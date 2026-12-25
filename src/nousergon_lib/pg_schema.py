"""Make a Postgres schema only when it is missing, for a login that may not make one.

``CREATE SCHEMA IF NOT EXISTS`` needs the right to create on the database even when the schema is there: Postgres checks
the right before it looks. A job whose login has only its own schemas would fail on every run.
"""

from __future__ import annotations

import re


def create_schema(name: str) -> str:
    """The statement, without a semicolon at its end. ``name`` is a plain lower-case name, as it stands in the SQL."""
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", name):
        raise ValueError(f"not a schema name: {name!r}")
    return f"DO $$ BEGIN IF to_regnamespace('{name}') IS NULL THEN CREATE SCHEMA {name}; END IF; END $$"
