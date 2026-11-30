"""Exercise negative ownership checks without risking any serving database."""

import os
import subprocess
import sys
from pathlib import Path

import psycopg

from owned_db import assert_owner


def main():
    dsn = os.environ["TEST_POSTGRES_DSN"]
    test = Path(__file__).resolve().parents[2] / "backend/tests/integration/importer"
    command = [sys.executable, "-m", "pytest", "-q", str(test)]
    cases = [
        ({"TEST_POSTGRES_IDENTITY": ""}, "wrapper-generated database ownership", False),
        (
            {"TEST_POSTGRES_DB": "starscout_test_wrong"},
            "database name does not match",
            False,
        ),
        (
            {"TEST_POSTGRES_IDENTITY": "wrong"},
            "database identity does not match",
            False,
        ),
        ({}, "ownership marker is missing or unreadable", True),
    ]
    with psycopg.connect(dsn, autocommit=True) as conn:
        assert_owner(conn)
        conn.execute("CREATE TABLE public.repo_aggregates (sentinel text)")
        conn.execute("INSERT INTO public.repo_aggregates VALUES ('untouched')")
        for env, message, hide_marker in cases:
            assert_owner(conn)
            if hide_marker:
                conn.execute(
                    "ALTER TABLE public.starscout_test_owner RENAME TO guard_hidden"
                )
            try:
                result = subprocess.run(
                    command,
                    env=os.environ | env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            finally:
                if hide_marker:
                    conn.execute(
                        "ALTER TABLE public.guard_hidden RENAME TO starscout_test_owner"
                    )
            if result.returncode != 1 or message not in result.stdout:
                raise RuntimeError(
                    f"Unexpected guard result:\n{result.stdout}\n{result.stderr}"
                )
            assert_owner(conn)
            assert conn.execute("SELECT * FROM public.repo_aggregates").fetchall() == [
                ("untouched",)
            ]
    subprocess.run(command, check=True, timeout=60)


if __name__ == "__main__":
    main()
