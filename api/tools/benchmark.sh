#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "$0")/../.." && pwd)
case "${1:-}" in
    --local-screen)
        shift
        if [[ ${1:-} == --help || ${1:-} == -h ]]; then
            echo 'Example: bash api/tools/benchmark.sh --local-screen -- --output "$HOME/starscout-screen.json" --rates 25,75,200,500 --seconds 10'
            echo 'Screen options after --: --output, --rates, --seconds, --trials, --p95-ms, --error-fraction'
            exit 0
        fi
        # Optional wrapper arguments come before `--`; screen arguments follow it.
        exec bash "$root/api/tools/integration.sh" screen --check-cleanup "$@"
        ;;
    --fixture-check)
        shift
        # The integration wrapper clears access settings, verifies ownership
        # before seed/reset, and owns all database and child-process cleanup.
        exec bash "$root/api/tools/integration.sh" comparators --check-cleanup "$@"
        ;;
    --help|-h)
        cat <<'EOF'
Usage:
  benchmark.sh --local-screen -- --output "$HOME/starscout-screen.json"
      Measure local latency, API process CPU/RSS and tested capacity.
      Requires Docker Desktop or local Postgres 17, release Rust and both
      Python references. Results are screening only, not a deployment gate.
  benchmark.sh --fixture-check [integration options]
      Compare Python, pooled Python and Rust against synthetic TLS fixtures.
      Requires psycopg-pool in backend/.venv and a built Rust test binary.
  benchmark.sh --check-cleanup
      Official collection preflight. Does not substitute local fixture checks
      or prototype runs for the required matched performance evidence.
EOF
        ;;
    --check-cleanup)
        [[ $# -eq 1 ]] || exit 2
        cat >&2 <<'EOF'
Official performance validation is blocked. No load was sent.
Required: a disposable serving host with the verified resource budget, a
separate quiet generator host over a private path, and a predeclared plan.
The fixed-arrival generator and report checker exist; matched-run orchestration,
equivalent same-key overlap instrumentation and resource collection are not
wired into this wrapper. See plans/rust-api-results.md.
EOF
        exit 2
        ;;
    *)
        echo "Use $0 --help" >&2
        exit 2
        ;;
esac
