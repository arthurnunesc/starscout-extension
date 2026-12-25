# Plan 002: Add aggregate API usage stats

- **Status:** Implemented for the Rust API; not deployed or enabled. Operator sign-off pending. · **Priority:** P2 · **Effort:** M · **Risk:** Medium
- **Planned at:** `0fe2e95`, 2026-11-27, for FastAPI · **Updated for Rust at:** `99d494f`, 2026-12-25 · **Dependencies:** None
- **Drift check:** `git diff --stat 99d494f -- api infra .env.example .env.deploy.example docs/deployment.md`. Keep the metric contract if the serving backend changes again.

## Serving backend

Rust serves production. Checked on 2026-12-25, not inferred from Plan 001: the running container uses the Rust image built from `b421139`, the production checkout is the merge of the Rust branch (`dbbe299`), and the public `/openapi.json` has the Rust serializer's key order, not FastAPI's. `infra/docker-compose.yml` builds the `api` service from `api/`. The legacy Python API and the importer are not instrumented.

## Goal and privacy boundary

Give StarScout operators a private dashboard for API traffic, dataset coverage among successful lookups, and reliability. Treat this as first-party operational monitoring. The [published privacy policy](https://arthurnun.es/projects/starscout-extension/privacy) discloses temporary operational logs, not per-repo analytics. Do not change the policy, what the extension sends, or the API's public behavior.

Record only cumulative counters and histogram buckets at the API level. Do not record actual `owner/repo` values, raw paths or query strings, IPs, user agents, request or installation IDs, request headers or bodies, exact timestamps for individual requests, or exemplars. Do not use access logs as input, add third-party exports, or write stats to Postgres. Scrape timestamps and deployment target labels are infrastructure metadata, not request data. Keep existing operational logs separate under their existing short-retention guidance.

## Current behavior

- `api/src/http.rs` sends every request to one fallback handler, `dispatch`. It decodes the path, matches the route, and turns a handler panic into a 500. The rate limiter can return 429 before the lookup runs.
- A lookup returns 200 with an `analyzed` Boolean. The Boolean describes dataset coverage, not whether a new analysis ran. Database, capacity and deadline failures return 503.
- `infra/docker-compose.yml` starts one API process and publishes its port on host loopback. The process has several runtime threads. The public proxy configuration and monitoring stack are not in this repository.
- Requests from a host proxy and from a host collector reach the container from the same Docker gateway address. The API cannot use the peer address to tell them apart.

## Metric contract

Count only GET requests with the decoded path shape `/repos/<one nonempty segment>/<one nonempty segment>/star-integrity`, without a trailing slash. Match the shape, not the owner/repo validation rules: a path that gets a 422 still counts. Requests blocked before reaching the API, including at a public proxy, do not count. Exclude preflights, health, docs, the scrape endpoint, slash redirects, and unrelated requests. Do not use the rate limiter's broader suffix predicate. The endpoint is implicit in the metric names; no route label is necessary.

| Metric | Labels | Semantics |
| --- | --- | --- |
| `starscout_star_integrity_requests_total` | `status_group`: `2xx`, `3xx`, `4xx`, `429`, `5xx` | One per matching request at response start, or one `5xx` for a panic that escapes before headers. `4xx` excludes 429; sum all groups for observed traffic. |
| `starscout_star_integrity_results_total` | `outcome`: `analyzed`, `not_analyzed` | One per 200 response start with a handler-produced result. No result for rate limits, failed validation, or pre-header failures. Post-header failures do not undo the recorded result or latency. |
| `starscout_star_integrity_response_start_seconds_bucket_total` | `le`: histogram bucket boundary only | Cumulative, bucket-only counts of time from middleware entry to response headers for successful 200s, using a monotonic clock. No duration sum is collected; the `+Inf` bucket is the total observation count. |

The dashboard title is **StarScout API requests**, not page views, active users, installs, or unique visitors. Requests satisfied by browser or proxy caches never reach this instrument. Retries that do reach it count again. A client that disconnects before the response starts is not counted.

## Implementation

1. **Opt-in instrumentation** (`api/src/metrics.rs`). A middleware wraps the whole router only when a scrape token is set. Without a token the router is unchanged. Each router has its own counters. The three families have 18 fixed series, all initialized to zero, and are written directly in the Prometheus text format. A client library is not necessary for a fixed set of counters. There are no process or runtime metrics, `_created` samples, duration sum, timestamps or exemplars.
   - The latency family is a counter with `le` labels, not a standard histogram, because a histogram also collects a duration sum. The exact labels are `"0.01"`, `"0.025"`, `"0.05"`, `"0.1"`, `"0.25"`, `"0.5"`, `"1.0"`, `"2.5"`, `"5.0"`, `"10.0"`, and `"+Inf"`. A successful 200 increments each bucket whose bound is not less than the elapsed time.
2. **Record without reading the body.** The lookup handler puts the `analyzed` Boolean in the response extensions, which are never sent. The middleware records once, when the inner router returns the response head, with a monotonic clock. Only a 200 that has the Boolean changes the result and latency counters. A panic that escapes the router adds one `5xx` and continues to unwind. A later body or connection failure changes nothing.
   - The Python plan relied on one event loop for consistent snapshots. The Rust runtime has several threads. One short lock covers each complete response update and each scrape snapshot. It is never held across an await, and there is no I/O on the request path.
3. **Private scrape target.** `STARSCOUT_METRICS_SCRAPE_TOKEN` is empty by default. A token must have at least 32 visible ASCII characters, or the API does not start. The middleware handles `/internal/metrics` and its trailing-slash forms before routing and counting. Only a `GET` on the exact raw path with exactly one valid bearer header gets the metrics. The token comparison is constant-time. All other requests get the usual JSON 404, with no redirect or `Allow` header. The route is not in the OpenAPI schema. The response has `Cache-Control: no-store`.
4. **Operator documentation.** [Private API Usage Metrics](../docs/deployment.md#private-api-usage-metrics) has the proxy rule, collector configuration, checklist, enable steps, dashboard and rollback. Production enablement is a separate operator decision.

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

Run these from the repository root. All must exit zero:

```sh
(cd api && cargo fmt --check && cargo clippy --locked --all-targets -- -D warnings)
(cd api && cargo test --locked && cargo build --locked)
bash api/tools/integration.sh all --check-cleanup
bash api/tools/integration.sh metrics --check-cleanup -- \
  --caddy /path/to/caddy --prometheus /path/to/prometheus --promtool /path/to/promtool
```

- **`cargo test`** compares the complete exposition text, so a new series, label or request value fails. It covers cumulative inclusive buckets, a panic before headers, a body failure after headers, a dropped request, scrape access and path forms, independent registries, and the real router's 422, 429, 500 and 503 paths. Preflights, other routes, slash redirects and scrapes do not count.
- **`integration.sh all`** runs in CI. It repeats the complete wire-contract comparison with metrics enabled, then checks counts from a real server against an owned synthetic database.
- **`integration.sh metrics`** runs `promtool` query tests from `api/tests/usage_queries.test.yml`, then real Caddy and Prometheus processes against synthetic data. It reads the proxy rule, scrape configuration and queries from `docs/deployment.md`. It compares ingested counters with a baseline, checks that blocked path forms never reach the upstream, uses an unblocked proxy as a control, and checks rollback. It is not in CI, because it needs downloaded binaries.

The query tests cover zero observations, a missing bucket, no overflow, exactly 5%, more than 5%, only overflow, and sparse samples that extrapolate differently. For some rates at exactly 5%, float rounding can select the overflow label. The panel is an estimate, so this is acceptable.

### Progress

| Check | Status |
| --- | --- |
| Rust format, lint, unit and router tests | Passed 2026-12-25 |
| `integration.sh all` and `usage`, with a local Postgres 17 cluster | Passed 2026-12-25 |
| `integration.sh metrics`, with Caddy 2.11.9 and Prometheus 3.17.0 | Passed 2026-12-25, including cleanup after interruption |
| Compose rendering and `integration.sh images` | Not run: no Docker on the implementation machine. CI runs both. |
| Release image with metrics code | Not built |
| [Private deployment checklist](../docs/deployment.md#checklist-before-you-enable-metrics) | Needs an operator |

## Scope and stop conditions

Implementation changes are limited to the Rust API and its dependencies, tests and test tools, the two environment templates, `infra/docker-compose.yml`, `docs/deployment.md`, and these plan documents. No extension, dataset, importer, Python API, API contract, access-log pipeline, external tracking service, or privacy-policy change.

Stop before production enablement if private collection and dashboard access cannot be confirmed, or if deployment uses multiple API processes behind one scrape target. Do not scrape a randomly chosen process; first design per-process targets or a verified multiprocess registry. Recheck privacy and metric cardinality before adding any dimension. Mark this plan DONE only after code gates pass and the private deployment checklist has an operator sign-off.

Apply the same retention, backup, and no-export gate to reused and dedicated collectors. For a dedicated Prometheus instance, configure time retention below 30 days with margin for block deletion, then verify effective retention and backup/export settings before enabling metrics. Stop if these cannot be confirmed.

The isolated smoke uses the existing wrapper's owned Postgres cluster, a new process group and a temporary directory. It does not use the stock Compose file, production settings, or GitHub. The wrapper removes only what it created, on success, failure and interruption.
