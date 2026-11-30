#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "$0")/../.." && pwd)
case "${1:-}" in
    --fixture-check)
        shift
        # The integration wrapper clears access settings, verifies ownership
        # before seed/reset, and owns all database and child-process cleanup.
        exec bash "$root/api/tools/integration.sh" comparators --check-cleanup "$@"
        ;;
    --help|-h)
        cat <<'EOF'
Usage:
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
