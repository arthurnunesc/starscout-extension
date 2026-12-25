//! Opt-in, service-wide counts for the star integrity endpoint.
//!
//! The counters have fixed labels. Never add a repository, client, path or
//! per-request value here: see `plans/002-aggregate-api-usage-stats.md`.

use std::{
    fmt::Write,
    panic::{AssertUnwindSafe, resume_unwind},
    sync::{Arc, Mutex},
    time::Duration,
};

use axum::{
    extract::{Request, State},
    http::{HeaderMap, Method, StatusCode, header},
    middleware::Next,
    response::{IntoResponse, Response},
};
use futures_util::FutureExt;
use percent_encoding::percent_decode_str;
use subtle::ConstantTimeEq;
use tokio::time::Instant;

use crate::http::{error, integrity_path};

const SCRAPE_PATH: &str = "/internal/metrics";
const CONTENT_TYPE: &str = "text/plain; version=0.0.4; charset=utf-8";
const STATUS_GROUPS: [&str; 5] = ["2xx", "3xx", "4xx", "429", "5xx"];
const OUTCOMES: [&str; 2] = ["analyzed", "not_analyzed"];
const BUCKETS: [(&str, Duration); 11] = [
    ("0.01", Duration::from_millis(10)),
    ("0.025", Duration::from_millis(25)),
    ("0.05", Duration::from_millis(50)),
    ("0.1", Duration::from_millis(100)),
    ("0.25", Duration::from_millis(250)),
    ("0.5", Duration::from_millis(500)),
    ("1.0", Duration::from_secs(1)),
    ("2.5", Duration::from_millis(2500)),
    ("5.0", Duration::from_secs(5)),
    ("10.0", Duration::from_secs(10)),
    ("+Inf", Duration::MAX),
];

/// Set by the lookup handler on its response, so that the result is counted
/// without reading the body. Extensions are never sent to the client.
#[derive(Clone, Copy)]
pub struct Analyzed(pub bool);

#[derive(Clone, Default)]
struct Counts {
    requests: [u64; STATUS_GROUPS.len()],
    results: [u64; OUTCOMES.len()],
    buckets: [u64; BUCKETS.len()],
}

pub struct Metrics {
    token: String,
    // One lock covers each response update and each snapshot, so a scrape never
    // sees a partly recorded response. Do not hold it across an await.
    counts: Mutex<Counts>,
}

impl Metrics {
    pub fn new(token: &str) -> Arc<Self> {
        Arc::new(Self {
            token: token.to_owned(),
            counts: Mutex::default(),
        })
    }

    fn record(&self, status: StatusCode, analyzed: Option<Analyzed>, elapsed: Duration) {
        let group = match status.as_u16() {
            200..=299 => 0,
            300..=399 => 1,
            429 => 3,
            400..=499 => 2,
            _ => 4,
        };
        let mut counts = self.counts.lock().unwrap();
        counts.requests[group] += 1;
        if let (StatusCode::OK, Some(Analyzed(analyzed))) = (status, analyzed) {
            counts.results[usize::from(!analyzed)] += 1;
            for (count, (_, limit)) in counts.buckets.iter_mut().zip(BUCKETS) {
                *count += u64::from(elapsed <= limit);
            }
        }
    }

    fn render(&self) -> String {
        let counts = self.counts.lock().unwrap().clone();
        let mut out = String::new();
        family(
            &mut out,
            "starscout_star_integrity_requests_total",
            "Star integrity API requests by status group, counted at response start.",
            "status_group",
            STATUS_GROUPS.into_iter().zip(counts.requests),
        );
        family(
            &mut out,
            "starscout_star_integrity_results_total",
            "Successful star integrity lookups by dataset coverage.",
            "outcome",
            OUTCOMES.into_iter().zip(counts.results),
        );
        family(
            &mut out,
            "starscout_star_integrity_response_start_seconds_bucket_total",
            "Successful lookups by time to response start, cumulative by upper bound.",
            "le",
            BUCKETS.into_iter().map(|(le, _)| le).zip(counts.buckets),
        );
        out
    }

    fn authorized(&self, headers: &HeaderMap) -> bool {
        let mut values = headers.get_all(header::AUTHORIZATION).iter();
        let (Some(value), None) = (values.next(), values.next()) else {
            return false;
        };
        let value = value.as_bytes();
        value
            .split_at_checked("Bearer ".len())
            .is_some_and(|(scheme, token)| {
                scheme.eq_ignore_ascii_case(b"Bearer ")
                    && bool::from(token.ct_eq(self.token.as_bytes()))
            })
    }

    fn scrape(&self, req: &Request) -> Response {
        // Serve only the exact raw path. Encoded forms are more likely to pass
        // a proxy rule, and a collector has no need for them.
        if req.method() != Method::GET
            || req.uri().path() != SCRAPE_PATH
            || !self.authorized(req.headers())
        {
            return error(StatusCode::NOT_FOUND, "Not Found");
        }
        (
            [
                (header::CONTENT_TYPE, CONTENT_TYPE),
                (header::CACHE_CONTROL, "no-store"),
            ],
            self.render(),
        )
            .into_response()
    }
}

fn family(
    out: &mut String,
    name: &str,
    help: &str,
    label: &str,
    samples: impl Iterator<Item = (&'static str, u64)>,
) {
    let _ = writeln!(out, "# HELP {name} {help}\n# TYPE {name} counter");
    for (value, count) in samples {
        let _ = writeln!(out, "{name}{{{label}=\"{value}\"}} {count}");
    }
}

/// Outermost middleware. It is installed only when a scrape token is set.
pub async fn observe(State(metrics): State<Arc<Metrics>>, req: Request, next: Next) -> Response {
    let start = Instant::now();
    let path = percent_decode_str(req.uri().path()).decode_utf8_lossy();
    if path.trim_end_matches('/') == SCRAPE_PATH {
        return metrics.scrape(&req);
    }
    let lookup = req.method() == Method::GET && integrity_path(&path).is_some();
    drop(path); // It can borrow from the request.
    if !lookup {
        return next.run(req).await;
    }
    // The router turns handler panics into a 500. Count one that escapes it, then
    // let it continue. A dropped request (client disconnect) records nothing.
    match AssertUnwindSafe(next.run(req)).catch_unwind().await {
        Ok(response) => {
            let analyzed = response.extensions().get::<Analyzed>().copied();
            metrics.record(response.status(), analyzed, start.elapsed());
            response
        }
        Err(panic) => {
            metrics.record(StatusCode::INTERNAL_SERVER_ERROR, None, start.elapsed());
            resume_unwind(panic)
        }
    }
}

#[cfg(test)]
mod tests {
    use axum::{
        Router,
        body::{Body, Bytes, to_bytes},
        http::Uri,
        middleware::from_fn_with_state,
    };
    use tower::ServiceExt;

    use super::*;

    const TOKEN: &str = "synthetic-scrape-token-0123456789abcdef";
    const LOOKUP: &str = "/repos/Owner/repo/star-integrity";

    /// Stands in for the API: the repository segment selects the behavior.
    async fn upstream(uri: Uri) -> Response {
        let repo = uri.path().split('/').nth(3).unwrap_or_default();
        if let Some(ms) = repo.strip_prefix("wait") {
            tokio::time::sleep(Duration::from_millis(ms.parse().unwrap())).await;
        }
        let body = match repo {
            "panic" => panic!("synthetic failure before headers"),
            "hang" => std::future::pending().await,
            "broken" => Body::from_stream(futures_util::stream::iter([
                Ok(Bytes::from_static(b"{")),
                Err(std::io::Error::other("synthetic failure after headers")),
            ])),
            _ => Body::empty(),
        };
        let mut response = body.into_response();
        if let Some(status) = repo.strip_prefix("status") {
            *response.status_mut() = status.parse().unwrap();
        }
        // Set on error responses too: only a 200 may count as a result.
        if repo != "unmarked" {
            response
                .extensions_mut()
                .insert(Analyzed(repo != "missing"));
        }
        response
    }

    fn app() -> (Arc<Metrics>, Router) {
        let metrics = Metrics::new(TOKEN);
        let app = Router::new()
            .fallback(upstream)
            .layer(from_fn_with_state(metrics.clone(), observe));
        (metrics, app)
    }

    async fn send(app: &Router, method: &str, uri: &str, auth: &[&[u8]]) -> Response {
        let mut req = Request::builder().method(method).uri(uri);
        for value in auth {
            req = req.header(header::AUTHORIZATION, *value);
        }
        app.clone()
            .oneshot(req.body(Body::empty()).unwrap())
            .await
            .unwrap()
    }

    async fn lookup(app: &Router, repo: &str) -> Response {
        send(
            app,
            "GET",
            &LOOKUP.replace("repo/", &format!("{repo}/")),
            &[],
        )
        .await
    }

    fn counts(metrics: &Metrics) -> ([u64; 5], [u64; 2], [u64; 11]) {
        let c = metrics.counts.lock().unwrap().clone();
        (c.requests, c.results, c.buckets)
    }

    #[tokio::test(start_paused = true)]
    async fn exposition_has_only_the_fixed_series() {
        let (_, app) = app();
        let canary = Request::builder()
            .uri("/repos/owner-canary/repo-canary/star-integrity?query=canary")
            .header(header::USER_AGENT, "agent-canary")
            .header("x-forwarded-for", "192.0.2.77")
            .header(header::AUTHORIZATION, "credential-canary");
        app.clone()
            .oneshot(canary.body(Body::empty()).unwrap())
            .await
            .unwrap();
        lookup(&app, "missing").await;
        lookup(&app, "status429").await;
        let auth = format!("Bearer {TOKEN}");
        let response = send(&app, "GET", SCRAPE_PATH, &[auth.as_bytes()]).await;
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(response.headers()[header::CONTENT_TYPE], CONTENT_TYPE);
        assert_eq!(response.headers()[header::CACHE_CONTROL], "no-store");
        let body = to_bytes(response.into_body(), 1 << 16).await.unwrap();
        // Compare the whole document, so that any new series, label, timestamp,
        // duration sum, exemplar or request value fails here.
        assert_eq!(
            std::str::from_utf8(&body).unwrap(),
            r#"# HELP starscout_star_integrity_requests_total Star integrity API requests by status group, counted at response start.
# TYPE starscout_star_integrity_requests_total counter
starscout_star_integrity_requests_total{status_group="2xx"} 2
starscout_star_integrity_requests_total{status_group="3xx"} 0
starscout_star_integrity_requests_total{status_group="4xx"} 0
starscout_star_integrity_requests_total{status_group="429"} 1
starscout_star_integrity_requests_total{status_group="5xx"} 0
# HELP starscout_star_integrity_results_total Successful star integrity lookups by dataset coverage.
# TYPE starscout_star_integrity_results_total counter
starscout_star_integrity_results_total{outcome="analyzed"} 1
starscout_star_integrity_results_total{outcome="not_analyzed"} 1
# HELP starscout_star_integrity_response_start_seconds_bucket_total Successful lookups by time to response start, cumulative by upper bound.
# TYPE starscout_star_integrity_response_start_seconds_bucket_total counter
starscout_star_integrity_response_start_seconds_bucket_total{le="0.01"} 2
starscout_star_integrity_response_start_seconds_bucket_total{le="0.025"} 2
starscout_star_integrity_response_start_seconds_bucket_total{le="0.05"} 2
starscout_star_integrity_response_start_seconds_bucket_total{le="0.1"} 2
starscout_star_integrity_response_start_seconds_bucket_total{le="0.25"} 2
starscout_star_integrity_response_start_seconds_bucket_total{le="0.5"} 2
starscout_star_integrity_response_start_seconds_bucket_total{le="1.0"} 2
starscout_star_integrity_response_start_seconds_bucket_total{le="2.5"} 2
starscout_star_integrity_response_start_seconds_bucket_total{le="5.0"} 2
starscout_star_integrity_response_start_seconds_bucket_total{le="10.0"} 2
starscout_star_integrity_response_start_seconds_bucket_total{le="+Inf"} 2
"#
        );
    }

    #[tokio::test]
    async fn only_successful_results_reach_coverage_and_latency() {
        let (metrics, app) = app();
        for repo in [
            "status307",
            "status422",
            "status429",
            "status500",
            "status503",
        ] {
            lookup(&app, repo).await;
        }
        lookup(&app, "status204").await;
        lookup(&app, "unmarked").await;
        assert_eq!(counts(&metrics), ([2, 1, 1, 1, 2], [0; 2], [0; 11]));
    }

    #[tokio::test(start_paused = true)]
    async fn latency_buckets_are_cumulative_with_inclusive_bounds() {
        let (metrics, app) = app();
        lookup(&app, "wait25").await;
        assert_eq!(counts(&metrics).2, [0, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1]);
        lookup(&app, "wait26").await;
        assert_eq!(counts(&metrics).2, [0, 1, 2, 2, 2, 2, 2, 2, 2, 2, 2]);
        lookup(&app, "wait10001").await;
        assert_eq!(counts(&metrics).2, [0, 1, 2, 2, 2, 2, 2, 2, 2, 2, 3]);
    }

    #[tokio::test]
    async fn escaping_panic_counts_once_and_keeps_unwinding() {
        let (metrics, app) = app();
        let result = AssertUnwindSafe(lookup(&app, "panic")).catch_unwind().await;
        assert_eq!(
            result.unwrap_err().downcast_ref::<&str>(),
            Some(&"synthetic failure before headers")
        );
        assert_eq!(counts(&metrics), ([0, 0, 0, 0, 1], [0; 2], [0; 11]));
    }

    #[tokio::test]
    async fn failure_after_headers_keeps_the_recorded_result() {
        let (metrics, app) = app();
        let response = lookup(&app, "broken").await;
        assert_eq!(response.status(), StatusCode::OK);
        let recorded = counts(&metrics);
        assert!(to_bytes(response.into_body(), 1024).await.is_err());
        assert_eq!(counts(&metrics), recorded);
        assert_eq!((recorded.0, recorded.1), ([1, 0, 0, 0, 0], [1, 0]));
        assert_eq!(recorded.2[10], 1);
    }

    #[tokio::test(start_paused = true)]
    async fn request_dropped_before_headers_records_nothing() {
        let (metrics, app) = app();
        let request = lookup(&app, "hang");
        assert!(
            tokio::time::timeout(Duration::from_secs(1), request)
                .await
                .is_err()
        );
        assert_eq!(counts(&metrics), ([0; 5], [0; 2], [0; 11]));
    }

    #[tokio::test]
    async fn counts_only_get_on_the_decoded_endpoint_shape() {
        let (metrics, app) = app();
        for (method, uri) in [
            ("HEAD", LOOKUP),
            ("POST", LOOKUP),
            ("OPTIONS", LOOKUP),
            ("GET", "/health"),
            ("GET", "/unmatched/star-integrity"),
            ("GET", "/repos/Owner/star-integrity"),
            ("GET", "/repos//repo/star-integrity"),
            ("GET", "/repos/a/b/c/star-integrity"),
            ("GET", "/repos/Owner/repo/star-integrity/"),
            ("GET", "/repos/Owner/repo/star-integrity%2F"),
            ("GET", SCRAPE_PATH),
        ] {
            send(&app, method, uri, &[]).await;
        }
        assert_eq!(counts(&metrics).0, [0; 5]);
        send(&app, "GET", "/repos/Owner%2Frepo/star%2Dintegrity?a=b", &[]).await;
        assert_eq!(counts(&metrics).0, [1, 0, 0, 0, 0]);
    }

    #[tokio::test]
    async fn scrape_needs_the_exact_request() {
        let (_, app) = app();
        let good = format!("Bearer {TOKEN}");
        let good = good.as_bytes();
        let valid: &[&[u8]] = &[good];
        let lower = format!("bearer {TOKEN}");
        for auth in [good, lower.as_bytes()] {
            let response = send(&app, "GET", SCRAPE_PATH, &[auth]).await;
            assert_eq!(response.status(), StatusCode::OK);
        }

        let long = format!("Bearer {TOKEN}x");
        let spaced = format!("Bearer  {TOKEN}");
        let basic = format!("Basic {TOKEN}");
        let list = format!("Bearer {TOKEN}, Bearer {TOKEN}");
        let bad_auth: &[&[&[u8]]] = &[
            &[],
            &[b""],
            &[b"Bearer"],
            &[b"Bearer "],
            &[b"Bearer wrong"],
            &[b"Bearer \xff"],
            &[TOKEN.as_bytes()],
            &[&good[..good.len() - 1]],
            &[long.as_bytes()],
            &[spaced.as_bytes()],
            &[basic.as_bytes()],
            &[list.as_bytes()],
            &[good, good],
            &[good, b"Bearer wrong"],
        ];
        let rejected = bad_auth
            .iter()
            .map(|auth| ("GET", SCRAPE_PATH, *auth))
            .chain(
                ["HEAD", "POST", "PUT", "DELETE", "OPTIONS"]
                    .map(|method| (method, SCRAPE_PATH, valid)),
            )
            .chain(
                [
                    "/internal/metrics/",
                    "/internal/metrics//",
                    "/internal/metrics%2F",
                    "/internal%2Fmetrics",
                    "/internal/%6Detrics",
                ]
                .map(|path| ("GET", path, valid)),
            );
        for (method, path, auth) in rejected {
            let response = send(&app, method, path, auth).await;
            assert_eq!(response.status(), StatusCode::NOT_FOUND, "{method} {path}");
            assert!(!response.headers().contains_key(header::ALLOW));
            assert!(!response.headers().contains_key(header::LOCATION));
            let body = to_bytes(response.into_body(), 1024).await.unwrap();
            assert!(!body.windows(9).any(|w| w == b"starscout"));
        }
    }
}
