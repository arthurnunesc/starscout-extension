"""Replay a small, synthetic extension workload against Python and Rust."""

import json
import os
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path

import httpx

from fixture_tls import tls_fixture
from verify import FIXTURE, ROOT, Stub, free_port, owned_connection, seed, server


class DelayedGitHub(Stub):
    def do_GET(self):
        if self.path == "/repos/Owner/cold":
            # Keep the first cache refresh in flight while other tabs arrive.
            time.sleep(0.5)
        super().do_GET()


def replay(label, binary, github_url, ca, stub):
    seed()
    stub.calls.clear()
    port = free_port()
    origin = f"http://127.0.0.1:{port}"
    env = os.environ | {
        "STARSCOUT_HOST": "127.0.0.1",
        "STARSCOUT_PORT": str(port),
        "STARSCOUT_GITHUB_BASE_URL": github_url,
        "STARSCOUT_TEST_GITHUB_CA_FILE": str(ca),
        "STARSCOUT_GITHUB_TOKEN": "",
        "STARSCOUT_REPO_INTEGRITY_RATE_LIMIT_PER_MINUTE": "60",
    }
    command = (
        [str(binary)]
        if binary
        else [
            sys.executable,
            str(ROOT / "api/tools/reference.py"),
            "--port",
            str(port),
            "--github",
            github_url,
            "--ca-file",
            str(ca),
        ]
    )
    fixtures = json.loads(FIXTURE.read_text())
    counts = Counter()
    headers = {"Accept": "application/json", "Origin": "https://github.com"}

    def request(client, repo, fixture):
        response = client.get(f"/repos/{repo}/star-integrity", headers=headers)
        expected = fixtures[fixture]
        assert response.status_code == expected["status"], (
            label,
            repo,
            response.status_code,
        )
        assert response.json() == expected["body"], (label, repo, response.text)
        assert response.headers["Access-Control-Allow-Origin"] == "https://github.com"
        assert response.headers["Vary"] == "Origin"
        if "cache-control" in expected["headers"]:
            assert (
                response.headers["Cache-Control"]
                == expected["headers"]["cache-control"]
            )
        return response.status_code

    with (
        server(command, env, port),
        httpx.Client(base_url=origin, trust_env=False, timeout=5) as client,
    ):
        # A session revisits a popular repo, browses unlisted repos and opens
        # analyzed repos whose cache is stale or upstream data is unavailable.
        visits = [
            ("Owner/fresh", "fresh"),
            ("Owner/missing", "missing"),
            ("Owner/fresh", "fresh"),
            ("owner/fresh", "case_sensitive"),
            ("Owner/stale", "stale"),
            ("Owner/stale", "stale"),
            ("Owner/status404", "github_404"),
            ("Owner/status429", "github_429"),
            ("Owner/status500", "github_500"),
            ("Owner/mismatch", "mismatch"),
            ("Owner/zero", "zero"),
            ("bad%20owner/repo", "owner_invalid"),
        ]
        for repo, fixture in visits:
            counts[request(client, repo, fixture)] += 1

        # Several tabs concurrently open the same previously uncached repo.
        barrier = threading.Barrier(6, timeout=5)

        def tab():
            with httpx.Client(base_url=origin, trust_env=False, timeout=5) as separate:
                barrier.wait()
                return request(separate, "Owner/cold", "cold")

        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(tab) for _ in range(6)]
            counts.update(f.result() for f in futures)

        # Confirm the written row can serve future visits without GitHub.
        cold_path = "/repos/Owner/cold"
        cold_calls = stub.calls.count(cold_path)
        counts[request(client, "Owner/cold", "cold")] += 1
        upstream = Counter(stub.calls)
        assert upstream == {
            "/repos/Owner/stale": 1,
            "/repos/Owner/status404": 1,
            "/repos/Owner/status429": 1,
            "/repos/Owner/status500": 1,
            cold_path: cold_calls,
        }, (label, upstream)
        assert 1 <= cold_calls <= 6, (label, cold_calls)
        if binary:
            assert cold_calls == 1, (label, cold_calls)

        # Same-client traffic above the default quota must not throttle health.
        for _ in range(60 - sum(counts.values())):
            counts[request(client, "Owner/fresh", "fresh")] += 1
        limited = client.get("/repos/Owner/fresh/star-integrity", headers=headers)
        assert limited.status_code == 429
        assert limited.json() == {"detail": "Rate limit exceeded."}
        assert int(limited.headers["Retry-After"]) > 0
        assert (
            limited.headers.get("Access-Control-Allow-Origin") == "https://github.com"
        ) == bool(binary)
        counts[429] += 1
        health = client.get("/health")
        assert health.status_code == 200 and health.json() == fixtures["health"]["body"]

    with owned_connection() as conn:
        writes = conn.execute(
            """SELECT repo, stargazers_count FROM github_repo_cache WHERE repo IN
               ('Owner/cold', 'Owner/stale', 'Owner/missing', 'Owner/status404',
                'Owner/status429', 'Owner/status500') ORDER BY repo"""
        ).fetchall()
    assert writes == [("Owner/cold", 100), ("Owner/stale", 100)], (label, writes)
    return {
        "candidate": label,
        "integrity_status_counts": dict(sorted(counts.items())),
        "health": 200,
        "same_key_burst_requests": 6,
        "same_key_upstream_calls": cold_calls,
        "total_upstream_calls": len(stub.calls),
        "cache_rows_written_or_refreshed": len(writes),
        "rate_limit_cors": limited.headers.get("Access-Control-Allow-Origin"),
    }


def main():
    binary = Path(sys.argv[1]).resolve(strict=True)
    tls, ca, _ = tls_fixture()
    with ThreadingHTTPServer(("127.0.0.1", 0), DelayedGitHub) as stub:
        stub.socket = tls.wrap_socket(stub.socket, server_side=True)
        stub.calls = []
        thread = threading.Thread(target=stub.serve_forever)
        thread.start()
        try:
            url = f"https://127.0.0.1:{stub.server_port}"
            results = [
                replay("checkout Python", None, url, ca, stub),
                replay("Rust", binary, url, ca, stub),
            ]
        finally:
            stub.shutdown()
            thread.join()
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
