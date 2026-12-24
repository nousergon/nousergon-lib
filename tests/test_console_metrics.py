"""Each test names the production failure it prevents. All names and figures are invented."""

from __future__ import annotations

import json
from contextlib import closing
from dataclasses import replace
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


def workflow_components(tmp_path: Path) -> list[console_metrics.Component]:
    return rows(tmp_path, {"release.yaml": (
        "component_id: release\nowning_repo: example\nlifecycle: in-service\nsubstrate: github-actions\n"
        "origin: example/.github/workflows/release.yml\ncadence_minutes: 60\n")})


def workflow_client(now: datetime = NOW):
    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket=BUCKET)
    client.put_object(Bucket=BUCKET, Key="ops/checks/workflow-health/latest.json", Body=json.dumps({
        "check_id": "workflow-health", "status": "attention", "summary": "one failed",
        "ran_at": now.isoformat(), "cadence_minutes": 1440}))
    client.put_object(Bucket=BUCKET, Key="ops/checks/workflow-health/rows.json", Body=json.dumps({
        "generated_utc": now.isoformat(), "rows": [{"origin": "example/.github/workflows/release.yml",
        "state": "attention", "detail": "failing: release failed"}]}))
    return client


@mock_aws
def test_a_workflow_whose_release_failed_is_shown_as_attention_not_unknown(tmp_path: Path) -> None:
    client = workflow_client()
    found = workflow_components(tmp_path)
    results, metrics, unreadable = console_metrics.read_results(client, BUCKET, found, "workflow-health")
    assert not metrics and not unreadable
    result = results["release"]
    assert (result.status, result.summary, result.ran_at, result.cadence_minutes, result.run_id) == (
        "attention", "failing: release failed", NOW, 1440, None)
    assert console_metrics.state(found[0], result, NOW) == "attention"
    assert console_metrics.tables(found, results, [], NOW).check_result == [
        ("release", "attention", "failing: release failed", NOW, 1440, None, NOW)]
    assert console_metrics.read_results(client, BUCKET, found)[0] == {}


@mock_aws
@pytest.mark.parametrize("excluded", ["origin", "substrate", "binding", "self_binding", "missing_rows"])
def test_a_workflow_without_a_matching_eligible_row_stays_unknown(tmp_path: Path, excluded: str) -> None:
    client = workflow_client()
    component = workflow_components(tmp_path)[0]
    if excluded == "origin":
        component = replace(component, origin="example/.github/workflows/other.yml")
    elif excluded == "substrate":
        component = replace(component, substrate="shared-box")
    elif excluded in ("binding", "self_binding"):
        component = replace(component, explicit_state_from=True,
                            state_from="other" if excluded == "binding" else "release")
    else:
        client.delete_object(Bucket=BUCKET, Key="ops/checks/workflow-health/rows.json")
    results, _, unreadable = console_metrics.read_results(client, BUCKET, [component], "workflow-health")
    assert results == {} and unreadable == {}
    assert console_metrics.state(component, None, NOW) == "unknown"


@mock_aws
def test_an_older_own_record_replaces_a_stored_workflow_result(server: str, tmp_path: Path) -> None:
    import psycopg2

    now = datetime.now(timezone.utc)
    client = workflow_client(now)
    found = workflow_components(tmp_path)
    results, _, _ = console_metrics.read_results(client, BUCKET, found, "workflow-health")
    previous = console_metrics.tables(found, results, [], now - timedelta(seconds=1))
    console_metrics.store(server, "console", previous)
    own_time = now - timedelta(hours=1)
    client.put_object(Bucket=BUCKET, Key="ops/checks/release/latest.json", Body=json.dumps({
        "check_id": "release", "status": "ok", "summary": "own record", "ran_at": own_time.isoformat(),
        "cadence_minutes": 60}))
    results, _, unreadable = console_metrics.read_results(client, BUCKET, found, "workflow-health")
    assert not unreadable and not results["release"].from_workflow
    for _ in range(2):
        console_metrics.store(server, "console", console_metrics.tables(found, results, [], now))
    console_metrics.store(server, "console", previous)
    with closing(psycopg2.connect(server)) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT state, summary, ran_at FROM console.component_now WHERE component_id = 'release'")
        assert cursor.fetchone() == ("ok", "own record", own_time)


@mock_aws
@pytest.mark.parametrize("body", ['{"rows": []}', '{"generated_utc": "bad", "rows": []}', '{broken'])
def test_an_unreadable_workflow_file_writes_no_result_and_preserves_stored_components(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    import psycopg2

    now = datetime.now(timezone.utc)
    client = workflow_client(now - timedelta(days=2))
    found = workflow_components(tmp_path)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("DATABASE_URL", server)
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    monkeypatch.setattr(console_metrics, "read_registry", lambda *_args: (found, "0" * 40))
    options = console_metrics.Options(BUCKET, "example/registry", None, "console", "console-metrics", True,
                                      "workflow-health")
    measured = console_metrics.measure(options, now)
    assert "1 took their state from workflow-health" in measured[1].detail
    client.put_object(Bucket=BUCKET, Key="ops/checks/workflow-health/rows.json", Body=body)
    results, metrics, unreadable = console_metrics.read_results(client, BUCKET, found, "workflow-health")
    assert not results and not metrics and list(unreadable) == ["workflow-health"]
    code = console_metrics.main(["--bucket", BUCKET, "--registry-repo", "example/registry", "--workflow-check",
                                 "workflow-health", "--cadence-minutes", "60", "--grace-minutes", "30", "--publish"])
    assert code == 1
    record = json.loads(client.get_object(Bucket=BUCKET, Key="ops/checks/console-metrics/latest.json")["Body"].read())
    detail = next(item["detail"] for item in record["findings"] if item["key"] == "results")
    assert "1 checks could not be read: workflow-health" in detail
    with closing(psycopg2.connect(server)) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT state, result_status FROM console.component_now WHERE component_id = 'release'")
        assert cursor.fetchone() == ("stale", "attention")
    client.delete_object(Bucket=BUCKET, Key="ops/checks/workflow-health/rows.json")
    console_metrics.measure(options, now + timedelta(seconds=1))
    with closing(psycopg2.connect(server)) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT state FROM console.component_now WHERE component_id = 'release'")
        assert cursor.fetchone() == ("unknown",)


@mock_aws
def test_an_unreadable_own_file_does_not_fall_back_to_workflow_health(tmp_path: Path) -> None:
    client = workflow_client()
    client.put_object(Bucket=BUCKET, Key="ops/checks/release/latest.json", Body="{broken")
    results, _, unreadable = console_metrics.read_results(
        client, BUCKET, workflow_components(tmp_path), "workflow-health")
    assert results == {} and list(unreadable) == ["release"]


@pytest.mark.parametrize(("age", "cadence", "expected"), [
    (timedelta(hours=10), 1440, "ok"), (timedelta(days=2), 1440, "stale"),
    (timedelta(hours=10), None, "stale"), (timedelta(hours=2), None, "ok"),
])
def test_hourly_workflow_staleness_agrees_with_sql_for_a_daily_check(
    server: str, tmp_path: Path, age: timedelta, cadence: int | None, expected: str
) -> None:
    import psycopg2

    now = datetime.now(timezone.utc)
    found = workflow_components(tmp_path)
    result = Result("release", "ok", "fine", now - age, cadence, None, snapshot=True)
    console_metrics.store(server, "console", console_metrics.tables(found, {"release": result}, [], now))
    assert console_metrics.state(found[0], result, now) == expected
    with closing(psycopg2.connect(server)) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT state FROM console.component_now WHERE component_id = 'release'")
        assert cursor.fetchone() == (expected,)
    assert console_metrics.state(replace(found[0], cadence_minutes=None), result, now) == "ok"
