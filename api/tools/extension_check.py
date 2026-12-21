"""Load the unchanged extension bundle against Rust and a synthetic GitHub page."""

import base64
import hashlib
import os
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

from fixture_tls import tls_fixture
from verify import ROOT, free_port, seed, server


class FixturePage(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in (
            "/repos/Owner/fresh/star-integrity",
            "/repos/Owner/missing/star-integrity",
        ):
            result = httpx.get(
                f"http://127.0.0.1:{self.server.api_port}{self.path}",
                timeout=3,
                trust_env=False,
            )
            self.send_response(result.status_code)
            self.send_header("Content-Type", result.headers["Content-Type"])
            self.send_header("Content-Length", str(len(result.content)))
            self.end_headers()
            self.wfile.write(result.content)
            return
        if self.path not in ("/Owner/fresh", "/Owner/missing"):
            self.send_error(404)
            return
        body = f"""<!DOCTYPE html>
            <meta name="octolytics-dimension-repository_nwo" content="{self.path[1:]}">
            <meta name="octolytics-dimension-repository_public" content="true">
            <title>Disposable StarScout fixture</title>
            <main><div class="mt-2"><span><svg class="octicon-star"></svg>
            <strong>100</strong> stars</span></div></main>""".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def main():
    chrome_bins = sorted(
        (Path.home() / ".agent-browser").glob("browsers/chrome-*/chrome")
    )
    if not chrome_bins:
        raise RuntimeError("Run agent-browser install before the extension check")
    seed()
    port = free_port()
    fixture_port = free_port()
    if fixture_port == port:
        raise RuntimeError("Fixture port collides with API port")
    origin = f"https://github.com:{fixture_port}"
    for path in ("assets", "entrypoints", "public"):
        subprocess.run(["cp", "-R", str(ROOT / "extension" / path), "."], check=True)
    for path in ("package.json", "pnpm-lock.yaml", "tsconfig.json", "wxt.config.ts"):
        subprocess.run(["cp", str(ROOT / "extension" / path), "."], check=True)
    subprocess.run(["pnpm", "install", "--frozen-lockfile"], check=True)
    subprocess.run(
        ["pnpm", "build"],
        check=True,
        env=os.environ
        | {
            "WXT_PUBLIC_STARSCOUT_API_BASE_URL": origin,
        },
    )

    context, _, cert = tls_fixture()
    public_key = subprocess.check_output(
        ["openssl", "x509", "-in", cert, "-pubkey", "-noout"]
    )
    der = subprocess.check_output(
        ["openssl", "pkey", "-pubin", "-outform", "DER"], input=public_key
    )
    pin = base64.b64encode(hashlib.sha256(der).digest()).decode()
    fixture = ThreadingHTTPServer(("127.0.0.1", fixture_port), FixturePage)
    fixture.api_port = port
    fixture.socket = context.wrap_socket(fixture.socket, server_side=True)
    thread = threading.Thread(target=fixture.serve_forever)
    thread.start()
    browser = [
        "agent-browser",
        "--session",
        f"starscout-fixture-{secrets.token_hex(8)}",
    ]

    def cli(*args, capture=False):
        return subprocess.run(
            [*browser, *args],
            check=True,
            timeout=35,
            text=True,
            capture_output=capture,
        ).stdout

    chrome = None
    try:
        env = os.environ | {
            "STARSCOUT_HOST": "127.0.0.1",
            "STARSCOUT_PORT": str(port),
            "STARSCOUT_GITHUB_BASE_URL": f"http://127.0.0.1:{free_port()}",
            "STARSCOUT_GITHUB_TOKEN": "",
            "STARSCOUT_CORS_ALLOW_ORIGIN_REGEX": rf"https://github\.com:{fixture.server_port}",
        }
        debug_port = free_port()
        unpacked = Path(".output/chrome-mv3").resolve()
        chrome = subprocess.Popen(
            [
                str(chrome_bins[-1]),
                "--no-proxy-server",
                "--headless=new",
                "--no-sandbox",
                "--no-first-run",
                "--host-resolver-rules=MAP github.com 127.0.0.1, MAP * ~NOTFOUND",
                "--disable-background-networking",
                f"--ignore-certificate-errors-spki-list={pin}",
                "--user-data-dir=" + str(Path("chrome-profile").resolve()),
                f"--remote-debugging-port={debug_port}",
                f"--disable-extensions-except={unpacked}",
                f"--load-extension={unpacked}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        with server([sys.argv[1]], env, port):
            for _ in range(100):
                if chrome.poll() is not None:
                    raise RuntimeError(chrome.stderr.read().decode(errors="replace"))
                try:
                    result = httpx.get(
                        f"http://127.0.0.1:{debug_port}/json/version",
                        trust_env=False,
                        timeout=0.2,
                    )
                    if result.is_success:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.05)
            else:
                raise RuntimeError("Disposable Chrome did not open its debug port")
            cli("--cdp", str(debug_port), "open", origin + "/Owner/fresh")
            for repo, badge, text in [
                ("fresh", "25% suspected", "Estimated legitimate stars"),
                (
                    "missing",
                    "Not analyzed",
                    "not present in the current StarScout aggregate dataset",
                ),
            ]:
                if repo != "fresh":
                    cli("open", origin + "/Owner/" + repo)
                try:
                    cli("wait", "--text", badge)
                except subprocess.CalledProcessError:
                    cli("snapshot")
                    cli("console")
                    raise
                cli("click", "#starscout-integrity-badge a")
                cli("wait", "--text", text)
                popover = cli(
                    "get", "text", "#starscout-integrity-popover", capture=True
                )
                assert text in popover
                if repo == "fresh":
                    assert all(
                        n in popover for n in ("100", "25", "75", "2025-01-01")
                    ), popover
        print(
            "Extension badge and popover passed for analyzed and missing synthetic repositories"
        )
    finally:
        try:
            cli("close")
        finally:
            if chrome:
                chrome.terminate()
                try:
                    chrome.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    chrome.kill()
                    chrome.wait()
                chrome.stderr.close()
            fixture.shutdown()
            thread.join()
            fixture.server_close()


if __name__ == "__main__":
    main()
