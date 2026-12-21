# Rust API results and deployment handoff

**Deployed 2026-12-21.** The Rust image built from `b421139` serves production.
It replaced only the API container; Postgres and its data were unchanged. Before the
switch, the isolated image rehearsal passed alongside production, and the full CI
suite passed on `1c536d3`, including parity, faults, importer image and rollback
rehearsal. After the switch, the public contract checks passed. In a 30-minute
watch, the server time for analyzed lookups had a median of 42 ms (66 ms max), and
no check failed. The Rust container used 2.5 MiB of memory; the Python service used 131.5 MiB.
The owner waived the formal Phase 5 benchmark gate: real traffic is under 100
requests a day. The previous Python image is kept for a network-independent
rollback (`uv run --no-sync`). The rest of this document is the pre-deployment record.

## Candidate and current evidence

Branch: `feat/rust-api` (checkout base `9669a3d38f32263b322b97ae2ecaf2eb7bf18cb0`).
Use the branch's reported handoff SHA, rather than a moving branch name, to
build the candidate. No candidate image ID or digest was produced here.

- **Implemented:** Rust serving code, static OpenAPI and docs, bounded pool,
  limiter and refresh work, API-only Compose build, import profile, disposable
  image rehearsal and CI checks. Python serving source, importer and schema
  are unchanged; the importer test now verifies database ownership.
- **Local baseline:** Python unit tests (19 passed), Ruff, fixed Python wire
  capture/replay, and negative ownership checks plus the synthetic importer
  regression passed. `cargo fmt --check`, Clippy and 18 Rust tests passed.
  Rust passed the fixed HTTP parity and fault checks against Postgres 17.6
  and a loopback stub. Fault checks covered overload, coalescing, a failed
  cache write, database transport loss and recovery, validation during an
  outage, and SIGTERM during an upstream lookup.
- **Local comparator checks:** Python baseline, pooled Python and Rust
  passed fixed response replay with a local TLS stub. These are synthetic
  contract checks, not matched performance trials. Twelve offline generator
  and report-checker tests passed.
- **Local extension checks:** `pnpm compile` passed. Chrome for Testing
  loaded a build from unchanged extension sources against the disposable
  Rust API and a synthetic GitHub page. Analyzed and missing badges and
  popovers passed. The installed Store build against live ingress is still
  a cutover check.
- **Parallel image rehearsal passed on the production server (2026-12-21):**
  runner commit `8914c77`, images built in private CI from `b421139` for
  `linux/amd64`. The bounded prebuilt run started test Postgres and Python,
  replaced only the test API with Rust (non-root, readiness, contract smoke,
  docs `HEAD`, cache write), confirmed the full cache row survived a Rust
  restart, rolled back to Python, which read the Rust row, and kept the test
  Postgres container, volume and network identities. Runner cleanup passed. Live
  health stayed `healthy` throughout (checked every 15 s). Python served all
  public traffic. The two earlier attempts failed safely and were fixed:
  internal networks publish no host ports (`049adf7`: probe the internal
  bridge), and `uv run` rebuilds the project at startup and needs the package
  index (`8914c77`: `--no-sync`). This is smoke and rollback-mechanics
  evidence, not full parity, the importer image check or performance evidence.
  The Python image here is the checkout baseline, not the live rollback image.
- **Cleanup:** Disposable local Postgres and child services were stopped and
  run directories removed after both successful and failed test runs.
  Docker-side cleanup is not validated here.

## Performance gate: blocked, no measurements

### Extension-like mock traffic

Three identical correctness runs used a fresh disposable Postgres 17.6 cluster
per run and a local TLS GitHub stub. Each server started from the same fixture
state. The traffic includes repeat visits, missing aggregates, stale cache,
GitHub 404/429/500 fallbacks, malformed input, a six-request burst to one cold
repository with a 500 ms upstream delay, and one request above the default
client quota. These are synthetic scenarios, not observed traffic proportions.

| Per run | Checkout Python | Rust |
|---|---:|---:|
| Integrity responses: 200 / 422 / 429 | 59 / 1 / 1 | 59 / 1 / 1 |
| Health response after rate limit | 200 | 200 |
| GitHub calls for the six overlapping cold requests | 6 | 1 |
| GitHub calls across the replay | 10 | 5 |
| Expected cache rows written or refreshed | 2 | 2 |

Expected response bodies matched. Rust also returned allowed-origin CORS on
the 429, as planned. Cleanup passed all three runs. Reproduce with
`bash api/tools/integration.sh usage --check-cleanup`; the wrapper also
supports a fresh local Postgres 17 cluster via `--local-postgres`.

The mock results support compatibility and reduced duplicate GitHub calls.
They do not establish latency, CPU, memory, or production capacity gains.

### Official validation

The two Python references are the unchanged checkout server and one-worker
pooled async Python. They are not verified substitutes for the deployed
revision. The pooled comparator, TLS parity fixtures, fixed-arrival generator
and fail-closed report checker are test tools. No performance measurement,
capacity claim or earlier prototype result is included.

Official collection still needs the agreed test budget and declaration, a
disposable serving machine with Docker, a separate quiet generator host and a
private API-only path. The wrapper also still needs matched-run orchestration,
equivalent server-side same-key overlap instrumentation, fault/soak coordination
and resource collection. Do not treat a passing fixture run as performance
evidence. Confirm the deployed revision and proxy rules, then run the paired
trials and pass the [report gate](../api/tools/benchmark-report.md) before
scheduling cutover.

## Source and build-mode validation

These are the standard source and build-mode checks. For the parallel test
on the production server, use the [operator plan](rust-api-rehearsal.md)
and the prebuilt commands below.

```sh
(cd backend && uv sync --locked)
(cd api && cargo build --locked)
bash api/tools/integration.sh all --check-cleanup
bash api/tools/integration.sh images --check-cleanup
```

The image rehearsal is meant to start the Python image, replace only the API
with Rust, persist a synthetic cache row, restart and check the candidate, then
replace only the API with Python. It verifies the running images and unchanged
Postgres container, network and volume identity. Record actual results before
proceeding.

### Prebuilt rehearsal on a shared host

The bounded prebuilt mode is prepared for an isolated Docker trial. It does
not load archives, build, pull, tag, or delete preloaded images. Check the
image references on the VPS daemon with preflight. During the bounded run
verify that loopback forwarding reaches
containers on the internal network.

On the build host, build the release and Python **checkout baseline** images
for the confirmed Linux architecture. Include Postgres 17 Alpine for these
fixtures. Save the images in an archive and record its SHA-256, byte size,
source revisions, and the three full image IDs. Use distinct rehearsal tags
that cannot overwrite any installed tag. On the rehearsal host, an authorized
operator verifies the archive checksum and available unpacking space before
loading it. Use the already populated, synthetic-test Python environment
required by `integration.sh`. Keep the archive and all input paths outside
the production project.

```sh
bash api/tools/integration.sh images --prebuilt \
  '<rust-image-id>' '<python-test-image-id>' '<postgres-test-image-id>' \
  --preflight --check-cleanup

# Only after reviewing headroom and authorizing the disposable run:
bash api/tools/integration.sh images --prebuilt \
  '<rust-image-id>' '<python-test-image-id>' '<postgres-test-image-id>' \
  --check-cleanup
```

The preflight checks local image IDs, native platform, and the disposable
Postgres Compose config without starting containers. During rehearsal the
wrapper uses its own project and generated credentials, an internal network,
and dynamically assigned loopback ports for the local API and DB probes. The
GitHub stub has no published port. Container limits are 0.25 CPU / 192 MiB
for Postgres, 0.25 CPU / 128 MiB for either API, and 0.10 CPU / 48 MiB for
the stub (368 MiB combined configured memory, excluding all host overhead).
The wrapper verifies the applied CPU, memory, and PID limits. It checks
container, network and disposable volume cleanup, leaving preloaded images
in place for the operator to retain or remove by their rehearsal-only tags.

For any shared-host run, review free RAM, current swap activity, CPU and disk
headroom before loading images. Set a deadline and agree on live health,
latency, error, restart and resource stop thresholds. Use a separate observer
with authority to interrupt the rehearsal; the script does not monitor the
live stack. Do not waive isolation if the internal network cannot support the
loopback probes. Status-only access cannot load images or start a rehearsal.
Do not broaden that access to use this script; a separately authorized
operator must run it. A Python checkout rehearsal is not evidence that the
exact live rollback image or the effective live configuration was preserved.

Once the exact candidate commit and target architecture `<os/arch>` are
confirmed, build off-host. The following produces a local image for testing
and export; do not publish it as part of implementation.

```sh
docker buildx build --platform '<os/arch>' --load \
  -t 'starscout-api:<candidate-sha>' api
docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' 'starscout-api:<candidate-sha>'
docker image save -o '<candidate-archive.tar>' 'starscout-api:<candidate-sha>'
```

Supply the verified archive or a digest-pinned image to the deployment agent.
The Python rollback tag must resolve to the **exact currently running Python
image ID**. Do not rebuild a rollback image from source. Prepare a complete
reviewed rollback Compose config with the pinned Python image, no API `build`
entry, and the original effective Uvicorn command, healthcheck, port, networks,
database configuration and runtime settings. Prepare the corresponding complete
candidate config with its pinned image and verified proxy trust rules. The
placeholders below represent those reviewed files, not unreviewed overrides.

## Cutover and rollback commands (deployment agent only)

Record the live project/file list, effective port and volumes, the existing
API image, and the Postgres container, network and volume identities. Check the
resolved image, command and healthcheck without logging secrets. Use original
Compose file order if an environment needs more than one `-f` argument.

Candidate:

```sh
docker compose -p '<project>' --project-directory '<dir>' --env-file '<env>' \
  -f '<candidate-config>' up -d --no-deps --no-build --pull never api
```

Rollback:

```sh
docker compose -p '<project>' --project-directory '<dir>' --env-file '<env>' \
  -f '<rollback-config>' up -d --no-deps --no-build --pull never api
```

In either direction, check the expected running image and original DB IDs:

```sh
docker inspect --format '{{.Image}}' '<api-container-id>'
docker inspect --format '{{.Id}} {{range .Mounts}}{{.Name}} {{end}}' '<postgres-container-id>'
docker volume inspect --format '{{.Name}} {{.CreatedAt}}' '<postgres-volume>'
```

Use the same project identity and network in both directions. Do not recreate
Postgres, restore or re-import data, or remove volumes during API replacement.
Ensure public ingress does not route `/ready`; use the in-container probe.
Check health, internal readiness (Rust), analyzed and missing aggregate
responses, malformed input, allowed-origin preflight, and the installed
extension. Compare an analyzed response with known aggregates from the serving
database, not historical counts in the docs. Roll back on readiness, contract,
restart/OOM, or latency/error budget failures. Observe one normal traffic cycle
before removing rollback artifacts.
