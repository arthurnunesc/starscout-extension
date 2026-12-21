"""Rehearse image replacement against the wrapper's disposable database only."""

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

import httpx

from verify import ROOT, owned_connection, seed


def command(*args, capture=False):
    return subprocess.run(
        args, check=True, text=True, stdout=subprocess.PIPE if capture else None
    ).stdout


def main():
    if len(sys.argv) != 4:
        raise SystemExit("Usage: images.py PROJECT DB_CONTAINER_FULL_ID VOLUME_NAME")
    project, db_id, volume = sys.argv[1:]
    if not re.fullmatch(r"starscouttest[a-z0-9]+", project):
        raise RuntimeError("invalid disposable project name")
    if not re.fullmatch(r"[0-9a-f]{64}", db_id):
        raise RuntimeError("expected full disposable Postgres container ID")
    run = Path.cwd()
    base = [
        "docker",
        "compose",
        "-p",
        project,
        "--project-directory",
        str(run),
        "--env-file",
        str(run / "empty.env"),
        "-f",
        str(ROOT / "infra/docker-compose.test.yml"),
    ]
    prebuilt = "FIXTURE_RUST_IMAGE" in os.environ
    rust_image = os.environ.get("FIXTURE_RUST_IMAGE", f"starscout-test-rust:{project}")
    python_image = os.environ.get(
        "FIXTURE_PYTHON_IMAGE", f"starscout-test-python:{project}"
    )
    if prebuilt:
        base += ["-f", str(ROOT / "infra/docker-compose.rehearsal.yml")]
    candidate = run / "candidate.json"
    rollback = run / "rollback.json"
    db_volume_created = None
    db_networks = None

    def inspect(kind, name):
        return json.loads(command("docker", kind, "inspect", name, capture=True))[0]

    def identity():
        nonlocal db_volume_created, db_networks
        current = command(*base, "ps", "-q", "postgres", capture=True).strip()
        db = inspect("container", current)
        vol = inspect("volume", volume)
        if db["Id"] != db_id:
            raise RuntimeError("Postgres container identity changed")
        for labels in (db["Config"]["Labels"], vol["Labels"]):
            if (
                labels.get("com.docker.compose.project") != project
                or labels.get("org.starscout.purpose") != "disposable-api-test"
            ):
                raise RuntimeError("Postgres ownership labels do not match")
        mounts = [
            m["Name"]
            for m in db["Mounts"]
            if m["Destination"] == "/var/lib/postgresql/data"
        ]
        if mounts != [volume]:
            raise RuntimeError("Postgres volume identity changed")
        networks = {
            name: network["NetworkID"]
            for name, network in db["NetworkSettings"]["Networks"].items()
        }
        if db_networks is None:
            db_networks = networks
            db_volume_created = vol["CreatedAt"]
        elif db_networks != networks or db_volume_created != vol["CreatedAt"]:
            raise RuntimeError("Postgres network or volume creation identity changed")
        with owned_connection():
            pass

    identity()
    # The stub shares the API network namespace and listens only on loopback.
    # This also satisfies the API's HTTP-upstream loopback restriction.
    stub_code = """\
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
class Handler(BaseHTTPRequestHandler):
 def do_GET(self):
  body = json.dumps(dict(full_name='Canonical/cold', id=12345678901, node_id='node', stargazers_count=100)).encode()
  self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
HTTPServer(('127.0.0.1', 8080), Handler).serve_forever()
"""
    env = {
        "STARSCOUT_DATABASE_URL": (
            f"postgresql://postgres:{os.environ['FIXTURE_PASSWORD']}@postgres:5432/"
            f"{os.environ['TEST_POSTGRES_DB']}"
        ),
        "STARSCOUT_GITHUB_BASE_URL": "http://127.0.0.1:8080",
        "STARSCOUT_GITHUB_TOKEN": "",
        "STARSCOUT_REPO_INTEGRITY_RATE_LIMIT_PER_MINUTE": "0",
        "STARSCOUT_HOST": "0.0.0.0",
        "STARSCOUT_PORT": "8000",
    }
    common = {
        "environment": env,
        "ports": ["127.0.0.1::8000"],
        "labels": {"org.starscout.purpose": "disposable-api-test"},
    }
    api_limits = {}
    stub_limits = {}
    if prebuilt:
        log_limits = {
            "driver": "json-file",
            "options": {"max-size": "2m", "max-file": "1"},
        }
        api_limits = {
            "cpus": 0.25,
            "mem_limit": "128m",
            "pids_limit": 64,
            "logging": log_limits,
            "pull_policy": "never",
        }
        stub_limits = {
            "cpus": 0.10,
            "mem_limit": "48m",
            "pids_limit": 32,
            "logging": log_limits,
            "pull_policy": "never",
        }
    # Use the environment built into the image. A plain `uv run` rebuilds the
    # project at startup, which needs package downloads the internal network blocks.
    python_cmd = [
        "uv",
        "run",
        "--no-sync",
        "--no-dev",
        "uvicorn",
        "starscout_api.main:app",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--proxy-headers",
    ]
    python_health = [
        "CMD",
        "uv",
        "run",
        "--no-sync",
        "--no-dev",
        "python",
        "-c",
        "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)",
    ]
    rust_cmd = ["/usr/local/bin/starscout-api"]
    rust_health = ["CMD", "/usr/local/bin/starscout-api", "healthcheck"]
    stub = {
        "image": python_image,
        "network_mode": "service:api",
        "command": ["python", "-c", stub_code],
        "labels": {"org.starscout.purpose": "disposable-api-test"},
        **stub_limits,
    }
    for path, image, cmd, health in (
        (candidate, rust_image, rust_cmd, rust_health),
        (rollback, python_image, python_cmd, python_health),
    ):
        api_env = env
        if image == python_image:
            # The rollback uses only synthetic cache hits. Fail closed if it
            # ever attempts a cache miss rather than contacting live GitHub.
            api_env = env | {
                "HTTPS_PROXY": "http://127.0.0.1:1",
                "HTTP_PROXY": "http://127.0.0.1:1",
                "NO_PROXY": "127.0.0.1,localhost",
            }
        config = {
            "services": {
                "api": common
                | {
                    "image": image,
                    "environment": api_env,
                    **api_limits,
                    "command": cmd,
                    "healthcheck": {
                        "test": health,
                        "interval": "1s",
                        "timeout": "3s",
                        "retries": 30,
                    },
                },
                "stub": stub,
            }
        }
        path.write_text(json.dumps(config))

    def compose(path, *args, capture=False):
        return command(*base, "-f", str(path), *args, capture=capture)

    def validate_config(path, image, cmd, health):
        config = json.loads(compose(path, "config", "--format", "json", capture=True))
        api = config["services"]["api"]
        if (
            api.get("image") != image
            or "build" in api
            or api.get("command") != cmd
            or api["healthcheck"]["test"] != health
        ):
            raise RuntimeError("rendered API configuration does not match pinned image")

    def api_id(path):
        return compose(path, "ps", "-q", "api", capture=True).strip()

    def validate_limits(container, cpu, memory, pids):
        if prebuilt:
            host = container["HostConfig"]
            if (host["NanoCpus"], host["Memory"], host["PidsLimit"]) != (
                cpu,
                memory * 2**20,
                pids,
            ):
                raise RuntimeError("Rehearsal service resource limits did not match")

    def smoke(path, repo="cold"):
        if prebuilt:
            # Internal networks publish no host ports; probe the project bridge.
            networks = inspect("container", api_id(path))["NetworkSettings"]["Networks"]
            if list(networks) != [f"{project}_default"]:
                raise RuntimeError("API is not attached only to the internal network")
            if not inspect("network", f"{project}_default")["Internal"]:
                raise RuntimeError("API network is not internal")
            address = networks[f"{project}_default"]["IPAddress"]
            if not re.fullmatch(r"\d+(\.\d+){3}", address):
                raise RuntimeError("API has no internal address")
            binding = f"{address}:8000"
        else:
            binding = compose(path, "port", "api", "8000", capture=True).strip()
            if not re.fullmatch(r"127\.0\.0\.1:\d+", binding):
                raise RuntimeError("API is not bound to loopback")
        with httpx.Client(
            base_url="http://" + binding, trust_env=False, timeout=5
        ) as client:
            for endpoint in ("/health", f"/repos/Owner/{repo}/star-integrity"):
                response = client.get(endpoint)
                response.raise_for_status()
                if endpoint != "/health" and response.json().get("currentStars") != 100:
                    raise RuntimeError("unexpected synthetic repository response")
            missing = client.get("/repos/Owner/missing/star-integrity")
            if (
                missing.status_code != 200
                or missing.json().get("analyzed") is not False
            ):
                raise RuntimeError("unexpected missing repository response")
            if path == candidate:
                invalid = client.get("/repos/bad%20owner/repo/star-integrity")
                preflight = client.options(
                    "/repos/Owner/cold/star-integrity",
                    headers={
                        "Origin": "https://github.com",
                        "Access-Control-Request-Method": "GET",
                    },
                )
                docs = client.head("/openapi.json")
                if (
                    invalid.status_code != 422
                    or preflight.status_code != 200
                    or preflight.headers.get("Access-Control-Allow-Origin")
                    != "https://github.com"
                    or docs.status_code != 200
                    or docs.content
                ):
                    raise RuntimeError(
                        "candidate validation, preflight or documentation probe failed"
                    )

    def replace(path, image):
        identity()
        expected = inspect("image", image)["Id"]
        compose(path, "up", "-d", "--no-deps", "--no-build", "--pull", "never", "api")
        actual = inspect("container", api_id(path))
        if actual["Image"] != expected:
            raise RuntimeError("running API image ID mismatch")
        validate_limits(actual, 250000000, 128, 64)
        networks = {
            name: network["NetworkID"]
            for name, network in actual["NetworkSettings"]["Networks"].items()
        }
        if networks != db_networks:
            raise RuntimeError("API no longer shares the original database network")
        print(
            f"Running {image}: container={actual['Id']} image={actual['Image']}",
            flush=True,
        )
        wait_healthy(actual["Id"])
        identity()

    def wait_healthy(container_id):
        for _ in range(30):
            state = inspect("container", container_id)["State"]
            if state["Health"]["Status"] == "healthy":
                return
            if state["Status"] == "exited":
                break
            time.sleep(1)
        raise RuntimeError(f"API did not become healthy: {container_id}")

    def interrupted(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    try:
        if not prebuilt:
            command("docker", "build", "-t", rust_image, str(ROOT / "api"))
            command("docker", "build", "-t", python_image, str(ROOT / "backend"))
        validate_config(candidate, rust_image, rust_cmd, rust_health)
        validate_config(rollback, python_image, python_cmd, python_health)
        # The importer does not parse arguments. `--help` would run an import.
        if not prebuilt:
            command(
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--name",
                f"{project}-importer-check",
                "--label",
                f"com.docker.compose.project={project}",
                "--label",
                "org.starscout.purpose=disposable-api-test",
                python_image,
                "uv",
                "run",
                "--no-dev",
                "python",
                "-c",
                "import starscout_api.importer.cli; print('importer available')",
            )
        identity()
        seed()
        replace(rollback, python_image)
        smoke(rollback, repo="fresh")
        replace(candidate, rust_image)
        compose(
            candidate, "up", "-d", "--no-deps", "--no-build", "--pull", "never", "stub"
        )
        stub_id = compose(candidate, "ps", "-q", "stub", capture=True).strip()
        validate_limits(inspect("container", stub_id), 100000000, 48, 32)
        for _ in range(30):
            ready = subprocess.run(
                (
                    "docker",
                    "exec",
                    stub_id,
                    "python",
                    "-c",
                    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/repos/Owner/cold', timeout=1)",
                ),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if ready.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("GitHub stub did not start")
        container = inspect("container", api_id(candidate))
        user = command(
            "docker", "exec", container["Id"], "id", "-u", capture=True
        ).strip()
        if user == "0" or not user.isdigit():
            raise RuntimeError("Rust image must run as non-root")
        command(
            "docker",
            "exec",
            container["Id"],
            "/usr/local/bin/starscout-api",
            "readiness",
        )
        smoke(candidate)
        written = read_cold_cache_row()
        if (
            written is None
            or written[:-1]
            != (
                "Owner/cold",
                "Canonical/cold",
                12345678901,
                "node",
                100,
            )
            or written[-1] is None
        ):
            raise RuntimeError("Rust did not persist the expected cache row")
        # Stop the stub before testing restart; a refetch must not hide a lost row.
        compose(candidate, "rm", "-s", "-f", "stub")
        command("docker", "restart", container["Id"])
        wait_healthy(container["Id"])
        if read_cold_cache_row() != written:
            raise RuntimeError("cache row changed across the Rust restart")
        smoke(candidate)
        replace(rollback, python_image)
        smoke(rollback)
        if read_cold_cache_row() != written:
            raise RuntimeError("cache row changed during rollback")
        identity()
        print("Image cutover and rollback rehearsal passed")
    finally:
        # The wrapper owns the project, DB, and volume. Remove only our API/stub
        # before removing unique image tags; wrapper still tears down the project.
        cleanup_errors = []
        operations = [(*base, "-f", str(candidate), "rm", "-s", "-f", "api", "stub")]
        for image in () if prebuilt else (rust_image, python_image):
            if (
                subprocess.run(
                    ("docker", "image", "inspect", image),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                ).returncode
                == 0
            ):
                operations.append(("docker", "image", "rm", image))
        for args in operations:
            result = subprocess.run(args, check=False)
            if result.returncode:
                cleanup_errors.append(" ".join(args))
        if cleanup_errors:
            print(
                "Image cleanup failed; inspect and remove: "
                + "; ".join(cleanup_errors),
                file=sys.stderr,
            )
            if sys.exc_info()[0] is None:
                raise RuntimeError("image cleanup failed")


def read_cold_cache_row():
    with owned_connection() as conn:
        return conn.execute(
            "SELECT repo, canonical_full_name, github_repo_id, github_node_id, "
            "stargazers_count, fetched_at FROM github_repo_cache WHERE repo = %s",
            ("Owner/cold",),
        ).fetchone()


if __name__ == "__main__":
    main()
