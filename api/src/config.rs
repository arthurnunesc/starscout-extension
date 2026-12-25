use std::{net::IpAddr, time::Duration};

use ipnet::IpNet;
use regex::Regex;

pub const DEFAULT_CORS: &str = r"^(https://github\.com|http://localhost(:\d+)?|http://127\.0\.0\.1(:\d+)?|chrome-extension://.+|moz-extension://.+)$";

pub struct Config {
    pub name: String,
    pub version: String,
    pub docs: bool,
    pub dsn: String,
    pub token: Option<String>,
    pub metrics_token: Option<String>,
    pub github_base: reqwest::Url,
    pub github_ca_file: Option<String>,
    pub cache_ttl: i64,
    pub rate: i64,
    pub cors: Regex,
    pub max_age: i64,
    pub log_level: tracing::Level,
    pub host: IpAddr,
    pub port: u16,
    pub trusted_proxies: Vec<IpNet>,
    pub pool_min: u32,
    pub pool_max: u32,
    pub acquire: Duration,
    pub statement: Duration,
    pub admission: usize,
    pub github_inflight: usize,
    pub github_wait: Duration,
    pub github_timeout: Duration,
    pub github_connect: Duration,
    pub deadline: Duration,
    pub limiter_size: usize,
    pub drain: Duration,
}

impl Config {
    pub fn from_env() -> Result<Self, String> {
        Self::load(|key| std::env::var(key).ok())
    }

    pub fn load(get: impl Fn(&str) -> Option<String>) -> Result<Self, String> {
        let val = |key: &str, default: &str| {
            get(&format!("STARSCOUT_{key}")).unwrap_or_else(|| default.to_owned())
        };
        macro_rules! parse {
            ($key:literal, $default:literal, $ty:ty) => {
                val($key, $default)
                    .parse::<$ty>()
                    .map_err(|_| concat!("Invalid STARSCOUT_", $key).to_owned())?
            };
        }
        macro_rules! budget {
            ($key:literal, $default:literal) => {
                Duration::from_millis(parse!($key, $default, u64))
            };
        }
        let docs = match val("ENABLE_DOCS", "true").to_ascii_lowercase().as_str() {
            "1" | "true" | "yes" | "on" | "t" | "y" => true,
            "0" | "false" | "no" | "off" | "f" | "n" => false,
            _ => return Err("Invalid STARSCOUT_ENABLE_DOCS".into()),
        };
        let pattern = val("CORS_ALLOW_ORIGIN_REGEX", DEFAULT_CORS);
        let cors = Regex::new(&format!(r"\A(?:{pattern})\z"))
            .map_err(|_| "Unsupported STARSCOUT_CORS_ALLOW_ORIGIN_REGEX")?;
        let trusted_proxies = val("TRUSTED_PROXIES", "")
            .split(',')
            .map(str::trim)
            .filter(|x| !x.is_empty())
            .map(|x| {
                x.parse::<IpNet>()
                    .or_else(|_| x.parse::<IpAddr>().map(IpNet::from))
            })
            .collect::<Result<Vec<_>, _>>()
            .map_err(|_| "Invalid STARSCOUT_TRUSTED_PROXIES")?;
        if trusted_proxies.iter().any(|p| p.prefix_len() == 0) {
            return Err("STARSCOUT_TRUSTED_PROXIES must not trust all addresses".into());
        }
        let github_base = parse!("GITHUB_BASE_URL", "https://api.github.com", reqwest::Url);
        let github_ca_file = get("STARSCOUT_TEST_GITHUB_CA_FILE").filter(|s| !s.is_empty());
        let log_level = match val("LOG_LEVEL", "info").to_ascii_lowercase().as_str() {
            "warning" => tracing::Level::WARN,
            "critical" => tracing::Level::ERROR,
            level => level.parse().map_err(|_| "Invalid STARSCOUT_LOG_LEVEL")?,
        };
        if !matches!(github_base.scheme(), "http" | "https")
            || github_base.host().is_none()
            || !github_base.username().is_empty()
            || github_base.password().is_some()
            || github_base.query().is_some()
            || github_base.fragment().is_some()
            || (github_base.scheme() == "http"
                && !matches!(github_base.host_str(), Some("127.0.0.1" | "[::1]")))
        {
            return Err(
                "Invalid STARSCOUT_GITHUB_BASE_URL (HTTPS required except loopback)".into(),
            );
        }
        let metrics_token = get("STARSCOUT_METRICS_SCRAPE_TOKEN").filter(|s| !s.trim().is_empty());
        // Refuse a token that is easy to guess or cannot be sent as a bearer value.
        if metrics_token
            .as_ref()
            .is_some_and(|t| t.len() < 32 || !t.bytes().all(|b| b.is_ascii_graphic()))
        {
            return Err(
                "Invalid STARSCOUT_METRICS_SCRAPE_TOKEN (32 or more visible ASCII characters)"
                    .into(),
            );
        }
        let cfg = Self {
            name: val("APP_NAME", "StarScout API"),
            version: val("APP_VERSION", "0.1.0"),
            docs,
            dsn: get("STARSCOUT_DATABASE_URL")
                .filter(|s| !s.trim().is_empty())
                .ok_or("STARSCOUT_DATABASE_URL is required")?,
            token: get("STARSCOUT_GITHUB_TOKEN").filter(|s| !s.trim().is_empty()),
            metrics_token,
            github_base,
            github_ca_file,
            cache_ttl: parse!("GITHUB_REPO_CACHE_TTL_SECONDS", "3600", i64),
            rate: parse!("REPO_INTEGRITY_RATE_LIMIT_PER_MINUTE", "60", i64),
            cors,
            max_age: parse!("API_CACHE_MAX_AGE_SECONDS", "300", i64),
            log_level,
            host: parse!("HOST", "0.0.0.0", IpAddr),
            port: parse!("PORT", "8000", u16),
            trusted_proxies,
            pool_min: parse!("DB_POOL_MIN", "1", u32),
            pool_max: parse!("DB_POOL_MAX", "4", u32),
            acquire: budget!("DB_ACQUIRE_MS", "1000"),
            statement: budget!("DB_STATEMENT_MS", "2000"),
            admission: parse!("INTEGRITY_INFLIGHT", "64", usize),
            github_inflight: parse!("GITHUB_INFLIGHT", "8", usize),
            github_wait: budget!("GITHUB_WAIT_MS", "1000"),
            github_timeout: budget!("GITHUB_TIMEOUT_MS", "10000"),
            github_connect: budget!("GITHUB_CONNECT_MS", "2000"),
            deadline: budget!("INTEGRITY_DEADLINE_MS", "15000"),
            limiter_size: parse!("RATE_LIMITER_CAPACITY", "10000", usize),
            drain: budget!("DRAIN_MS", "20000"),
        };
        let valid_duration = |t: Duration| !t.is_zero() && t <= Duration::from_secs(60);
        if cfg.port == 0
            || cfg.pool_max == 0
            || cfg.pool_min > cfg.pool_max
            || [cfg.admission, cfg.github_inflight, cfg.limiter_size]
                .iter()
                .any(|&n| n == 0 || n > tokio::sync::Semaphore::MAX_PERMITS)
            || cfg.max_age < 0
            || cfg.deadline <= Duration::from_millis(250)
            || ![
                cfg.acquire,
                cfg.statement,
                cfg.github_wait,
                cfg.github_timeout,
                cfg.github_connect,
                cfg.deadline,
                cfg.drain,
            ]
            .into_iter()
            .all(valid_duration)
            || cfg.drain > Duration::from_secs(20)
        {
            return Err("Invalid StarScout resource limits".into());
        }
        Ok(cfg)
    }
}
