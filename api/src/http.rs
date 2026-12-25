use std::{
    net::{IpAddr, SocketAddr},
    panic::AssertUnwindSafe,
    sync::{
        Arc, LazyLock, Mutex,
        atomic::{AtomicBool, AtomicU64, Ordering},
    },
    time::Duration,
};

use axum::{
    Json, Router,
    body::{Body, HttpBody},
    extract::{ConnectInfo, Request, State},
    http::{HeaderMap, HeaderValue, Method, StatusCode, header, request::Parts},
    middleware::from_fn_with_state,
    response::{Html, IntoResponse, Response},
};
use futures_util::FutureExt;
use percent_encoding::{AsciiSet, CONTROLS, percent_decode_str, utf8_percent_encode};
use regex::Regex;
use serde_json::{Value, json};
use tokio::{
    sync::Semaphore,
    time::{Instant, timeout_at},
};

use crate::{
    config::Config,
    github::GitHub,
    integrity::Integrity,
    metrics::{self, Analyzed, Metrics},
    rate_limit::{self, Decision, Limiter},
    refresh::Refresh,
    repository::Repository,
};

const OWNER: &str = r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$";
const REPO: &str = r"^[A-Za-z0-9_.-]+$";
static OWNER_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(OWNER).unwrap());
static REPO_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(REPO).unwrap());
const CORS_METHODS: &str = "GET, OPTIONS";
const CORS_HEADERS: &str = "Accept, Accept-Language, Content-Language, Content-Type";
const REDIRECT_ENCODE: &AsciiSet = &CONTROLS.add(b' ').add(b'?').add(b'#').add(b'%').add(b'\\');

#[derive(Clone)]
pub struct App(Arc<AppState>);

struct AppState {
    config: Arc<Config>,
    db: Repository,
    refresh: Refresh,
    limiter: Mutex<Limiter>,
    admission: Arc<Semaphore>,
    stopping: AtomicBool,
    openapi: Value,
    cache_control: HeaderValue,
    overloaded: AtomicU64,
}

impl App {
    pub async fn open(config: Config) -> Result<Self, &'static str> {
        let github = GitHub::new(
            config.github_base.clone(),
            config.token.as_deref(),
            config.github_connect,
            config.github_ca_file.as_deref(),
        )
        .map_err(|_| "GitHub client configuration is invalid")?;
        let db = Repository::open(
            &config.dsn,
            config.pool_min,
            config.pool_max,
            config.acquire,
            config.statement,
        )
        .await
        .map_err(|_| "Postgres connection failed")?;
        db.ready()
            .await
            .map_err(|_| "Required Postgres tables or permissions unavailable")?;
        Ok(Self::new(config, github, db))
    }

    fn new(config: Config, github: GitHub, db: Repository) -> Self {
        let cache_control = format!("public, max-age={}", config.max_age)
            .parse()
            .unwrap();
        let mut openapi: Value = serde_json::from_str(include_str!("../openapi.json")).unwrap();
        openapi["info"] = json!({"title": config.name, "version": config.version});
        let config = Arc::new(config);
        Self(Arc::new(AppState {
            admission: Arc::new(Semaphore::new(config.admission)),
            refresh: Refresh::new(config.clone(), db.clone(), github),
            config,
            db,
            limiter: Mutex::default(),
            stopping: AtomicBool::new(false),
            openapi,
            cache_control,
            overloaded: AtomicU64::new(0),
        }))
    }

    pub fn router(&self) -> Router {
        let router = Router::new().fallback(dispatch).with_state(self.clone());
        match &self.0.config.metrics_token {
            Some(token) => router.layer(from_fn_with_state(Metrics::new(token), metrics::observe)),
            None => router,
        }
    }

    pub fn stop(&self) {
        self.0.stopping.store(true, Ordering::Release);
        self.0.admission.close();
    }

    pub async fn drain(&self) {
        self.0.refresh.drain().await;
        self.0.db.close().await;
    }

    pub async fn maintenance(&self) {
        let mut tick = tokio::time::interval(Duration::from_secs(30));
        tick.tick().await;
        loop {
            tick.tick().await;
            let size = self.0.limiter.lock().unwrap().prune(Instant::now());
            tracing::info!(
                limiter_entries = size,
                inflight = self.0.config.admission - self.0.admission.available_permits(),
                overload_rejections = self.0.overloaded.swap(0, Ordering::Relaxed),
                "capacity"
            );
        }
    }
}

fn unavailable() -> Response {
    (
        StatusCode::SERVICE_UNAVAILABLE,
        [
            (header::CACHE_CONTROL, "no-store"),
            (header::RETRY_AFTER, "1"),
        ],
        Json(json!({"detail":"Service unavailable."})),
    )
        .into_response()
}

pub(crate) fn error(status: StatusCode, message: &'static str) -> Response {
    (status, Json(json!({"detail":message}))).into_response()
}

enum Route<'a> {
    Health,
    Ready,
    Openapi,
    Docs,
    OAuth,
    Redoc,
    Integrity(&'a str, &'a str),
}

impl Route<'_> {
    fn supports_head(&self) -> bool {
        matches!(self, Self::Openapi | Self::Docs | Self::OAuth | Self::Redoc)
    }

    fn name(&self) -> &'static str {
        match self {
            Self::Health => "/health",
            Self::Ready => "/ready",
            Self::Openapi => "/openapi.json",
            Self::Docs => "/docs",
            Self::OAuth => "/docs/oauth2-redirect",
            Self::Redoc => "/redoc",
            Self::Integrity(..) => "/repos/{owner}/{repo}/star-integrity",
        }
    }
}

fn route<'a>(path: &'a str, config: &Config, peer: IpAddr) -> Option<Route<'a>> {
    match path {
        "/health" => Some(Route::Health),
        "/ready" if peer.is_loopback() => Some(Route::Ready),
        "/openapi.json" => Some(Route::Openapi),
        "/docs" if config.docs => Some(Route::Docs),
        "/docs/oauth2-redirect" if config.docs => Some(Route::OAuth),
        "/redoc" if config.docs => Some(Route::Redoc),
        _ => integrity_path(path).map(|(owner, repo)| Route::Integrity(owner, repo)),
    }
}

/// The owner and repo segments of a decoded lookup path, before validation.
pub(crate) fn integrity_path(path: &str) -> Option<(&str, &str)> {
    let mut fields = path.strip_prefix("/repos/")?.split('/');
    match (fields.next(), fields.next(), fields.next(), fields.next()) {
        (Some(owner), Some(repo), Some("star-integrity"), None)
            if !owner.is_empty() && !repo.is_empty() =>
        {
            Some((owner, repo))
        }
        _ => None,
    }
}

async fn dispatch(State(App(app)): State<App>, req: Request) -> Response {
    let (req, _) = req.into_parts();
    let start = Instant::now();
    let path = percent_decode_str(req.uri.path()).decode_utf8_lossy();
    let peer = req
        .extensions
        .get::<ConnectInfo<SocketAddr>>()
        .map(|addr| addr.0.ip())
        .unwrap_or(IpAddr::from([0, 0, 0, 0]));
    let origin = req
        .headers
        .get(header::ORIGIN)
        .filter(|o| o.to_str().is_ok_and(|s| app.config.cors.is_match(s)));
    let mut response = if req.method == Method::OPTIONS
        && req.headers.contains_key(header::ORIGIN)
        && req
            .headers
            .contains_key(header::ACCESS_CONTROL_REQUEST_METHOD)
    {
        preflight(&req.headers, origin)
    } else {
        let matched = route(&path, &app.config, peer);
        let template = matched.as_ref().map_or("unmatched", Route::name);
        let mut response = AssertUnwindSafe(serve(&app, &req, &path, matched, peer, start))
            .catch_unwind()
            .await
            .unwrap_or_else(|_| {
                tracing::error!(route = template, "unexpected handler failure");
                (
                    StatusCode::INTERNAL_SERVER_ERROR,
                    [(header::CACHE_CONTROL, "no-store")],
                    Json(json!({"detail":"Internal Server Error"})),
                )
                    .into_response()
            });
        if let Some(origin) = origin {
            cors_headers(response.headers_mut(), origin);
        }
        tracing::debug!(
            route = template,
            status = response.status().as_u16(),
            elapsed_ms = start.elapsed().as_millis() as u64,
            "request finished"
        );
        response
    };
    if req.method == Method::HEAD {
        if let Some(length) = response.body().size_hint().exact() {
            response
                .headers_mut()
                .entry(header::CONTENT_LENGTH)
                .or_insert(length.into());
        }
        *response.body_mut() = Body::empty();
    }
    response
}

fn cors_headers(headers: &mut HeaderMap, origin: &HeaderValue) {
    headers.insert(header::ACCESS_CONTROL_ALLOW_ORIGIN, origin.clone());
    headers.insert(header::VARY, HeaderValue::from_static("Origin"));
}

fn preflight(headers: &HeaderMap, origin: Option<&HeaderValue>) -> Response {
    let mut refused = Vec::new();
    if origin.is_none() {
        refused.push("origin");
    }
    if !headers
        .get(header::ACCESS_CONTROL_REQUEST_METHOD)
        .is_some_and(|m| m == "GET" || m == "OPTIONS")
    {
        refused.push("method");
    }
    if headers
        .get(header::ACCESS_CONTROL_REQUEST_HEADERS)
        .is_some_and(|h| {
            h.to_str().map_or(true, |s| {
                s.split(',').any(|v| {
                    ![
                        "accept",
                        "accept-language",
                        "content-language",
                        "content-type",
                    ]
                    .iter()
                    .any(|name| v.trim().eq_ignore_ascii_case(name))
                })
            })
        })
    {
        refused.push("headers");
    }
    if headers.contains_key("access-control-request-private-network") {
        refused.push("private-network");
    }
    let mut response = if refused.is_empty() {
        "OK".into_response()
    } else {
        (
            StatusCode::BAD_REQUEST,
            format!("Disallowed CORS {}", refused.join(", ")),
        )
            .into_response()
    };
    let h = response.headers_mut();
    h.insert(
        header::ACCESS_CONTROL_ALLOW_HEADERS,
        HeaderValue::from_static(CORS_HEADERS),
    );
    h.insert(
        header::ACCESS_CONTROL_ALLOW_METHODS,
        HeaderValue::from_static(CORS_METHODS),
    );
    h.insert(
        header::ACCESS_CONTROL_MAX_AGE,
        HeaderValue::from_static("600"),
    );
    h.insert(header::VARY, HeaderValue::from_static("Origin"));
    if let Some(origin) = origin {
        cors_headers(h, origin);
    }
    response
}

async fn serve(
    app: &AppState,
    req: &Parts,
    path: &str,
    route_match: Option<Route<'_>>,
    peer: IpAddr,
    start: Instant,
) -> Response {
    let get = req.method == Method::GET;
    if get && path.ends_with("/star-integrity") {
        let ip = rate_limit::client_ip(peer, &req.headers, &app.config.trusted_proxies);
        match app.limiter.lock().unwrap().check(
            ip,
            Instant::now(),
            app.config.rate,
            app.config.limiter_size,
        ) {
            Decision::Allow => {}
            Decision::Full => {
                app.overloaded.fetch_add(1, Ordering::Relaxed);
                return unavailable();
            }
            Decision::Limited(wait) => {
                let mut response = error(StatusCode::TOO_MANY_REQUESTS, "Rate limit exceeded.");
                response
                    .headers_mut()
                    .insert(header::RETRY_AFTER, wait.into());
                return response;
            }
        }
    }
    let Some(matched) = route_match else {
        let alternative = if path.ends_with('/') {
            path.trim_end_matches('/').to_owned()
        } else {
            format!("{path}/")
        };
        if path != "/" && route(&alternative, &app.config, peer).is_some() {
            let scheme = if rate_limit::https(peer, &req.headers, &app.config.trusted_proxies) {
                "https"
            } else {
                "http"
            };
            let target_path = utf8_percent_encode(&alternative, REDIRECT_ENCODE);
            let query = req.uri.query().map(|q| format!("?{q}")).unwrap_or_default();
            let host = req.headers.get(header::HOST).and_then(|h| h.to_str().ok());
            let location = host.map_or_else(
                || format!("{target_path}{query}"),
                |h| format!("{scheme}://{h}{target_path}{query}"),
            );
            if let Ok(location) = HeaderValue::from_str(&location) {
                return (
                    StatusCode::TEMPORARY_REDIRECT,
                    [(header::LOCATION, location)],
                )
                    .into_response();
            }
        }
        return error(StatusCode::NOT_FOUND, "Not Found");
    };
    let supports_head = matched.supports_head();
    if !(get || supports_head && req.method == Method::HEAD) {
        let mut response = error(StatusCode::METHOD_NOT_ALLOWED, "Method Not Allowed");
        let allow = if supports_head { "HEAD, GET" } else { "GET" };
        response
            .headers_mut()
            .insert(header::ALLOW, HeaderValue::from_static(allow));
        return response;
    }
    match matched {
        Route::Health => Json(json!({"status":"ok", "service":app.config.name})).into_response(),
        Route::Ready => {
            if app.stopping.load(Ordering::Acquire) || app.db.ready().await.is_err() {
                unavailable()
            } else {
                ([(header::CACHE_CONTROL, "no-store")], Json(json!({"status":"ready"}))).into_response()
            }
        },
        Route::Openapi => Json(&app.openapi).into_response(),
        Route::Docs => Html(concat!(
            "<!DOCTYPE html><html><title>StarScout API</title>",
            "<link rel=\"stylesheet\" href=\"https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css\">",
            "<div id=\"swagger-ui\"></div><script src=\"https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js\"></script>",
            "<script>SwaggerUIBundle({url:'/openapi.json',dom_id:'#swagger-ui'})</script></html>",
        )).into_response(),
        Route::Redoc => Html(concat!(
            "<!DOCTYPE html><html><title>StarScout API</title><redoc spec-url='/openapi.json'></redoc>",
            "<script src='https://cdn.jsdelivr.net/npm/redoc@2/bundles/redoc.standalone.js'></script></html>",
        )).into_response(),
        Route::OAuth => Html("<!DOCTYPE html><html><title>OAuth redirect</title></html>").into_response(),
        Route::Integrity(owner, repo) => {
            let mut detail = Vec::new();
            validate(&mut detail, owner, "owner", 39, OWNER, &OWNER_RE);
            validate(&mut detail, repo, "repo", 100, REPO, &REPO_RE);
            if !detail.is_empty() {
                return (StatusCode::UNPROCESSABLE_ENTITY, Json(json!({"detail":detail}))).into_response();
            }
            let Ok(permit) = app.admission.clone().try_acquire_owned() else {
                app.overloaded.fetch_add(1, Ordering::Relaxed);
                return unavailable();
            };
            let permit = Arc::new(permit);
            let deadline = start + app.config.deadline;
            match timeout_at(deadline, lookup(app, format!("{owner}/{repo}"), deadline, &permit)).await {
                Ok(Ok(payload)) => {
                    let analyzed = Analyzed(payload.analyzed);
                    let headers = [(header::CACHE_CONTROL, app.cache_control.clone())];
                    let mut response = (headers, Json(payload)).into_response();
                    // A serialization failure also produces a response, but not a 200.
                    response.extensions_mut().insert(analyzed);
                    response
                }
                _ => unavailable(),
            }
        }
    }
}

fn validate(
    errors: &mut Vec<Value>,
    input: &str,
    field: &str,
    max: usize,
    pattern: &str,
    regex: &Regex,
) {
    let loc = ["path", field];
    if input.chars().count() > max {
        errors.push(json!({"type":"string_too_long","loc":loc,"input":input,
            "msg":format!("String should have at most {max} characters"),"ctx":{"max_length":max}}));
    } else if !regex.is_match(input) {
        errors.push(
            json!({"type":"string_pattern_mismatch","loc":loc,"input":input,
            "msg":format!("String should match pattern '{pattern}'"),"ctx":{"pattern":pattern}}),
        );
    }
}

async fn lookup(
    app: &AppState,
    key: String,
    deadline: Instant,
    permit: &Arc<tokio::sync::OwnedSemaphorePermit>,
) -> Result<Integrity, ()> {
    let Some(aggregate) = app.db.aggregate(&key).await.map_err(|_| ())? else {
        return Ok(Integrity::missing(key));
    };
    let metadata = if let Some(m) = app
        .db
        .cached(&key, app.config.cache_ttl)
        .await
        .map_err(|_| ())?
    {
        tracing::debug!(cache = "hit", "metadata cache");
        Ok(m)
    } else {
        tracing::debug!(cache = "miss", "metadata cache");
        app.refresh.get(&key, deadline, permit).await?
    };
    Ok(Integrity::analyzed(key, aggregate, metadata))
}

#[cfg(test)]
mod tests {
    use axum::body::to_bytes;
    use tower::ServiceExt;

    use super::*;

    const TOKEN: &str = "synthetic-scrape-token-0123456789abcdef";
    const LOOKUP: &str = "/repos/Owner/repo/star-integrity";

    /// The real router with a database that never accepts a connection.
    fn app(rate: &str, token: Option<&str>) -> App {
        let config = Config::load(|key| match key {
            "STARSCOUT_DATABASE_URL" => Some("postgresql://fixture@127.0.0.1:1/fixture".into()),
            "STARSCOUT_REPO_INTEGRITY_RATE_LIMIT_PER_MINUTE" => Some(rate.into()),
            "STARSCOUT_DB_ACQUIRE_MS" => Some("50".into()),
            "STARSCOUT_METRICS_SCRAPE_TOKEN" => token.map(str::to_owned),
            _ => None,
        })
        .unwrap();
        let github = GitHub::new(
            config.github_base.clone(),
            None,
            config.github_connect,
            None,
        );
        let db = Repository::disconnected(&config.dsn, config.acquire, config.statement);
        App::new(config, github.unwrap(), db)
    }

    async fn send(router: &Router, method: &str, uri: &str, headers: &[(&str, &str)]) -> Response {
        let mut req = Request::builder().method(method).uri(uri);
        for (name, value) in headers {
            req = req.header(*name, *value);
        }
        let req = req.body(Body::empty()).unwrap();
        router.clone().oneshot(req).await.unwrap()
    }

    /// Nonzero samples from an authorized scrape.
    async fn samples(router: &Router) -> Vec<String> {
        let auth = format!("Bearer {TOKEN}");
        let response = send(
            router,
            "GET",
            "/internal/metrics",
            &[("authorization", &auth)],
        )
        .await;
        assert_eq!(response.status(), StatusCode::OK);
        let body = to_bytes(response.into_body(), 1 << 16).await.unwrap();
        String::from_utf8(body.to_vec())
            .unwrap()
            .lines()
            .filter(|line| !line.starts_with('#') && !line.ends_with(" 0"))
            .map(str::to_owned)
            .collect()
    }

    fn requests(group: &str, count: u64) -> String {
        format!("starscout_star_integrity_requests_total{{status_group=\"{group}\"}} {count}")
    }

    #[tokio::test]
    async fn metrics_count_each_failure_once_and_ignore_other_routes() {
        let router = app("0", Some(TOKEN)).router();
        let preflight = [
            ("origin", "https://github.com"),
            ("access-control-request-method", "GET"),
        ];
        for (method, uri, headers, status) in [
            ("GET", "/health", &[][..], 200),
            ("GET", "/docs", &[], 200),
            ("GET", "/openapi.json", &[], 200),
            ("GET", "/unmatched/star-integrity", &[], 404),
            ("GET", "/repos/Owner/repo/star-integrity/", &[], 307),
            ("HEAD", LOOKUP, &[], 405),
            ("OPTIONS", LOOKUP, &preflight, 200),
        ] {
            let response = send(&router, method, uri, headers).await;
            assert_eq!(response.status(), status, "{method} {uri}");
        }
        assert!(samples(&router).await.is_empty());

        let invalid = send(
            &router,
            "GET",
            "/repos/bad%20owner/repo/star-integrity",
            &[],
        )
        .await;
        assert_eq!(invalid.status(), 422);
        let unavailable = send(&router, "GET", LOOKUP, &[]).await;
        assert_eq!(unavailable.status(), 503);
        assert_eq!(
            samples(&router).await,
            [requests("4xx", 1), requests("5xx", 1)]
        );
    }

    #[tokio::test]
    async fn metrics_separate_rate_limits_and_registries() {
        let limited = app("1", Some(TOKEN)).router();
        let other = app("1", Some(TOKEN)).router();
        for status in [503, 429, 429] {
            assert_eq!(send(&limited, "GET", LOOKUP, &[]).await.status(), status);
        }
        assert_eq!(
            samples(&limited).await,
            [requests("429", 2), requests("5xx", 1)]
        );
        assert!(samples(&other).await.is_empty());
    }

    #[tokio::test]
    async fn metrics_count_a_handler_panic_as_one_server_failure() {
        let app = app("1", Some(TOKEN));
        let state = app.0.clone();
        let _ = std::thread::spawn(move || {
            let _guard = state.limiter.lock().unwrap();
            panic!("synthetic lock poisoning");
        })
        .join();
        let router = app.router();
        assert_eq!(send(&router, "GET", LOOKUP, &[]).await.status(), 500);
        assert_eq!(samples(&router).await, [requests("5xx", 1)]);
    }

    #[tokio::test]
    async fn metrics_are_off_without_a_token() {
        for token in [None, Some(""), Some("  ")] {
            let router = app("0", token).router();
            for auth in ["Bearer ", "Bearer   ", &format!("Bearer {TOKEN}")] {
                let response = send(
                    &router,
                    "GET",
                    "/internal/metrics",
                    &[("authorization", auth)],
                )
                .await;
                assert_eq!(response.status(), 404);
            }
        }
    }
}
