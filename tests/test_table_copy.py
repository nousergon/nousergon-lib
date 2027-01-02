"""The SQLite copy of a Postgres schema, against a real server."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import boto3
import pytest
from botocore.stub import ANY, Stubber
from moto import mock_aws

from nousergon_lib import table_copy
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV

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


@mock_aws
def test_the_list_is_of_the_same_moment_as_the_copy_and_a_wrong_query_is_not_read_as_an_empty_list(
        server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psycopg2

    monkeypatch.setenv("DATABASE_URL", server)
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket=BUCKET)
    with closing(psycopg2.connect(server)) as conn, conn, conn.cursor() as cursor:
        cursor.execute("CREATE SCHEMA work; CREATE TABLE work.job AS SELECT 'router' AS name, 'error' AS state")
    query = tmp_path / "rows.yaml"

    def run(sql: str) -> tuple[str, object]:
        query.write_text(f"sql: {sql}")
        [verdict] = table_copy.measure("work", BUCKET, "table-copy", True, datetime.now(timezone.utc), query)
        return verdict.state, json.loads(s3.get_object(Bucket=BUCKET, Key="ops/checks/table-copy/rows.json")["Body"].read())["rows"]

    assert run("SELECT name AS item, state FROM job") == ("ok", [{"item": "router", "state": "error"}])
    assert run("SELECT nothing FROM job") == ("unknown", [{"item": "router", "state": "error"}])


@mock_aws
@pytest.mark.parametrize("broken", ["SELECT private_column FROM job", "DROP TABLE job", "'  '"],
                         ids=["missing-column", "would-change-the-next-list", "empty-query"])
def test_two_readers_get_separate_lists_and_a_broken_query_leaves_only_its_own_list_old(
        broken: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def copy(database_url: str, schema: str, target: Path) -> dict[str, int]:
        with closing(sqlite3.connect(target)) as made:
            made.execute("CREATE TABLE job AS SELECT 'router' AS name, 'error' AS state")
        return {"job": 1}

    monkeypatch.setenv("DATABASE_URL", "unused")
    monkeypatch.setattr(table_copy, "copy", copy)
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket=BUCKET)
    query = tmp_path / "rows.yaml"

    def run(first: str, second: str) -> int:
        query.write_text(f"lists:\n  reader-1: {first}\n  other: {second}")
        return table_copy.main(["--schema", "jobs", "--bucket", BUCKET, "--check-id", "table-copy",
                                "--cadence-minutes", "60", "--grace-minutes", "5", "--rows-sql", str(query), "--publish"])

    def read(name: str) -> bytes:
        return s3.get_object(Bucket=BUCKET, Key=f"ops/checks/table-copy/{name}.json")["Body"].read()

    assert run("SELECT name FROM job", "SELECT state FROM job") == 0
    old = read("reader-1")
    assert json.loads(old)["rows"] == [{"name": "router"}]
    assert json.loads(read("other"))["rows"] == [{"state": "error"}]

    assert run(broken, "SELECT count(*) AS total FROM job") == 1
    assert read("reader-1") == old
    assert json.loads(read("other"))["rows"] == [{"total": 1}]
    [finding] = json.loads(read("latest"))["findings"]
    assert "reader-1 unknown" in finding["detail"] and "private_column" not in finding["detail"]


@pytest.mark.parametrize("config", ["sql: SELECT 1\nlists: {a: SELECT 2}", "lists: {}", "lists: [a]",
                                    "lists: {a: SELECT 1}\nb: SELECT 2",
                                    "lists: {../bad: SELECT 1}", "lists: {latest: SELECT 1}"])
def test_ambiguous_empty_or_unsafe_lists_are_refused_before_writing(config: str, tmp_path: Path) -> None:
    query = tmp_path / "rows.yaml"
    query.write_text(config)
    with pytest.raises(ValueError):
        table_copy._queries(query, "table-copy")


@pytest.mark.parametrize("option", ["--log-group", "--log-units-sql"])
def test_half_a_log_configuration_is_refused_before_copying(option: str) -> None:
    with pytest.raises(SystemExit) as error:
        table_copy.main(["--schema", "work", "--bucket", BUCKET, "--check-id", "table-copy",
                         "--cadence-minutes", "60", "--grace-minutes", "5", option, "example"])
    assert error.value.code == 2


@mock_aws
@pytest.mark.parametrize(("publish", "denied", "endless", "detail"), [
    (True, (), (), "3 units, 9 lines, 1 skipped"),
    (False, (), (), "3 units, 9 lines, 1 skipped"),
    (True, (), ("worker@1",), "3 units, 6 lines, 1 skipped, 1 unreadable: OverflowError at "),
    (True, ("router", "worker@1", "sync"), (), "3 units, 0 lines, 1 skipped, 3 unreadable: AccessDeniedException at "),
], ids=["interleaved-units-in-time-order", "dry-run-withholds-lines", "one-unit-with-too-many-pages", "every-unit-denied"])
def test_failed_units_have_their_messages_and_one_unreadable_log_does_not_lose_the_others(
        publish: bool, denied: tuple[str, ...], endless: tuple[str, ...], detail: str, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def copy(database_url: str, schema: str, target: Path) -> dict[str, int]:
        with closing(sqlite3.connect(target)) as made:
            made.execute("""CREATE TABLE job AS SELECT 'router' AS name UNION ALL SELECT 'bad"name'
                            UNION ALL SELECT 'worker@1' UNION ALL SELECT 'router' UNION ALL SELECT 'sync'""")
        return {"job": 5}

    monkeypatch.setenv("DATABASE_URL", "unused")
    monkeypatch.setattr(table_copy, "copy", copy)
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket=BUCKET)
    logs = boto3.client("logs", region_name="us-east-1")
    monkeypatch.setattr(boto3, "client", {"s3": s3, "logs": logs}.__getitem__)
    units = tmp_path / "units.yaml"
    units.write_text("sql: SELECT name AS unit FROM job ORDER BY rowid")
    rows = tmp_path / "rows.yaml"
    rows.write_text("sql: SELECT count(*) AS total FROM failure_log" if publish else "sql: SELECT line FROM failure_log")
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    end = int(now.timestamp() * 1000)
    expected = {}
    with Stubber(logs) as stub:
        for offset, unit in enumerate(("router", "worker@1", "sync")):
            request = {
                "logGroupName": "journal", "startTime": end - 86400000, "endTime": end,
                "filterPattern": f'{{ $._SYSTEMD_UNIT = "{unit}.service" || $.UNIT = "{unit}.service" }}',
            }
            if unit in denied:
                stub.add_client_error("filter_log_events", "AccessDeniedException", "private reason", expected_params=request)
                continue
            if unit in endless:
                private = [{"timestamp": end - 1, "message": json.dumps({"MESSAGE": "private endless"})}]
                for _ in range(20):
                    stub.add_response("filter_log_events", {"events": private, "nextToken": "more"})
                continue
            events = []
            for number in range(3):
                at = now.replace(day=1, hour=23, microsecond=(3 * number + offset) * 1000)
                timestamp = int(at.timestamp() * 1000)
                line = f"private message {number}"
                events.append({"timestamp": timestamp, "message": json.dumps({"MESSAGE": line})})
                expected[timestamp] = (unit, at.isoformat(), line)
            stub.add_response("filter_log_events", {"events": events}, request)
        verdict, finding = table_copy.measure("work", BUCKET, "table-copy", publish, now, rows, "journal", units)
        stub.assert_no_pending_responses()
    assert verdict.state == "ok" and finding.key == "failure-log"
    output = capsys.readouterr().out
    assert "private" not in output + finding.detail
    assert finding.state == ("unknown" if denied or endless else "ok") and finding.detail.startswith(detail)
    if not publish:
        assert "9 rows listed" in verdict.detail
        return
    target = tmp_path / "copy.sqlite"
    s3.download_file(BUCKET, "ops/checks/table-copy/work.sqlite", str(target))
    with closing(sqlite3.connect(target)) as made:
        assert made.execute("SELECT count(*) FROM job").fetchone() == (5,)
        assert made.execute("SELECT unit, at, line FROM failure_log ORDER BY rowid").fetchall() == [
            expected[timestamp] for timestamp in sorted(expected)
        ]
    listed = s3.get_object(Bucket=BUCKET, Key="ops/checks/table-copy/rows.json")
    assert json.loads(listed["Body"].read())["rows"] == [{"total": len(expected)}]


def test_a_wrong_query_for_the_failed_units_does_not_stop_the_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "unused")
    monkeypatch.setattr(table_copy, "copy", lambda database_url, schema, target: target.touch() or {"job": 0})
    units = tmp_path / "units.yaml"
    units.write_text("sql: SELECT 1 AS other")
    verdict, finding = table_copy.measure("work", BUCKET, "table-copy", False, datetime.now(timezone.utc), None, "journal", units)
    assert (verdict.state, finding.state) == ("ok", "unknown") and finding.detail.startswith("ValueError at ")


@mock_aws
def test_only_the_newest_40_text_messages_survive_across_log_pages() -> None:
    logs = boto3.client("logs", region_name="us-east-1")
    now = datetime.now(timezone.utc)
    start = int(now.timestamp() * 1000) - 1000
    events = [{"timestamp": start + i, "message": json.dumps({"MESSAGE": str(i) + "x" * 1000})} for i in range(41)]
    events.append({"timestamp": start + 41, "message": '{"MESSAGE": [1, 2]}'})
    with Stubber(logs) as stub:
        stub.add_response("filter_log_events", {"events": events[:20], "nextToken": "more"})
        stub.add_response("filter_log_events", {"events": events[20:]}, {
            "logGroupName": "journal", "startTime": ANY, "endTime": ANY, "filterPattern": ANY, "nextToken": "more",
        })
        lines = table_copy._tail(logs, "journal", "router", now)
        stub.assert_no_pending_responses()
    assert [line for _, _, line in lines] == [(str(i) + "x" * 1000)[:1000] for i in range(1, 41)]


@mock_aws
def test_the_page_limit_never_presents_an_incomplete_history_as_the_newest_lines() -> None:
    logs = boto3.client("logs", region_name="us-east-1")
    with Stubber(logs) as stub:
        for page in range(20):
            stub.add_response("filter_log_events", {"events": [], "nextToken": str(page)})
        with pytest.raises(OverflowError):
            table_copy._tail(logs, "journal", "router", datetime.now(timezone.utc))
        stub.assert_no_pending_responses()
