# Plan 001: Migrate the serving API to Rust

## Status and goal

- **Status:** Candidate implemented; verification and rollout gates remain open.
  See [local results and deployment handoff](rust-api-results.md). Phase 6 was
  not run.
- **Planned at:** `893adda`, 2026-10-19.
- **Reviewed against:** `0fe2e95`, 2026-11-30.
- **Priority / effort / risk:** P1 / L / medium.
- **Dependencies:** none. The async Python comparator is test tooling, not a production prerequisite.
- **Goal:** reduce API memory and CPU use, and increase sustainable request capacity on the existing Hetzner VPS while preserving the extension's API contract.

Follow the phases in order. Record checks and measurements as each phase completes. A language change alone is not evidence of a performance gain.

First run:

```sh
git status --short
git diff --stat 893adda..HEAD -- backend infra extension/entrypoints/content.ts docs .env.example .env.deploy.example
```

Compare changes with the current-state notes below. Preserve unrelated work.

## Recommendation

Build one Rust API process using **Axum + Tokio**, **SQLx/Postgres**, and a shared **reqwest** client. Keep the existing Postgres schema and Python importer. Keep the public hostname, routes, response fields, and settings compatible so installed extensions need no update.

Fix resource ownership as part of the port: one bounded database pool, one reusable HTTP client, bounded in-flight work, and expiring rate-limit state. Benchmark before replacing the deployed API.

Use a short API-only replacement window and an image-based rollback. Earlier discussions accepted a few minutes of downtime; confirm that this still applies before scheduling the change. There is no need for two production databases or a permanent dual-API setup.

### Assumptions to confirm in Phase 0

1. The current host is still the Hetzner CX23 named in the earlier plan. CPU, RAM, architecture, running services, and limits must be checked on the host.
2. The live application may differ from this checkout. In particular, async Python or pooling may already have been deployed there.
3. Postgres remains the serving database, and the Python importer remains an occasional job.
4. Lower runtime resource use is the goal. Rust build time and retaining two development toolchains are acceptable costs.

These assumptions allow implementation planning now. Host facts and the rollout window must be settled before deployment.

## Current state and earlier exploration

| Evidence | Finding and migration consequence |
| --- | --- |
| `backend/src/starscout_api/api.py:50–60` | Each request constructs a service and opens a new psycopg connection. There is no explicit close/yield lifecycle in that dependency. |
| `backend/src/starscout_api/api.py:69–77` | The route is synchronous. FastAPI runs normal `def` routes and dependencies in a thread pool; the old claim that one slow GitHub request blocks every request is incorrect. Slow requests can still occupy threads and DB connections. |
| `backend/src/starscout_api/github/client.py:31–58` | Uses top-level `httpx.get`, follows redirects, and has a 10-second timeout. There is no application-owned reusable HTTP client. |
| `backend/src/starscout_api/core/rate_limit.py:15–44` | Fixed 60-second windows in a process-local dictionary. Entries are never removed. |
| `backend/src/starscout_api/persistence/postgres/repositories.py:130–231` | Indexed exact-name aggregate lookup, metadata cache lookup, and metadata upsert are the API's database operations. Cache freshness defaults to one hour. |
| `backend/src/starscout_api/persistence/postgres/schema.py` | API reads `repo_aggregates` and reads/writes `github_repo_cache`. Facts and import metadata belong to the importer. No schema migration is needed. |
| `infra/docker-compose.yml:20–39` | Compose overrides the image command with Uvicorn and uses Python for health checks. Both must change when switching the image. |
| `docs/deployment.md:84–89` | Import currently runs through the API image. A Rust-only image requires a separate Python importer service. |
| `extension/entrypoints/content.ts:19–33,333–341` | Installed extension expects camelCase JSON at the existing route and rejects non-2xx responses. |

Important excerpts for the drift check:

```python
# backend/src/starscout_api/api.py:50–54
def get_star_integrity_service() -> StarIntegrityService:
    settings = get_settings()
    connection = connect_postgres()
    return StarIntegrityService(

# backend/src/starscout_api/integrity/service.py:83–86
def _percentage(numerator: int, denominator: int) -> float:
    if denominator <= 0:
        return 0.0
    return round((numerator / denominator) * 100, 2)
```

The existing separation between route, integrity calculation, repository, and GitHub provider is useful. Preserve those small boundaries in Rust; do not port the importer or build a generic repository framework.

### Verification baseline from this planning session

- `backend/.venv/bin/python -m pytest -m 'not integration'`, from `backend/`: **19 passed, 1 deselected** with `TEST_POSTGRES_DSN` unset.
- `backend/.venv/bin/ruff check .`, from `backend/`: **passed**.
- The local `pytest` launcher failed to execute; invoking the virtual environment's Python module worked. No environment repair was needed.
- Database integration tests, container builds, live-host inspection, and performance tests were not run.
- No CI workflow files were found in `.github/`.

## Target architecture

```text
Existing public ingress
        |
        v
Rust API: one process, one Tokio runtime
  routing / validation / CORS / rate limit / admission control
        |
  aggregate lookup --> missing: return not-analyzed; no GitHub call
        |
  fresh Postgres metadata cache --> calculate response
        |
  stale/missing metadata --> shared bounded GitHub client
        |                      |
        +---- cache upsert <---+ or existing denominator fallback

Python importer (on demand) --> unchanged Postgres tables
```

Create `api/` as a standalone Cargo package. Leave `backend/` available for the importer and the Python reference implementation through rollout.

Suggested files:

```text
api/
  Cargo.toml, Cargo.lock, rust-toolchain.toml, Dockerfile, .dockerignore
  src/{lib,main,config,http,integrity,repository,github,rate_limit}.rs
  openapi.json
  tests/{contract,repository,github,limits,lifecycle}.rs
  tests/fixtures/                         # synthetic fixtures only
  tools/{reference,verify,benchmark,compare}.py
  tools/{integration,benchmark}.sh
  README.md
```

- Pin a stable Rust toolchain and commit `Cargo.lock`. Select supported, compatible crate releases at implementation time; do not copy outdated versions from this plan.
- Use Serde for JSON and `tracing` for structured operational logs. Use Tower/tower-http where useful, but explicitly test middleware order and error conversion.
- Use runtime SQLx queries with bound parameters and typed rows. This avoids requiring a database during compilation. Exercise every query against disposable Postgres in integration tests.
- Reuse a `PgPool` and a reqwest `Client` in application state. Never open a pool/client per request.
- Release each DB checkout before waiting on GitHub. Do not hold a transaction across an HTTP request. Use autocommit for the cache upsert.
- Use signed 64-bit application values for GitHub IDs and safe arithmetic for counts. Match Postgres `INTEGER` versus `BIGINT` types when decoding rows.
- Compile the release image away from the serving VPS where possible, for the host's verified architecture. Use a small compatible runtime image with CA certificates and a non-root process. Runtime needs no Python, Cargo, or compiler.

### Initial resource profile to measure

These are conservative test settings, not established production capacity. Keep them configurable with `STARSCOUT_` names, validate them at startup, and adjust from Phase 5 results.

| Resource | Starting value / behavior |
| --- | --- |
| Processes | 1; Tokio runtime threads sized to available CPU quota |
| DB pool | minimum 1, maximum 4 total connections |
| DB wait / query deadline | 1 second acquisition; 2 seconds per query, with server-side statement timeout too |
| Integrity requests in flight | 64; reject excess promptly with 503, no unbounded queue |
| GitHub requests in flight | 8; wait at most 1 second for a permit, then return the overload 503 |
| GitHub deadlines | After acquiring a permit: at most 10 seconds total, with connection timeout at most 2 seconds; also cap both by the remaining budget rule below |
| Integrity request deadline | 15 seconds including all waits |
| Rate limit | existing default 60 requests/minute/client, fixed window |
| Rate-limit state | expire after window end; initial maximum 10,000 entries |
| Shutdown | stop accepting, drain within 20 seconds; Compose grace period at least 25 seconds |

At the rate-limit map limit, remove expired entries first. If all entries are active, reject new client keys with a non-cacheable 503; do not evict active buckets and thereby reset limits. Existing keys must still be checked. Configure the cap from expected active clients, and test saturation explicitly.

Use one monotonic absolute deadline per request; do not restart it after a pool, refresh, or semaphore wait. The shared refresh gets a fixed deadline equal to the initiating request's deadline minus the 250 ms response margin. After the task's cache recheck and permit acquisition, give the outbound lookup (including body decoding) at most the lesser of its configured timeout and the remaining refresh time minus the sum of one DB acquisition and one statement budget. If no time remains for the lookup, skip GitHub and share the lookup-failed fallback. If the outbound deadline expires first, share that same fallback. If the refresh deadline actually expires, the semaphore wait exceeds its limit, or a required DB operation fails, share a 503. A successful upstream result is not returned until the cache write succeeds.

Keep liveness independent of the integrity admission limit. Timeouts and overload responses must be JSON, must not be cacheable, and must release permits and connections.

## API compatibility contract

Capture these in executable fixtures before writing business logic:

| Case | Required result |
| --- | --- |
| `GET /health` | 200, `{"status":"ok","service":"StarScout API"}` with configured service name. Keep it a liveness check. |
| Known aggregate + fresh metadata | Same full camelCase response, canonical GitHub repo name and numeric ID; no GitHub request. |
| Missing aggregate | 200 with `analyzed: false`, explicit null metric fields, original requested repo, existing warning; no GitHub request or cache write. |
| Stale/missing metadata | Fetch GitHub, save under the original aggregate repo key, return canonical metadata. |
| GitHub 404 | Existing not-found warning and StarScout-count denominator fallback. |
| GitHub 403 / 429 | Existing rate-limit warning and denominator fallback. |
| Other HTTP failure | Existing lookup-failed warning and denominator fallback. |
| Suspected count exceeds current count | Estimated legitimate count is zero; percentage may exceed 100; preserve mismatch warning. |
| Zero denominator | Percentage is zero. |
| Input validation | Preserve owner regex and max 39 characters; repo regex and max 100; invalid parameters return 422 with a compatible `detail` validation structure. |
| Repo identity | Preserve case-sensitive DB lookup. Do not lowercase names or invent renamed-repo alias resolution. |
| API rate limit | Preserve 429, `{"detail":"Rate limit exceeded."}`, and positive integer `Retry-After`; values <= 0 disable it. Apply it before route dispatch to any GET whose decoded path ends in `/star-integrity`, including unmatched paths. |
| Success caching | Preserve `Cache-Control: public, max-age=...` (default 300), including current fallback responses. |
| CORS | Preserve configured allowed origins, GET/OPTIONS, Accept/Content-Type, no credentials. Characterize allowed/disallowed preflights and `Vary`. |
| Other routes/methods | Characterize 404, 405, HEAD, trailing-slash redirect, and percent-encoded path handling. Do not rely on Axum defaults matching FastAPI. |
| API documentation | Preserve `/openapi.json`. Current FastAPI exposes it even when docs UIs are disabled; `/docs` and `/redoc` follow `STARSCOUT_ENABLE_DOCS`. Serving a reviewed static schema and small docs pages is sufficient. |

Use `backend/tests/test_star_integrity_api.py` as the response fixture pattern; the analyzed case asserts the full response dictionary. Also port service, star-count-provider, GitHub client, and health tests. Preserve explicit JSON nulls rather than omitting optional fields. Preserve warning text and ordering, including the older wording in existing wire responses; new prose must use **suspected non-legit stars**.

Test percentage rounding against the Python implementation, including halfway cases, zero, large counts, and values above 100%. Rust's default rounding is not a substitute for Python's float rounding. Compare numeric JSON values, not whitespace or object-key order; a 0.01 difference is a contract failure.

### Intentional behavior improvements

Record these separately in fixtures rather than mistaking them for parity failures:

- Map transport timeouts, connection failures, and invalid GitHub payloads to the existing lookup-failed fallback. Python currently catches its own lookup exceptions but does not translate all httpx/JSON exceptions.
- Return a non-cacheable 503 with `{"detail":"Service unavailable."}` and `Retry-After: 1` for database unavailability, capacity rejection, or an exhausted overall deadline. An unexpected internal error is a generic non-cacheable 500. Do not expose DB details.
- Include CORS headers on new and existing error responses for allowed origins. The current outer rate-limit middleware can bypass CORS on a 429.
- Bound rate-limit state and in-flight work as above.
- Validate matched route parameters before any DB or GitHub I/O. An invalid path below the rate limit returns 422 even if Postgres is unavailable; Python can attempt to connect while resolving its dependency.

Other behavior changes need a separate decision. In particular, keep the current stale-cache fallback policy rather than introducing stale serving or background refresh during the port.

## Scope

Implementation may add `api/**`, `infra/docker-compose.test.yml`, `.github/workflows/api.yml`, `plans/rust-api-baseline.md`, `plans/rust-api-results.md`, and targeted changes to `infra/docker-compose.yml`, `.gitignore`, the safe root environment templates, `README.md`, `backend/README.md`, `docs/{development,deployment,architecture}.md`, and the plan status. The importer integration test may change only to guard its destructive setup as specified below. Add a safe `api/.env.example` if useful.

Keep the Python source, importer logic, dataset, database schema, extension UI, public API hostname, and host routing configuration outside the implementation changes. Benchmark reference code can live under `api/tools/` and import the Python source without editing it. Retain the existing Python Dockerfile for the importer and rollback/reference builds.

Use a branch such as `feat/rust-api`. Commit logical phases with Conventional Commits. Do not publish or deploy as an incidental part of implementation.

## Phase 0 — Record the actual baseline

1. Reconcile checkout and deployed revision/image. Record host CPU quota, RAM, architecture, swap, storage headroom, container limits, active services, API process count, Postgres version, `max_connections`, and existing connection use. Record facts without credentials or full rendered environment dumps.
2. Identify how ingress reaches the API and how the current deployment determines client IP. Record effective Uvicorn trusted-proxy settings, including defaults, CLI overrides, and `FORWARDED_ALLOW_IPS` if set. Axum does not inherit Uvicorn's proxy-header behavior. Specify exact trusted proxy addresses/CIDRs and the forwarding header chain. Ignore forwarded headers from untrusted peers; test spoofed values and multiple-hop chains. If ingress uses a different client-IP header, document it before implementation.
3. Observe existing normal load: successful requests/sec, request mix, latency percentiles, CPU, resident/container memory, DB connections, and GitHub cache misses/errors. Do not run saturation tests against production.
4. Record whether MongoDB is still running and its resource share. It is an import-time service; making it opt-in later can save host resources independently of Rust. Do not stop a running import.
5. Confirm the maintenance window and capture the running Python image ID, project/network identity, and matching effective API configuration for rollback. Ensure a local rollback image reference resolves to that exact image ID before starting.

**Gate:** create `plans/rust-api-baseline.md` with verified facts, unknowns, exact image/revision, intended test-machine budget, and provisional performance thresholds. If host access is unavailable, mark host facts pending and proceed with local implementation only; deployment remains blocked.

## Phase 1 — Freeze behavior and prepare isolated verification

1. Add synthetic fixtures under `api/tests/fixtures/` covering the contract table. Use the current Python service and a local GitHub stub to generate the reference outputs; never use live GitHub for parity tests.
2. Add `api/tools/reference.py` to run the Python API with test settings and injected GitHub base URL. Keep the reference handler/database behavior intact for benchmarks. Run from an isolated temporary working directory so local `.env` files cannot be loaded accidentally.
3. Add `api/tools/verify.py` to compare both servers against the same fixtures and check expected HTTP headers/statuses. Allow only the intentional behavior changes listed above. Also test the Rust server by itself against the fixed fixtures.
4. Add a disposable Postgres 17 test setup and a cleanup wrapper, `api/tools/integration.sh`. Give it a unique project name, loopback-only ephemeral ports, no fixed container names, and synthetic seed data. Never reuse `infra/docker-compose.yml`'s production volumes or `.env`.
5. Register cleanup for EXIT/INT/TERM before startup; label resources with project/purpose, record exact container and volume IDs, and remove only resources owned by this run. Give the wrapper a `--check-cleanup` mode that checks after both successful and failed runs. Preserve a nonzero test exit status, and also fail an otherwise successful run if cleanup fails. Do the same for child processes and the GitHub stub.

The existing importer integration test drops tables. Before any test DDL, require both a wrapper-generated test DSN and a per-run identity: make the wrapper verify it owns the new container and volume, create a fresh test database with a randomized name, and write a random identity to a marker table outside the tables the fixture drops. Pass the expected name and identity to pytest. On the same connection the test would use for DDL, query the current database and marker and fail closed if either differs or the marker is missing. A missing DSN may skip as before; a configured DSN without the expected identity must fail without modifying the database. Start from an isolated working directory with inherited connection settings (including libpq variables), DSNs, and GitHub tokens cleared. Test missing and mismatched ownership markers against synthetic databases and verify sentinel tables remain intact. Preserve these guards in CI.

**Verify:** from `backend/`, `env -u TEST_POSTGRES_DSN uv run python -m pytest -m 'not integration'` and `uv run ruff check .` pass. At Phase 1 completion, `bash api/tools/integration.sh reference --check-cleanup` must pass the reference fixture suite and verify resource cleanup. These wrapper commands are new interfaces to implement, not existing tools.

## Phase 2 — Implement Rust configuration, HTTP contract, and calculation

1. Create the Cargo package and application factory. Keep configuration parsing separate from the router so tests can supply settings without process-global mutation.
2. Preserve `STARSCOUT_APP_NAME`, `APP_VERSION`, `ENABLE_DOCS`, `DATABASE_URL`, `GITHUB_TOKEN`, `GITHUB_REPO_CACHE_TTL_SECONDS`, `REPO_INTEGRITY_RATE_LIMIT_PER_MINUTE`, `CORS_ALLOW_ORIGIN_REGEX`, `API_CACHE_MAX_AGE_SECONDS`, and `LOG_LEVEL` (each with the `STARSCOUT_` prefix). Match existing defaults where applicable; production must require an explicit DSN. Treat an empty token as absent. Import-only variables can be ignored by the Rust API.
3. Implement the response types, validation, integrity math, warning strings, health endpoint, documentation routes, and explicit error mapping. Test configurable CORS regex compatibility; reject unsupported syntax clearly rather than silently changing matches.
4. Add rate-limit and admission middleware, including client-IP handling from Phase 0. Use a monotonic clock, bounded state, and injectable/testable time. Apply the suffix predicate outside the router; keep integrity admission separate and preserve health/preflight exclusions. Do not hold a mutex across an await.

**Verify:** from `api/`, `cargo fmt --check`, `cargo clippy --locked --all-targets -- -D warnings`, and `cargo test --locked --lib --test contract --test limits` pass. Include concurrent limiter tests, boundary timestamps, cleanup, saturation, CORS errors, and trusted-peer handling. Assert an unmatched suffix path consumes quota before a matched GET, and a malformed owner on a matched route returns 422 with the DB unavailable and zero DB acquisitions.

## Phase 3 — Implement Postgres and GitHub adapters

1. Port the three SQL operations in `repositories.py:134–231` with bound parameters and unchanged tables. Preserve freshness at the TTL boundary, UTC timestamps, original cache key, canonical name, and IDs.
2. Initialize one bounded pool. Confirm required tables/columns at startup without creating schema. Add private/internal `/ready` behavior that returns 503 if dependencies required for serving are unavailable; keep `/health` as liveness. Do not expose sensitive diagnostic output.
3. Initialize one reqwest client with TLS verification, a descriptive User-Agent, the existing GitHub Accept/API-version headers, optional bearer auth, and explicit deadlines. Support repository redirects with a finite limit; never forward credentials to an unrelated origin. Give tests a local base URL without enabling arbitrary request-controlled destinations.
4. Put a global semaphore around GitHub requests. Coalesce simultaneous refreshes for the same aggregate repo into one task, including failures for that in-flight group. Recheck the DB cache inside the task. Each caller waits until its own deadline; an expired caller returns 503 and leaves, and a disconnected caller simply leaves. Neither cancels or restarts the task while another caller is still waiting. All remaining callers receive the same published outcome, including fallback when the initiator's budget shortened the upstream timeout. If all callers leave, cancel the task and retain its key until it stops so a new request cannot start a second overlapping fetch. A request arriving during cancellation receives a 503; a later request after removal may start a new group. The initiator and task share one admission permit with two owners; release it only after both the initiating handler (including response construction or cancellation) and task (including cleanup) finish. Each other caller retains its own permit until its handler finishes. Bound task and registry lifetimes by those permits, join outstanding tasks on shutdown within the drain budget, and never hold a DB checkout while waiting. Do not add persistent negative caching or automatic retry loops.
5. On successful metadata fetch, persist the cache before returning success. Keep DB read/write failures distinct from a missing aggregate or GitHub fallback; return the defined 503.
6. Add SIGTERM/SIGINT handling, stop admission, bound drain time, close the pool, and clean up maintenance tasks.

**Verify:** `bash api/tools/integration.sh all --check-cleanup` passes Rust tests plus Python/Rust parity. Cover fresh/stale cache, exact TTL boundary, redirects, all GitHub status classes, slow/invalid responses, DB loss/recovery, cache write failure, pool exhaustion, and shutdown during a lookup. With a controlled clock and staggered callers, test that cancellation of the initiator does not cancel work with waiters; for independent expiry, pause an earlier-admitted caller before refresh registration, let a later caller start the refresh, then let the earlier caller join. Assert that the earlier caller gets 503 at its own deadline and the later caller still gets the shared result. Verify that an earlier upstream timeout shares fallback, last eligible upstream success leaves budget for its write, and actual refresh expiry shares 503. Saturate admission and test both completion orders of the shared permit owners, plus all-callers cancellation, immediate re-arrival, and eventual cleanup without overlapping fetches or stranded slots. Assert a single upstream call per overlapping refresh group, at most four DB connections, and continued health responsiveness during a slow lookup.

## Phase 4 — Package the runtime and preserve importer operations

1. Add a multi-stage `api/Dockerfile`. Build in release mode with the lockfile, copy only runtime artifacts, and supply a health probe available in the final image (for example, a small binary subcommand). Update `.gitignore` for `api/target/` and private benchmark artifacts; keep synthetic fixtures and `Cargo.lock` tracked.
2. Update Compose's `api` build/image selection, remove the Uvicorn command override, and replace the Python healthcheck. Preserve service networking and published port. Make image tags explicit so rollback does not rebuild old source.
3. Add a profile-gated `importer` service using `backend/Dockerfile` and an explicit importer command. Put MongoDB behind the import profile. A normal serving startup must start only API and Postgres. The importer retains its own required MongoDB/database settings and no API port.
4. Document the new explicit importer command. Keep schema creation with the importer; the Rust service never imports data or alters tables on startup.
5. Update safe env examples and developer/deployment docs. Add CI checks for Rust formatting, Clippy, tests, synthetic DB integration, Python importer regression tests, and image smoke tests with the same disposable-resource lifecycle.
6. Emit low-cardinality operational metrics or periodic summaries: request outcome/latency by route template, pool wait/use, GitHub attempts/latency/cache outcome, in-flight requests, overload rejections, and limiter size. Avoid repo names/IPs as metric labels or raw URL fields in tracing. Use existing log rotation and retention.

**Verify:** `docker compose --env-file .env.deploy.example -f infra/docker-compose.yml config --quiet` succeeds. In the isolated wrapper, build and smoke-test the final runtime image, confirm it runs non-root and survives restart, verify the importer help command without running an import, then run the synthetic importer integration test. `bash api/tools/integration.sh images --check-cleanup` must cover this. Builds occur during authorized implementation, not as part of this planning session.

## Phase 5 — Prove performance and resource gains

Implement `api/tools/benchmark.sh` and `api/tools/benchmark.py`. Compare the release Rust image with two Python references: the deployed revision for rollout safety (use the checkout provisionally if it is unknown) and one-worker pooled async Python for the migration decision. Keep the async comparator in test tooling, match Rust's DB pool ceiling and HTTP client reuse, and retain equivalent success-path validation, CORS, serialization, and other enabled middleware. Verify ordinary response parity for benchmark cases before measuring. For failure and overload cases, predeclare fixture outcomes separately for each candidate: Python references use their characterized status/body or timeout behavior; Rust must satisfy the explicit fallback, error and overload contract above. Check those expectations in deterministic fixtures before using the stress runs to measure counts and latency by outcome. Do not require Python to return Rust's new 503s or count intentional fault-injection outcomes as successful throughput. Run candidates **sequentially**, rotating order, with the same API CPU/memory budget, Postgres fixture/indexes, stub delays, load-client settings, logging level, and request corpus. Use production-equivalent service builds and transport, including TLS for the GitHub stub. Reset mutable cache state between cold runs and warm it identically for warm runs.

Run the load generator on a separate, quiet host. Record its CPU use, actual dispatch rate, and p95 launch lag from scheduled dispatch. Set a validity threshold before collecting comparison results (start with p95 launch lag at most 5 ms and actual dispatch rate within 1% of target). Reject invalid runs for all candidates and repeat the affected comparison; do not treat generator-limited results as API failures. Do not compile during measurement. Earlier local prototypes support testing a production-equivalent Rust candidate but do not satisfy this gate; they ran short stages, shared support CPU, omitted parts of the Rust contract, and exceeded the generator limit on multiple stages.

The benchmark wrapper must reuse Phase 1's disposable-service lifecycle, credential clearing, ownership checks, and cleanup validation. Before seeding, resetting cache, or fault injection, verify the database's generated name and ownership marker on the connection used for SQL, and verify exact owned container/volume IDs before any service-level fault. If identity is unavailable because of an injected fault, do not perform further mutations until identity is verified again. The remote generator may reach only the per-run isolated test API over a private path; require a per-run process identity check before sending load. Do not expose test Postgres or the GitHub stub to the load generator, and never target production.

Measure each workload separately:

1. Unknown repositories: aggregate lookup and not-analyzed response, no GitHub.
2. Analyzed repositories with fresh metadata, using both hot keys and a broad synthetic set.
3. Cold metadata with a deterministic GitHub delay. For distinct misses, use a unique cold key per request. For same-key refreshes, run a predeclared sequence of equal-sized bursts, each against a new, verified cold key. Gate on the entire offered burst, including rejections before admission, errors, timeouts, and requests served from cache after the write; compute failure rate over all offered requests and successful-response p95 for the whole burst schedule. Use test-only, equivalent server measurements in all candidates: mark the first upstream attempt and first successful write for each key, and count another caller in the overlapping cohort only if the server observes its cache miss while that refresh is in flight. Report conditional overlap latency separately from the full-burst gate, along with upstream calls per burst. At each gated load require at least 100 overlapping samples across at least 20 bursts per candidate per trial, or a higher predeclared minimum. Verify write completion and reset the cold key set before each matched trial.
4. Slow/failing GitHub, failed database operations, and capacity saturation.
5. A representative request mix. Until real proportions are known, report several mixes; do not reuse the old plan's unsupported 95% cache-hit assumption.

Use a concurrency sweep (1, 8, 32, 64, 128) to find the likely capacity boundary. Then use a common fixed-arrival rate grid and predeclared stage lengths to measure tail latency and errors without hiding queue growth. Disable per-client rate limiting only for isolated throughput comparison in all candidates; test real rate-limit behavior separately. Include a 30-minute steady-load run and a distinct-client limiter cleanup test.

Record:

- successful requests/sec, offered rate, p50/p95/p99, 429/503/500 counts, timeouts;
- API CPU seconds per successful request, idle/loaded RSS, peak container memory;
- Postgres CPU/memory and total connection count, pool wait and query time;
- upstream call count and active lookups, process/file-descriptor growth;
- API-plus-database host cost, not just the Rust process size.

**Proposed acceptance thresholds:** agree and record these before collecting comparison results. They are targets, not claims about the current system.

- Exact contract parity except documented intentional changes.
- At matched successful request rate, Rust API loaded RSS at least **30% lower** than pooled async Python.
- For local-DB workloads, either **20% lower API CPU per successful request** than pooled async Python or **20% greater sustainable successful throughput** at the same recorded latency/error budget.
- Apply the p95 non-regression threshold (**10%** at matched load) against both Python references, and require no unexpected errors below declared capacity.
- No material increase in total API-plus-Postgres memory/CPU, no swap/OOM, and no sustained state/connection growth during the soak. Define the measurement/noise allowance in the baseline report before comparing.
- Configured pool/upstream/state limits hold under overload; no unbounded queue; health remains responsive.

Require at least three valid matched trial sets for each gated workload and load level. A set has all three candidates at the same offered rate with the same stage length and fixture state. For healthy workloads enforce the error budget on all offered requests, including admission rejections and timeouts. A valid set above the error budget fails that load for the affected candidate; do not discard it or compare its successful-request latency as if the load passed. If offered load is valid but the same-key overlap cohort is too small, still retain the all-offered outcome and any failure; at an otherwise passing load, run more matched sets or leave the gate blocked for insufficient overlap evidence. Predeclare the acceptable difference in achieved successful rate for matched CPU/RSS comparisons; a set outside tolerance cannot establish a resource gain and cannot erase an error-budget failure. Compare the median of per-trial resource and p95 metrics, and report every trial and the range. For throughput, use the highest common-grid rate at which every valid trial for that candidate meets the latency/error budget and the successful rate meets the declared tolerance. If the grid never brackets the boundary, report a lower bound and add rates if needed to settle the gate. Insufficient valid evidence blocks the gate.

Add `api/tools/compare.py` to evaluate report JSON against the recorded thresholds. `python3 api/tools/compare.py --deployed <python.json> --pooled <async-python.json> --candidate <rust.json> --check` must exit 0 only when the gates pass. Store sanitized summaries in `plans/rust-api-results.md`; keep raw logs and any operational data private and ignored.

If GitHub latency or Postgres dominates, report that limit honestly. A smaller API can still be useful, but do not claim a latency gain from faster JSON serialization. If targets fail, profile pool wait, SQL, allocation and tracing before adding caches or increasing concurrency. Return for a decision if a measured gain requires changing scope.

## Phase 6 — Replace the API and verify rollback

1. Complete image-based rollback rehearsal on disposable services after Rust has written cache rows. Prepare a rollback Compose file that names the pinned Python image, has no `build` entry for `api`, restores the Python command and healthcheck, and retains service DNS, networks, loopback port binding, and DB configuration. Preserve each environment's project name and network identity across both directions. In rehearsal, render the config and verify it resolves to the expected image, command, and healthcheck. Run the same API-only rollback command shape as production with `--no-deps --no-build --pull never`; inspect the recreated container's image ID, repeat smoke checks, and verify the Postgres container and volume IDs are unchanged.
2. On the VPS, verify the image architecture, schema compatibility, current baseline, ingress/client-IP rules, and agreed maintenance window. Use a prebuilt immutable Rust image. Record a recent database backup location according to existing operations; rollback itself does not restore or modify the dataset.
3. Replace only the API service. Record the actual project name, project directory, file list, and env-file path in the runbook. With the pre-reviewed Compose file and preloaded Rust image, use `docker compose -p <project> --project-directory <dir> --env-file <env> -f <candidate-config> up -d --no-deps --no-build --pull never api`. Verify the running image ID. Do not run a full stack teardown or recreate Postgres.
4. Check liveness, readiness, an analyzed repo, a missing aggregate, input rejection, allowed-origin preflight, and installed-extension badge/popover behavior. Use known aggregate values from the database, not the historical current-star counts printed in deployment docs.
5. Watch latency, errors, memory, DB connections, upstream requests, and rate limiting. If readiness fails, contract checks fail, OOM/restarts occur, or the agreed latency/error budget is exceeded, run the rehearsed command from step 3 with `<rollback-config>` in place of `<candidate-config>`. Verify the running Python image ID and unchanged Postgres IDs; repeat smoke checks.
6. Observe for one normal traffic cycle, preferably 24 hours. Keep the rollback artifact and Python reference during this period. Mark completion only after the observation and cleanup checks pass.

Do not use `pg_restore`, re-import the dataset, or delete volumes for an API rollback. Postgres tables and cache rows remain compatible throughout.

## Commands and completion gates

New commands below must be supplied by this implementation. The existing Python checks are already verified; Rust, image, and benchmark checks have not yet run.

| Gate | Command / expected result |
| --- | --- |
| Python baseline | In `backend/`: `env -u TEST_POSTGRES_DSN uv run python -m pytest -m 'not integration'`; all pass |
| Python lint | In `backend/`: `uv run ruff check .`; exit 0 |
| Rust format | In `api/`: `cargo fmt --check`; exit 0 |
| Rust lint | In `api/`: `cargo clippy --locked --all-targets -- -D warnings`; exit 0 |
| Rust behavior + DB parity | `bash api/tools/integration.sh all --check-cleanup`; all tests pass, no owned resources remain |
| Container/importer/rollback | `bash api/tools/integration.sh images --check-cleanup`; all smoke and rollback checks pass |
| Performance | `bash api/tools/benchmark.sh --check-cleanup`, then compare reports with `api/tools/compare.py --check`; gates pass |
| Extension compatibility | In `extension/`: `pnpm compile`; exit 0. Manually verify existing extension against candidate API |
| Scope | `git diff --stat` and `git status --short`; changes confined to approved paths, no datasets or secrets |

Done requires all of these, completed baseline/results records, the live observation window if deployment is included in the assignment, verified cleanup of test resources, and an updated status in `plans/README.md`. Implementation can be handed off as ready-to-deploy before host access is available; label that status precisely.

## Stop conditions and maintenance notes

- If the live API/schema differs from this plan, reconcile it before porting or deploying. The deployed contract is more important than an old document.
- If a port requires a schema change, extension release, importer rewrite, or a new external service, return with evidence and a revised scope.
- If synthetic tests cannot be isolated from production DSNs/volumes, stop before running them.
- If proxy trust cannot be established, do not ship an IP limiter that groups all users under one proxy or trusts arbitrary forwarded headers.
- If the resource/performance gates fail, do not roll out on the assumption that Rust must be faster.
- Retain a single-process deployment while rate limiting and refresh coalescing are process-local. Adding replicas requires a new coordination decision.
- Keep Python reference fixtures until compatibility is stable. Removing the old Python serving modules can be a later cleanup; importer modules and shared schema code remain needed.
- Treat database replacement, full-dataset in-memory loading, extra response caches, and background refresh as separate measured proposals.

## References

- Product/data contract: `plans/starscout-extension-implementation.md:5–52`.
- FastAPI thread-pool behavior: https://fastapi.tiangolo.com/async/#path-operation-functions
- Axum state and middleware: https://docs.rs/axum/latest/axum/ and https://github.com/tokio-rs/axum/tree/main/examples/graceful-shutdown
- SQLx pool configuration: https://docs.rs/sqlx/latest/sqlx/postgres/type.PgPoolOptions.html
- reqwest client reuse: https://docs.rs/reqwest/latest/reqwest/struct.Client.html

Axum and SQLx documentation was checked through Context7 during planning. After its quota was reached, FastAPI and reqwest behavior was checked in their official documentation.
