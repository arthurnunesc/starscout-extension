# StarScout Rust serving API

The Rust candidate uses the unchanged Postgres schema. The Python importer
creates the schema and loads the dataset. The public API continues to serve
`GET /health`, `GET /repos/{owner}/{repo}/star-integrity` and `/openapi.json`.
The liveness endpoint does not check Postgres. The `readiness` subcommand checks
the private loopback `/ready` endpoint.

## Build and check

```sh
(cd backend && uv sync --locked)
(cd api && cargo fmt --check && cargo clippy --locked --all-targets -- -D warnings)
(cd api && cargo test --locked && cargo build --locked)
bash api/tools/integration.sh reference --check-cleanup
bash api/tools/integration.sh all --check-cleanup
bash api/tools/integration.sh usage --check-cleanup
bash api/tools/integration.sh images --check-cleanup
```

The wrapper needs Linux, Docker Compose and the backend virtual environment.
Without Docker, correctness checks can use `--local-postgres <pg17-bin>` and a
fresh local Postgres cluster. Neither path uses an existing DSN or `.env` file.
The optional `extension` mode also needs `pnpm`, `openssl`, and `agent-browser`
with Chrome for Testing. It loads the unchanged extension sources configured
for the disposable API and a synthetic GitHub page.

The `usage` mode replays extension-like requests against the checkout Python
baseline and Rust with the same seed and local TLS GitHub stub. It compares
responses, cache behavior, same-repo burst coalescing, and the default rate
limit. It is not a capacity or performance benchmark.

## Configuration

Set `STARSCOUT_DATABASE_URL` explicitly. Use the safe root templates for
Compose. For direct execution, variables are read from the environment; the
binary does not load `.env`. Development defaults: `0.0.0.0:8000`, OpenAPI docs
enabled, 60 requests per minute per client, 3600-second GitHub cache TTL, and
300-second response cache lifetime. Compose overrides some defaults.

Resource defaults (all variables have the `STARSCOUT_` prefix):

| Setting | Default |
|---|---:|
| `DB_POOL_MIN` / `DB_POOL_MAX` | 1 / 4 |
| `DB_ACQUIRE_MS` / `DB_STATEMENT_MS` | 1000 / 2000 |
| `INTEGRITY_INFLIGHT` / `GITHUB_INFLIGHT` | 64 / 8 |
| `GITHUB_WAIT_MS` / `GITHUB_TIMEOUT_MS` / `GITHUB_CONNECT_MS` | 1000 / 10000 / 2000 |
| `INTEGRITY_DEADLINE_MS` / `DRAIN_MS` | 15000 / 20000 |
| `RATE_LIMITER_CAPACITY` | 10000 |

`TRUSTED_PROXIES` is an empty-by-default, comma-separated list of IPs or CIDRs.
Do not trust a forwarding header until the direct peer and forwarding chain
are verified. `LOG_LEVEL=debug` exposes request timings by route template, pool
checkout timings and upstream/cache events without logging repository keys.

## Benchmark tooling

The TLS comparator check is a correctness run, not a benchmark:

```sh
uv pip install --python backend/.venv/bin/python psycopg-pool==3.3.0
bash api/tools/benchmark.sh --fixture-check
```

`python3 api/tools/benchmark.py generate --help` documents the fixed-arrival
generator for a separate quiet host. It refuses to send load before verifying
the identity of a private disposable endpoint. The [report schema](tools/benchmark-report.md)
lists the evidence required by `compare.py`. See the
[results and handoff](../plans/rust-api-results.md) for remaining gates.
