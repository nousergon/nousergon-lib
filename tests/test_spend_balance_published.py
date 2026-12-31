"""A prepaid credit whose balance another job publishes in S3. Each test names the production failure it catches.
All names and figures are invented."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import boto3
import pytest
import requests
from moto import mock_aws
from pydantic import ValidationError

from nousergon_lib.run_check import derive
from nousergon_lib.spend import monitor
from nousergon_lib.spend.models import SpendConfig
from nousergon_lib.spend.store import DocumentStore
from nousergon_lib.yaml_strict import safe_load_unique
from tests.test_spend_balance import HOUR, LINE, NOW

BUCKET = "example-bucket"
KEY = "ledgers/chat-credit/state.json"
PUBLISHED: dict[str, object] = {
    "meter": "published_balance",
    "line": "chat-credit",
    "label": "Chat credit",
    "document": f"s3://{BUCKET}/{KEY}",
    "warn_days": 0,
    "floor_usd": 20.0,
    "burn_days": 3.0,
    "min_burn_hours": 6.0,
    "max_unread_hours": 6.0,
}


def config(**overrides: object) -> SpendConfig:
    return SpendConfig.model_validate(
        {
            "check_id": "example-spend",
            "checks_bucket": BUCKET,
            "cadence_minutes": 60,
            "grace_minutes": 30,
            "document": f"s3://{BUCKET}/spend/",
            "sources": [LINE],
            "balances": [{**PUBLISHED, **overrides}],
        }
    )


class World:
    def __init__(self) -> None:
        self.s3 = boto3.client("s3", "us-east-1")
        self.s3.create_bucket(Bucket=BUCKET)

    def publish(self, body: object) -> None:
        self.s3.put_object(Bucket=BUCKET, Key=KEY, Body=json.dumps(body).encode())

    def left(self, dollars: float, at: datetime) -> None:
        self.publish({"available_usd": dollars, "generated_at": at.isoformat(), "spent_usd": 1.0})

    def run(self, cfg: SpendConfig, now: datetime) -> tuple[str, str]:
        store = DocumentStore(cfg, self.s3)
        measured, _ = monitor.measure(cfg, store, now, "run-1", lambda name: f"value-of-{name}", publish=True)
        mine = [m for m in measured if m.key == "balance:chat-credit"]
        status, _, findings = derive(mine, ("balance:chat-credit",), now, now)
        return status, " ".join(str(finding["detail"]) for finding in findings) or mine[0].detail


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch):
    for name, value in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_REGION": "us-east-1"}.items():
        monkeypatch.setenv(name, value)

    def send(_session: requests.Session, _request: requests.PreparedRequest, **_: object) -> requests.Response:
        response = requests.Response()
        month = {"period": "2031.12", "total_cost": 100, "items": []}
        response.status_code, response._content = 200, json.dumps({"months": [month]}).encode()
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    with mock_aws():
        yield World()


def test_a_published_credit_falling_under_its_floor_is_attention_before_it_runs_out(world: World) -> None:
    """The incident: the prepaid Claude credit was spent down with no warning before callers were held."""
    cfg = config()
    for hours, dollars in ((0, 62.0), (6, 45.0), (12, 18.0)):
        world.left(dollars, NOW + hours * HOUR - 2 * timedelta(minutes=1))
        status, detail = world.run(cfg, NOW + hours * HOUR)
    assert status == "attention"
    assert "$18.00 left" in detail and "a day" in detail


def test_a_healthy_published_credit_is_ok_with_a_measured_burn(world: World) -> None:
    cfg = config()
    for hours, dollars in ((0, 90.0), (6, 84.0), (12, 78.0)):
        world.left(dollars, NOW + hours * HOUR)
        status, detail = world.run(cfg, NOW + hours * HOUR)
    assert status == "ok"
    assert "$78.00 left" in detail and "$24.00 a day" in detail


def test_a_publisher_that_stopped_turns_to_an_error_instead_of_looking_current(world: World) -> None:
    """A stopped publisher leaves its last document in place; re-reading it must not count as a new reading."""
    cfg = config()
    world.left(90.0, NOW)
    assert world.run(cfg, NOW)[0] == "ok"
    status, _ = world.run(cfg, NOW + 7 * HOUR)
    assert status == "error"


@pytest.mark.parametrize(
    "body",
    [
        {"available_usd": "62", "generated_at": NOW.isoformat()},
        {"available_usd": True, "generated_at": NOW.isoformat()},
        {"available_usd": 62.0, "generated_at": "2031-12-14T15:00:00"},
        {"available_usd": 62.0},
        {"available_usd": 62.0, "generated_at": "2031-12-14T15:00:00+00:60"},
        {"available_usd": 10**400, "generated_at": NOW.isoformat()},
        ["not", "an", "object"],
    ],
)
def test_a_malformed_published_balance_is_an_error_never_zero_or_full(world: World, body: object) -> None:
    world.publish(body)
    status, detail = world.run(config(), NOW)
    assert status == "error"
    assert "62" not in detail


def test_a_published_time_in_the_future_is_refused(world: World) -> None:
    world.left(62.0, NOW + timedelta(minutes=1))
    status, detail = world.run(config(), NOW)
    assert status == "error"
    assert "later than this run" in detail


def test_a_balance_just_over_the_floor_is_not_rounded_onto_the_wrong_side(world: World) -> None:
    world.left(20.00004, NOW)
    status, _ = world.run(config(floor_usd=20.00004), NOW)
    assert status == "attention"


def test_a_time_with_another_offset_is_stated_in_utc_when_a_later_read_fails(world: World) -> None:
    cfg = config()
    world.left(90.0, datetime(2031, 12, 14, 19, 30, tzinfo=timezone(timedelta(hours=5))))
    world.run(cfg, NOW)
    world.publish({"available_usd": "broken"})
    status, detail = world.run(cfg, NOW + HOUR)
    assert status == "ok"
    assert "14:30 UTC" in detail


def test_a_missing_published_document_is_an_error(world: World) -> None:
    status, _ = world.run(config(), NOW)
    assert status == "error"


def test_other_field_names_are_read_as_configured(world: World) -> None:
    world.publish({"left": 30.0, "read_at": NOW.isoformat()})
    status, detail = world.run(config(usd_field="left", at_field="read_at"), NOW)
    assert status == "ok" and "$30.00 left" in detail


def test_a_published_balance_written_in_yaml_loads_with_its_defaults() -> None:
    cfg = SpendConfig.model_validate(
        safe_load_unique(
            f"""
check_id: example-spend
checks_bucket: {BUCKET}
cadence_minutes: 60
grace_minutes: 30
document: s3://{BUCKET}/spend/
sources: [{json.dumps(LINE)}]
balances:
  - meter: published_balance
    line: chat-credit
    label: Chat credit
    document: s3://{BUCKET}/{KEY}
    warn_days: 0
    floor_usd: 20.0
    burn_days: 3.0
    min_burn_hours: 6.0
    max_unread_hours: 6.0
"""
        )
    )
    (source,) = cfg.balances
    assert source.meter == "published_balance"
    assert (source.usd_field, source.at_field) == ("available_usd", "generated_at")


@pytest.mark.parametrize("document", ["s3://bucket-only", "https://example.com/state.json", "s3://b/state.txt"])
def test_a_published_document_that_is_not_an_s3_json_object_is_refused(document: str) -> None:
    with pytest.raises(ValidationError):
        config(document=document)
