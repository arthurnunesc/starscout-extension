"""Run the unchanged Python API against a loopback GitHub test server.

Run in an isolated working directory with explicit STARSCOUT_DATABASE_URL.
"""

import argparse
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

import httpx

from owned_db import verify_serving_dsn

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend" / "src"))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--github", required=True)
    parser.add_argument("--ca-file")
    parser.add_argument("--log-level", default="warning")
    args = parser.parse_args()
    target = urlsplit(args.github)
    if (
        target.scheme not in {"http", "https"}
        or target.hostname != "127.0.0.1"
        or not target.port
        or target.username
        or target.password
        or target.query
        or target.fragment
    ):
        parser.error("--github must be a loopback HTTP(S) URL")
    if target.scheme == "https" and not args.ca_file:
        parser.error("HTTPS fixtures require --ca-file")
    if not os.environ.get("STARSCOUT_DATABASE_URL") or os.environ.get(
        "STARSCOUT_GITHUB_TOKEN"
    ):
        parser.error("an explicit fixture DSN and no GitHub token are required")
    verify_serving_dsn()
    from starscout_api.github.client import GitHubClient
    import starscout_api.api as api
    import uvicorn

    # Inject only the transport endpoint; handlers, DB lifecycle and service stay intact.
    class LoopbackGitHubClient(GitHubClient):
        def __init__(self, token=None):
            super().__init__(token=token, base_url=args.github)

    api.GitHubClient = LoopbackGitHubClient
    # Keep one HTTPX client per lookup. An in-process request hook rejects
    # redirects out of the synthetic origin without changing the handler.
    import ssl

    context = ssl.create_default_context(cafile=args.ca_file) if args.ca_file else True

    def check_origin(request):
        url = request.url
        if (url.scheme, url.host, url.port) != (
            target.scheme,
            target.hostname,
            target.port,
        ):
            raise httpx.RequestError(
                "fixture redirect left loopback origin", request=request
            )

    def fixture_get(url, *, headers, follow_redirects, timeout):
        with httpx.Client(
            verify=context,
            trust_env=False,
            event_hooks={"request": [check_origin]},
        ) as client:
            return client.get(
                url, headers=headers, follow_redirects=follow_redirects, timeout=timeout
            )

    from starscout_api.github import client

    client.httpx.get = fixture_get

    uvicorn.run(
        "starscout_api.main:app",
        host="127.0.0.1",
        port=args.port,
        log_level=args.log_level,
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
