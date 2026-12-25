"""Capture or verify synthetic wire fixtures. Requires an owned disposable DB."""

import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import psycopg

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "api/tests/fixtures/wire.json"
SCRAPE_TOKEN = "synthetic-scrape-token-0123456789abcdef"
LE = (
    "0.01",
    "0.025",
    "0.05",
    "0.1",
    "0.25",
    "0.5",
    "1.0",
    "2.5",
    "5.0",
    "10.0",
    "+Inf",
)
sys.path.insert(0, str(ROOT / "backend/src"))
from starscout_api.persistence.postgres.schema import SCHEMA_SQL  # noqa: E402
from owned_db import assert_owner  # noqa: E402

# Each scenario gets a clean seed. Cases are independent except limiter steps.
CASES = [
    ("health", "GET", "/health", {}),
    ("fresh", "GET", "/repos/Owner/fresh/star-integrity", {}),
    ("missing", "GET", "/repos/Owner/missing/star-integrity", {}),
    ("case_sensitive", "GET", "/repos/owner/fresh/star-integrity", {}),
    ("cold", "GET", "/repos/Owner/cold/star-integrity", {}),
    ("stale", "GET", "/repos/Owner/stale/star-integrity", {}),
    *[
        (f"github_{code}", "GET", f"/repos/Owner/status{code}/star-integrity", {})
        for code in (404, 403, 429, 500)
    ],
    ("invalid_github_payload", "GET", "/repos/Owner/invalidpayload/star-integrity", {}),
    ("mismatch", "GET", "/repos/Owner/mismatch/star-integrity", {}),
    ("zero", "GET", "/repos/Owner/zero/star-integrity", {}),
    *[
        (f"round_{n}_{d}", "GET", f"/repos/Owner/round{n}x{d}/star-integrity", {})
        for n, d in ((1, 32), (1, 160), (1000000000, 3))
    ],
    ("owner_invalid", "GET", "/repos/bad%20owner/repo/star-integrity", {}),
    ("owner_long", "GET", "/repos/" + "a" * 40 + "/repo/star-integrity", {}),
    ("repo_invalid", "GET", "/repos/Owner/bad%20repo/star-integrity", {}),
    ("repo_long", "GET", "/repos/Owner/" + "a" * 101 + "/star-integrity", {}),
    (
        "preflight_allowed",
        "OPTIONS",
        "/repos/Owner/fresh/star-integrity",
        {
            "Origin": "https://github.com",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "content-type",
        },
    ),
    (
        "preflight_denied",
        "OPTIONS",
        "/repos/Owner/fresh/star-integrity",
        {"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
    ),
    ("cors_get", "GET", "/health", {"Origin": "https://github.com"}),
    ("not_found", "GET", "/missing", {}),
    ("method", "POST", "/health", {}),
    ("head", "HEAD", "/health", {}),
    ("slash", "GET", "/health/", {}),
    ("encoded", "GET", "/repos/%4Fwner/fresh/star-integrity", {}),
    ("encoded_slash", "GET", "/repos/Owner%2Ffresh/star-integrity", {}),
    ("openapi", "GET", "/openapi.json", {}),
    ("docs", "GET", "/docs", {}),
    ("redoc", "GET", "/redoc", {}),
]


def owned_connection():
    dsn = os.environ.get("STARSCOUT_DATABASE_URL")
    if not dsn or dsn != os.environ.get("TEST_POSTGRES_DSN"):
        raise RuntimeError("Expected wrapper-generated fixture DSN")
    conn = psycopg.connect(dsn)
    try:
        assert_owner(conn)
        return conn
    except BaseException:
        conn.close()
        raise


def seed():
    with owned_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(SCHEMA_SQL)
            cur.execute("DELETE FROM github_repo_cache")
            cur.execute("DELETE FROM repo_aggregates")
            repos = [
                "fresh",
                "cold",
                "stale",
                "status404",
                "status403",
                "status429",
                "status500",
                "invalidpayload",
                "mismatch",
                "zero",
                "round1x32",
                "round1x160",
                "round1000000000x3",
            ]
            for repo in repos:
                count = 25
                if repo == "zero":
                    count = 0
                if repo.startswith("round"):
                    count = int(repo[5:].split("x")[0])
                cur.execute(
                    "INSERT INTO repo_aggregates VALUES (%s,%s,%s,%s,%s,%s)",
                    ("Owner/" + repo, count, 20, 10, 5, "2025-01-01"),
                )
            for repo, stars, age in [
                ("fresh", 100, "0 seconds"),
                ("stale", 10, "2 hours"),
                ("mismatch", 10, "0 seconds"),
                ("zero", 0, "0 seconds"),
                ("round1x32", 32, "0 seconds"),
                ("round1x160", 160, "0 seconds"),
                ("round1000000000x3", 3, "0 seconds"),
            ]:
                cur.execute(
                    "INSERT INTO github_repo_cache VALUES (%s,%s,%s,%s,%s,now() - %s::interval)",
                    (
                        "Owner/" + repo,
                        "Canonical/" + repo,
                        12345678901,
                        "node",
                        stars,
                        age,
                    ),
                )


class Stub(BaseHTTPRequestHandler):
    calls = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.calls.append(self.path)
        repo = self.path.rsplit("/", 1)[-1]
        status = int(repo[6:]) if repo.startswith("status") else 200
        body = json.dumps(
            {
                "full_name": "Canonical/" + repo,
                "id": 12345678901,
                "node_id": "node",
                "stargazers_count": 100,
            }
        ).encode()
        if repo == "invalidpayload":
            body = b"{"
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class SlowStub(Stub):
    def do_GET(self):
        self.server.started.set()
        self.server.release.wait(5)
        try:
            super().do_GET()
        except (BrokenPipeError, ConnectionResetError):
            pass


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def server(command, env, port, ready="/health"):
    with tempfile.TemporaryFile() as log:
        process = subprocess.Popen(command, env=env, stdout=log, stderr=log)
        try:
            for _ in range(100):
                if process.poll() is not None:
                    raise RuntimeError(
                        f"server exited with status {process.returncode}"
                    )
                try:
                    response = httpx.get(
                        f"http://127.0.0.1:{port}{ready}", timeout=0.2, trust_env=False
                    )
                    if response.status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.05)
            else:
                raise RuntimeError("server did not start")
            yield process
        except Exception as exc:
            log.seek(0)
            exc.add_note(
                "Disposable service log:\n" + log.read().decode(errors="replace")
            )
            raise
        finally:
            process.terminate()
            try:
                process.wait(timeout=21)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def wire(response, port):
    headers = {}
    for name in (
        "cache-control",
        "content-type",
        "access-control-allow-origin",
        "access-control-allow-methods",
        "access-control-allow-headers",
        "access-control-allow-credentials",
        "access-control-max-age",
        "vary",
        "allow",
        "location",
        "retry-after",
    ):
        if name in response.headers:
            value = response.headers[name].replace(
                f"127.0.0.1:{port}", "127.0.0.1:<PORT>"
            )
            if name == "retry-after":
                if not value.isdigit() or int(value) < 1:
                    raise AssertionError("invalid Retry-After")
                value = "<positive-integer>"
            headers[name] = value
    body = response.text
    if "application/json" in response.headers.get("content-type", "") and body:
        body = response.json()
    # Docs contain a CDN script and dynamic whitespace, but their existence is the contract.
    elif (
        response.request.url.path in ("/docs", "/redoc") and response.status_code == 200
    ):
        body = "<html>"
    return {"status": response.status_code, "headers": headers, "body": body}


def check_docs_methods(client, enabled):
    for path in (
        "/openapi.json",
        "/docs",
        "/redoc",
        "/docs/oauth2-redirect",
        "/health",
    ):
        visible = path in ("/openapi.json", "/health") or enabled
        head_supported = visible and path != "/health"
        original = client.get(path)
        assert original.status_code == (200 if visible else 404), (path, enabled)
        head = client.head(path)
        assert not head.content, path
        assert head.status_code == (
            200 if head_supported else 405 if visible else 404
        ), (path, enabled)
        if head_supported:
            for name in ("content-type", "content-length"):
                assert head.headers[name] == original.headers[name], (
                    path,
                    name,
                    enabled,
                )
        for response in (head, client.options(path), client.post(path)):
            if response is not head:
                assert response.status_code == (405 if visible else 404), (
                    path,
                    enabled,
                )
            if response.status_code == 405:
                # Starlette's Allow token order can vary with its process hash seed.
                allowed = {
                    method.strip() for method in response.headers["Allow"].split(",")
                }
                assert allowed == ({"GET", "HEAD"} if head_supported else {"GET"}), (
                    path,
                    enabled,
                )
                if response is not head:
                    assert response.json() == {"detail": "Method Not Allowed"}, path
            else:
                assert "Allow" not in response.headers, path


def run(binary=None, reference="reference.py", tls=None, extra_env=()):
    seed()
    stub = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    if tls:
        stub.socket = tls[0].wrap_socket(stub.socket, server_side=True)
    stub.calls = []
    thread = threading.Thread(target=stub.serve_forever, daemon=True)
    thread.start()
    port = free_port()
    env = os.environ.copy()
    env.update(
        STARSCOUT_REPO_INTEGRITY_RATE_LIMIT_PER_MINUTE="0",
        STARSCOUT_GITHUB_TOKEN="",
        STARSCOUT_ENABLE_DOCS="true",
        STARSCOUT_GITHUB_BASE_URL=f"http://127.0.0.1:{stub.server_port}",
        STARSCOUT_HOST="127.0.0.1",
        STARSCOUT_PORT=str(port),
    )
    env.update(extra_env)
    if tls:
        env["STARSCOUT_GITHUB_BASE_URL"] = f"https://127.0.0.1:{stub.server_port}"
        env["STARSCOUT_TEST_GITHUB_CA_FILE"] = str(tls[1])
    command = (
        [str(binary)]
        if binary
        else [
            sys.executable,
            str(ROOT / "api/tools" / reference),
            "--port",
            str(port),
            "--github",
            env["STARSCOUT_GITHUB_BASE_URL"],
        ]
    )
    if tls and not binary:
        command += ["--ca-file", str(tls[1])]
    result = {}
    try:
        with (
            server(command, env, port),
            httpx.Client(
                base_url=f"http://127.0.0.1:{port}",
                follow_redirects=False,
                trust_env=False,
                timeout=15,
            ) as client,
        ):
            check_docs_methods(client, enabled=True)
            for name, method, path, headers in CASES:
                before = len(stub.calls)
                response = client.request(method, path, headers=headers)
                result[name] = wire(response, port)
                result[name]["github_calls"] = stub.calls[before:]
        # Verify persistent cache under the aggregate key after cold and stale lookups.
        with owned_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT repo, canonical_full_name, github_repo_id, github_node_id, stargazers_count FROM github_repo_cache WHERE repo IN ('Owner/cold','Owner/stale') ORDER BY repo"
            )
            result["cache_writes"] = [list(row) for row in cur.fetchall()]
            cur.execute(
                "SELECT repo FROM github_repo_cache WHERE repo IN ('Owner/missing', 'owner/fresh', 'Owner/invalidpayload')"
            )
            result["unexpected_cache_writes"] = [list(row) for row in cur.fetchall()]
        env["STARSCOUT_REPO_INTEGRITY_RATE_LIMIT_PER_MINUTE"] = "1"
        with (
            server(command, env, port),
            httpx.Client(
                base_url=f"http://127.0.0.1:{port}", trust_env=False
            ) as client,
        ):
            result["limiter_unmatched"] = wire(
                client.get("/unmatched/star-integrity"), port
            )
            result["limiter_rejected"] = wire(
                client.get(
                    "/repos/Owner/fresh/star-integrity",
                    headers={"Origin": "https://github.com"},
                ),
                port,
            )
        env["STARSCOUT_ENABLE_DOCS"] = "false"
        env["STARSCOUT_REPO_INTEGRITY_RATE_LIMIT_PER_MINUTE"] = "0"
        with (
            server(command, env, port),
            httpx.Client(
                base_url=f"http://127.0.0.1:{port}", trust_env=False
            ) as client,
        ):
            check_docs_methods(client, enabled=False)
            for path in ("docs", "redoc", "openapi.json"):
                result["disabled_" + path] = wire(client.get("/" + path), port)
    finally:
        stub.shutdown()
        thread.join()
        stub.server_close()
    return result


def unavailable(response):
    assert response.status_code == 503, response.text
    assert response.json() == {"detail": "Service unavailable."}
    assert response.headers["Retry-After"] == "1"
    assert response.headers["Cache-Control"] == "no-store"


def rust_faults(binary):
    seed()
    stub = ThreadingHTTPServer(("127.0.0.1", 0), SlowStub)
    stub.calls = []
    stub.started = threading.Event()
    stub.release = threading.Event()
    thread = threading.Thread(target=stub.serve_forever)
    thread.start()
    port = free_port()
    env = os.environ | {
        "STARSCOUT_GITHUB_TOKEN": "",
        "STARSCOUT_HOST": "127.0.0.1",
        "STARSCOUT_PORT": str(port),
        "STARSCOUT_GITHUB_BASE_URL": f"http://127.0.0.1:{stub.server_port}",
        "STARSCOUT_REPO_INTEGRITY_RATE_LIMIT_PER_MINUTE": "-1",
        "STARSCOUT_INTEGRITY_INFLIGHT": "2",
        "STARSCOUT_GITHUB_INFLIGHT": "1",
        "STARSCOUT_GITHUB_TIMEOUT_MS": "3000",
        "STARSCOUT_GITHUB_WAIT_MS": "100",
        "STARSCOUT_DB_POOL_MIN": "1",
        "STARSCOUT_DB_POOL_MAX": "1",
        "STARSCOUT_DB_ACQUIRE_MS": "1000",
        "STARSCOUT_DB_STATEMENT_MS": "2000",
    }
    base = f"http://127.0.0.1:{port}"
    cold = base + "/repos/Owner/cold/star-integrity"
    fresh = base + "/repos/Owner/fresh/star-integrity"
    stale = base + "/repos/Owner/stale/star-integrity"

    def get(url):
        return httpx.get(url, trust_env=False, timeout=5)

    try:
        with (
            server([str(binary)], env, port),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            assert get(base + "/ready").status_code == 200
            first = pool.submit(get, cold)
            assert stub.started.wait(1)
            # A distinct cache miss cannot acquire the only upstream slot.
            unavailable(get(stale))
            second = pool.submit(get, cold)
            # Let the already launched waiter register before taking a slot with
            # the next probe. That probe must not race the waiter for admission.
            time.sleep(0.15)
            unavailable(get(fresh))
            assert get(base + "/health").status_code == 200
            stub.release.set()
            assert first.result().json() == second.result().json()
            assert stub.calls == ["/repos/Owner/cold"]
            with owned_connection() as c:
                assert c.execute(
                    "SELECT stargazers_count FROM github_repo_cache "
                    "WHERE repo = 'Owner/cold'"
                ).fetchone() == (100,)

            # Force a statement timeout and pool exhaustion, without touching the
            # fixture Postgres process or letting the schema change persist.
            with owned_connection() as c:
                c.execute("LOCK TABLE repo_aggregates IN ACCESS EXCLUSIVE MODE")
                blocked = pool.submit(get, fresh)
                for _ in range(100):
                    with owned_connection() as observer:
                        (waiting,) = observer.execute(
                            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                            "AND wait_event_type = 'Lock' AND query LIKE 'SELECT suspected_non_legit_stars%'"
                        ).fetchone()
                    if waiting:
                        break
                    time.sleep(0.005)
                else:
                    raise RuntimeError("aggregate query did not wait on fixture lock")
                unavailable(get(fresh))
                assert (
                    get(base + "/repos/bad%20owner/fresh/star-integrity").status_code
                    == 422
                )
                assert get(base + "/health").status_code == 200
                unavailable(blocked.result())
            assert get(fresh).status_code == 200

            # Fail the cache write after a successful upstream response.
            with owned_connection() as c:
                c.execute(
                    "ALTER TABLE github_repo_cache ADD CHECK (stargazers_count <> 100) NOT VALID"
                )
            response = httpx.get(
                stale, headers={"Origin": "https://github.com"}, trust_env=False
            )
            unavailable(response)
            assert (
                response.headers["Access-Control-Allow-Origin"] == "https://github.com"
            )
            with owned_connection() as c:
                c.execute(
                    "ALTER TABLE github_repo_cache DROP CONSTRAINT github_repo_cache_stargazers_count_check"
                )
                c.execute("ALTER TABLE repo_aggregates RENAME TO fixture_offline")
            unavailable(get(base + "/ready"))
            unavailable(get(fresh))
            assert (
                get(base + "/repos/bad%20owner/fresh/star-integrity").status_code == 422
            )
            with owned_connection() as c:
                c.execute("ALTER TABLE fixture_offline RENAME TO repo_aggregates")
            assert get(base + "/ready").status_code == 200
            assert get(fresh).status_code == 200

        seed()
        env["STARSCOUT_GITHUB_TIMEOUT_MS"] = "200"
        stub.started.clear()
        stub.release.clear()
        with (
            server([str(binary)], env, port) as running,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            one = pool.submit(get, cold)
            assert stub.started.wait(1)
            two = pool.submit(get, cold)
            assert get(base + "/health").status_code == 200
            one = one.result()
            two = two.result()
            assert one.json() == two.json()
            assert one.json()["githubRepoId"] is None
            assert one.json()["currentStars"] == 25

            stub.started.clear()
            request = pool.submit(get, stale)
            assert stub.started.wait(1)
            running.terminate()
            assert request.result().status_code == 200
            assert running.wait(timeout=3) == 0

        # A closed fixture port is a transport failure, not an API 503.
        env["STARSCOUT_GITHUB_BASE_URL"] = f"http://127.0.0.1:{free_port()}"
        with server([str(binary)], env, port):
            response = get(stale)
            assert response.status_code == 200
            assert "lookup failed" in response.json()["warnings"][0]

        # Drop only the synthetic API's database transport; the fixture cluster
        # and its identity connection are unaffected.
        from db_transport import through_fixture_tunnel

        with (
            owned_connection() as conn,
            through_fixture_tunnel(conn, env["STARSCOUT_DATABASE_URL"]) as (
                tunnel,
                relay_dsn,
            ),
        ):
            relay_env = env | {
                "STARSCOUT_DATABASE_URL": relay_dsn,
                "STARSCOUT_DB_POOL_MIN": "0",
            }
            with server([str(binary)], relay_env, port):
                assert get(fresh).status_code == 200
                tunnel.online.clear()
                assert tunnel.drained.wait(2)
                attempts = tunnel.attempts
                assert (
                    get(base + "/repos/bad%20owner/fresh/star-integrity").status_code
                    == 422
                )
                assert tunnel.attempts == attempts, (
                    "invalid route attempted database I/O"
                )
                unavailable(get(fresh))
                unavailable(get(base + "/ready"))
                assert get(base + "/health").status_code == 200
                tunnel.online.set()
                assert get(base + "/ready").status_code == 200
                assert get(fresh).status_code == 200
    finally:
        stub.release.set()
        stub.shutdown()
        thread.join()
        stub.server_close()


def usage_series(requests=(), results=()):
    """All fixed series. None marks a bucket count that depends on timing."""
    prefix = "starscout_star_integrity_"
    series = {
        f'{prefix}requests_total{{status_group="{group}"}}': 0
        for group in ("2xx", "3xx", "4xx", "429", "5xx")
    }
    series |= {
        f'{prefix}results_total{{outcome="{outcome}"}}': 0
        for outcome in ("analyzed", "not_analyzed")
    }
    for group, count in dict(requests).items():
        series[f'{prefix}requests_total{{status_group="{group}"}}'] = count
    for outcome, count in dict(results).items():
        series[f'{prefix}results_total{{outcome="{outcome}"}}'] = count
    # The slowest fixture lookup is far below the last finite bound.
    total = sum(dict(results).values())
    for le in LE:
        name = f'{prefix}response_start_seconds_bucket_total{{le="{le}"}}'
        series[name] = total if le in ("10.0", "+Inf") else None
    return series


def assert_usage(text, expected):
    lines = [line for line in text.splitlines() if not line.startswith("#")]
    # Exactly two fields: no timestamps or exemplars.
    actual = {name: int(value) for name, value in (line.split(" ") for line in lines)}
    assert len(actual) == len(lines) and actual.keys() == expected.keys(), text
    for name, value in expected.items():
        assert value is None or actual[name] == value, (name, value, text)
    buckets = [value for name, value in actual.items() if "_bucket_total" in name]
    assert buckets == sorted(buckets), text


def rust_metrics(binary):
    seed()
    port = free_port()
    env = os.environ | {
        "STARSCOUT_GITHUB_TOKEN": "",
        "STARSCOUT_HOST": "127.0.0.1",
        "STARSCOUT_PORT": str(port),
        # Fail closed: these lookups use only synthetic cache rows.
        "STARSCOUT_GITHUB_BASE_URL": f"http://127.0.0.1:{free_port()}",
        "STARSCOUT_REPO_INTEGRITY_RATE_LIMIT_PER_MINUTE": "4",
        "STARSCOUT_METRICS_SCRAPE_TOKEN": SCRAPE_TOKEN,
    }
    auth = {"Authorization": f"Bearer {SCRAPE_TOKEN}"}
    fresh = "/repos/Owner/fresh/star-integrity"
    with (
        server([str(binary)], env, port),
        httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client,
    ):

        def scrape():
            response = client.get("/internal/metrics", headers=auth)
            assert response.status_code == 200
            assert response.headers["Cache-Control"] == "no-store"
            assert response.headers["Content-Type"].startswith("text/plain; version=")
            return response.text

        assert_usage(scrape(), usage_series())
        response = client.get(
            fresh + "?q=query-canary", headers={"User-Agent": "agent-canary"}
        )
        assert response.json()["analyzed"] is True
        response = client.get("/repos/owner-canary/repo-canary/star-integrity")
        assert response.json()["analyzed"] is False
        assert client.get("/repos/bad%20owner/repo/star-integrity").status_code == 422
        with owned_connection() as c:
            c.execute("ALTER TABLE repo_aggregates RENAME TO fixture_offline")
        unavailable(client.get(fresh))
        with owned_connection() as c:
            c.execute("ALTER TABLE fixture_offline RENAME TO repo_aggregates")
        assert client.get(fresh).status_code == 429
        assert "/internal" not in client.get("/openapi.json").text
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            for method in ("GET", "OPTIONS"):
                response = client.request(method, "/internal/metrics", headers=headers)
                assert response.status_code == 404 and "Allow" not in response.headers
        text = scrape()
        assert_usage(
            text,
            usage_series(
                {"2xx": 2, "4xx": 1, "429": 1, "5xx": 1},
                {"analyzed": 1, "not_analyzed": 1},
            ),
        )
        for canary in ("canary", "Owner", "127.0.0.1", SCRAPE_TOKEN):
            assert canary not in text


def assert_matches(actual, expected, candidate):
    if actual == expected:
        return
    changes = {
        k: {"expected": expected.get(k), "actual": actual.get(k)}
        for k in actual.keys() | expected.keys()
        if actual.get(k) != expected.get(k)
    }
    raise AssertionError(
        f"{candidate} differs from fixed fixtures:\n" + json.dumps(changes, indent=2)
    )


def rust_expected(expected):
    expected = json.loads(json.dumps(expected))
    expected["limiter_rejected"]["headers"].update(
        {
            "access-control-allow-origin": "https://github.com",
            "vary": "Origin",
        }
    )
    fallback = json.loads(json.dumps(expected["github_500"]))
    fallback["body"]["repo"] = "Owner/invalidpayload"
    fallback["github_calls"] = ["/repos/Owner/invalidpayload"]
    expected["invalid_github_payload"] = fallback
    return expected


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["reference", "all", "comparators"])
    parser.add_argument("--capture", action="store_true")
    parser.add_argument("--rust", type=Path)
    args = parser.parse_args()
    if args.capture and args.mode != "reference":
        parser.error("--capture requires reference mode")
    if args.mode != "reference" and not args.rust:
        parser.error("mode requires --rust")
    if args.rust and not args.rust.is_absolute():
        args.rust = args.rust.resolve()
    tls = None
    if args.mode == "comparators":
        from fixture_tls import tls_fixture

        tls = tls_fixture()
    actual = run(tls=tls)
    if args.capture:
        if FIXTURE.exists():
            raise RuntimeError(
                "fixture already exists; remove deliberately before recapture"
            )
        FIXTURE.write_text(json.dumps(actual, indent=2, sort_keys=True) + "\n")
        print("captured", FIXTURE)
        return
    expected = json.loads(FIXTURE.read_text())
    assert_matches(actual, expected, "Python reference")
    if args.mode != "reference":
        assert_matches(run(args.rust, tls=tls), rust_expected(expected), "Rust")
    if args.mode == "all":
        enabled = {"STARSCOUT_METRICS_SCRAPE_TOKEN": SCRAPE_TOKEN}
        assert_matches(
            run(args.rust, extra_env=enabled),
            rust_expected(expected),
            "Rust with metrics",
        )
        rust_metrics(args.rust)
        rust_faults(args.rust)
    if args.mode == "comparators":
        assert_matches(run(reference="pooled.py", tls=tls), expected, "Pooled Python")
    print("fixture verification passed:", args.mode)


if __name__ == "__main__":
    main()
