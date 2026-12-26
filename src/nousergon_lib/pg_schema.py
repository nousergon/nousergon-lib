"""Shared Postgres helpers: a schema that is only made when missing, and a named transaction.

``CREATE SCHEMA IF NOT EXISTS`` needs the right to create on the database even when the schema is there: Postgres checks
the right before it looks. A job whose login has only its own schemas would fail on every run.

:func:`transaction` connects, runs the block in one transaction with a statement timeout, and names the job in
``pg_stat_activity`` through libpq's ``application_name``. ``psycopg2`` is imported inside it because it is an extra.
"""

from __future__ import annotations

import re
from collections.abc import Generator
from contextlib import closing, contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from psycopg2.extensions import cursor as Cursor


def create_schema(name: str) -> str:
    """The statement, without a semicolon at its end. ``name`` is a plain lower-case name, as it stands in the SQL."""
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", name):
        raise ValueError(f"not a schema name: {name!r}")
    return f"DO $$ BEGIN IF to_regnamespace('{name}') IS NULL THEN CREATE SCHEMA {name}; END IF; END $$"


@contextmanager
def transaction(
    database_url: str, application_name: str, statement_seconds: int = 30
) -> Generator[Cursor]:
    """One transaction on ``database_url``, named ``application_name``, yielding its cursor.

    Commits when the block ends, rolls back when it raises, and closes the connection either way. The server's
    connection list shows ``application_name``, so a connection can be traced to the job that opened it.
    """
    import psycopg2

    with closing(psycopg2.connect(
        database_url, connect_timeout=10, application_name=application_name
    )) as conn, conn, conn.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = %s", (f"{statement_seconds}s",))
        yield cursor
