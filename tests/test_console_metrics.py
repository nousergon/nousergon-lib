"""Each test names the production failure it prevents. All names and figures are invented."""

from __future__ import annotations

import json
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
from moto import mock_aws

from nousergon_lib import component_registry, console_metrics
from nousergon_lib.component_registry import Metric
from nousergon_lib.console_metrics import Result
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV

BUCKET = "example-bucket"
NOW = datetime(2026, 1, 10, 12, tzinfo=timezone.utc)


def rows(tmp_path: Path, files: dict[str, str]) -> list[console_metrics.Component]:
    """The components of registry files, read the way a run reads them."""
    folder = tmp_path / "0"
    folder.mkdir()
    for name, text in files.items():
        _ = (folder / name).write_text(text, encoding="utf-8")
    return console_metrics.components(component_registry.load(folder), {folder: "gen"}, {"gen": "Gen"})


@mock_aws
def test_an_unreadable_registry_file_writes_a_partial_component_table(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket=BUCKET)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("DATABASE_URL", "postgresql://example")
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")

    def fetch(org: str, repo: str, commit: str, _token: str, folder: Path) -> None:
        """The repository as GitHub's archive unpacks it: one folder, holding a registry folder per product."""
        assert (org, repo, commit) == ("example", "registry", "0" * 40)
        registry = folder / "example-registry-1" / "gen" / "observability.d"
        registry.mkdir(parents=True)
        _ = (registry / "a.yaml").write_text("component_id: a\nlifecycle: in-service\n", encoding="utf-8")
        _ = (registry / "b.yaml").write_text("component_id: [unclosed\n", encoding="utf-8")

    def refused(*_args: object) -> None:
        raise AssertionError("a run with an unreadable registry wrote to the database")

    monkeypatch.setattr(console_metrics, "newest", lambda *_args: SimpleNamespace(sha="0" * 40))
    monkeypatch.setattr(console_metrics, "fetch", fetch)
    monkeypatch.setattr(console_metrics, "store", refused)
    code = console_metrics.main(["--bucket", BUCKET, "--registry-repo", "example/registry", "--cadence-minutes", "60",
                                 "--grace-minutes", "30", "--publish"])
    assert code == 1
    record = json.loads(client.get_object(Bucket=BUCKET, Key="ops/checks/console-metrics/latest.json")["Body"].read())
    assert record["status"] == "error"
    registry = next(item["detail"] for item in record["findings"] if item["key"] == "registry")
    assert registry.startswith("1 faults, the first: gen/observability.d/b.yaml: unreadable")
    assert "unclosed" not in capsys.readouterr().out


@mock_aws
def test_one_unreadable_check_does_not_stop_the_others_being_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket=BUCKET)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("DATABASE_URL", "postgresql://example")
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    found = rows(tmp_path, {"a.yaml": "component_id: a\nowning_repo: example\nlifecycle: in-service\n"
                                      "substrate: shared-box\norigin: systemd:x\ncadence_minutes: 60\n"})
    written: list[list[str]] = []

    def stored(_url: str, _schema: str, _rows: object, kept: list[str]) -> bool:
        written.append(kept)
        return True

    monkeypatch.setattr(console_metrics, "read_registry", lambda *_args: (found, "0" * 40))
    monkeypatch.setattr(console_metrics, "read_results", lambda *_args: ({}, [], {"a": "ValidationError"}))
    monkeypatch.setattr(console_metrics, "store", stored)
    code = console_metrics.main(["--bucket", BUCKET, "--registry-repo", "example/registry", "--cadence-minutes", "60",
                                 "--grace-minutes", "30", "--publish"])
    assert code == 1
    assert written == [["a"]]


def test_a_component_without_a_result_reads_as_healthy(tmp_path: Path) -> None:
    found = rows(tmp_path, {"a.yaml": "component_id: a\nowning_repo: example\nlifecycle: in-service\n"
                                      "substrate: shared-box\norigin: systemd:x\ncadence_minutes: 60\n"})
    assert console_metrics.state(found[0], None, NOW) == "unknown"
    assert found[0].product == "Gen"
    assert console_metrics.tables(found, {}, [], NOW).check_result == []


def test_day_rows_take_a_flag_a_text_or_an_undeclared_field_for_a_figure() -> None:
    lines = Metric(name="lines", block="did", unit="lines", subject="repo")
    landed = Metric(name="landed", block="did", unit="items")
    found = console_metrics.day_rows("repo-lines", [
        {"day": "2026-01-09", "repo": "a", "lines": 120, "code": 99, "landed": True},
        {"day": "2026-01-09", "repo": "b", "lines": "120", "landed": 3},
        {"day": "2026-01-09", "lines": 7},
        {"day": "2026-02-30", "repo": "a", "lines": 1},
        {"repo": "a", "lines": 1},
        "not a row",
    ], [lines, landed], "r1")
    assert [(item.metric, item.subject, item.day, item.value) for item in found] == [
        ("lines", "a", date(2026, 1, 9), 120.0), ("landed", "", date(2026, 1, 9), 3.0)]


def test_an_event_driven_component_reads_stale_or_unknown_instead_of_its_binding_check(tmp_path: Path) -> None:
    found = rows(tmp_path, {
        "guard.yaml": "component_id: guard\nowning_repo: example\nlifecycle: in-service\ncadence: event_driven\n"
                      "substrate: shared-box\norigin: systemd:x\nstate_from: health\n",
        "health.yaml": "component_id: health\nowning_repo: example\nlifecycle: in-service\ncadence_minutes: 5\n"
                       "substrate: shared-box\norigin: systemd:x\n",
    })
    guard, health = found
    assert (guard.state_from, guard.cadence_minutes, guard.metrics) == ("health", None, ())
    old = Result("health", "attention", "one late", NOW - timedelta(days=3), 5, None)
    assert console_metrics.state(guard, old, NOW) == "attention"
    assert console_metrics.state(health, old, NOW) == "stale"
    assert [row[5] for row in console_metrics.tables(found, {}, [], NOW).component] == ["health", "health"]


def test_a_check_that_could_not_be_read_keeps_no_result_from_an_earlier_run(server: str, tmp_path: Path) -> None:
    found = rows(tmp_path, {
        "a.yaml": "component_id: a\nowning_repo: example\nlifecycle: in-service\nsubstrate: shared-box\n"
                  "origin: systemd:x\ncadence_minutes: 60\n",
        "b.yaml": "component_id: b\nowning_repo: example\nlifecycle: in-service\nsubstrate: shared-box\n"
                  "origin: systemd:y\ncadence_minutes: 60\n",
    })
    now = datetime.now(timezone.utc)
    both = {name: Result(name, "ok", "fine", now, 60, None) for name in ("a", "b")}
    _ = console_metrics.store(server, "console", console_metrics.tables(found, both, [], now))
    _ = console_metrics.store(server, "console", console_metrics.tables(found, {"a": both["a"]}, [], now))
    import psycopg2

    with closing(psycopg2.connect(server)) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT component_id, state FROM console.component_now ORDER BY 1")
        assert cursor.fetchall() == [("a", "ok"), ("b", "unknown")]


def test_an_unreadable_check_keeps_its_last_result(server: str, tmp_path: Path) -> None:
    found = rows(tmp_path, {
        "a.yaml": "component_id: a\nowning_repo: example\nlifecycle: in-service\nsubstrate: shared-box\n"
                  "origin: systemd:x\ncadence_minutes: 60\n",
        "b.yaml": "component_id: b\nowning_repo: example\nlifecycle: in-service\nsubstrate: shared-box\n"
                  "origin: systemd:y\ncadence_minutes: 60\n",
    })
    now = datetime.now(timezone.utc)
    both = {name: Result(name, "ok", "fine", now, 60, None) for name in ("a", "b")}
    _ = console_metrics.store(server, "console", console_metrics.tables(found, both, [], now))
    _ = console_metrics.store(server, "console", console_metrics.tables(found, {"a": both["a"]}, [], now), ["b"])
    import psycopg2

    with closing(psycopg2.connect(server)) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT component_id, state FROM console.component_now ORDER BY 1")
        assert cursor.fetchall() == [("a", "ok"), ("b", "ok")]


@mock_aws
def test_a_record_check_rows_replace_its_last_rows_and_an_unread_check_keeps_them(
    server: str, tmp_path: Path
) -> None:
    """List pages replace snapshots, preserve unreadable checks, retire declarations and keep the caller's time."""
    import psycopg2

    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket=BUCKET)
    _ = client.put_object(Bucket=BUCKET, Key="ops/checks/a/latest.json", Body=json.dumps(
        {"check_id": "a", "status": "ok", "summary": "fine", "ran_at": NOW.isoformat()}).encode())
    found = rows(tmp_path, {
        "page.yaml": "component_id: page\nowning_repo: example\nlifecycle: in-service\n"
                     "substrate: shared-box\norigin: systemd:x\ncadence_minutes: 60\n"
                     "state_from: a\nrecords: true\n",
    })
    assert found[0].records

    def snapshot() -> list[tuple[str, int, dict[str, object], datetime]]:
        with closing(psycopg2.connect(server)) as conn, conn.cursor() as cursor:
            cursor.execute("SELECT check_id, position, row, loaded_at FROM console.check_row ORDER BY 1, 2")
            return cursor.fetchall()

    def load() -> dict[str, str]:
        results, metrics, unreadable, records = console_metrics.read_results(client, BUCKET, found)
        assert metrics == []
        _ = console_metrics.store(server, "console", console_metrics.tables(found, results, metrics, NOW, records),
                                  list(unreadable))
        return unreadable

    _ = client.put_object(Bucket=BUCKET, Key="ops/checks/a/rows.json",
                          Body=json.dumps({"rows": [{"issue": 1}, "skip", {"issue": 2}]}).encode())
    assert load() == {}
    assert snapshot() == [("a", 0, {"issue": 1}, NOW), ("a", 1, {"issue": 2}, NOW)]
    _ = client.put_object(Bucket=BUCKET, Key="ops/checks/a/rows.json",
                          Body=json.dumps({"rows": [{"issue": 2}]}).encode())
    assert load() == {}
    assert snapshot() == [("a", 0, {"issue": 2}, NOW)]
    _ = client.put_object(Bucket=BUCKET, Key="ops/checks/a/rows.json", Body=b"invalid json")
    assert load() == {"a": "JSONDecodeError"}
    assert snapshot() == [("a", 0, {"issue": 2}, NOW)]

    # Even an unreadable check loses its rows once records is no longer declared.
    plain = [console_metrics.Component("page", "Gen", "example", "in-service", 60, "a", ())]
    _ = console_metrics.store(server, "console", console_metrics.tables(plain, {}, [], NOW), ["a"])
    assert snapshot() == []

    # A records-only write must use the supplied time with all three original tables empty.
    _ = console_metrics.store(server, "console", console_metrics.tables([], {}, [], NOW, {"a": [{"issue": 3}]}))
    assert snapshot() == [("a", 0, {"issue": 3}, NOW)]
    _ = client.delete_object(Bucket=BUCKET, Key="ops/checks/a/rows.json")
    results, metrics, unreadable, records = console_metrics.read_results(client, BUCKET, found)
    assert (metrics, unreadable, records) == ([], {}, {"a": []})
    _ = console_metrics.store(server, "console", console_metrics.tables(found, results, metrics, NOW, records))
    assert snapshot() == []
