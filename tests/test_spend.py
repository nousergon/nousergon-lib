"""The spend monitor. Each test names the production failure it catches. All names and figures are invented."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
import pytest
import requests
from botocore.exceptions import ClientError
from moto import mock_aws
from pydantic import ValidationError

from nousergon_lib.spend import monitor
from nousergon_lib.spend.grade import project
from nousergon_lib.spend.meters import DEEPINFRA_USAGE_URL
from nousergon_lib.spend.models import SpendConfig, safe_reason
from nousergon_lib.spend.publish import DocumentStore

NOW = datetime(2031, 12, 14, 15, tzinfo=timezone.utc)
CONFIG = {
    "mode": "live",
    "document": "s3://example-bucket/spend/",
    "checks_bucket": "example-checks",
    "cadence_minutes": 60,
    "sources": [
        {"meter": "deepinfra", "line": "models", "secret": "/example/KEY", "budget_usd": 20.0, "max_unread_hours": 3},
        {"meter": "fixed", "line": "plan", "monthly_usd": 17.0},
        {"meter": "none", "line": "manual", "why": "no billing API"},
    ],
}


class S3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.missing = "NoSuchKey"
        self.read_only = False

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, io.BytesIO]:
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": self.missing}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:
        if self.read_only:
            raise ClientError({"Error": {"Code": "SlowDown"}}, "PutObject")
        self.objects[Key] = Body


class World:
    """The outside of the monitor: DeepInfra's answer, the bucket and the check records."""

    def __init__(self) -> None:
        self.s3, self.status, self.body = S3(), 200, b""
        self.requests: list[requests.PreparedRequest] = []
        self.checks: dict[str, dict] = {}
        self.checks_down = False

    def send(self, _session: requests.Session, request: requests.PreparedRequest, **_: object) -> requests.Response:
        self.requests.append(request)
        response = requests.Response()
        response.status_code, response._content = self.status, self.body
        return response

    def emit(self, envelope: dict, *, bucket: str) -> str | None:
        assert bucket == "example-checks"
        self.checks[envelope["check_id"]] = envelope
        return None if self.checks_down else "s3://example-checks/envelope"

    def run(self, now: datetime, cents: object = None, mode: str = "live", period: str = "") -> int:
        """One run in which DeepInfra bills ``cents``, or refuses the key when that is ``None``."""
        self.status = 401 if cents is None else 200
        month = {"period": period or now.strftime("%Y.%m"), "total_cost": cents, "items": []}
        self.body = json.dumps({"months": [month]}).encode()
        config = SpendConfig.model_validate({**CONFIG, "mode": mode})
        return monitor.run(config, DocumentStore(config, self.s3), now, "run-1", lambda name: f"value-of-{name}")

    @property
    def check(self) -> dict:
        return self.checks["spend-monitor"]

    def details(self) -> str:
        return " | ".join(finding["detail"] for finding in self.check["findings"])

    def document(self, period: str = "2031-12") -> dict:
        return json.loads(self.s3.objects[f"spend/{period}.json"])


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    world = World()
    monkeypatch.setattr(requests.Session, "send", lambda session, request, **k: world.send(session, request, **k))
    monkeypatch.setattr(monitor.fleet_check_result, "emit", world.emit)
    return world


def praxis_spend(doc: dict, provider: str, now: datetime) -> tuple[float, str] | None:
    """The admission rule of the document's main reader, praxis ``budget.rollup_meter``: the row's
    spend and its age stamp, or ``None`` for unknown, which admits nothing."""
    row = next((r for r in doc["providers"] if r["key"] == provider), None)
    if doc["period"] != now.strftime("%Y-%m") or row is None or row["status"] != "ok":
        return None
    assert type(row["mtd_cost_usd"]) in (int, float) and isinstance(doc["as_of"], str)
    return row["mtd_cost_usd"], doc["as_of"]


def test_deepinfra_cents_reach_the_reader_as_dollars_with_the_run_time(world: World) -> None:
    assert world.run(NOW, 283) == 0
    assert praxis_spend(world.document(), "models", NOW) == (2.83, "2031-12-14T15:00:00Z")
    assert world.requests[0].url == f"{DEEPINFRA_USAGE_URL}?from=2031.12"
    assert world.requests[0].headers["Authorization"] == "Bearer value-of-/example/KEY"


@pytest.mark.parametrize("answer", [
    {}, {"cents": "283"}, {"cents": 2.5}, {"cents": True}, {"cents": -1}, {"cents": 283, "period": "2031.11"},
])
def test_a_failed_read_after_a_good_one_is_unknown_not_zero_and_not_the_old_figure(world: World, answer: dict) -> None:
    world.run(NOW, 283)
    assert world.run(NOW + timedelta(hours=1), **answer) == 0
    assert praxis_spend(world.document(), "models", NOW) is None
    row = world.document()["providers"][0]
    assert (row["status"], row["mtd_cost_usd"], row["verdict"]) == ("error", None, "unknown")
    assert "value-of" not in json.dumps(row)


def test_a_line_that_was_not_measured_never_reads_as_ok(world: World) -> None:
    world.run(NOW, 283)
    assert [r["status"] for r in world.document()["providers"]] == ["ok", "fixed", "unmetered"]


def test_shadow_does_not_touch_the_live_document_or_check(world: World) -> None:
    world.run(NOW, 100)
    live, check = world.document(), world.check
    assert world.run(NOW + timedelta(hours=1), 2100, mode="shadow") == 0
    assert (world.document(), world.check) == (live, check)
    assert world.document("shadow/2031-12")["providers"][0]["verdict"] == "over now"
    assert world.checks["spend-monitor-shadow"]["status"] == "attention"


@pytest.mark.parametrize("key", ["2031-12", "2031-11"])
@pytest.mark.parametrize("change", [
    {"period": "2031-10"}, {"mode": "shadow"}, {"providers": None}, {"as_of": "2031-11-14T15:00:00"},
    {"as_of": "2032-01-14T15:00:00Z"},
])
def test_a_refused_document_is_left_alone_and_does_not_hide_an_over_budget_line(
    world: World, key: str, change: dict[str, object]
) -> None:
    world.run(NOW, 283)
    stored = json.dumps({**world.document(), "period": key, **change}).encode()
    world.s3.objects = {f"spend/{key}.json": stored}
    assert world.run(NOW + timedelta(hours=1), 2100) == 1
    assert world.s3.objects == {f"spend/{key}.json": stored}
    assert world.check["status"] == "error" and "over now: $21.00 of $20.00" in world.details()


@pytest.mark.parametrize("at", ["2031-12-14T15:00:00", "2032-01-14T15:00:00Z"])
def test_a_last_reading_without_a_zone_or_from_the_future_is_refused(world: World, at: str) -> None:
    world.run(NOW, 283)
    document = world.document()
    document["providers"][0]["last_read"]["at"] = at
    world.s3.objects = {"spend/2031-12.json": json.dumps(document).encode()}
    assert world.run(NOW + timedelta(hours=1)) == 1
    assert "stored document is refused" in world.check["summary"]


def test_a_failed_write_does_not_hide_an_over_budget_line(world: World) -> None:
    world.s3.read_only = True
    assert world.run(NOW, 2100) == 1
    assert world.check["status"] == "error"
    assert "over now: $21.00 of $20.00" in world.details() and "was not written" in world.details()


def test_a_blind_hour_does_not_make_an_over_budget_line_look_recovered(world: World) -> None:
    world.run(NOW, 2100)
    for hour in range(1, 6):
        assert world.run(NOW + timedelta(hours=hour)) == 0
        assert world.check["status"] == "attention" and "over now: $21.00 of $20.00" in world.details()
    assert "spend unknown, not read since 2031-12-14 15:00 UTC" in world.details()


def test_a_blind_meter_needs_a_person_only_after_its_limit_even_across_a_month_end(world: World) -> None:
    start = datetime(2031, 12, 31, 22, tzinfo=timezone.utc)
    seen: list[str] = []
    for hour, cents in enumerate([1900, None, None, None, None, 10, None]):
        world.run(start + timedelta(hours=hour), cents)
        seen.append(world.check["status"])
    assert seen == ["ok", "ok", "ok", "ok", "attention", "ok", "ok"]
    assert "1 unread" in world.check["summary"]


def test_a_line_that_was_never_read_needs_a_person_at_once(world: World) -> None:
    assert world.run(NOW) == 0
    assert world.check["status"] == "attention"
    assert "no good reading on record (read failed: HTTP 401" in world.details()


def test_a_new_month_clears_an_over_budget_line(world: World) -> None:
    world.run(NOW, 2100)
    world.run(datetime(2032, 1, 1, tzinfo=timezone.utc), 10)
    assert (world.check["status"], world.check["findings"]) == ("ok", [])


def test_every_run_publishes_when_it_ran_so_a_stopped_monitor_goes_stale(world: World) -> None:
    assert world.run(NOW, 283) == 0
    assert (world.check["ran_at"], world.check["cadence_minutes"]) == (NOW.isoformat(), 60)


def test_a_run_that_cannot_report_or_list_its_bucket_fails(world: World) -> None:
    world.checks_down = True
    assert world.run(NOW, 283) == 1
    world.checks_down, world.s3.missing, world.s3.objects = False, "AccessDenied", {}
    assert world.run(NOW, 283) == 1
    assert world.s3.objects == {}
    assert "could not be read: AccessDenied" in world.check["summary"]


def test_a_forecast_uses_the_time_of_the_reading_and_needs_a_full_day() -> None:
    assert project(5.0, datetime(2031, 12, 1, 23, tzinfo=timezone.utc)) is None
    assert project(3.0, datetime(2031, 12, 2, 12, tzinfo=timezone.utc)) == 62.0


@pytest.mark.parametrize("source", [
    {"meter": "fixed", "line": "models", "monthly_usd": 1.0},
    {"meter": "fixed", "line": "other", "monthly_usd": float("nan")},
    {"meter": "fixed", "line": "other", "monthly_usd": 1.0, "budget": 2.0},
    {"meter": "unheard-of", "line": "other"},
])
def test_a_config_mistake_is_refused_not_ignored(source: dict) -> None:
    with pytest.raises(ValidationError):
        SpendConfig.model_validate({**CONFIG, "sources": [*CONFIG["sources"], source]})


@pytest.mark.parametrize(("text", "reason"), [
    ("mode: sample-secret\n", "mode: literal_error"),
    ("sources: [{meter: fixed, line: plan, monthly_usd: sample-secret}]\n", "sources.0.fixed.monthly_usd: float_type"),
    ("mode: live\nmode: sample-secret\n", "DuplicateKeyError at line"),
    ("mode: 'sample-secret\n", "ScannerError at line"),
    ("sample-secret", "top level: model_type"),
    ("sample-secret: 1\n", "top level: extra_forbidden"),
    ("sources: [{meter: fixed, line: plan, monthly_usd: 1.0, sample-secret: 1}]\n", "sources.0.fixed: extra_forbidden"),
    ("a: " + "[" * 5000, "RecursionError"),
])
def test_a_refused_config_names_the_place_and_never_the_value(
    text: str, reason: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    assert monitor.main(["--config", str(path)]) == 1
    output = "".join(capsys.readouterr())
    assert reason in output and "sample-secret" not in output and "Traceback" not in output


@pytest.mark.parametrize(("sources", "reason"), [
    (CONFIG["sources"][1:], "no_metered_line"), ([CONFIG["sources"][0]] * 2, "line_configured_twice"),
])
def test_a_config_that_measures_nothing_or_repeats_a_line_is_refused(sources: list[object], reason: str) -> None:
    with pytest.raises(ValidationError) as refused:
        SpendConfig.model_validate({**CONFIG, "sources": sources})
    assert safe_reason(refused.value) == f"top level: {reason}"


def test_the_command_runs_from_a_yaml_file_and_reads_the_key_by_its_full_parameter_name(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(json.dumps({**CONFIG, "mode": "shadow"}))
    world.body = json.dumps({"months": []}).encode()
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    with mock_aws():
        s3, ssm = boto3.client("s3", "us-east-1"), boto3.client("ssm", "us-east-1")
        s3.create_bucket(Bucket="example-bucket")
        ssm.put_parameter(Name="/example/KEY", Value="sample", Type="SecureString")
        assert monitor.main(["--config", str(path)]) == 0
        assert monitor.main(["--config", str(path)]) == 0
        (stored,) = s3.list_objects_v2(Bucket="example-bucket", Prefix="spend/shadow/")["Contents"]
        row = json.loads(s3.get_object(Bucket="example-bucket", Key=stored["Key"])["Body"].read())["providers"][0]
    assert "0 times" in row["error"] and world.requests[0].headers["Authorization"] == "Bearer sample"
