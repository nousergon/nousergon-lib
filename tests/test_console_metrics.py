"""Each test names the production failure it prevents. All names and figures are invented."""

from __future__ import annotations

import json
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast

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
    monkeypatch.setattr(console_metrics, "read_results", lambda *_args: ({}, [], {"a": "ValidationError"}, []))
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


def workflow_rows(tmp_path: Path, file: str) -> list[console_metrics.Component]:
    """The components of one registry folder, holding one GitHub Actions workflow."""
    text = ("component_id: release\nowning_repo: example\nlifecycle: in-service\nsubstrate: github-actions\n"
            f"origin: example/.github/workflows/{file}\ncadence_minutes: 60\n")
    return rows(tmp_path, {"release.yaml": text})


def put(client: object, key: str, document: object) -> None:
    client.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(document).encode())  # type: ignore[attr-defined]


def workflow_latest(state: str, cadence: int = 1440, ran_at: datetime = NOW) -> dict[str, object]:
    return {"check_id": "workflow-health", "status": state, "summary": "the worst of the workflows",
            "ran_at": ran_at.isoformat(), "cadence_minutes": cadence}


def workflow_row(state: str = "attention", detail: str = "failing: 2 of the newest 3 scheduled runs failed") -> dict:
    return {"generated_utc": NOW.isoformat(),
            "rows": [{"origin": "example/.github/workflows/release.yml", "state": state, "detail": detail}]}


@mock_aws
def test_a_workflow_whose_release_failed_is_shown_as_attention_not_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket=BUCKET)
    put(client, "ops/checks/workflow-health/latest.json", workflow_latest("attention"))
    put(client, "ops/checks/workflow-health/rows.json", workflow_row())
    found = workflow_rows(tmp_path, "release.yml")
    results, _, unreadable, from_workflow = console_metrics.read_results(
        client, BUCKET, found, "workflow-health")
    assert unreadable == {}
    assert from_workflow == ["release"]
    release = results["release"]
    assert (release.status, release.summary, release.cadence_minutes, release.run_id) == (
        "attention", "failing: 2 of the newest 3 scheduled runs failed", 1440, None)
    assert release.ran_at == NOW
    assert console_metrics.state(found[0], release, NOW) == "attention"
    assert console_metrics.tables(found, results, [], NOW).check_result == [
        ("release", "attention", release.summary, NOW, 1440, None, NOW)]


@mock_aws
def test_a_components_own_record_is_not_replaced_by_the_workflow_check_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket=BUCKET)
    put(client, "ops/checks/workflow-health/latest.json", workflow_latest("attention"))
    put(client, "ops/checks/workflow-health/rows.json", workflow_row())
    oldest = NOW - timedelta(days=40)
    put(client, "ops/checks/release/latest.json",
        {"check_id": "release", "status": "ok", "summary": "its own, much older", "ran_at": oldest.isoformat(),
         "cadence_minutes": 60, "run_id": "r1"})
    found = workflow_rows(tmp_path, "release.yml")
    results, _, unreadable, from_workflow = console_metrics.read_results(
        client, BUCKET, found, "workflow-health")
    assert unreadable == {}
    assert from_workflow == []
    own = results["release"]
    assert (own.status, own.summary, own.run_id, own.ran_at) == ("ok", "its own, much older", "r1", oldest)


@mock_aws
def test_a_workflow_with_no_row_stays_unknown(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket=BUCKET)
    put(client, "ops/checks/workflow-health/latest.json", workflow_latest("attention"))
    put(client, "ops/checks/workflow-health/rows.json", workflow_row())
    found = workflow_rows(tmp_path, "another.yml")
    results, _, unreadable, from_workflow = console_metrics.read_results(
        client, BUCKET, found, "workflow-health")
    assert unreadable == {}
    assert from_workflow == []
    assert console_metrics.state(found[0], results.get("release"), NOW) == "unknown"


def test_an_hourly_workflow_from_a_daily_check_is_stale_after_two_days_not_one(tmp_path: Path) -> None:
    found = workflow_rows(tmp_path, "release.yml")
    daily = Result("release", "ok", "fine", NOW - timedelta(hours=10), 1440, None)
    two_days = Result("release", "ok", "fine", NOW - timedelta(days=2), 1440, None)
    assert console_metrics.state(found[0], daily, NOW) == "ok"
    assert console_metrics.state(found[0], two_days, NOW) == "stale"
    # A result that states no cadence of its own is held to the component's, as before.
    assert console_metrics.state(found[0], Result("release", "ok", "fine", NOW - timedelta(hours=2), None, None),
                                 NOW) == "ok"
    assert console_metrics.state(found[0], Result("release", "ok", "fine", NOW - timedelta(hours=10), None, None),
                                 NOW) == "stale"


def test_the_view_and_the_function_agree_on_a_daily_result_of_an_hourly_workflow(server: str, tmp_path: Path) -> None:
    """A workflow that runs hourly and is graded daily must not read stale all day, in SQL or in ``state``."""
    found = workflow_rows(tmp_path, "release.yml")
    release = found[0]
    now = datetime.now(timezone.utc)
    import psycopg2

    def shown(age: timedelta) -> tuple[str, str]:
        ran_at = now - age
        result = Result("release", "ok", "fine", ran_at, 1440, None)
        _ = console_metrics.store(server, "console", console_metrics.tables(found, {"release": result}, [], now))
        with closing(psycopg2.connect(server)) as conn, conn.cursor() as cursor:
            cursor.execute("SELECT state FROM console.component_now WHERE component_id = 'release'")
            return cast("tuple[str]", cursor.fetchone())[0], console_metrics.state(release, result, now)

    assert shown(timedelta(hours=10)) == ("ok", "ok")
    assert shown(timedelta(days=2)) == ("stale", "stale")


@mock_aws
def test_a_rows_file_of_another_shape_counts_as_one_check_that_could_not_be_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket=BUCKET)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("DATABASE_URL", "postgresql://example")
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    put(client, "ops/checks/workflow-health/latest.json", workflow_latest("attention"))
    put(client, "ops/checks/workflow-health/rows.json", {"rows": [{"origin": "x", "state": "ok"}]})
    found = workflow_rows(tmp_path, "release.yml")
    written: list[list[str]] = []

    def stored(_url: str, _schema: str, _rows: object, kept: list[str]) -> bool:
        written.append(kept)
        return True

    original = console_metrics.read_results

    def read(*_args: object) -> object:
        return original(client, BUCKET, found, "workflow-health")

    monkeypatch.setattr(console_metrics, "read_registry", lambda *_args: (found, "0" * 40))
    monkeypatch.setattr(console_metrics, "read_results", read)
    monkeypatch.setattr(console_metrics, "store", stored)
    code = console_metrics.main(["--bucket", BUCKET, "--registry-repo", "example/registry", "--workflow-check",
                                 "workflow-health", "--cadence-minutes", "60", "--grace-minutes", "30", "--publish"])
    assert code == 1
    # Nothing of the workflow check is written, and its last result is kept rather than dropped.
    assert written == [["workflow-health"]]
    record = json.loads(client.get_object(Bucket=BUCKET, Key="ops/checks/console-metrics/latest.json")["Body"].read())
    results = next(item["detail"] for item in record["findings"] if item["key"] == "results")
    assert "1 checks could not be read: workflow-health (ValidationError)" in results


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
