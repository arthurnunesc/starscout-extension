"""Open only the per-run fixture database before performing test mutations."""

import os

import psycopg
from psycopg import sql


def assert_owner(conn):
    db = os.environ["TEST_POSTGRES_DB"]
    identity = os.environ["TEST_POSTGRES_IDENTITY"]
    if not db.startswith("starscout_test_") or not identity:
        raise RuntimeError("missing fixture database identity")
    if conn.execute("SELECT pg_catalog.current_database()").fetchone() != (db,):
        raise RuntimeError("wrong fixture database")
    if conn.execute("SELECT identity FROM public.starscout_test_owner").fetchall() != [
        (identity,)
    ]:
        raise RuntimeError("wrong fixture identity")


def verify_serving_dsn():
    dsn = os.environ.get("STARSCOUT_DATABASE_URL")
    if not dsn or dsn != os.environ.get("TEST_POSTGRES_DSN"):
        raise RuntimeError("expected wrapper-generated fixture DSN")
    with psycopg.connect(dsn) as conn:
        assert_owner(conn)


def bootstrap():
    # Only called by the isolation wrapper after verifying its new service.
    from urllib.parse import urlsplit, urlunsplit

    dsn = urlsplit(os.environ["TEST_POSTGRES_DSN"])
    db = os.environ["TEST_POSTGRES_DB"]
    with psycopg.connect(
        urlunsplit(dsn._replace(path="/postgres")), autocommit=True
    ) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))
    with psycopg.connect(os.environ["TEST_POSTGRES_DSN"]) as conn:
        conn.execute(
            "CREATE TABLE public.starscout_test_owner (identity text NOT NULL)"
        )
        conn.execute(
            "INSERT INTO public.starscout_test_owner VALUES (%s)",
            (os.environ["TEST_POSTGRES_IDENTITY"],),
        )


if __name__ == "__main__":
    bootstrap()
