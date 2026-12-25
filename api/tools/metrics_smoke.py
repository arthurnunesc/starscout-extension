"""Smoke-test usage metrics with real Caddy and Prometheus processes.

Run through `integration.sh metrics`, which owns the synthetic database, the
process group and the temporary directory. The proxy rule, scrape configuration
and dashboard queries are read from docs/deployment.md, so this tests the
documented text. Nothing here contacts production or GitHub.
"""

import argparse
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time

import httpx

from verify import (
    ROOT,
    SCRAPE_TOKEN,
    free_port,
    owned_connection,
    seed,
    server,
    usage_series,
)

DOC = (ROOT / "docs/deployment.md").read_text()
QUERY_TESTS = ROOT / "api/tests/usage_queries.test.yml"
AUTH = {"Authorization": f"Bearer {SCRAPE_TOKEN}"}
FRESH = "/repos/Owner/fresh/star-integrity"
# Forms that a proxy or the API could normalize to the scrape route.
DENIED = [
    "/internal/metrics",
    "/internal/metrics?x=1",
    "/internal/metrics/",
    "/internal/metrics//",
    "/internal/metrics%2F",
    "/internal/metrics/.",
    "/internal//metrics",
    "/internal/x/../metrics",
    "/internal%2Fmetrics",
    "/internal%2fmetrics",
    "/internal/%6Detrics",
    "/%69nternal/metrics",
    "/INTERNAL/metrics",
    "//internal/metrics",
    "/./internal/metrics",
    "/repos/../internal/metrics",
    "/repos/%2e%2e/internal/metrics",
    "/repos%2F..%2Finternal%2Fmetrics",
]


def documented(language):
    return re.findall(rf"^```{language}\n(.*?)^```", DOC, re.M | re.S)


def replaced(text, changes):
    for old, new in changes.items():
        assert text.count(old) == 1, f"expected one {old!r} in the documented text"
        text = text.replace(old, new)
    return text


class Relay(BaseHTTPRequestHandler):
    """Record what the proxy forwards, then pass it to the API unchanged."""

    def log_message(self, *args):
        pass

    def forward(self):
        path = self.requestline.split(" ")[1]
        self.server.seen.append(path)
        status, body = request(self.server.api, path, self.command, self.headers)
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = do_HEAD = do_POST = do_OPTIONS = forward


def request(port, path, method="GET", headers=AUTH):
    # http.client sends the path as given. httpx would normalize it.
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, headers=dict(headers))
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def check_proxy(guarded, unguarded, relay):
    assert request(guarded, "/health")[0] == 200
    relay.seen.clear()
    attempts = [("GET", path) for path in DENIED]
    attempts += [(m, "/internal/metrics") for m in ("HEAD", "POST", "OPTIONS")]
    for method, path in attempts:
        status, body = request(guarded, path, method)
        assert status == 404 and b"starscout" not in body, (method, path, status)
    assert not relay.seen, f"forwarded: {relay.seen}"
    # A double-encoded path is forwarded, but the API decodes only once.
    status, body = request(guarded, "/internal%252Fmetrics")
    assert status == 404 and b"starscout" not in body
    # Control: without the rule, the relay sees the request and the API answers.
    relay.seen.clear()
    status, body = request(unguarded, "/internal/metrics")
    assert status == 200 and b"starscout_star_integrity_requests_total" in body
    assert relay.seen == ["/internal/metrics"]


def main():
    # The wrapper stops this process group with SIGTERM. Unwind, so that every
    # server has exited before the wrapper removes the temporary directory.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    parser = argparse.ArgumentParser()
    parser.add_argument("binary")
    for tool in ("caddy", "prometheus", "promtool"):
        parser.add_argument(f"--{tool}", required=True, type=Path)
    args = parser.parse_args()
    tools = [args.caddy, args.prometheus, args.promtool]
    if not all(tool.is_absolute() and os.access(tool, os.X_OK) for tool in tools):
        parser.error("pass absolute paths to executable files")
    run = Path.cwd()
    clean = {"HOME": str(run), "PATH": os.environ["PATH"]}

    queries = [" ".join(query.split()) for query in documented("promql")]
    assert len(queries) == 5
    daily, (quantile, overflow) = queries[:3], queries[3:]
    tested = " ".join(QUERY_TESTS.read_text().split())
    assert quantile in tested and overflow in tested, "query tests differ from the docs"
    subprocess.run([args.promtool, "test", "rules", QUERY_TESTS], check=True, env=clean)

    seed()
    api, guarded, unguarded, prometheus = (free_port() for _ in range(4))
    relay = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
    relay.api = api
    relay.seen = []

    (site,) = documented("caddyfile")
    upstream = f"127.0.0.1:{relay.server_port}"
    site = replaced(
        site,
        {
            "YOUR_API_HOST": f"http://127.0.0.1:{guarded}",
            "127.0.0.1:8000": upstream,
        },
    )
    caddyfile = run / "Caddyfile"
    caddyfile.write_text(
        "{\n\tadmin off\n\tauto_https off\n\tpersist_config off\n}\n"
        f"{site}\nhttp://127.0.0.1:{unguarded} {{\n\treverse_proxy {upstream}\n}}\n"
    )
    token = run / "scrape-token"
    token.touch(mode=0o600)
    token.write_text(SCRAPE_TOKEN)
    (config,) = documented("yaml")
    prometheus_yml = run / "prometheus.yml"
    prometheus_yml.write_text(
        replaced(
            config,
            {
                "scrape_interval: 30s": "scrape_interval: 1s",
                "/etc/prometheus/starscout-scrape-token": str(token),
                "127.0.0.1:8000": f"127.0.0.1:{api}",
            },
        )
    )
    subprocess.run(
        [args.promtool, "check", "config", prometheus_yml], check=True, env=clean
    )

    env = os.environ | {
        "STARSCOUT_GITHUB_TOKEN": "",
        "STARSCOUT_HOST": "127.0.0.1",
        "STARSCOUT_PORT": str(api),
        # Fail closed: these lookups use only synthetic cache rows.
        "STARSCOUT_GITHUB_BASE_URL": f"http://127.0.0.1:{free_port()}",
        "STARSCOUT_REPO_INTEGRITY_RATE_LIMIT_PER_MINUTE": "7",
        "STARSCOUT_METRICS_SCRAPE_TOKEN": SCRAPE_TOKEN,
    }

    def query(expression):
        response = httpx.get(
            f"http://127.0.0.1:{prometheus}/api/v1/query",
            params={"query": expression},
            trust_env=False,
            timeout=5,
        ).json()
        assert response["status"] == "success", response
        return response["data"]["result"]

    def wait_for(expected):
        """Wait until Prometheus has ingested exactly these series."""
        for _ in range(60):
            actual = {}
            for sample in query('{__name__=~"starscout.*"}'):
                labels = sample["metric"]
                name = labels.pop("__name__")
                assert labels.pop("job") == "starscout-api"
                assert labels.pop("instance") == f"127.0.0.1:{api}"
                ((label, value),) = labels.items()
                actual[f'{name}{{{label}="{value}"}}'] = int(sample["value"][1])
            if actual.keys() == expected.keys() and all(
                value is None or actual[name] == value
                for name, value in expected.items()
            ):
                return
            time.sleep(0.25)
        raise AssertionError(json.dumps(actual, indent=2))

    thread = threading.Thread(target=relay.serve_forever, daemon=True)
    thread.start()
    try:
        with (
            server([args.binary], env, api),
            server([args.caddy, "run", "--config", caddyfile], clean, guarded),
            server(
                [
                    args.prometheus,
                    f"--config.file={prometheus_yml}",
                    f"--storage.tsdb.path={run / 'prometheus'}",
                    f"--web.listen-address=127.0.0.1:{prometheus}",
                ],
                clean,
                prometheus,
                ready="/-/ready",
            ),
        ):
            wait_for(usage_series())
            assert [s["value"][1] for s in query('up{job="starscout-api"}')] == ["1"]
            for expression in (quantile, overflow):
                assert query(expression) == [], "zero observations gave a latency"

            statuses = [request(guarded, FRESH, headers={})[0] for _ in range(3)]
            for path in (
                "/repos/Owner/missing",
                "/repos/Owner/other",
                "/repos/bad%20o/r",
            ):
                path += "/star-integrity"
                statuses.append(request(guarded, path, headers={})[0])
            with owned_connection() as c:
                c.execute("ALTER TABLE repo_aggregates RENAME TO fixture_offline")
            statuses.append(request(guarded, FRESH, headers={})[0])
            with owned_connection() as c:
                c.execute("ALTER TABLE fixture_offline RENAME TO repo_aggregates")
            statuses += [request(guarded, FRESH, headers={})[0] for _ in range(2)]
            assert statuses == [200] * 5 + [422, 503, 429, 429], statuses
            wait_for(
                usage_series(
                    {"2xx": 5, "4xx": 1, "429": 2, "5xx": 1},
                    {"analyzed": 3, "not_analyzed": 2},
                )
            )
            assert [len(query(expression)) for expression in daily] == [1, 2, 2]
            (p95,) = query(quantile)
            assert 0 < float(p95["value"][1]) <= 10, p95
            assert query(overflow) == []

            check_proxy(guarded, unguarded, relay)

            retention = httpx.get(
                f"http://127.0.0.1:{prometheus}/api/v1/status/runtimeinfo",
                trust_env=False,
            ).json()["data"]["storageRetention"]
            assert retention in ("21d", "3w"), retention

        # Rollback: an empty token turns the endpoint off for the old credential.
        env["STARSCOUT_METRICS_SCRAPE_TOKEN"] = ""
        with server([args.binary], env, api):
            assert request(api, "/internal/metrics")[0] == 404
            assert request(api, "/health")[0] == 200
    finally:
        relay.shutdown()
        thread.join()
        relay.server_close()
    print("metrics smoke passed: scrape, queries, proxy denial and rollback")


if __name__ == "__main__":
    main()
