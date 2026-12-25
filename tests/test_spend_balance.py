"""Prepaid balances in the spend monitor. Each test names the production failure it catches. All names and figures
are invented."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import boto3
import pytest
import requests
from moto import mock_aws
from pydantic import ValidationError

from nousergon_lib.run_check import derive
from nousergon_lib.spend import monitor
from nousergon_lib.spend.balance import burn_per_day
from nousergon_lib.spend.meters import DEEPINFRA_CHECKLIST_URL
from nousergon_lib.spend.models import BalanceReading, SpendConfig
from nousergon_lib.spend.store import DocumentStore
from nousergon_lib.yaml_strict import safe_load_unique

NOW = datetime(2031, 12, 14, 15, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
CREDIT: dict[str, object] = {
    "meter": "deepinfra_balance",
    "line": "models-credit",
    "label": "Models credit",
    "secret": "/example/models",
    "warn_days": 3.0,
    "floor_usd": 5.0,
    "burn_days": 7.0,
    "min_burn_hours": 6.0,
    "max_unread_hours": 3.0,
}
RECORDED: dict[str, object] = {
    "meter": "recorded_balance",
    "line": "chat-credit",
    "label": "Chat credit",
    "warn_days": 3.0,
    "floor_usd": 2.0,
    "balance_usd": 40.0,
    "recorded_at": "2031-12-12T15:00:00Z",
    "burn_usd_per_day": 4.0,
    "max_record_days": 10.0,
}
LINE: dict[str, object] = {
    "meter": "deepinfra",
    "line": "models",
    "label": "Models",
    "secret": "/example/models",
    "budget_usd": 20.0,
    "alert_at_percent": [80.0],
    "max_unread_hours": 3.0,
}


def config(**balances: dict[str, object]) -> SpendConfig:
    return SpendConfig.model_validate(
        {
            "check_id": "example-spend",
            "checks_bucket": "example-bucket",
            "cadence_minutes": 60,
            "grace_minutes": 30,
            "document": "s3://example-bucket/spend/",
            "sources": [LINE],
            "balances": list(balances.values()),
        }
    )


class World:
    def __init__(self) -> None:
        self.s3 = boto3.client("s3", "us-east-1")
        self.s3.create_bucket(Bucket="example-bucket")
        self.checklist: tuple[int, bytes] = (500, b"")

    def send(self, _session: requests.Session, request: requests.PreparedRequest, **_: object) -> requests.Response:
        response = requests.Response()
        if (request.url or "").startswith(DEEPINFRA_CHECKLIST_URL):
            response.status_code, response._content = self.checklist
        else:
            month = {"period": "2031.12", "total_cost": 100, "items": []}
            response.status_code, response._content = 200, json.dumps({"months": [month]}).encode()
        return response

    def credit(self, cents_left: float | None, *, recent: float = 0, suspended: bool = False) -> None:
        """What DeepInfra's checklist says; ``None`` refuses the key."""
        body = {
            "stripe_balance": -(cents_left or 0) - recent,
            "recent": recent,
            "suspended": suspended,
            "limit": None,
            "suspend_reason": None,
            "email": True,
        }
        self.checklist = (401, b"") if cents_left is None else (200, json.dumps(body).encode())

    def run(self, cfg: SpendConfig, now: datetime) -> tuple[str, dict[str, str]]:
        store = DocumentStore(cfg, self.s3)
        measured, _ = monitor.measure(cfg, store, now, "run-1", lambda name: f"value-of-{name}", publish=True)
        expected = ("line:models", *(f"balance:{source.line}" for source in cfg.balances), "document")
        status, _, findings = derive(measured, expected, now, now)
        return status, {finding["key"]: finding["detail"] for finding in findings}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch):
    for name, value in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_REGION": "us-east-1"}.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        world = World()
        monkeypatch.setattr(requests.Session, "send", lambda session, request, **k: world.send(session, request, **k))
        yield world


def test_a_credit_draining_toward_zero_is_attention_before_it_runs_out(world: World) -> None:
    """The incident: a prepaid credit ran out overnight and nothing said so first."""
    cfg = config(credit=CREDIT)
    for hours, cents in ((0, 5000), (6, 4000), (12, 3000)):
        world.credit(cents)
        status, findings = world.run(cfg, NOW + hours * HOUR)
    assert status == "attention"
    assert "$30.00 left, about 0.8 days at $40.00 a day" in findings["balance:models-credit"]


def test_a_healthy_credit_is_ok_and_its_first_reading_does_not_guess_a_burn(world: World) -> None:
    cfg = config(credit=CREDIT)
    world.credit(50000)
    assert world.run(cfg, NOW) == ("ok", {})
    world.credit(49900)
    assert world.run(cfg, NOW + 12 * HOUR) == ("ok", {})


def test_usage_not_yet_invoiced_is_taken_off_the_credit(world: World) -> None:
    world.credit(400, recent=10000)
    status, findings = world.run(config(credit=CREDIT), NOW)
    assert status == "attention"
    assert "$4.00 left; the burn is not measured yet" in findings["balance:models-credit"]


def test_a_suspended_account_is_attention_whatever_its_balance(world: World) -> None:
    world.credit(50000, suspended=True)
    status, findings = world.run(config(credit=CREDIT), NOW)
    assert status == "attention"
    assert "suspended" in findings["balance:models-credit"]


def test_a_top_up_is_not_negative_spend() -> None:
    readings = [
        BalanceReading(at=NOW + hours * HOUR, usd=usd, suspended=False)
        for hours, usd in ((0, 10.0), (12, 4.0), (13, 104.0), (24, 98.0))
    ]
    assert burn_per_day(readings, 6.0) == pytest.approx(12.0)


@pytest.mark.parametrize(
    "answer",
    [
        (401, b""),
        (200, b"{}"),
        (200, b'{"stripe_balance": "x", "recent": 0, "suspended": false}'),
        (200, b'{"stripe_balance": -50000, "recent": 0}'),
    ],
)
def test_a_balance_never_read_is_unknown_not_healthy(world: World, answer: tuple[int, bytes]) -> None:
    world.checklist = answer
    status, findings = world.run(config(credit=CREDIT), NOW)
    assert status == "error"
    assert "no good reading" in findings["balance:models-credit"]


def test_an_unreadable_balance_stands_on_its_last_reading_then_goes_unknown(world: World) -> None:
    cfg = config(credit=CREDIT)
    world.credit(50000)
    world.run(cfg, NOW)
    world.credit(None)
    assert world.run(cfg, NOW + HOUR) == ("ok", {})
    status, findings = world.run(cfg, NOW + 4 * HOUR)
    assert status == "error"
    assert "read too long ago" in findings["balance:models-credit"]


def test_a_recorded_credit_is_estimated_from_its_record_and_burn(world: World) -> None:
    status, findings = world.run(config(recorded=RECORDED), NOW)  # 40 - 2 days x 4 = 32: 8 days
    assert (status, findings) == ("ok", {})
    status, findings = world.run(config(recorded=RECORDED), NOW + 6 * 24 * HOUR)  # 8 days on: 40 - 32 = 8, 2 days left
    assert status == "attention"
    assert "about $8.00 left, about 2.0 days" in findings["balance:chat-credit"]


def test_a_forgotten_record_fails_closed_to_unknown(world: World) -> None:
    status, findings = world.run(config(recorded=RECORDED), NOW + 6 * 24 * HOUR)
    assert status == "attention"
    status, findings = world.run(config(recorded={**RECORDED, "burn_usd_per_day": 0.0}), NOW + 6 * 24 * HOUR)
    assert status == "ok"
    status, findings = world.run(config(recorded=RECORDED), NOW + 9 * 24 * HOUR)
    assert status == "error"
    assert "record it again" in findings["balance:chat-credit"]


def test_a_credit_about_to_expire_is_attention_even_when_full(world: World) -> None:
    cfg = config(recorded={**RECORDED, "burn_usd_per_day": 0.0, "expires_on": "2031-12-16"})
    status, findings = world.run(cfg, NOW)
    assert status == "attention"
    assert "expires on 2031-12-16" in findings["balance:chat-credit"]
    assert config(recorded={**RECORDED, "expires_on": date(2032, 1, 30).isoformat()}).balances


def test_a_balance_configured_twice_is_refused() -> None:
    with pytest.raises(ValidationError, match="configured twice"):
        config(one=CREDIT, two=CREDIT)


def test_a_document_written_before_balances_existed_is_still_read(world: World) -> None:
    world.s3.put_object(
        Bucket="example-bucket",
        Key="spend/2031-12.json",
        Body=json.dumps(
            {
                "period": "2031-12",
                "as_of": "2031-12-14T14:00:00Z",
                "check_id": "example-spend",
                "run_id": "old",
                "providers": [],
            }
        ).encode(),
    )
    world.credit(50000)
    assert world.run(config(credit=CREDIT), NOW) == ("ok", {})


def test_a_recorded_credit_written_in_yaml_is_read_as_written() -> None:
    """A person records the balance in the deployed YAML; a bare YAML timestamp or date must not be refused."""
    text = (
        "check_id: example-spend\nchecks_bucket: example-bucket\ncadence_minutes: 60\ngrace_minutes: 30\n"
        "document: s3://example-bucket/spend/\nsources: [{meter: deepinfra, line: models, label: Models, "
        "secret: /example/models, budget_usd: 20.0, alert_at_percent: [80.0], max_unread_hours: 3.0}]\n"
        "balances:\n  - {meter: recorded_balance, line: chat-credit, label: Chat credit, warn_days: 3.0, "
        "floor_usd: 2.0, balance_usd: 40.0, recorded_at: 2031-12-12T15:00:00Z, burn_usd_per_day: 4.0, "
        "max_record_days: 10.0, expires_on: 2032-01-30}\n"
    )
    (credit,) = SpendConfig.model_validate(safe_load_unique(text)).balances
    assert credit.meter == "recorded_balance"
    assert credit.recorded_at == datetime(2031, 12, 12, 15, tzinfo=timezone.utc)


def test_the_burn_history_survives_the_first_of_the_month(world: World) -> None:
    """Each month has its own document: the 1st's run must still measure the burn from last month's readings."""
    cfg = config(credit=CREDIT)
    for at, cents in (
        (datetime(2031, 12, 31, 18, tzinfo=timezone.utc), 5000),
        (datetime(2031, 12, 31, 23, tzinfo=timezone.utc), 4500),
        (datetime(2032, 1, 1, 5, tzinfo=timezone.utc), 4000),
    ):
        world.credit(cents)
        _, findings = world.run(cfg, at)
    assert "$40.00 left, about 1.8 days" in findings["balance:models-credit"]
    january = json.loads(world.s3.get_object(Bucket="example-bucket", Key="spend/2032-01.json")["Body"].read())
    assert len(january["balances"][0]["readings"]) == 3


def test_a_record_written_with_an_offset_is_stated_in_utc(world: World) -> None:
    status, findings = world.run(
        config(recorded={**RECORDED, "recorded_at": "2031-12-12T17:00:00+02:00"}), NOW + 9 * 24 * HOUR
    )
    assert status == "error"
    assert "recorded at 2031-12-12 15:00 UTC" in findings["balance:chat-credit"]


def test_an_expired_credit_is_attention_with_nothing_left(world: World) -> None:
    status, findings = world.run(config(recorded={**RECORDED, "expires_on": "2031-12-13"}), NOW)
    assert status == "attention"
    assert "expired on 2031-12-13, so nothing is left" in findings["balance:chat-credit"]


def test_a_recorded_credit_with_no_burn_does_not_claim_a_measurement(world: World) -> None:
    cfg = config(recorded={**RECORDED, "burn_usd_per_day": 0.0, "floor_usd": 50.0})
    status, findings = world.run(cfg, NOW)
    assert status == "attention"
    assert "no burn is expected" in findings["balance:chat-credit"]
    assert "nothing was spent" not in findings["balance:chat-credit"]


def test_a_burn_window_shorter_than_the_unread_window_is_refused() -> None:
    with pytest.raises(ValidationError, match="burn_days must cover max_unread_hours"):
        config(credit={**CREDIT, "burn_days": 0.1})
