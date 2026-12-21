"""The spend monitor. Each test names the production failure it catches. All names and figures are invented."""

from __future__ import annotations

import io
import json
from datetime import date, datetime, timedelta, timezone

import boto3
import pytest
import requests
from botocore.exceptions import ClientError
from moto import mock_aws
from pydantic import ValidationError

from nousergon_lib.spend import monitor
from nousergon_lib.spend.grade import daily_spend
from nousergon_lib.spend.meters import DEEPINFRA_USAGE_URL
from nousergon_lib.spend.models import SpendConfig
from nousergon_lib.spend.publish import DocumentStore

NOW = datetime(2031, 12, 14, 15, tzinfo=timezone.utc)
CONFIG = {
    "mode": "live",
    "document": "s3://example-bucket/spend/",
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

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, io.BytesIO]:
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": self.missing}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:
        self.objects[Key] = Body


class World:
    """The outside of the monitor: DeepInfra's answer, the bucket and the alert channel."""

    def __init__(self) -> None:
        self.s3, self.status, self.body = S3(), 200, b""
        self.requests: list[requests.PreparedRequest] = []
        self.alerts: list[tuple[str, str]] = []
        self.channel_down = False

    def send(self, _session: requests.Session, request: requests.PreparedRequest, **_: object) -> requests.Response:
        self.requests.append(request)
        response = requests.Response()
        response.status_code, response._content = self.status, self.body
        return response

    def alert(self, kind: str, message: str) -> None:
        if self.channel_down:
            raise RuntimeError("every channel failed")
        self.alerts.append((kind, message))

    def run(self, now: datetime, cents: object = None, mode: str = "live", period: str = "") -> int:
        """One run in which DeepInfra bills ``cents``, or refuses the key when that is ``None``."""
        self.status = 401 if cents is None else 200
        month = {"period": period or now.strftime("%Y.%m"), "total_cost": cents, "items": []}
        self.body = json.dumps({"months": [month]}).encode()
        config = SpendConfig.model_validate({**CONFIG, "mode": mode})
        return monitor.run(config, DocumentStore(config.document, self.s3), now, "run-1", lambda name: f"value-of-{name}")

    def document(self, period: str = "2031-12") -> dict:
        return json.loads(self.s3.objects[f"spend/{period}.json"])


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    world = World()
    monkeypatch.setattr(requests.Session, "send", lambda session, request, **k: world.send(session, request, **k))
    monkeypatch.setattr(monitor.alerts, "publish", lambda message, **_: world.alert("page", message))
    monkeypatch.setattr(monitor.alerts, "publish_clear", lambda message, **_: world.alert("clear", message))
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


def test_a_new_month_does_not_carry_last_months_spend(world: World) -> None:
    world.run(datetime(2031, 12, 31, 23, tzinfo=timezone.utc), 1900)
    world.run(datetime(2032, 1, 1, 0, tzinfo=timezone.utc), 10)
    row = world.document("2032-01")["providers"][0]
    assert (row["mtd_cost_usd"], row["daily"], row["verdict"]) == (0.1, {"2032-01-01": 0.1}, "too early")


def test_shadow_never_pages_but_still_writes_the_document(world: World) -> None:
    assert world.run(NOW, 2100, mode="shadow") == 0
    assert world.alerts == [] and world.document()["open_alerts"] == []
    assert world.document()["providers"][0]["verdict"] == "over now"


def test_an_over_budget_line_pages_once_survives_a_blind_hour_and_clears(world: World) -> None:
    for hour, cents in enumerate([2100, 2110, None, 2120]):
        world.run(NOW + timedelta(hours=hour), cents)
    assert [kind for kind, _ in world.alerts] == ["page"]
    assert "models: over now, $21.00 of $20.00" in world.alerts[0][1]
    world.run(datetime(2032, 1, 1, tzinfo=timezone.utc), 10)
    assert [kind for kind, _ in world.alerts] == ["page", "clear"]


def test_a_blind_meter_pages_only_after_its_grace_and_once_across_a_month_end(world: World) -> None:
    start = datetime(2031, 12, 31, 22, tzinfo=timezone.utc)
    sent: list[int] = []
    for hour in range(6):
        world.run(start + timedelta(hours=hour))
        sent.append(len(world.alerts))
    assert sent == [0, 0, 0, 1, 1, 1]
    assert "no reading since 2031-12-31 22:00 UTC" in world.alerts[0][1]


def test_an_undelivered_page_fails_the_run_keeps_the_document_and_is_retried(world: World) -> None:
    world.channel_down = True
    assert world.run(NOW, 2100) == 1
    assert praxis_spend(world.document(), "models", NOW) is not None
    world.channel_down = False
    assert world.run(NOW + timedelta(hours=1), 2100) == 0
    assert [kind for kind, _ in world.alerts] == ["page"]


def test_an_unreadable_history_stops_the_run_and_is_not_overwritten(world: World) -> None:
    world.s3.missing = "AccessDenied"
    with pytest.raises(ClientError):
        world.run(NOW, 283)
    assert world.s3.objects == {}


def test_starting_mid_month_does_not_forecast_the_whole_month_from_one_day(world: World) -> None:
    assert daily_spend(date(2031, 12, 1), {date(2031, 12, 4): 8.0, date(2031, 12, 6): 9.0}) == {
        date(2031, 12, day): spend for day, spend in enumerate([2.0, 2.0, 2.0, 2.0, 0.5, 0.5], 1)}
    world.run(NOW, 1400)
    row = world.document()["providers"][0]
    assert (row["projected_month_end_usd"], row["verdict"]) == (31.0, "going over")


@pytest.mark.parametrize("source", [
    {"meter": "fixed", "line": "models", "monthly_usd": 1.0},
    {"meter": "fixed", "line": "other", "monthly_usd": float("nan")},
    {"meter": "fixed", "line": "other", "monthly_usd": 1.0, "budget": 2.0},
    {"meter": "unheard-of", "line": "other"},
])
def test_a_config_mistake_is_refused_not_ignored(source: dict) -> None:
    with pytest.raises(ValidationError):
        SpendConfig.model_validate({**CONFIG, "sources": [*CONFIG["sources"], source]})


def test_the_command_runs_from_a_yaml_file_and_reads_the_key_by_its_full_parameter_name(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path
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
        (stored,) = s3.list_objects_v2(Bucket="example-bucket", Prefix="spend/")["Contents"]
        row = json.loads(s3.get_object(Bucket="example-bucket", Key=stored["Key"])["Body"].read())["providers"][0]
    assert "0 times" in row["error"] and world.requests[0].headers["Authorization"] == "Bearer sample"
