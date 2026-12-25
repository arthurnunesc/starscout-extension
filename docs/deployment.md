# Docker Compose Beta Deployment

## Overview

The service runs the Rust API and Postgres. The Rust API has served production since
2026-12-21 ([results](../plans/rust-api-results.md)). The `import` profile adds the
unchanged Python importer and its MongoDB source. MongoDB is needed only for
imports and can stay stopped otherwise.

## Environment

Copy the deployment template and replace every placeholder secret before starting
services:

```sh
cp .env.deploy.example .env
```

Important variables:

- `POSTGRES_PASSWORD` must be a real secret, not the example value.
- `STARSCOUT_DATABASE_URL` must match the Postgres user, password, host, and database.
- `STARSCOUT_GITHUB_TOKEN` is optional but recommended to raise GitHub REST rate limits.
- `STARSCOUT_CORS_ALLOW_ORIGIN_REGEX` should allow GitHub and the dev-loaded extension origins only.
- `STARSCOUT_REPO_INTEGRITY_RATE_LIMIT_PER_MINUTE` controls public API abuse protection.
- `STARSCOUT_LOG_LEVEL` controls Rust log verbosity. Use `debug` for per-request,
  pool checkout, upstream and cache-event timings.
- `STARSCOUT_API_IMAGE` selects the API image. In production, pin a verified,
  locally loaded tag and start with `--no-build`, so Compose never rebuilds it.
- `STARSCOUT_TRUSTED_PROXIES` defaults to empty. Set it to the verified ingress
  peers/CIDRs only. If a host proxy reaches the API through the published
  loopback port, the API sees the Compose network's gateway, not the proxy's
  loopback address. Trust that gateway (a `/32`) only if the proxy discards
  client-sent forwarding headers, as Caddy does by default. Ingress must replace or append the observed client address
  to `X-Forwarded-For`; the API walks trusted hops from right to left. It ignores
  the header from untrusted direct peers. Verify ingress before cutover.
- `STARSCOUT_METRICS_SCRAPE_TOKEN` is empty by default, which keeps usage metrics off.
  See [Private API Usage Metrics](#private-api-usage-metrics) before you set it.

## Start Services

```sh
docker compose --env-file .env -f infra/docker-compose.yml up -d --no-build postgres api
```

Check service health:

```sh
docker compose --env-file .env -f infra/docker-compose.yml ps
curl http://127.0.0.1:8000/health
docker compose --env-file .env -f infra/docker-compose.yml exec -T api \
  /usr/local/bin/starscout-api readiness
```

## Restore And Import Dataset

If you already imported the dataset locally, prefer the faster Postgres dump path
below. Use the Mongo restore/import path only when the VPS must perform the full
dataset import itself.

### Faster Path: Copy Local Postgres Export

On your local machine, export the already-imported serving database:

```sh
docker exec starscout-postgres pg_dump -U starscout -d starscout -Fc > starscout.dump
```

Copy the dump to the VPS repository root:

```sh
scp starscout.dump root@YOUR_VPS_IP:/root/real-github-stars-extension/
```

On the VPS, start Postgres and restore the dump:

```sh
docker compose --env-file .env -f infra/docker-compose.yml up -d postgres
docker compose --env-file .env -f infra/docker-compose.yml exec -T postgres \
  pg_restore -U starscout -d starscout --clean --if-exists < starscout.dump
```

Then start the API:

```sh
docker compose --env-file .env -f infra/docker-compose.yml up -d api
```

### Full Path: Restore Mongo And Run Importer

Start the import profile's database services. Place `mongodb.zip` on the VPS
repository root, then restore the importer-required collections:

```sh
docker compose --env-file .env -f infra/docker-compose.yml --profile import up -d postgres mongo
unzip -o mongodb.zip "mongodb/fake_stars/low_activity_stars*" "mongodb/fake_stars/clustered_stars*"
docker run --rm --network host -v "$PWD/mongodb:/dump" mongo:8-noble \
  mongorestore --gzip --drop --uri="mongodb://127.0.0.1:${MONGO_PORT:-27017}" /dump
```

Run the dedicated importer service:

```sh
docker compose --env-file .env -f infra/docker-compose.yml --profile import run --rm importer
```

The importer bootstraps the required Postgres tables before writing facts and
aggregates. Re-running the same dataset is idempotent.

### Verified Full Import Result

The StarScout MongoDB archive was restored from `mongodb.zip` at the repository
root. Only the importer-required suspicious-star collections were extracted and
restored:

- `fake_stars.low_activity_stars`
- `fake_stars.clustered_stars`

Known restore result:

- `82,458,891` MongoDB documents restored successfully
- `0` MongoDB documents failed to restore

Known importer result:

- Source name: `starscout-mongodb`
- Source version: `2025-01-01`
- Low-activity source rows: `1,062,836`
- Lockstep source rows: `4,932,068`
- Deduped suspicious-star facts: `5,985,854`
- Repo aggregates: `26,640`
- Import status: `completed`

Top imported aggregate sample:

| Repo | Suspected | Low Activity | Lockstep | Overlap | Analyzed Through |
| --- | ---: | ---: | ---: | ---: | --- |
| `xai-org/grok-1` | `44,079` | `908` | `43,999` | `828` | `2025-01-01` |
| `sindresorhus/awesome` | `22,476` | `13,433` | `9,043` | `0` | `2025-01-01` |
| `lizongying/my-tv` | `20,537` | `674` | `20,281` | `418` | `2025-01-01` |
| `abi/screenshot-to-code` | `19,077` | `642` | `18,582` | `147` | `2025-01-01` |
| `charlax/professional-programming` | `18,905` | `358` | `18,736` | `189` | `2025-01-01` |

## API Verification

Health route:

```sh
curl http://YOUR_HOST:8000/health
```

Expected response:

```json
{"status":"ok","service":"StarScout API"}
```

Analyzed repository route:

```sh
curl http://YOUR_HOST:8000/repos/xai-org/grok-1/star-integrity
```

Expected response summary for the known full import:

- `analyzed`: `true`
- `currentStars`: `51,527`
- `suspectedNonLegitStars`: `44,079`
- `estimatedLegitStars`: `7,448`
- `suspectedNonLegitPercent`: `85.55`
- `breakdown.lowActivity`: `908`
- `breakdown.lockstep`: `43,999`
- `breakdown.overlap`: `828`

Not-analyzed repository route:

```sh
curl http://YOUR_HOST:8000/repos/octocat/Hello-World/star-integrity
```

Expected response summary:

- `analyzed`: `false`
- `suspectedNonLegitStars`: `null`
- `breakdown`: `null`
- Warning: `Repository has no StarScout suspicious-star aggregate.`

## Extension Verification

The extension type-check passes with `pnpm compile`. Browser display
verification still requires loading the development extension and checking the
badge and popover manually against the backend under test.

## Rollback To A Python Image

A rollback must not depend on network access. The Python image's plain
`uv run` rebuilds the project at startup and needs the package index. For a Python
rollback, pin the previous image by ID and start it with
`uv run --no-sync --no-dev uvicorn ...`. Use `--no-sync` in its health check too.
Replace only the `api` service (`up -d --no-deps --no-build --pull never api`).
Never recreate Postgres or its volume.

## Restart Behavior

Compose services use `restart: unless-stopped`, so containers restart after process
failure or VPS reboot unless intentionally stopped by an operator.

## Logging

The Rust API logs to stdout/stderr with route templates and capacity fields.
The runtime owns log rotation and retention. The API does not require user
identity or extension identifiers.

Repository names are part of the API path, so ingress access logs can contain
public `owner/repo` identifiers. Keep retention short and avoid
adding user identity or extension-specific IDs to logs.

## Private API Usage Metrics

The Rust API can count requests to the star integrity endpoint. This is off by default.
Do not enable it in production until every item in the
[checklist](#checklist-before-you-enable-metrics) has an operator sign-off. The metric
contract is in [Plan 002](../plans/002-aggregate-api-usage-stats.md#metric-contract).

The counters show **API requests**. They do not show users, installs or page views.
Browser and proxy caches answer some requests before they reach the API, and each
retry that reaches the API counts again. The API holds three sets of cumulative
counters in memory: requests by status group, successful lookups by dataset
coverage, and response-start time buckets. A restart sets them to zero. They contain
no repository, path, IP, user agent, extension ID, or individual time or duration.

`GET /internal/metrics` returns the counters when the request has the correct bearer
token. All other requests to that path get a 404. If `STARSCOUT_METRICS_SCRAPE_TOKEN`
is empty, the API counts nothing and the endpoint does not exist.

### Block The Route At The Public Proxy

The token is a second control. The public proxy must reject the route and must not
forward it. The API cannot do this itself: requests from a host proxy and from a local
collector arrive from the same Docker gateway address.

Apply the rule to the normalized path, after any rewrite. A rule that compares only
the raw path misses encoded forms. For Caddy, `path` matches the decoded, cleaned path:

```caddyfile
YOUR_API_HOST {
	@private path /internal /internal/*
	handle @private {
		respond 404
	}
	handle {
		reverse_proxy 127.0.0.1:8000
	}
}
```

If the site already has `handle` or `route` blocks, put the rule before the block that
proxies to the API. Check the order in the output of `caddy adapt`.

### Configure The Collector

Reuse a collector only if it meets the checklist. Otherwise run a dedicated Prometheus
instance and an operator-only dashboard. They are not part of the API Compose
deployment. The collector must reach the API on the host loopback port. A collector in
a bridge-network container cannot do this.

```yaml
global:
  scrape_interval: 30s
storage:
  tsdb:
    retention:
      time: 21d
scrape_configs:
  - job_name: starscout-api
    metrics_path: /internal/metrics
    follow_redirects: false
    authorization:
      credentials_file: /etc/prometheus/starscout-scrape-token
    static_configs:
      - targets: ["127.0.0.1:8000"]
```

Only the collector account may read the credentials file. Bind Prometheus to loopback
(`--web.listen-address=127.0.0.1:9090`). Prometheus deletes a block only after all its
data expires, and blocks can cover 10% of the retention time. Thus 21 days leaves a
margin below the 30-day limit. Older Prometheus versions set retention with
`--storage.tsdb.retention.time=21d` only. Do not configure remote write, federation or
long-term backups for these series.

Use one scrape target for the one API process. If the API ever runs as more than one
process, stop and design per-process targets first.

### Checklist Before You Enable Metrics

- [ ] The [isolated smoke test](#isolated-smoke-test) passes for the release commit.
- [ ] The loaded proxy configuration blocks the route. Send requests **without the
  token** for `/internal/metrics`, `/internal/metrics/`, `/internal%2Fmetrics` and
  `/repos/../internal/metrics` (`curl --path-as-is`). Confirm in a proxy rule trace or at the upstream
  that none are forwarded. A public 404 is not proof, because the API also returns 404.
- [ ] Only operators can open the collector and the dashboard.
- [ ] Effective retention is at most 30 days. No export, remote write or longer-lived
  backup includes these series.
- [ ] The API runs as one process.
- [ ] The release image contains the metrics code, and its image ID is recorded.

Never send the production token through the public proxy.

### Enable

1. Build and verify the release image, and pin it in `STARSCOUT_API_IMAGE`. To build from
   the repository root, use `docker compose --env-file .env -f infra/docker-compose.yml build api`.
2. Generate a token with `openssl rand -hex 32`. Put it in `STARSCOUT_METRICS_SCRAPE_TOKEN`
   in `.env` and in the collector's credentials file. The API refuses to start if the token
   has fewer than 32 characters. Do not put the token in a URL, a command line or a log.
3. Recreate only the API. A plain `restart` does not read the new environment:

   ```sh
   docker compose --env-file .env -f infra/docker-compose.yml up -d \
     --no-build --no-deps --force-recreate api
   ```

4. Check the running image ID, API health and readiness, and the public `/health` route. In
   Prometheus, `up{job="starscout-api"}` must be `1`, and all three metric families
   must have samples.
5. Record the date, the image ID and the operator who completed the checklist.

### Dashboard

Name the dashboard **StarScout API requests**. Restrict it to operators.

Evaluate the first three panels at midnight UTC with a one-day step, so that each point
is one complete UTC day. Label them as estimates: scrape boundaries, downtime and
restarts cause gaps and extrapolation. Do not fill missing data with zero. Show
collector uptime separately from API requests.

API requests per day:

```promql
sum(increase(starscout_star_integrity_requests_total{job="starscout-api"}[1d]))
```

Results by outcome per day (`analyzed` means that the dataset covers the repository):

```promql
sum by (outcome) (increase(starscout_star_integrity_results_total{job="starscout-api"}[1d]))
```

Rate limits and server failures per day:

```promql
sum by (status_group) (increase(starscout_star_integrity_requests_total{job="starscout-api",status_group=~"429|5xx"}[1d]))
```

p95 time to response headers, successful lookups (estimate):

```promql
histogram_quantile(0.95, sum by (le) (rate(starscout_star_integrity_response_start_seconds_bucket_total{job="starscout-api"}[1h])))
and (sum(rate(starscout_star_integrity_response_start_seconds_bucket_total{job="starscout-api",le="10.0"}[1h])) >= 0.95 * sum(rate(starscout_star_integrity_response_start_seconds_bucket_total{job="starscout-api",le="+Inf"}[1h])))
and (sum(rate(starscout_star_integrity_response_start_seconds_bucket_total{job="starscout-api",le="+Inf"}[1h])) > 0)
and (count(sum by (le) (rate(starscout_star_integrity_response_start_seconds_bucket_total{job="starscout-api"}[1h]))) == 11)
```

p95 overflow. If this returns a sample, show `>10 s (estimate)`, even if the value of
the sample is zero:

```promql
(sum(rate(starscout_star_integrity_response_start_seconds_bucket_total{job="starscout-api",le="10.0"}[1h])) < 0.95 * sum(rate(starscout_star_integrity_response_start_seconds_bucket_total{job="starscout-api",le="+Inf"}[1h])))
and (sum(rate(starscout_star_integrity_response_start_seconds_bucket_total{job="starscout-api",le="+Inf"}[1h])) > 0)
and (count(sum by (le) (rate(starscout_star_integrity_response_start_seconds_bucket_total{job="starscout-api"}[1h]))) == 11)
```

If neither p95 query returns a sample, there is not enough data. Show no value. Sparse
traffic makes both queries less accurate.

### Turn Metrics Off

1. Remove the value of `STARSCOUT_METRICS_SCRAPE_TOKEN` from `.env`. Unset it in the shell
   too, because Compose uses a shell value before the `.env` value.
2. Recreate the API with the `up` command from [Enable](#enable). Do not rebuild.
3. From the host, send the old token to `http://127.0.0.1:8000/internal/metrics`. The
   result must be 404. Read the header from a protected file (`curl -H @FILE`), so that
   the token does not appear in the process list.
4. Remove the scrape target and the credentials file. Stored samples expire with the
   collector's retention time.

This does not change the public API. Keep the proxy rule in place. A rollback to an image
without the metrics code also ends collection.

### Isolated Smoke Test

This test starts the API with synthetic data, a real Caddy and a real Prometheus on
loopback ports. It uses the proxy rule, scrape configuration and queries from this page,
and removes everything that it starts. It does not contact production or GitHub. Use
verified release binaries and absolute paths:

```sh
(cd backend && uv sync --locked)
(cd api && cargo build --locked)
bash api/tools/integration.sh metrics --check-cleanup -- \
  --caddy /path/to/caddy --prometheus /path/to/prometheus --promtool /path/to/promtool
```

## Extension Backend URL

Configure the dev-loaded extension to call the deployed backend by setting WXT's
public API URL before starting the extension dev server:

```sh
cd extension
WXT_PUBLIC_STARSCOUT_API_BASE_URL="https://YOUR_API_HOST" pnpm dev
```

For local development, use `pnpm dev`; that script injects
`WXT_PUBLIC_STARSCOUT_API_BASE_URL=http://127.0.0.1:8000`. The source fallback
URL is the production API.

## Package Dev-Loaded Extension

Build the Chrome MV3 zip for the deployed backend URL:

```sh
cd extension
pnpm zip
```

The generated package for Store updates is written to:

```text
extension/.output/starscout-extension-0.1.3-chrome.zip
```

For Firefox, use `WXT_PUBLIC_STARSCOUT_API_BASE_URL="https://starscout-extension-api.arthurnun.es" pnpm zip:firefox`.

See [development.md](development.md#packaging) for packaging and verification
guidance.
