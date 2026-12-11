"""Postgres access. Every query is parameterised; no SQL is built from user input."""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator, List, Optional, Sequence

import psycopg
from psycopg.rows import dict_row

from app.config import get_settings


@contextmanager
def connect() -> Iterator[psycopg.Connection]:
    url = get_settings().database_url
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    with psycopg.connect(url, row_factory=dict_row) as conn:
        conn.execute("SET TIME ZONE 'Asia/Tokyo'")   # every time the pages show is Japan time
        yield conn


def query(sql: str, params: Sequence[Any] = ()) -> List[dict]:
    with connect() as conn:
        return conn.execute(sql, params).fetchall()


def one(sql: str, params: Sequence[Any] = ()) -> Optional[dict]:
    with connect() as conn:
        return conn.execute(sql, params).fetchone()


def execute(sql: str, params: Sequence[Any] = ()) -> None:
    with connect() as conn:
        conn.execute(sql, params)


@contextmanager
def advisory_lock(name: str) -> Iterator[None]:
    """Cross-process mutual exclusion on a name, held by a dedicated connection.

    Used so the engine and the keeper never move the same donor layer's money at
    the same time, even when they run in different processes.
    """
    with connect() as conn:
        conn.execute("SELECT pg_advisory_lock(hashtext(%s))", (name,))
        try:
            yield
        finally:
            conn.execute("SELECT pg_advisory_unlock(hashtext(%s))", (name,))


def require(wait_seconds: int = 60) -> None:
    """Stop early, with a plain message, when the database is not reachable.

    Scripts call this before they touch the ledger, so a missing database never leaves a
    run half done. A database that was just started needs a few seconds: wait for it.
    """
    import time

    deadline = time.time() + wait_seconds
    waiting = False
    while True:
        try:
            one("SELECT 1 AS ok FROM households LIMIT 1")  # the schema is there, not only the server
            return
        except RuntimeError as exc:
            raise SystemExit(f"Database: {exc}. Run `python scripts/init_env.py devnet` (or local) first.")
        except (psycopg.OperationalError, psycopg.errors.UndefinedTable):
            if time.time() >= deadline:
                raise SystemExit(
                    "The database is not reachable on 127.0.0.1:5432.\n"
                    "Start it with:  docker compose up -d db   (Docker Desktop must be running),\n"
                    "then run this command again. Nothing was sent to the ledger.")
            if not waiting:
                print("waiting for the database to be ready ...", flush=True)
                waiting = True
            time.sleep(2)
