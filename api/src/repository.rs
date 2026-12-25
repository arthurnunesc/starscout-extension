use std::time::Duration;

use sqlx::{PgPool, Postgres, Row, pool::PoolConnection, postgres::PgPoolOptions};
use tokio::time::{Instant, timeout};

#[derive(Clone)]
pub struct Repository {
    pool: PgPool,
    statement: Duration,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Aggregate {
    pub suspected_non_legit_stars: i32,
    pub low_activity_count: i32,
    pub lockstep_count: i32,
    pub overlap_count: i32,
    pub analyzed_through: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Metadata {
    pub canonical_full_name: String,
    pub github_repo_id: i64,
    pub github_node_id: String,
    pub stargazers_count: i32,
}

const AGGREGATE_SQL: &str = "SELECT suspected_non_legit_stars, low_activity_count, \
    lockstep_count, overlap_count, analyzed_through FROM repo_aggregates WHERE repo = $1";
const CACHE_SQL: &str = "SELECT canonical_full_name, github_repo_id, github_node_id, \
    stargazers_count FROM github_repo_cache WHERE repo = $1 \
    AND fetched_at >= now() - ($2::bigint * interval '1 second')";
const SAVE_SQL: &str = "INSERT INTO github_repo_cache \
    (repo, canonical_full_name, github_repo_id, github_node_id, stargazers_count, fetched_at) \
    VALUES ($1, $2, $3, $4, $5, now()) ON CONFLICT (repo) DO UPDATE SET \
    canonical_full_name = EXCLUDED.canonical_full_name, github_repo_id = EXCLUDED.github_repo_id, \
    github_node_id = EXCLUDED.github_node_id, stargazers_count = EXCLUDED.stargazers_count, \
    fetched_at = now()";

// Verify exact wire types, not just SQL castability: row decoding relies on these.
const SCHEMA_SQL: &str = r#"
    SELECT bool_and(a.attnum IS NOT NULL AND a.atttypid = expected.type_name::regtype
                    AND a.attnotnull
                    AND (SELECT bool_and(has_column_privilege(c.oid, a.attname, privilege))
                         FROM unnest(string_to_array(expected.privileges, ',')) AS privilege))
    FROM (VALUES
      ('repo_aggregates', 'repo', 'text', 'SELECT'),
      ('repo_aggregates', 'suspected_non_legit_stars', 'integer', 'SELECT'),
      ('repo_aggregates', 'low_activity_count', 'integer', 'SELECT'),
      ('repo_aggregates', 'lockstep_count', 'integer', 'SELECT'),
      ('repo_aggregates', 'overlap_count', 'integer', 'SELECT'),
      ('repo_aggregates', 'analyzed_through', 'text', 'SELECT'),
      ('github_repo_cache', 'repo', 'text', 'SELECT,INSERT'),
      ('github_repo_cache', 'canonical_full_name', 'text', 'SELECT,INSERT,UPDATE'),
      ('github_repo_cache', 'github_repo_id', 'bigint', 'SELECT,INSERT,UPDATE'),
      ('github_repo_cache', 'github_node_id', 'text', 'SELECT,INSERT,UPDATE'),
      ('github_repo_cache', 'stargazers_count', 'integer', 'SELECT,INSERT,UPDATE'),
      ('github_repo_cache', 'fetched_at', 'timestamp with time zone', 'SELECT,INSERT,UPDATE')
    ) AS expected(table_name, column_name, type_name, privileges)
    LEFT JOIN pg_catalog.pg_class c ON c.oid = to_regclass(expected.table_name)
    LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
      AND a.attname = expected.column_name AND NOT a.attisdropped
"#;

impl Repository {
    pub async fn open(
        dsn: &str,
        min: u32,
        max: u32,
        acquire: Duration,
        statement: Duration,
    ) -> Result<Self, sqlx::Error> {
        let timeout = statement_timeout(statement);
        let pool = PgPoolOptions::new()
            .min_connections(min)
            .max_connections(max)
            .acquire_timeout(acquire)
            .after_connect(move |connection, _| {
                let timeout = timeout.clone();
                Box::pin(async move {
                    sqlx::query("SELECT set_config('statement_timeout', $1, false)")
                        .bind(timeout)
                        .execute(connection)
                        .await?;
                    Ok(())
                })
            })
            .connect(dsn)
            .await?;
        Ok(Self { pool, statement })
    }

    /// A pool that connects on first use, for router tests without a database.
    #[cfg(test)]
    pub fn disconnected(dsn: &str, acquire: Duration, statement: Duration) -> Self {
        let options = PgPoolOptions::new().acquire_timeout(acquire);
        Self {
            pool: options.connect_lazy(dsn).unwrap(),
            statement,
        }
    }

    async fn acquire(&self) -> Result<PoolConnection<Postgres>, sqlx::Error> {
        let start = Instant::now();
        let conn = self.pool.acquire().await;
        tracing::debug!(
            wait_ms = start.elapsed().as_millis() as u64,
            size = self.pool.size(),
            idle = self.pool.num_idle(),
            success = conn.is_ok(),
            "postgres checkout"
        );
        conn
    }

    async fn query<T>(
        &self,
        future: impl Future<Output = Result<T, sqlx::Error>>,
    ) -> Result<T, sqlx::Error> {
        let start = Instant::now();
        let result = timeout(self.statement, future)
            .await
            .unwrap_or_else(|_| Err(sqlx::Error::Protocol("query deadline expired".into())));
        tracing::debug!(
            elapsed_ms = start.elapsed().as_millis() as u64,
            success = result.is_ok(),
            "postgres statement"
        );
        result
    }

    pub async fn ready(&self) -> Result<(), sqlx::Error> {
        let mut conn = self.acquire().await?;
        let valid: bool = self
            .query(sqlx::query_scalar(SCHEMA_SQL).fetch_one(&mut *conn))
            .await?;
        if !valid {
            return Err(sqlx::Error::Protocol(
                "required schema or privileges unavailable".into(),
            ));
        }
        // Planning the actual upsert checks the conflict arbiter and remaining write
        // privileges without changing data or issuing DDL.
        self.query(
            sqlx::query(&format!("EXPLAIN {SAVE_SQL}"))
                .bind("")
                .bind("")
                .bind(0_i64)
                .bind("")
                .bind(0_i32)
                .execute(&mut *conn),
        )
        .await?;
        Ok(())
    }

    pub async fn aggregate(&self, key: &str) -> Result<Option<Aggregate>, sqlx::Error> {
        let mut conn = self.acquire().await?;
        self.query(
            sqlx::query(AGGREGATE_SQL)
                .bind(key)
                .fetch_optional(&mut *conn),
        )
        .await?
        .map(|row| {
            Ok(Aggregate {
                suspected_non_legit_stars: row.try_get("suspected_non_legit_stars")?,
                low_activity_count: row.try_get("low_activity_count")?,
                lockstep_count: row.try_get("lockstep_count")?,
                overlap_count: row.try_get("overlap_count")?,
                analyzed_through: row.try_get("analyzed_through")?,
            })
        })
        .transpose()
    }

    pub async fn cached(&self, key: &str, ttl: i64) -> Result<Option<Metadata>, sqlx::Error> {
        let mut conn = self.acquire().await?;
        self.query(
            sqlx::query(CACHE_SQL)
                .bind(key)
                .bind(ttl)
                .fetch_optional(&mut *conn),
        )
        .await?
        .map(|row| {
            Ok(Metadata {
                canonical_full_name: row.try_get("canonical_full_name")?,
                github_repo_id: row.try_get("github_repo_id")?,
                github_node_id: row.try_get("github_node_id")?,
                stargazers_count: row.try_get("stargazers_count")?,
            })
        })
        .transpose()
    }

    pub async fn save(&self, key: &str, metadata: &Metadata) -> Result<(), sqlx::Error> {
        let mut conn = self.acquire().await?;
        self.query(
            sqlx::query(SAVE_SQL)
                .bind(key)
                .bind(&metadata.canonical_full_name)
                .bind(metadata.github_repo_id)
                .bind(&metadata.github_node_id)
                .bind(metadata.stargazers_count)
                .execute(&mut *conn),
        )
        .await?;
        Ok(())
    }

    pub async fn close(&self) {
        self.pool.close().await;
    }
}

fn statement_timeout(duration: Duration) -> String {
    // Zero means "disabled" to Postgres. Round up sub-millisecond budgets.
    let millis = duration.as_nanos().div_ceil(1_000_000);
    format!("{}ms", millis.clamp(1, i32::MAX as u128))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn statement_timeout_is_bounded_and_never_disabled() {
        assert_eq!(statement_timeout(Duration::ZERO), "1ms");
        assert_eq!(statement_timeout(Duration::from_nanos(1)), "1ms");
        assert_eq!(statement_timeout(Duration::from_micros(1001)), "2ms");
        assert_eq!(statement_timeout(Duration::MAX), "2147483647ms");
    }

    #[test]
    fn queries_preserve_key_and_freshness_contract() {
        assert!(AGGREGATE_SQL.contains("WHERE repo = $1"));
        assert!(CACHE_SQL.contains("fetched_at >= now()"));
        assert!(SAVE_SQL.contains("ON CONFLICT (repo) DO UPDATE"));
    }
}
