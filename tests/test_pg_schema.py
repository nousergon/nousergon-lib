"""The shared "make this schema when it is missing" statement, against a real server."""

from __future__ import annotations

from contextlib import closing

import psycopg2
import pytest

from nousergon_lib.costs.ledger.store import Statements
from nousergon_lib.pg_schema import create_schema, transaction


def test_a_connection_can_be_traced_to_its_job(server: str) -> None:
    with transaction(server, "some-job") as cursor:
        cursor.execute("SELECT current_setting('application_name'), current_setting('statement_timeout')")
        assert cursor.fetchone() == ("some-job", "30s")


def test_a_login_that_may_not_create_schemas_runs_where_its_schemas_are_there(server: str) -> None:
    with closing(psycopg2.connect(server)) as conn, conn, conn.cursor() as cursor:
        cursor.execute(create_schema("made"))
        cursor.execute("CREATE ROLE job LOGIN; GRANT ALL ON SCHEMA made TO job")
    with closing(psycopg2.connect(server.replace("user=test", "user=job"))) as conn, conn, conn.cursor() as cursor:
        cursor.execute(create_schema("made") + "; CREATE TABLE made.row (n int)")
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            cursor.execute(create_schema("missing"))


def test_a_name_that_is_more_than_a_name_is_refused() -> None:
    with pytest.raises(ValueError):
        _ = create_schema("a; DROP SCHEMA b")


def test_the_cost_ledger_admits_its_own_schema_statement() -> None:
    sql = Statements("example", "example.cost", "example.usage")
    sql.check(sql.create_schema)
