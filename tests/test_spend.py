"""The spend monitor. Each test names the production failure it catches. All names and figures are invented."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
import requests
from botocore.exceptions import ClientError
from moto import mock_aws
from pydantic import ValidationError

from nousergon_lib.spend import monitor
from nousergon_lib.spend.grade import project
from nousergon_lib.spend.meters import DEEPINFRA_USAGE_URL
from nousergon_lib.spend.models import SpendConfig
from nousergon_lib.spend.publish import DocumentStore

NOW = datetime(2031, 12, 14, 15, tzinfo=timezone.utc)
CONFIG = {
    "mode": "live",
    "document": "s3://example-bucket/spend/",
    "checks_bucket": "example-checks",
    "cadence_minutes": 60,
    "sources": [
        {"meter": "deepinfra", "line": "models", "secret": "/example/KEY", "budget_usd": 20.0, "page_after_hours": 3},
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
    """The outside of the monitor: DeepInfra's answer, the bucket and the alert channel."""

    def __init__(self) -> None:
        self.s3, self.status, self.body = S3(), 200, b""
        self.requests: list[requests.PreparedRequest] = []
        self.pages: dict[str, str] = {}
        self.channel_down = False
        self.checks: dict[str, dict] = {}
        self.checks_down = False

    def send(self, _session: requests.Session, request: requests.PreparedRequest, **_: object) -> requests.Response:
        self.requests.append(request)
        response = requests.Response()
        response.status_code, response._content = self.status, self.body
        return response

    def publish(self, message: str, *, dedup_key: str, dedup_window_min: int | None, **_: object) -> SimpleNamespace:
        """krepis.alerts.publish: a delivered key is marked, for ever when the window is None."""
        assert dedup_window_min is None
        repeat = dedup_key in self.pages
        if not self.channel_down:
            self.pages.setdefault(dedup_key, message)
        return SimpleNamespace(any_ok=repeat or not self.channel_down, dedup_skipped=repeat)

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

    def document(self, period: str = "2031-12") -> dict:
        return json.loads(self.s3.objects[f"spend/{period}.json"])


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    world = World()
    monkeypatch.setattr(requests.Session, "send", lambda session, request, **k: world.send(session, request, **k))
    monkeypatch.setattr(monitor.alerts, "publish", world.publish)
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


def test_shadow_neither_pages_nor_touches_the_live_document_or_check(world: World) -> None:
    world.run(NOW, 100)
    live, check = world.document(), world.checks["spend-monitor"]
    assert world.run(NOW + timedelta(hours=1), 2100, mode="shadow") == 0
    assert (world.document(), world.checks["spend-monitor"], world.pages) == (live, check, {})
    assert world.document("shadow/2031-12")["providers"][0]["verdict"] == "over now"
    assert world.checks["spend-monitor-shadow"]["status"] == "attention"


@pytest.mark.parametrize("key", ["2031-12", "2031-11"])
@pytest.mark.parametrize("change", [{"period": "2031-10"}, {"mode": "shadow"}, {"providers": None}])
def test_a_document_that_is_not_what_its_key_says_is_refused_not_carried_on(
    world: World, key: str, change: dict[str, object]
) -> None:
    world.run(NOW, 283)
    stored = json.dumps({**world.document(), "period": key, **change}).encode()
    world.s3.objects = {f"spend/{key}.json": stored}
    assert world.run(NOW + timedelta(hours=1), 300) == 1
    assert world.s3.objects == {f"spend/{key}.json": stored}
    assert world.checks["spend-monitor"]["status"] == "error"


def test_an_over_budget_line_pages_once_a_month_even_when_nothing_can_be_stored(world: World) -> None:
    for hour, cents in enumerate([2100, 2110, None, 2120]):
        world.run(NOW + timedelta(hours=hour), cents)
    assert list(world.pages.values()) == ["models: over now, $21.00 of $20.00, forecast $47.78"]
    world.s3.read_only = True
    assert world.run(NOW + timedelta(hours=4), 2130) == 1
    assert len(world.pages) == 1


def test_a_blind_meter_pages_only_after_its_grace_and_once_per_outage(world: World) -> None:
    start = datetime(2031, 12, 31, 22, tzinfo=timezone.utc)
    sent: list[int] = []
    for hour in range(10):
        world.run(start + timedelta(hours=hour), 10 if hour == 5 else None)
        sent.append(len(world.pages))
    assert sent == [0, 0, 0, 1, 1, 1, 1, 1, 1, 2]
    assert "no reading since 2031-12-31 22:00 UTC" in next(iter(world.pages.values()))


def test_an_undelivered_page_fails_the_run_keeps_the_document_and_is_retried(world: World) -> None:
    world.channel_down = True
    assert world.run(NOW, 2100) == 1
    assert praxis_spend(world.document(), "models", NOW) is not None
    assert "models:page" in {finding["key"] for finding in world.checks["spend-monitor"]["findings"]}
    world.channel_down = False
    assert world.run(NOW + timedelta(hours=1), 2100) == 0
    assert len(world.pages) == 1


@pytest.mark.parametrize(("cents", "status"), [(283, "ok"), (2100, "attention"), (None, "error")])
def test_every_run_publishes_its_state_so_a_stopped_monitor_goes_stale(
    world: World, cents: int | None, status: str
) -> None:
    assert world.run(NOW, cents) == 0
    check = world.checks["spend-monitor"]
    assert (check["status"], check["ran_at"], check["cadence_minutes"]) == (status, NOW.isoformat(), 60)


def test_a_run_that_cannot_write_or_report_does_not_look_healthy(world: World) -> None:
    world.checks_down = True
    assert world.run(NOW, 283) == 1
    world.checks_down, world.s3.missing, world.s3.objects = False, "AccessDenied", {}
    assert world.run(NOW, 283) == 1
    assert world.s3.objects == {}
    assert "could not be read: AccessDenied" in world.checks["spend-monitor"]["summary"]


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
    ("sample-secret", "document: model_type"),
])
def test_a_refused_config_names_the_place_and_never_the_value(
    text: str, reason: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    assert monitor.main(["--config", str(path)]) == 1
    output = "".join(capsys.readouterr())
    assert reason in output and "sample-secret" not in output and "Traceback" not in output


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
