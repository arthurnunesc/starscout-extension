"""One-worker pooled async Python benchmark comparator, not a production API.

Run from an isolated working directory with STARSCOUT_DATABASE_URL set and
without a GitHub token. Install the backend dependencies plus psycopg_pool.
Example: pooled.py --port 8001 --github https://127.0.0.1:8443 --ca-file ca.pem

The Python baseline falls back only for GitHub HTTP error statuses: 404, 403/429,
and other 4xx/5xx have distinct warnings. Transport errors, timeouts, malformed
JSON/fields and database errors are uncaught and normally produce HTTP 500;
client or proxy timeouts can instead end the request. Rate limiting returns 429.
This comparator deliberately does not implement the Rust failure contract.
"""

import argparse
import os
import ssl
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend" / "src"))

import httpx
import uvicorn
from fastapi import APIRouter, Response
from psycopg_pool import AsyncConnectionPool

from owned_db import verify_serving_dsn
from starscout_api.api import OwnerPath, RepoPath, StarIntegrityResponse
from starscout_api.core.settings import get_settings
from starscout_api.github.client import GitHubRepositoryMetadata
from starscout_api.integrity.models import RepoAggregateRecord, StarCountSnapshot
from starscout_api.integrity.service import StarIntegrityService
from starscout_api.integrity.star_counts import (
    GITHUB_LOOKUP_FAILED_WARNING,
    GITHUB_NOT_FOUND_WARNING,
    GITHUB_RATE_LIMIT_WARNING,
)
from starscout_api.main import create_app


def local_origin(url: str) -> tuple[str, str, int]:
    target = urlsplit(url)
    if (
        target.scheme not in {"http", "https"}
        or target.hostname != "127.0.0.1"
        or target.port is None
        or target.username is not None
        or target.password is not None
        or target.query
        or target.fragment
    ):
        raise ValueError(
            "upstream must be an explicit loopback HTTP(S) URL without credentials"
        )
    return target.scheme, target.hostname, target.port


def create_comparator(github_url: str, ca_file: str | None):
    origin = local_origin(github_url)
    settings = get_settings()
    if settings.github_token:
        raise ValueError("GitHub credentials are not permitted")
    tls = ssl.create_default_context(cafile=ca_file) if ca_file else True

    async def check_upstream(request: httpx.Request) -> None:
        # Also applies to every redirect, so a fixture cannot reach the live network.
        if local_origin(str(request.url)) != origin:
            raise ValueError("upstream redirect left the fixture origin")

    @asynccontextmanager
    async def lifespan(app):
        async with AsyncConnectionPool(
            settings.database_url, min_size=1, max_size=4, open=False
        ) as pool:
            async with httpx.AsyncClient(
                verify=tls,
                follow_redirects=True,
                timeout=10.0,
                trust_env=False,
                event_hooks={"request": [check_upstream]},
            ) as client:
                app.state.pool = pool
                app.state.github = client
                yield

    app = create_app(settings)
    app.router.lifespan_context = lifespan
    # Replace only the baseline route; keep health and all configured middleware.
    app.router.routes = [
        route
        for route in app.router.routes
        if getattr(route, "path", None) != "/repos/{owner}/{repo}/star-integrity"
    ]
    router = APIRouter()

    @router.get(
        "/repos/{owner}/{repo}/star-integrity",
        response_model=StarIntegrityResponse,
        response_model_by_alias=True,
        tags=["repos"],
    )
    async def get_star_integrity(owner: OwnerPath, repo: RepoPath, response: Response):
        response.headers["Cache-Control"] = (
            f"public, max-age={settings.api_cache_max_age_seconds}"
        )
        name = f"{owner}/{repo}"
        async with app.state.pool.connection() as conn:
            cursor = await conn.execute(
                """SELECT repo, suspected_non_legit_stars, low_activity_count,
                          lockstep_count, overlap_count, analyzed_through
                   FROM repo_aggregates WHERE repo = %s""",
                (name,),
            )
            row = await cursor.fetchone()
        aggregate = RepoAggregateRecord(*row) if row else None
        snapshot = None
        if aggregate is not None:
            async with app.state.pool.connection() as conn:
                cursor = await conn.execute(
                    """SELECT canonical_full_name, github_repo_id, github_node_id,
                              stargazers_count, fetched_at
                       FROM github_repo_cache WHERE repo = %s""",
                    (aggregate.repo,),
                )
                cached = await cursor.fetchone()
            metadata = None
            if cached:
                fetched_at = cached[4]
                if fetched_at.tzinfo is None:
                    fetched_at = fetched_at.replace(tzinfo=UTC)
                if fetched_at >= datetime.now(UTC) - timedelta(
                    seconds=settings.github_repo_cache_ttl_seconds
                ):
                    metadata = GitHubRepositoryMetadata(*cached[:4])
            warning = None
            if metadata is None:
                result = await app.state.github.get(
                    f"{github_url.rstrip('/')}/repos/{aggregate.repo}",
                    headers={
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                )
                if result.status_code == 404:
                    warning = GITHUB_NOT_FOUND_WARNING
                elif result.status_code in {403, 429}:
                    warning = GITHUB_RATE_LIMIT_WARNING
                elif result.status_code >= 400:
                    warning = GITHUB_LOOKUP_FAILED_WARNING
                else:
                    payload = result.json()
                    metadata = GitHubRepositoryMetadata(
                        payload["full_name"],
                        payload["id"],
                        payload["node_id"],
                        payload["stargazers_count"],
                    )
                    async with app.state.pool.connection() as conn:
                        await conn.execute(
                            """INSERT INTO github_repo_cache
                               (repo, canonical_full_name, github_repo_id, github_node_id,
                                stargazers_count, fetched_at)
                               VALUES (%s, %s, %s, %s, %s, NOW())
                               ON CONFLICT (repo) DO UPDATE SET
                                 canonical_full_name = EXCLUDED.canonical_full_name,
                                 github_repo_id = EXCLUDED.github_repo_id,
                                 github_node_id = EXCLUDED.github_node_id,
                                 stargazers_count = EXCLUDED.stargazers_count,
                                 fetched_at = NOW()""",
                            (
                                aggregate.repo,
                                metadata.repo,
                                metadata.github_repo_id,
                                metadata.github_node_id,
                                metadata.current_stars,
                            ),
                        )
            snapshot = (
                StarCountSnapshot(
                    metadata.repo, metadata.github_repo_id, metadata.current_stars, []
                )
                if metadata
                else StarCountSnapshot(
                    aggregate.repo, None, aggregate.suspected_non_legit_stars, [warning]
                )
            )

        # Delegate the response policy, arithmetic, rounding and warnings to baseline code.
        class Aggregate:
            def get_by_repo(self, _repo):
                return aggregate

        class Counts:
            def get_current_stars(self, _aggregate):
                return snapshot

        return StarIntegrityService(Aggregate(), Counts()).get_integrity(name)

    app.include_router(router)
    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--github", required=True)
    parser.add_argument("--ca-file")
    parser.add_argument("--log-level", default="warning")
    args = parser.parse_args()
    if not os.environ.get("STARSCOUT_DATABASE_URL"):
        parser.error("STARSCOUT_DATABASE_URL is required")
    verify_serving_dsn()
    try:
        app = create_comparator(args.github, args.ca_file)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=args.port,
        workers=1,
        log_level=args.log_level,
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
