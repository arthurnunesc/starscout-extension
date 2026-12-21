# StarScout Rust API: operator review plan

**Decision:** Run the isolated rehearsal on the production server while
Python continues to serve all public traffic. Review the results before
deciding whether to promote Rust. A passing run does not switch traffic.

## What stays in scope

Rehearse Python → Rust → Python with synthetic data in a separate Compose
project on the VPS. Only the test API changes during these steps. Leave production API, Postgres,
credentials, ingress and status-only SSH access untouched. Do not run
capacity or soak traffic on the VPS. Do not publish images as part of this
work. Use the existing runner rather than creating a deployment system.

## 1. Prepare the rehearsal inputs

The Python/Rust parity and fault suite passed locally after the docs fix and
again before `7e0aafd` was committed. No Docker rehearsal has run. The
prebuilt flow proves smoke and replacement behavior, not full parity, and
skips the containerized importer check.

1. Select `0918f61` or a reviewed descendant on `feat/rust-api` with the docs
   method parity fix, prebuilt runner and full cache-row restart check. Check
   changes since its base; keep unrelated extension work out of the rehearsal.
2. Obtain the target architecture from the operator. Stage prebuilt images
   for that architecture: the release Rust image, repository Python baseline
   and a matching Postgres 17 fixture image. Give each a
   rehearsal-only tag and export only those tags. Record source revisions,
   full image IDs, platforms, archive size and checksum for the operator.
   The checkout baseline proves rehearsal
   mechanics; it is not the exact production rollback artifact.
3. Rerun and record the standard tests on the selected commit. Use Plan 001's
   Rust and Python checks, disposable parity/fault suite, TLS comparator
   fixtures and extension compile. Record the importer image check separately;
   the bounded prebuilt run does not perform it.

## 2. Check the production server before starting

Use the existing authorized operator session. The agent's status-only SSH
account cannot start containers. Stage the rehearsal checkout, its populated
`backend/.venv` and archives outside the live project directory. Verify the
test environment before loading images. Include the host-side Python and
importer guard tests in the headroom estimate; container limits do not
cover them. Keep host identities and configuration in the private record.

Before loading an archive, measure available memory, swap activity, CPU and
disk headroom, including the archive and unpacked image layers. Confirm the
daemon platform and that rehearsal tags cannot displace installed tags. Check
current live health, normal latency and error rate, restart counts, installed
image tags and IDs, and live API and Postgres container, volume and network
identities. Start observation before archive loading and continue through
cleanup. Monitor liveness and the existing DB-backed serving signal in
ingress metrics. Record a short deadline and stop thresholds. Use a
persistent operator session and give the observer a way to interrupt the
foreground rehearsal with Ctrl-C, allowing its cleanup trap to run. Stop on
failed live health, a live service restart, OOM, increased swap pressure, or
the agreed resource or latency breach. If spare capacity is insufficient,
defer the run until the server has enough headroom.

## 3. Execute the synthetic rehearsal

On the daemon socket selected by the wrapper, check the archive checksum and
embedded tags against the manifest and installed tags before loading. Match
the three loaded image IDs to the manifest. Run the [prebuilt preflight and
rehearsal commands](rust-api-results.md#prebuilt-rehearsal-on-a-shared-host)
in order; stop if preflight fails. Confirm the internal network is separate
from live dependencies and only the loopback fixture ports are reachable.

Use the same random Compose project, internal network and disposable volume
for all steps. Use generated test credentials, verify the database ownership
marker before fixture writes, and check the applied CPU, memory and PID
limits. The local DB and API probes use ephemeral loopback ports; the local
GitHub stub has no published port.

1. Start test Postgres and the pinned test Python API. Seed synthetic rows.
   Record the Python container image ID and the Postgres container, volume
   and network identities. Smoke-test health, a cache hit and a missing repo.
2. Replace only the test API with Rust using the documented `up -d --no-deps
   --no-build --pull never api` command shape. Verify the running image,
   non-root runtime, readiness, missing and analyzed responses, malformed
   input, CORS preflight and documentation `HEAD`. Force a cache miss **only
   on the synthetic repo**, verify the persisted metadata, and check it again
   after Rust restarts. Before sending the first post-restart integrity
   request, compare the full cache row (including `fetched_at`) with the row
   captured before restart. The runner stops the stub before restarting and
   fails on any row difference. A successful response alone could hide a refetch.
3. With the stub still stopped, replace only the test API with the original pinned
   Python image. Verify it reads the row Rust wrote and still handles health
   and a missing repo. Verify the Postgres container, volume and network
   identities are unchanged after both replacements.
4. On pass, failure or interruption, clean up only the owned test project.
   Confirm no test containers, volumes or networks remain. Verify live health
   and container identities match the pre-run baseline. Verify cleanup
   independently by exact project label after a normal run and a controlled
   interruption with fixture containers running. Allow the stop grace period.
   Record the test image IDs, resource peaks, and results; retain or remove
   only rehearsal-specific archives and tags as separately agreed. Do not
   remove preloaded images by image ID.

**Manual recovery:** Record the wrapper's selected Docker daemon socket
before startup, and the exact disposable project and working directory as
soon as the project is created, including while
Postgres is starting. If the wrapper is killed, disconnected or reports
failed cleanup, confirm it is no longer running, then recover from the
operator session. Use the recorded socket explicitly for recovery and
independent cleanup checks. Use only the recorded disposable project and checked-in
fixture Compose files (with synthetic inputs) if the generated file is
unusable. Verify exact project labels and the disposable-purpose label on
containers and volumes before any manual removal. If ownership cannot be
established, stop. Confirm zero matching test resources before retrying.
Remove or retain the separate staging directory as agreed. Never prune the host.

## 4. Separate decision: readiness for a live cutover

The rehearsal proves replacement and rollback mechanics on disposable data.
Before any real cutover, the owner must separately approve the release and
window. Complete the [live baseline checks](rust-api-baseline.md#live-facts-the-deployment-agent-must-confirm)
and reconcile any deployed contract or schema drift. Pin the exact running
Python image by ID and preserve its effective command, health check, limits,
proxy settings and environment. The image's default `uv run` command rebuilds
the project at every start and needs the package index. Do not let rollback
depend on the network: confirm the live command and health check, and use
`uv run --no-sync` (or the venv's `uvicorn`) in the rollback configuration.
Before cutover, prove the pinned live image starts and serves `/health` with
no network access. Review standalone candidate and rollback
Compose files with no API build entries, preserving live project identity,
file order where applicable, env inputs, ports and networks. Render and check
both without logging secrets. Pin the Rust commit, platform and image ID or
digest. On Docker 29 with the containerd image store, the daemon's image ID is
not the config digest; verify loaded images by their full layer list and pin
the ID the daemon reports; use the same release image for the final rehearsal, benchmark and
cutover. Record test-only settings, including the fixture DSN and GitHub
stub, disabled rate limiting for the rehearsal and throughput tests, and
the shared-host rehearsal resource limits. Test the intended live settings
separately, including enabled rate limiting, trusted proxies, and resource
budgets. If the image or relevant settings change, rerun the affected gates.
The prior five-second, shared-host
screen compared warm workloads; it did not establish sustainable production
capacity or pass the official gate. Before cutover, complete [Plan 001's benchmark
gate](001-rust-api-migration.md#phase-5--prove-performance-and-resource-gains):
agree on the load and budgets, finish the missing matched-run orchestration,
overlap instrumentation and resource collection, and record a passing comparison
report. The bounded parallel rehearsal does not satisfy this gate. If that
comparison cannot be run within the shared server's agreed limits, record it
as unresolved when presenting results; do not start a capacity test on the VPS.

Use the [API-only cutover and rollback commands](rust-api-results.md#cutover-and-rollback-commands-deployment-agent-only)
only after those gates pass. Verify the running image and unchanged live
Postgres identities. In each direction, resolve the current containers from
the live project and verify the replacement API shares the original Postgres
network ID. Check that public ingress excludes `/ready` and preserves HTTPS;
check internal readiness, analyzed values against live aggregates, a missing
aggregate, invalid input, CORS preflight and the installed extension.
Roll back only the API if readiness or contract checks
fail, the candidate restarts or is OOM-killed, or the agreed latency or error
budget is exceeded. Do not restore or re-import Postgres or remove volumes.
After rollback, confirm the Python image ID and unchanged Postgres identities
and repeat the smoke checks. Observe one normal traffic cycle before retiring
the rollback artifact.
