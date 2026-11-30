#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "$0")/../.." && pwd)
# Do not inherit any application, Python, GitHub, libpq, or Compose settings.
if [[ ${1:-} != --isolated ]]; then
    exec env -i PATH="$PATH" HOME="$HOME" \
        USER="${USER:-$(id -un)}" XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-}" \
        bash "$root/api/tools/integration.sh" --isolated "$@"
fi
shift
mode=${1:-}
[[ $mode =~ ^(reference|all|images|guard)$ ]] || {
    echo "Usage: $0 {reference|all|images|guard} [--check-cleanup] [--capture] [--local-postgres BIN]" >&2
    exit 2
}
shift
check=false
capture=()
pgbin=
while (($#)); do
    case "$1" in
        --check-cleanup) check=true; shift ;;
        --capture) [[ $mode == reference ]]; capture=(--capture); shift ;;
        --local-postgres) pgbin=$(realpath "$2"); shift 2 ;;
        --local-postgres-lib) export LD_LIBRARY_PATH; LD_LIBRARY_PATH=$(realpath "$2"); shift 2 ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done
if [[ -n $pgbin ]]; then
    [[ $mode != images ]] || { echo "Image checks require Docker Compose" >&2; exit 2; }
    "$pgbin/postgres" --version | grep -E '^postgres \(PostgreSQL\) 17\.'
else
    command -v docker >/dev/null || { echo "Docker Compose is required" >&2; exit 2; }
    docker compose version
fi
python="$root/backend/.venv/bin/python"
[[ -x $python ]] || { echo "Run uv sync --locked in backend first" >&2; exit 2; }
base=/tmp
[[ ! -w /tmp/opencode ]] || base=/tmp/opencode
run=$(mktemp -d "$base/starscout-api.XXXXXXXX")
project="starscouttest$(basename "$run" | cut -d. -f2 | tr '[:upper:]' '[:lower:]')"
cd "$run"
touch empty.env
compose=(docker compose -p "$project" --project-directory "$run" --env-file "$run/empty.env"
         -f "$root/infra/docker-compose.test.yml")
db_id=
volume=
child=
started=false
cleanup() {
    local status=$? failed=0 ids volumes
    trap - EXIT
    trap '' INT TERM
    if [[ -n $child ]]; then
        kill -TERM -- "-$child" 2>/dev/null || true
        wait "$child" 2>/dev/null || true
        if kill -0 -- "-$child" 2>/dev/null; then
            kill -KILL -- "-$child" 2>/dev/null || true
            failed=1
        fi
    fi
    if [[ -n $pgbin ]]; then
        if [[ -e $run/pg/postmaster.pid ]]; then
            "$pgbin/pg_ctl" -D "$run/pg" -m immediate -w stop || failed=1
        fi
        $check && [[ -e $run/pg/postmaster.pid ]] && failed=1
    elif $started; then
        # Project is random and was empty before startup, even after a partial failure.
        "${compose[@]}" down --volumes --remove-orphans || failed=1
        if $check; then
            ids=$(docker ps -aq --filter "label=com.docker.compose.project=$project") || failed=1
            volumes=$(docker volume ls -q --filter "label=com.docker.compose.project=$project") || failed=1
            [[ -z $ids && -z $volumes ]] || failed=1
        fi
    fi
    if ((failed)); then
        echo "Cleanup failed: directory=$run project=$project postgres=$db_id volume=$volume" >&2
    else
        rm -rf -- "$run" || failed=1
        $check && [[ -e $run ]] && failed=1
    fi
    ((status != 0)) && exit "$status"
    exit "$failed"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

export TEST_POSTGRES_DB="starscout_test_${project#starscouttest}"
export TEST_POSTGRES_IDENTITY FIXTURE_PASSWORD
TEST_POSTGRES_IDENTITY=$("$python" -c 'import secrets; print(secrets.token_hex(32))')
FIXTURE_PASSWORD=$("$python" -c 'import secrets; print(secrets.token_hex(24))')
if [[ -n $pgbin ]]; then
    echo "Disposable local cluster: $run/pg"
    chmod 700 "$run"
    (umask 077; printf '%s\n' "$FIXTURE_PASSWORD" > password)
    "$pgbin/initdb" -D "$run/pg" -U postgres --auth=scram-sha-256 \
        --pwfile="$run/password" --no-locale -E UTF8 > init.log
    rm password
    port=$("$python" -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')
    "$pgbin/pg_ctl" -D "$run/pg" -l "$run/postgres.log" \
        -o "-h 127.0.0.1 -k $run -p $port" -w start
else
    [[ -z $(docker ps -aq --filter "label=com.docker.compose.project=$project") ]]
    [[ -z $(docker volume ls -q --filter "label=com.docker.compose.project=$project") ]]
    started=true
    "${compose[@]}" up -d --wait postgres
    db_id=$(docker inspect -f '{{.Id}}' $("${compose[@]}" ps -q postgres))
    volume=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Name}}{{end}}{{end}}' "$db_id")
    [[ $(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}/{{index .Config.Labels "org.starscout.purpose"}}' "$db_id") == "$project/disposable-api-test" ]]
    [[ $(docker volume inspect -f '{{index .Labels "com.docker.compose.project"}}/{{index .Labels "org.starscout.purpose"}}' "$volume") == "$project/disposable-api-test" ]]
    echo "Disposable Postgres: $db_id; volume: $volume"
    binding=$("${compose[@]}" port postgres 5432)
    [[ $binding =~ ^127\.0\.0\.1:([0-9]+)$ ]]
    port=${BASH_REMATCH[1]}
fi
export TEST_POSTGRES_DSN="postgresql://postgres:$FIXTURE_PASSWORD@127.0.0.1:$port/$TEST_POSTGRES_DB"
export STARSCOUT_DATABASE_URL="$TEST_POSTGRES_DSN"
"$python" "$root/api/tools/owned_db.py"

run_child() {
    setsid "$@" &
    child=$!
    local status=0
    wait "$child" || status=$?
    if ! kill -0 -- "-$child" 2>/dev/null; then child=; fi
    return "$status"
}

run_child "$python" "$root/api/tools/check_import_guard.py"
case "$mode" in
    guard) ;;
    reference) run_child "$python" "$root/api/tools/verify.py" reference "${capture[@]}" ;;
    all) run_child "$python" "$root/api/tools/verify.py" all --rust "$root/api/target/debug/starscout-api" ;;
    images) run_child "$python" "$root/api/tools/images.py" "$project" "$db_id" "$volume" ;;
esac
