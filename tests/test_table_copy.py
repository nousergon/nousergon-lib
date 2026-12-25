"""The SQLite copy of a Postgres schema, against a real server."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from nousergon_lib import table_copy

BUCKET = "example-bucket"


@mock_aws
def test_a_reader_gets_every_value_or_the_whole_old_copy_and_never_half_a_new_one(
        server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psycopg2

    monkeypatch.setattr(table_copy, "PAGE", 2)
    monkeypatch.setenv("DATABASE_URL", server)
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket=BUCKET)
    target = tmp_path / "copy.sqlite"

    def run(statement: str) -> str:
        with closing(psycopg2.connect(server)) as conn, conn, conn.cursor() as cursor:
            cursor.execute(statement)
        [verdict] = table_copy.measure("shown", BUCKET, "table-copy", publish=True, now=datetime.now(timezone.utc))
        s3.download_file(BUCKET, "ops/checks/table-copy/shown.sqlite", str(target))
        return verdict.state

    def read(statement: str) -> list[tuple[object, ...]]:
        with closing(sqlite3.connect(target)) as copy:
            return copy.execute(statement).fetchall()

    assert run("""CREATE SCHEMA shown; CREATE TABLE hidden (secret text);
        CREATE TABLE shown.cost (day date, usd numeric, ok bool, more jsonb, at timestamptz, "odd ""name" text);
        INSERT INTO shown.cost SELECT '2026-01-02', 1.5, true, '{"a": [1]}', '2026-01-02 03:04:05+00', 'x' FROM generate_series(1, 5);
        INSERT INTO shown.cost DEFAULT VALUES; CREATE VIEW shown.spent AS SELECT sum(usd) AS usd FROM shown.cost;
        CREATE TABLE shown.nothing (a int)""") == "ok"
    assert read("SELECT name FROM sqlite_master ORDER BY 1") == [("copy_info",), ("cost",), ("nothing",), ("spent",)]
    assert read("SELECT * FROM cost LIMIT 1") == [("2026-01-02", 1.5, 1, '{"a": [1]}', "2026-01-02T03:04:05+00:00", "x")]
    assert read("SELECT count(*), count(usd), sum(usd) FROM cost") == [(6, 5, 7.5)]
    assert read("SELECT usd FROM spent") == [(7.5,)]
    made = read("SELECT copied_at FROM copy_info")

    # The second table of the copy can't be read, so the first is not shown either.
    assert run("INSERT INTO shown.cost DEFAULT VALUES; CREATE VIEW shown.fails AS SELECT 1 / (count(*) - 7) AS a FROM shown.cost") == "unknown"
    assert read("SELECT count(*) FROM cost") == [(6,)] and read("SELECT copied_at FROM copy_info") == made
