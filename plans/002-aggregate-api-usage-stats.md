# Plan 002: Add aggregate API usage stats

- **Status:** TODO · **Priority:** P2 · **Effort:** M · **Risk:** Medium
- **Planned at:** `0fe2e95`, 2026-11-27 · **Dependencies:** None
- **Drift check:** `git diff --stat 0fe2e95 -- backend infra .env.example .env.deploy.example docs/deployment.md`. If the Rust API has replaced FastAPI, rebase the implementation plan before coding. Keep the metric contract.

## Goal and privacy boundary

Give StarScout operators a private dashboard for API traffic, dataset coverage among successful lookups, and reliability. Treat this as first-party operational monitoring. The [published privacy policy](https://arthurnun.es/projects/starscout-extension/privacy) discloses temporary operational logs, not per-repo analytics. Do not change the policy, what the extension sends, or the API's public behavior.

Record only cumulative counters and histogram buckets at the API level. Do not record actual `owner/repo` values, raw paths or query strings, IPs, user agents, request or installation IDs, request headers or bodies, exact timestamps for individual requests, or exemplars. Do not use access logs as input, add third-party exports, or write stats to Postgres. Scrape timestamps and deployment target labels are infrastructure metadata, not request data. Keep existing operational logs separate under their existing short-retention guidance.

## Current behavior

- `backend/src/starscout_api/main.py:9–35` builds the app and installs CORS and `RepoIntegrityRateLimitMiddleware`. The limiter can return 429 without calling the router (`backend/src/starscout_api/core/rate_limit.py:21–37`).
- `backend/src/starscout_api/api.py:63–77` serves `GET /repos/{owner}/{repo}/star-integrity` and sets `Cache-Control: public, max-age=…`. The `analyzed` Boolean in its result describes dataset coverage, not whether a new analysis ran.
- `backend/tests/test_star_integrity_api.py` uses `create_app(Settings(...))`, overrides `get_star_integrity_service`, and verifies a 200, validation failures, 429, and CORS without Postgres or GitHub.
- `infra/docker-compose.yml:20–34` starts one Uvicorn worker by default and publishes the API port on host loopback. `docs/deployment.md:183–191` distinguishes application and proxy access logs; the public proxy configuration and monitoring stack are not in this repository.

## Metric contract

Count only GET requests with the decoded ASGI path shape `/repos/<one nonempty segment>/<one nonempty segment>/star-integrity`, without a trailing slash. Match the shape, not the owner/repo validation rules: a path that gets a 422 still counts. Requests blocked before reaching the API, including at a public proxy, do not count. Exclude preflights, health, docs, the scrape endpoint, slash redirects, and unrelated requests. Do not use the rate limiter's broader suffix predicate. The endpoint is implicit in the metric names; no route label is necessary.

| Metric | Labels | Semantics |
| --- | --- | --- |
| `starscout_star_integrity_requests_total` | `status_group`: `2xx`, `3xx`, `4xx`, `429`, `5xx` | One per matching request at response start, or one `5xx` for an exception escaping before headers. `4xx` excludes 429; sum all groups for observed traffic. |
| `starscout_star_integrity_results_total` | `outcome`: `analyzed`, `not_analyzed` | One per 200 response start with a handler-produced result. No result for rate limits, failed validation, or pre-header exceptions. Post-header failures do not undo the recorded result or latency. |
| `starscout_star_integrity_response_start_seconds_bucket_total` | `le`: histogram bucket boundary only | Cumulative, bucket-only counts of time from middleware entry to response headers for successful 200s, using a monotonic clock. No duration sum is collected; the `+Inf` bucket is the total observation count. |

The dashboard title is **StarScout API requests**, not page views, active users, installs, or unique visitors. Requests satisfied by browser or proxy caches never reach this instrument. Retries that do reach it count again.

## Implementation

1. **Add opt-in instrumentation.** Add `prometheus-client` to `backend/pyproject.toml` and update `backend/uv.lock` with `uv`. Put the metric definitions, scrape response and pure ASGI middleware in `backend/src/starscout_api/core/metrics.py`. Use a new registry per app; register only the three metric families, with no automatic process, runtime, or request instrumentation. Disable the Python client's `_created` samples with `disable_created_metrics()` when enabling metrics; this service owns its client configuration. Initialize the fixed counter series to zero. Implement the latency family as a `Counter` named `starscout_star_integrity_response_start_seconds_bucket` with `le` labels; the exposition sample ends in `_bucket_total`. Use the exact label strings `"0.01"`, `"0.025"`, `"0.05"`, `"0.1"`, `"0.25"`, `"0.5"`, `"1.0"`, `"2.5"`, `"5.0"`, `"10.0"`, and `"+Inf"`. Use the finite labels' numeric values for comparison, but pass the strings unchanged to the counter. For each successful 200 increment every qualifying finite bucket and always increment `+Inf`. Do not use the client's standard `Histogram`, which also accumulates a duration sum.
2. **Record the result without inspecting the response body.** In `backend/src/starscout_api/api.py`, set a request-local `analyzed` Boolean after `service.get_integrity()` returns. Install the metrics middleware in `main.py` as the outermost user middleware, after adding the rate limiter. Wrap ASGI `send` and record once at `http.response.start`; only a 200 with the Boolean set increments a result counter. Successful 200s also add one latency observation. If an ordinary exception escapes before response headers and the request was not counted, record one 5xx and re-raise so the existing server error middleware still handles it. Do not replace error handling, swallow cancellations, double count an error after response start, or introduce network or disk I/O on the request path.

   Keep metric updates and scrape snapshots on the same event loop in the single supported worker. The entire response update and the registry serialization must each run without yielding; serialize in the async middleware without offloading to a worker thread. The synchronous lookup handler only sets request state.
3. **Expose a private scrape target.** In `core/settings.py`, add `metrics_scrape_token: SecretStr | None = None`. An empty or unset `STARSCOUT_METRICS_SCRAPE_TOKEN` means no instrumentation and no scrape endpoint. When set, use a randomly generated high-entropy token. Handle `/internal/metrics` and its trailing-slash forms directly in the outer metrics ASGI middleware, before routing and before counting requests. Serve only the canonical `GET /internal/metrics`, with no OpenAPI entry. Require exactly one valid bearer authorization header, compare token bytes with `hmac.compare_digest`, and return 404 for missing, duplicate, malformed, or incorrect credentials, non-GET requests, or trailing-slash forms. Do not redirect or return 405 for these paths. On success return `generate_latest(registry)` with `Content-Type` set to `prometheus_client.CONTENT_TYPE_LATEST` and `Cache-Control: no-store`. Do not put the token in a URL or log it. Wire the optional value through Compose and add blank examples in `.env.example` and `.env.deploy.example`. Require a public-route allowlist or an explicit deny evaluated on the normalized upstream path after any proxy rewrites. Do not rely on a raw-path-only check. Bearer auth is a second control, not a substitute for keeping the route private.
4. **Document the dashboard and rollout in `docs/deployment.md`.** Reuse a collector only if it can scrape the host-loopback API with bearer auth and an operator confirms private access, at most 30 days of effective retention for these series, and no downstream export or longer-lived backups of them. Otherwise use a dedicated self-hosted Prometheus collector and operator-only dashboard; provisioning is an operator step, not part of the API Compose deployment. Scrape every 30 seconds with `metrics_path: /internal/metrics`, `authorization.credentials_file` pointing to a protected file, and `follow_redirects: false`. Run the isolated deployment smoke below first. Before production enablement, confirm the active public proxy rule rejects the path without forwarding it and the collector and dashboard meet the access and retention requirements. Build the approved release from the repository root with `docker compose --env-file .env -f infra/docker-compose.yml build api` or confirm Compose points at the verified release image. Then set the token and run `docker compose --env-file .env -f infra/docker-compose.yml up -d --no-build --no-deps --force-recreate api`. After enablement verify the deployed image, private scrape, and public `/health` before sign-off. To roll back metrics, remove or blank the effective token in both the Compose environment file and the invoking shell, recreate the API with the same `up` command without rebuilding, verify the old credential gets 404 over the private connection, and remove the scrape target. A plain `restart` does not update the container environment, and recreation alone does not build a new image.

### Dashboard queries

Use one scrape target for the API process; protect dashboards and the collector. The `increase` panels use complete UTC days, evaluated at midnight UTC with a one-day step. Label them estimates: scrape boundaries, downtime, and restarts can leave gaps or cause extrapolation. Never fill missing data as zero. Dashboard uptime is separate from API uptake.

| Panel | PromQL |
| --- | --- |
| API requests per day | `sum(increase(starscout_star_integrity_requests_total[1d]))` |
| Results by outcome per day | `sum by (outcome) (increase(starscout_star_integrity_results_total[1d]))` |
| Rate limits and server failures per day | `sum by (status_group) (increase(starscout_star_integrity_requests_total{status_group=~"429\|5xx"}[1d]))` |
| p95 time to response headers, successful lookups | Use the quantile and overflow expressions below. |

Use a stable, dedicated scrape job named `starscout-api` and add `{job="starscout-api"}` to the daily selectors when the collector is shared. For p95, substitute these expressions for the names below; these are query abbreviations, not additional stored series:

- `B`: `sum by (le) (rate(starscout_star_integrity_response_start_seconds_bucket_total{job="starscout-api"}[1h]))`
- `F`: `sum(rate(starscout_star_integrity_response_start_seconds_bucket_total{job="starscout-api",le="10.0"}[1h]))`
- `T`: `sum(rate(starscout_star_integrity_response_start_seconds_bucket_total{job="starscout-api",le="+Inf"}[1h]))`
- `V`: `(T > 0) and (count(B) == 11)`

The quantile expression is `histogram_quantile(0.95, B) and V and (F >= 0.95 * T)`. The overflow expression is `(F < 0.95 * T) and V`: if it returns a sample, even if that sample's value is zero, show `>10 s (estimate)`. Do not use `bool` comparisons; the absence of a sample means the condition does not apply. At equality show the quantile. With zero successful observations or missing bucket rates, show neither a quantile nor an overflow label. Label the p95 panel an estimate: independent counter extrapolation can affect the threshold, especially for sparse traffic.

## Verification

Add `backend/tests/test_usage_metrics.py` using the existing dependency-override pattern and parsed metric samples, never production services. Use `TestClient(..., raise_server_exceptions=False)` for the real failure case. Verify:

- Disabled with unset and empty token; absent, invalid (including duplicate or malformed headers), and valid bearer auth with metrics enabled. With redirects disabled in the test client, verify that trailing-slash forms and non-GET methods return 404 even with valid credentials, with no redirect or `Allow` header. An authorized canonical scrape has `no-store` and the Prometheus text content type, and the endpoint is absent from OpenAPI.
- Two synthetic lookups with distinct repos and opposite results increment the same `2xx` series and one series per outcome; the success histogram count is two.
- A 422, a 429, and a pre-header handler exception that produces a 500 each contribute exactly once to the right request group and never to coverage or latency. Use separate app instances where rate limiting would mask validation or failure. Add a middleware-level test that sets an outcome and sends 200 headers, then raises; verify one 2xx, one outcome, one `+Inf` observation, and no second count or 5xx.
- Health, docs, unrelated suffix matches, OPTIONS, trailing-slash redirects tested without following them, and scrapes do not contribute. Two fresh app instances have independent registries.
- Metric text does not contain synthetic path, repo, query, IP, user-agent, header, or credential canaries. Assert exactly the two request/result `_total` counters and `_bucket_total`; assert the fixed label names and values, including the exact set of `le` strings from step 1. Assert no duration sum, exemplars, or per-sample timestamps.
- Existing API response, cache, rate-limit, and CORS tests still pass.

Run from `backend/`: `uv run --locked pytest tests/test_usage_metrics.py tests/test_star_integrity_api.py tests/test_health.py`, then `uv run --locked pytest -m 'not integration'` and `uv run --locked ruff check src tests`. All must exit zero.

Before deployment, use `promtool test rules` with synthetic `input_series` and `promql_expr_test` cases for the production quantile and overflow expressions. Assert no quantile or overflow with all-zero observations or missing bucket rates, a numeric p95 and no overflow with zero estimated overflow or exactly 5%, and overflow with greater than 5%. Use aligned scrape samples with positive starting counters for the threshold cases so that extrapolation does not move the boundary. Also test a sparse fixture: at 15 and 45 minutes, set the finite counters to 0 and 19 and `+Inf` to 20 and 40; evaluate at 60 minutes with no other samples. Assert that the observed 19/20 delta ratio is on the 5% boundary but the estimated finite rate is below the threshold because the counters extrapolate differently.

For deployment smoke, use an isolated deployment with synthetic fixtures or dependency overrides, a test token, and a real Prometheus scrape. Verify `up{job="starscout-api"} == 1` and samples from all three families are ingested. Verify the test proxy denies the canonical path and path forms that its proxy and API stack could normalize to the route, even with the test token, and that none reach the upstream. In production, verify the loaded proxy config implements that deny, and check blocked requests without credentials using a proxy rule trace or upstream observation; a public 404 alone is insufficient. Do not send the production bearer token through the public proxy. Verify public `/health` returns 200.

## Scope and stop conditions

Implementation changes are limited to the backend instrumentation, backend dependency files and tests, the two environment templates, `infra/docker-compose.yml`, and `docs/deployment.md`. No extension, dataset, importer, API contract, access-log pipeline, external tracking service, or privacy-policy change.

Stop before production enablement if private collection and dashboard access cannot be confirmed, or if deployment uses multiple workers behind one scrape target. Do not scrape a randomly chosen worker; first design per-process targets or a verified multiprocess registry. Recheck privacy and metric cardinality before adding any dimension. Mark this plan DONE only after code gates pass and the private deployment checklist has an operator sign-off.

Apply the same retention, backup, and no-export gate to reused and dedicated collectors. For a dedicated Prometheus instance, configure time retention below 30 days with margin for block deletion, then verify effective retention and backup/export settings before enabling metrics. Stop if these cannot be confirmed.

For the isolated smoke, use a disposable fixture API process with a service dependency override and no production environment, Postgres, or GitHub connection, plus an isolated proxy and Prometheus with disposable storage. Do not use the stock Compose file: its fixed container names and ports can collide even with a unique project name. Before launch, register cleanup for `EXIT`, `INT`, and `TERM`. Label test containers with the project and run purpose; record exact process, container, and volume IDs. Stop only those processes and containers and remove only that run's containers, volumes, and temporary files. Preserve source bind mounts and the test exit status. Verify that no owned resources remain and report any cleanup failure with the remaining IDs. Capture a baseline scrape, generate known synthetic successes and failures, and compare the ingested counters to the baseline after the next scrape: check the expected deltas by status and outcome and in `le="+Inf"`. Verify the latency query returns a quantile for a nonempty fixture window.
