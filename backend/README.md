# StarScout Python importer and API reference

This package owns the importer and Postgres schema. The FastAPI server remains
available as a contract reference and rollback build; the new serving candidate
is in [`../api`](../api/README.md).

## Local Development

Install `uv`, then run:

```sh
uv sync --dev
uv run uvicorn starscout_api.main:app --reload
```

Health check:

```sh
curl http://127.0.0.1:8000/health
```

Repo star integrity API:

```sh
curl http://127.0.0.1:8000/repos/owner/repo/star-integrity
```

The API reads aggregate suspicious-star metrics from Postgres, fetches current GitHub
star counts through the GitHub REST API, and returns only repo-level counts. It does
not expose suspected actor identities.

Tests:

```sh
env -u TEST_POSTGRES_DSN uv run python -m pytest -m 'not integration'
```

Import from a restored MongoDB dataset:

```sh
uv run python -m starscout_api.importer.cli
```

The importer expects a restored StarScout MongoDB dataset and a reachable Postgres database. See the root docs for environment variables and local service setup.

Use `bash api/tools/integration.sh guard --check-cleanup` from the repository root
to test the importer against an owned, disposable database. Do not point the
integration test at a development or serving database.
