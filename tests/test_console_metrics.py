"""Each test names the production failure it prevents. All names and figures are invented."""

from __future__ import annotations

import json
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
from botocore.stub import Stubber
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


@mock_aws
def test_a_component_known_only_by_its_alarms_reads_unknown_or_healthier_than_the_worst(tmp_path: Path) -> None:
    cloudwatch = boto3.client("cloudwatch", region_name="us-east-1")
    for name, value in (("fine", "OK"), ("loud", "ALARM"), ("new", "INSUFFICIENT_DATA")):
        cloudwatch.put_metric_alarm(AlarmName=name, MetricName="m", Namespace="n", Period=60, EvaluationPeriods=1,
                                    Threshold=1, ComparisonOperator="GreaterThanThreshold", Statistic="Sum")
        cloudwatch.set_alarm_state(AlarmName=name, StateValue=value, StateReason="test")
    found = rows(tmp_path, {
        f"{name}.yaml": f"component_id: {name}\nowning_repo: example\nlifecycle: in-service\nsubstrate: lambda\n"
                        f"origin: lambda:x\ncadence: event_driven\nalarms: [{alarms}]\n"
        for name, alarms in {"a": "fine", "b": "new, fine, loud", "c": "fine, new", "d": "fine, gone"}.items()
    })
    results, unreadable = console_metrics.read_alarms(lambda: cloudwatch, found, NOW)
    assert {name: result.status for name, result in results.items()} == {
        "a": "ok", "b": "attention", "c": "unknown", "d": "unknown"}
    assert unreadable == {"d": "no alarm gone"}
    # An alarm on a log query comes in a list of its own, and only when it is asked for.
    with Stubber(cloudwatch) as stub:
        stub.add_response("describe_alarms", {"LogAlarms": [{"AlarmName": "fine", "StateValue": "ALARM"}]}, {
            "AlarmNames": ["fine"], "AlarmTypes": ["MetricAlarm", "CompositeAlarm", "LogAlarm"]})
        results, unreadable = console_metrics.read_alarms(lambda: cloudwatch, found[:1], NOW)
    assert (results["a"].status, unreadable) == ("attention", {})


@mock_aws
def test_the_home_page_rows_are_written_when_the_database_write_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket=BUCKET)
    # S3 answers without a region and CloudWatch does not, so the row with an alarm can't be read either.
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("DATABASE_URL", "postgresql://example")
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    client.put_object(Bucket=BUCKET, Key="ops/checks/health/rows.json", Body=b"not JSON")  # leaves only workflows unread
    found = rows(tmp_path, {"a.yaml": "component_id: a\nowning_repo: example\nlifecycle: in-service\n"
                                      "substrate: shared-box\norigin: systemd:x\ncadence_minutes: 60\n",
                            "b.yaml": "component_id: b\nowning_repo: example\nlifecycle: in-service\n"
                                      "substrate: shared-box\norigin: systemd:y\ncadence_minutes: 60\n",
                            "c.yaml": "component_id: c\nowning_repo: example\nlifecycle: in-service\n"
                                      "substrate: lambda\norigin: lambda:z\ncadence: event_driven\nalarms: [loud]\n"})
    result = Result("a", "ok", "fine", NOW, 60, None)

    def refused(*_args: object) -> bool:
        raise OSError("the database is asleep")

    monkeypatch.setattr(console_metrics, "read_registry", lambda *_args: (found, "0" * 40))
    monkeypatch.setattr(console_metrics, "read_results", lambda *_args: ({"a": result}, [], {}))
    monkeypatch.setattr(console_metrics, "store", refused)
    _ = console_metrics.main(["--bucket", BUCKET, "--registry-repo", "example/registry", "--cadence-minutes", "60",
                              "--grace-minutes", "30", "--workflow-check", "health", "--publish"])
    keys = [item["Key"] for item in client.list_objects_v2(Bucket=BUCKET)["Contents"]]
    key = next(name for name in keys if name.endswith("console-metrics/rows.json"))
    written = json.loads(client.get_object(Bucket=BUCKET, Key=key)["Body"].read())["rows"]
    by_id = {row["component_id"]: row for row in written}
    assert by_id["a"]["product"] == "Gen"
    assert by_id["b"]["state"] == "unknown" and by_id["b"]["ran_at"] is None
    assert by_id["a"]["summary"] == "fine"
    assert (by_id["c"]["state"], by_id["c"]["summary"]) == ("unknown", "loud: not read")


@mock_aws
def test_a_failed_release_workflow_reads_unknown_or_hides_behind_an_old_record(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket=BUCKET)
    now = datetime.now(timezone.utc)

    def put(key: str, body: object) -> None:
        client.put_object(Bucket=BUCKET, Key=f"ops/checks/{key}.json", Body=json.dumps(body).encode())

    def record(check_id: str, hours: int) -> dict[str, object]:
        return {"check_id": check_id, "status": "ok", "summary": "its own", "cadence_minutes": 1440,
                "ran_at": (now - timedelta(hours=hours)).isoformat()}

    def graded(hours: int, *names: str) -> dict[str, object]:
        return {"generated_utc": (now - timedelta(hours=hours)).isoformat(), "rows": [
            {"origin": f"example/.github/workflows/{name}.yml", "state": "attention", "detail": "red"} for name in names]}

    found = rows(tmp_path, {f"{name}.yaml": f"component_id: {name}\nowning_repo: example\nlifecycle: in-service\n{more}"
                            for name, more in {
        **{name: f"substrate: github-actions\norigin: example/.github/workflows/{name}.yml\ncadence_minutes: 60\n"
           for name in ("release", "own", "ungraded")},
        "bound": "substrate: github-actions\norigin: example/.github/workflows/bound.yml\ncadence_minutes: 60\n"
                 "state_from: health\n",
        "health": "substrate: shared-box\norigin: systemd:x\ncadence_minutes: 1440\n"}.items()})

    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("DATABASE_URL", server)
    monkeypatch.setattr(console_metrics, "read_registry", lambda *_args: (found, "c" * 40))
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    options = console_metrics.Options(BUCKET, "example/registry", None, "console", "console-metrics", "health", True)

    def shown(read: str = "ok") -> dict[str, str]:
        verdict = {item.key: item for item in console_metrics.measure(options, now)}
        assert verdict["results"].state == read and "wrote 5 components" in verdict["store"].detail, verdict
        import psycopg2

        with closing(psycopg2.connect(server)) as conn, conn.cursor() as cursor:
            cursor.execute("SELECT component_id, state, summary, ran_at FROM console.component_now")
            table = {name: more for name, *more in cursor.fetchall()}
        page = json.loads(client.get_object(Bucket=BUCKET, Key="ops/checks/console-metrics/rows.json")["Body"].read())["rows"]
        assert table == {row["component_id"]: [row["state"], row["summary"], row["ran_at"] and datetime.fromisoformat(row["ran_at"])]
                         for row in page}, "the home page and the database say the same"
        return {name: more[0] for name, more in table.items()}

    put("health/latest", record("health", 10))
    assert shown("unknown")["release"] == "unknown", "a file that isn't there was not read"
    put("health/rows", graded(48, "release"))
    assert shown()["release"] == "stale"
    # Hourly itself, but graded once a day: ten hours is not late.
    put("health/rows", graded(10, "release", "own", "bound"))
    assert shown() == {"release": "attention", "own": "attention", "ungraded": "unknown", "bound": "ok", "health": "ok"}
    # Its own record wins, though it is older than what the check says.
    put("own/latest", record("own", 20))
    assert shown()["own"] == "ok"
    put("health/rows", {"rows": []})
    assert shown("unknown")["release"] == "attention", "the last result stays while the file can't be read"
    client.put_object(Bucket=BUCKET, Key="ops/checks/own/latest.json", Body=b"not JSON")
    assert shown("unknown") == {"release": "attention", "own": "ok", "ungraded": "unknown", "bound": "ok", "health": "ok"}
    # The home page changed and the database missed it, once with a new result and once without the old one, and then
    # the source can't be read: neither may leave the database with what the page no longer shows.
    for key, body, name, state in (("own/latest", {**record("own", 1), "status": "error", "run_id": "r9"}, "own", "error"),
                                   ("health/rows", graded(1, "ungraded"), "release", "unknown")):
        put(key, body)
        monkeypatch.setenv("DATABASE_URL", "postgresql://127.0.0.1:1/none")
        assert {item.key: item.state for item in console_metrics.measure(options, now)}["store"] == "unknown"
        monkeypatch.setenv("DATABASE_URL", server)
        client.put_object(Bucket=BUCKET, Key=f"ops/checks/{key}.json", Body=b"not JSON")
        assert shown("unknown")[name] == state
    put("own/latest", record("own", 5))
    assert shown("unknown")["own"] == "ok", "a file that went back in time counts on both"
    client.put_object(Bucket=BUCKET, Key="ops/checks/console-metrics/rows.json", Body=b"not JSON")
    assert {item.key: item.state for item in console_metrics.measure(options, now)}["store"] == "unknown"


def _units(taken: datetime, *units: dict[str, object]) -> dict[str, object]:
    return {"generated_utc": taken.isoformat(), "host": {"vcpus": 2, "load_1m": None, "mem_available_bytes": None},
            "rows": [{"kind": str(u["unit"]).rsplit(".", 1)[1], "active_state": "inactive", "result": "success",
                      "started_by": None, "changed": (taken - timedelta(hours=1)).isoformat(), "last_trigger": None,
                      **u} for u in units]}


@mock_aws
def test_a_trading_box_unit_reads_its_own_run_and_never_fresh_from_a_stopped_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """strategy#80: 14 trading-box units showed no result. A timer that stopped weeks ago must not read fresh from the
    snapshot's time, a failed oneshot behind a timer must read failed, and an absent unit stays unknown."""
    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket=BUCKET)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    week_ago = NOW - timedelta(days=7)
    client.put_object(Bucket=BUCKET, Key="ops/checks/trading-box-units/units.json", Body=json.dumps(_units(
        NOW - timedelta(minutes=10),
        {"unit": "daily.timer", "active_state": "active", "last_trigger": (NOW - timedelta(hours=3)).isoformat()},
        {"unit": "daily.service", "started_by": ["daily.timer"]},
        {"unit": "stale.timer", "active_state": "active", "last_trigger": week_ago.isoformat()},
        {"unit": "stale.service", "started_by": ["stale.timer"]},
        {"unit": "stopped.timer", "active_state": "inactive", "last_trigger": (NOW - timedelta(hours=3)).isoformat()},
        {"unit": "stopped.service", "started_by": ["stopped.timer"]},
        {"unit": "broken.timer", "active_state": "active", "last_trigger": (NOW - timedelta(hours=3)).isoformat()},
        {"unit": "broken.service", "started_by": ["broken.timer"], "active_state": "failed", "result": "exit-code"},
        {"unit": "never.timer", "active_state": "active"},
        {"unit": "never.service", "started_by": ["never.timer"]},
        {"unit": "gateway.service", "active_state": "active"},
        {"unit": "alert.service", "changed": (NOW - timedelta(hours=1)).isoformat()},
        {"unit": "own.timer", "active_state": "inactive"},
        # The box restarted since yesterday's failed run: systemd forgot the result, the persistent timer did not.
        {"unit": "restarted.timer", "active_state": "active", "last_trigger": (NOW - timedelta(hours=20)).isoformat()},
        {"unit": "restarted.service", "started_by": ["restarted.timer"], "changed": None},
    )).encode())
    client.put_object(Bucket=BUCKET, Key="ops/checks/console-metrics/rows.json", Body=json.dumps({"rows": [
        {"check_id": f"trading-box-units/{unit}", "status": "error", "summary": "failed yesterday",
         "ran_at": (NOW - timedelta(hours=20)).isoformat(), "cadence_minutes": None, "run_id": None}
        for unit in ("restarted.timer", "absent.timer")]}).encode())
    client.put_object(Bucket=BUCKET, Key="ops/checks/own/latest.json", Body=json.dumps({
        "check_id": "own", "status": "ok", "summary": "its own", "ran_at": week_ago.isoformat()}).encode())
    box = "substrate: ec2-always-on\nowning_repo: example\nlifecycle: in-service\n"
    found = rows(tmp_path, {
        **{f"{n}.yaml": f"component_id: {n}\n{box}origin: systemd:{n}.timer\ncadence_minutes: 1440\n"
           for n in ("daily", "stale", "stopped", "broken", "never", "absent", "own", "restarted")},
        "gateway.yaml": f"component_id: gateway\n{box}origin: systemd:gateway.service\ncadence: event_driven\n",
        "alert.yaml": f"component_id: alert\n{box}origin: systemd:alert.service\ncadence: event_driven\n",
        "shared.yaml": "component_id: shared\nsubstrate: shared-box\nowning_repo: example\nlifecycle: in-service\n"
                       "origin: systemd:daily.timer\ncadence_minutes: 1440\n",
    })
    options = console_metrics.Options(BUCKET, "example/registry", None, "console", "console-metrics", None, False,
                                      units_checks={"ec2-always-on": "trading-box-units"})
    read = console_metrics._read_all(options, client, lambda _name: None, found, NOW)  # pyright: ignore[reportPrivateUsage]
    states = {item.component_id: console_metrics.state(item, read.shown.get(item.state_from), NOW)
              for item in read.components}
    assert states == {
        "daily": "ok", "stale": "stale", "stopped": "error", "broken": "error", "never": "unknown",
        "absent": "error",  # the snapshot can't tell, so its last shown result stays and ages
        "restarted": "error",  # not "ok" from a forgotten result after a restart
        "gateway": "ok", "alert": "ok",
        "own": "stale",  # its own result wins, though the snapshot would call its timer stopped
        "shared": "unknown",  # another substrate: the trading box's snapshot does not speak for it
    }
    assert read.shown["trading-box-units/daily.timer"].ran_at == NOW - timedelta(hours=3), "the timer's trigger"
    assert {item.component_id: item.state_from for item in read.components}["own"] == "own"


@mock_aws
def test_an_unreadable_units_snapshot_is_named_and_reads_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket=BUCKET)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    found = rows(tmp_path, {"a.yaml": "component_id: a\nsubstrate: ec2-always-on\nowning_repo: example\n"
                                      "lifecycle: in-service\norigin: systemd:a.timer\ncadence_minutes: 1440\n"})
    options = console_metrics.Options(BUCKET, "example/registry", None, "console", "console-metrics", None, False,
                                      units_checks={"ec2-always-on": "trading-box-units"})
    read = console_metrics._read_all(options, client, lambda _name: None, found, NOW)  # pyright: ignore[reportPrivateUsage]
    assert read.unreadable == {"trading-box-units/units.json": "FileNotFoundError"}
    assert console_metrics.state(read.components[0], read.shown.get(read.components[0].state_from), NOW) == "unknown"
