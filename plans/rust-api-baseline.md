# Rust API baseline

## Local facts

- Implementation base: `origin/main` at `9669a3d38f32263b322b97ae2ecaf2eb7bf18cb0`.
  Clean checkout before branching. No serving code changes since the plan's
  review base (`0fe2e95`). Since `893adda`, Compose has tightened database
  exposure and the extension has gained support for GitHub's new sidebar;
  preserve both. Plan 002 is separate and is not part of this work.
- Python baseline source: same revision. No verified deployed revision or
  running image ID. Local Compose has one Uvicorn worker by default,
  `--proxy-headers`, loopback API publication, and Postgres `17-alpine`.
  With no `FORWARDED_ALLOW_IPS` override, Uvicorn trusts `127.0.0.1`;
  this does not establish the ingress peer seen inside a container.
- The implementation machine is Debian 12/x86-64 with two available CPUs
  and no explicit cgroup CPU or memory quota. No Docker CLI or daemon socket. A fresh
  local Postgres 17.6 cluster can be used for correctness checks, not image
  checks or official performance results. No separate load-generator host.
- For local checks the API must use synthetic database contents and a local
  GitHub stub only. Never reuse a local development cluster.

## Benchmark budget and thresholds (provisional, not yet agreed)

Use the verified serving host's CPU quota, architecture, and API/DB memory
limits on a separate disposable serving machine. Run the generator on its
own quiet host. Exact machine budget is pending confirmation. Before
measurement, agree on the load grid, workload ratios, latency/error budget,
stage lengths, and noise allowances. Proposed starting tolerances:
generator p95 launch lag ≤5 ms and actual dispatch within 1% of target;
matched achieved successful rate within 2%; at most 5% increase in total
API plus Postgres memory/CPU; at least three valid matched sets per gate.
Rust targets: at least 30% lower loaded RSS than pooled async Python, and
at least 20% lower CPU per success or 20% more sustainable throughput;
p95 no more than 10% worse than either Python reference at matched load.
No unexpected errors below declared capacity, swap/OOM, or sustained growth.

## Live facts the deployment agent must confirm

1. Exact deployed revision, running Python image ID and locally resolvable
   rollback tag; effective command, healthcheck, worker count, and API
   settings (no credentials or rendered secret-bearing environment dumps).
2. Host type, architecture, CPU count/quota, RAM, swap, free storage,
   container limits and running services; active MongoDB imports and their
   resource use. Postgres version, schema, connection limit and current use.
3. Ingress route, project name/directory, Compose file order, network, port
   binding, and effective env-file path. Verify actual API peer addresses,
   Uvicorn trust settings and the full forwarded chain, including where
   untrusted headers are replaced. Configure only verified peers/CIDRs.
4. Normal request rate/mix, latency, CPU/RSS, Postgres connections and
   upstream cache misses/errors. Do not run a saturation test on production.
5. Maintenance window and downtime tolerance, recent backup location, and
   verified immutable candidate and rollback images for that architecture.
