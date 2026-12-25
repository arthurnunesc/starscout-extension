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
[[ $mode =~ ^(reference|all|images|guard|comparators|extension|usage|screen|metrics)$ ]] || {
    echo "Usage: $0 {reference|all|images|guard|comparators|extension|usage|screen|metrics} [--check-cleanup] [--local-postgres BIN] [-- SCREEN_OR_METRICS_ARGS]" >&2
    exit 2
}
shift
check=false
capture=()
pgbin=
extra=()
prebuilt=false
preflight=false
usage='images --prebuilt <rust-image-id> <python-image-id> <postgres-image-id> [--preflight] --check-cleanup'
while (($#)); do
    case "$1" in
        --check-cleanup) check=true; shift ;;
        --prebuilt)
            if [[ $mode != images || $# -lt 4 || $prebuilt == true ]]; then
                echo "Usage: $0 $usage" >&2
                exit 2
            fi
            for image in "$2" "$3" "$4"; do
                [[ $image =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "Expected full local image IDs" >&2; exit 2; }
            done
            [[ $2 != "$3" && $2 != "$4" && $3 != "$4" ]] || { echo "Expected three distinct image IDs" >&2; exit 2; }
            export FIXTURE_RUST_IMAGE="$2" FIXTURE_PYTHON_IMAGE="$3" FIXTURE_POSTGRES_IMAGE="$4"
            prebuilt=true
            shift 4 ;;
        --preflight) preflight=true; shift ;;
        --capture) [[ $mode == reference ]]; capture=(--capture); shift ;;
        --local-postgres) pgbin=$(realpath "$2"); shift 2 ;;
        --local-postgres-lib) export LD_LIBRARY_PATH; LD_LIBRARY_PATH=$(realpath "$2"); shift 2 ;;
        --) [[ $mode == screen || $mode == metrics ]]; shift; extra=("$@"); break ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done
if $preflight && ! $prebuilt; then
    echo "Usage: $0 $usage" >&2
    exit 2
fi
if $prebuilt; then check=true; fi
if [[ -n $pgbin ]]; then
    [[ $mode != images ]] || { echo "Image checks require Docker Compose" >&2; exit 2; }
    "$pgbin/postgres" --version | grep -E '^postgres \(PostgreSQL\) 17\.'
else
    command -v docker >/dev/null || { echo "Docker Compose is required" >&2; exit 2; }
fi
python="$root/backend/.venv/bin/python"
[[ -x $python ]] || { echo "Run uv sync --locked in backend first" >&2; exit 2; }
base=/tmp
[[ ! -w /tmp/opencode ]] || base=/tmp/opencode
run=$(mktemp -d "$base/starscout-api.XXXXXXXX")
project="starscouttest$(basename "$run" | cut -d. -f2 | tr '[:upper:]' '[:lower:]')"
cd "$run"
touch empty.env
if [[ -z $pgbin ]]; then
    export DOCKER_CONFIG="$run/docker"
    mkdir "$DOCKER_CONFIG"
    export DOCKER_HOST=unix:///var/run/docker.sock
    if [[ -n ${XDG_RUNTIME_DIR:-} && -S $XDG_RUNTIME_DIR/docker.sock ]]; then
        DOCKER_HOST="unix://$XDG_RUNTIME_DIR/docker.sock"
    fi
    if [[ $(uname -s) == Darwin ]]; then
        if [[ -S $HOME/.docker/run/docker.sock ]]; then
            DOCKER_HOST="unix://$HOME/.docker/run/docker.sock"
        fi
        plugin=/Applications/Docker.app/Contents/Resources/cli-plugins/docker-compose
        if [[ -x $plugin ]]; then
            mkdir "$DOCKER_CONFIG/cli-plugins"
            ln -s "$plugin" "$DOCKER_CONFIG/cli-plugins/docker-compose"
        fi
    fi
fi
compose=(docker compose -p "$project" --project-directory "$run" --env-file "$run/empty.env"
         -f "$root/infra/docker-compose.test.yml")
if $prebuilt; then compose+=(-f "$root/infra/docker-compose.rehearsal.yml"); fi
db_id=
db_host=127.0.0.1
volume=
child=
started=false
cleanup() {
    local status=$? failed=0 ids volumes networks
    trap - EXIT
    trap '' INT TERM
    if [[ -n $child ]]; then
        # If interrupted before the launcher calls setsid(), terminate the
        # launcher PID rather than waiting on an un-signalled child.
        kill -TERM -- "-$child" 2>/dev/null || kill -TERM "$child" 2>/dev/null || true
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
        teardown=("${compose[@]}")
        if [[ $mode == images && -f $run/candidate.json ]]; then
            teardown+=(-f "$run/candidate.json")
        fi
        "${teardown[@]}" down --volumes --remove-orphans || failed=1
        if [[ $mode == images ]]; then
            local image importer_check info
            importer_check="$project-importer-check"
            if info=$(docker inspect -f '{{.Id}} {{index .Config.Labels "com.docker.compose.project"}} {{index .Config.Labels "org.starscout.purpose"}}' "$importer_check" 2>/dev/null); then
                if [[ $info =~ ^([0-9a-f]{64})\ $project\ disposable-api-test$ ]]; then
                    docker rm -f "${BASH_REMATCH[1]}" || failed=1
                else
                    failed=1
                fi
            fi
            if ! $prebuilt; then
                for image in "starscout-test-rust:$project" "starscout-test-python:$project"; do
                    if docker image inspect "$image" >/dev/null 2>&1; then
                        docker image rm "$image" || failed=1
                    fi
                done
            fi
        fi
        if $check; then
            ids=$(docker ps -aq --filter "label=com.docker.compose.project=$project") || failed=1
            volumes=$(docker volume ls -q --filter "label=com.docker.compose.project=$project") || failed=1
            networks=$(docker network ls -q --filter "label=com.docker.compose.project=$project") || failed=1
            [[ -z $ids && -z $volumes && -z $networks ]] || failed=1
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
    docker compose version
    if $prebuilt; then
        server_platform=$(docker version --format '{{.Server.Os}}/{{.Server.Arch}}')
        for image in "$FIXTURE_RUST_IMAGE" "$FIXTURE_PYTHON_IMAGE" "$FIXTURE_POSTGRES_IMAGE"; do
            actual=$(docker image inspect -f '{{.Id}} {{.Os}}/{{.Architecture}}' "$image")
            [[ $actual == "$image $server_platform" ]] || { echo "Image ID or platform mismatch: $actual" >&2; exit 2; }
            echo "Verified local image: $actual"
        done
        "${compose[@]}" config --quiet
        if $preflight; then
            echo "Image/platform and Postgres Compose preflight passed. No containers started."
            exit 0
        fi
    fi
    existing=$(docker ps -aq --filter "label=com.docker.compose.project=$project")
    [[ -z $existing ]]
    existing=$(docker volume ls -q --filter "label=com.docker.compose.project=$project")
    [[ -z $existing ]]
    existing=$(docker network ls -q --filter "label=com.docker.compose.project=$project")
    [[ -z $existing ]]
    if [[ $mode == images ]]; then
        for image in "starscout-test-rust:$project" "starscout-test-python:$project"; do
            if docker image inspect "$image" >/dev/null 2>&1; then
                echo "Refusing to reuse image tag $image" >&2
                exit 2
            fi
        done
    fi
    if $prebuilt; then
        printf 'Disposable project=%s directory=%s daemon=%s\n' "$project" "$run" "$DOCKER_HOST"
    fi
    started=true
    if $prebuilt; then
        "${compose[@]}" up -d --wait --no-build --pull never postgres
        db_id=$("${compose[@]}" ps -q postgres)
        actual=$(docker inspect -f '{{.Image}} {{.HostConfig.NanoCpus}} {{.HostConfig.Memory}} {{.HostConfig.PidsLimit}}' "$db_id")
        [[ $actual == "$FIXTURE_POSTGRES_IMAGE 250000000 201326592 64" ]] || {
            echo "Disposable Postgres image or limits did not match" >&2; exit 2;
        }
        [[ $(docker network inspect -f '{{.Internal}}' "${project}_default") == true ]]
    else
        "${compose[@]}" up -d --wait postgres
    fi
    db_id=$(docker inspect -f '{{.Id}}' $("${compose[@]}" ps -q postgres))
    volume=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Name}}{{end}}{{end}}' "$db_id")
    [[ $(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}/{{index .Config.Labels "org.starscout.purpose"}}' "$db_id") == "$project/disposable-api-test" ]]
    [[ $(docker volume inspect -f '{{index .Labels "com.docker.compose.project"}}/{{index .Labels "org.starscout.purpose"}}' "$volume") == "$project/disposable-api-test" ]]
    echo "Disposable Postgres: $db_id; volume: $volume"
    if $prebuilt; then
        # Docker publishes no host ports on internal networks. The host reaches
        # the fixture directly on the project's internal bridge instead.
        db_host=$(docker inspect -f "{{(index .NetworkSettings.Networks \"${project}_default\").IPAddress}}" "$db_id")
        [[ $db_host =~ ^[0-9]+(\.[0-9]+){3}$ ]] || { echo "No internal fixture address: '$db_host'" >&2; exit 2; }
        port=5432
    else
        binding=$("${compose[@]}" port postgres 5432)
        [[ $binding =~ ^127\.0\.0\.1:([0-9]+)$ ]] || { echo "Unexpected fixture binding: '$binding'" >&2; exit 2; }
        port=${BASH_REMATCH[1]}
    fi
fi
export TEST_POSTGRES_DSN="postgresql://postgres:$FIXTURE_PASSWORD@$db_host:$port/$TEST_POSTGRES_DB?connect_timeout=3"
export STARSCOUT_DATABASE_URL="$TEST_POSTGRES_DSN"
"$python" "$root/api/tools/owned_db.py"

run_child() {
    "$python" -c 'import os, sys; os.setsid(); os.execv(sys.argv[1], sys.argv[1:])' "$@" &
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
    comparators) run_child "$python" "$root/api/tools/verify.py" comparators --rust "$root/api/target/debug/starscout-api" ;;
    extension) run_child "$python" "$root/api/tools/extension_check.py" "$root/api/target/debug/starscout-api" ;;
    usage) run_child "$python" "$root/api/tools/usage_check.py" "$root/api/target/debug/starscout-api" ;;
    metrics) run_child "$python" "$root/api/tools/metrics_smoke.py" "$root/api/target/debug/starscout-api" "${extra[@]}" ;;
    screen) run_child "$python" "$root/api/tools/local_screen.py" "${extra[@]}" ;;
    images) run_child "$python" "$root/api/tools/images.py" "$project" "$db_id" "$volume" ;;
esac
