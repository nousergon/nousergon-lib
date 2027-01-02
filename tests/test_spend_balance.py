"""Prepaid balances in the spend monitor. Each test names the production failure it catches. All names and figures
are invented."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import boto3
import pytest
import requests
import yaml
from moto import mock_aws
from pydantic import ValidationError

from nousergon_lib.run_check import derive
from nousergon_lib.spend import monitor
from nousergon_lib.spend.balance import burn_per_day, state_measured, state_recorded
from nousergon_lib.spend.meters import DEEPINFRA_CHECKLIST_URL, DEEPSEEK_ORIGIN
from nousergon_lib.spend.models import (
    BalanceReading,
    BalanceRow,
    DeepInfraBalanceSource,
    DeepSeekBalanceSource,
    RecordedBalanceSource,
    SpendConfig,
)
from nousergon_lib.spend.store import DocumentStore
from nousergon_lib.yaml_strict import safe_load_unique

NOW = datetime(2031, 12, 14, 15, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
MEASURED: dict[str, object] = {
    "line": "models-credit",
    "label": "Models credit",
    "secret": "/example/models",
    "warn_days": 3,
    "floor_usd": 5.0,
    "burn_days": 7.0,
    "min_burn_hours": 6.0,
    "max_unread_hours": 3.0,
}
CREDIT: dict[str, object] = {**MEASURED, "meter": "deepinfra_balance", "invoice_tax_rate": 0.2}
RECORDED: dict[str, object] = {
    "meter": "recorded_balance",
    "line": "chat-credit",
    "label": "Chat credit",
    "warn_days": 3,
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
        self.deepseek: tuple[int, bytes] = (401, b"")
        self.cents_spent = 100

    def send(self, _session: requests.Session, request: requests.PreparedRequest, **_: object) -> requests.Response:
        response = requests.Response()
        if (request.url or "").startswith(DEEPINFRA_CHECKLIST_URL):
            response.status_code, response._content = self.checklist
        elif request.url == f"{DEEPSEEK_ORIGIN}user/balance":
            response.status_code, response._content = self.deepseek
        else:
            month = {"period": "2031.12", "total_cost": self.cents_spent, "items": []}
            response.status_code, response._content = 200, json.dumps({"months": [month]}).encode()
        return response

    def credit(self, dollars_left: float | None, *, recent: float = 0, suspended: bool = False) -> None:
        """What DeepInfra's checklist says; ``None`` refuses the key."""
        body = {
            "stripe_balance": -(dollars_left or 0) - recent,
            "recent": recent,
            "suspended": suspended,
            "limit": None,
            "suspend_reason": None,
            "email": True,
        }
        self.checklist = (401, b"") if dollars_left is None else (200, json.dumps(body).encode())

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
    for hours, dollars in ((0, 50), (6, 40), (12, 30)):
        world.credit(dollars, recent=50 - dollars)
        status, findings = world.run(cfg, NOW + hours * HOUR)
    assert status == "attention"
    assert "$30.00 left, about 0.8 days at $40.00 a day" in findings["balance:models-credit"]


def test_a_healthy_credit_is_ok_and_its_first_reading_does_not_guess_a_burn(world: World) -> None:
    cfg = config(credit=CREDIT)
    world.credit(500)
    assert world.run(cfg, NOW) == ("ok", {})
    world.credit(499)
    assert world.run(cfg, NOW + 12 * HOUR) == ("ok", {})


def test_usage_not_yet_invoiced_is_taken_off_the_credit(world: World) -> None:
    world.credit(4, recent=100)
    status, findings = world.run(config(credit=CREDIT), NOW)
    assert status == "attention"
    assert "$4.00 left; the burn is not measured yet" in findings["balance:models-credit"]


@pytest.mark.parametrize("surplus", [-5, 0, 100])
def test_taxed_invoice_warns_only_inside_the_window_and_when_it_takes_all_credit(world: World, surplus: int) -> None:
    cfg = config(credit={**CREDIT, "invoice_tax_rate": 0.15})
    start = datetime(2031, 12, 29, tzinfo=timezone.utc)
    invoice = 92  # $4 a day brings usage to $80 by January 1, before tax.
    credit = invoice + surplus
    for hours, recent in ((-12, 66), (-6, 67), (0, 68)):
        world.credit(credit - recent, recent=recent)
        status, findings = world.run(cfg, start + hours * HOUR)
        if hours < 0 or surplus > 0:
            assert (status, findings) == ("ok", {})
        else:
            assert status == "attention"
            detail = findings["balance:models-credit"]
            assert f"invoice on 2032-01-01 UTC is ${invoice:.2f}" in detail
            assert f"${credit}.00 credit" in detail
            if surplus == 0:
                assert "Top up to keep credit" in detail
            else:
                assert f"Top up by ${-surplus:.2f}" in detail


def test_a_fractional_cent_shortfall_needs_a_whole_cent_to_cover_it(world: World) -> None:
    cfg = config(credit=CREDIT)
    world.credit(19.999, recent=100)
    start = datetime(2031, 12, 30, tzinfo=timezone.utc)
    world.run(cfg, start)
    status, findings = world.run(cfg, start + 6 * HOUR)
    assert status == "attention"
    assert "Top up by $0.01" in findings["balance:models-credit"]


def test_an_older_run_cannot_reorder_invoice_history_without_daily_alerts(world: World) -> None:
    cfg = config(credit=CREDIT)
    world.credit(50, recent=10)
    world.run(cfg, NOW)
    world.credit(60, recent=0)
    status, findings = world.run(cfg, NOW - HOUR)
    assert status == "error" and "a newer run" in findings["document"]
    stored = DocumentStore(cfg, world.s3).load(NOW)
    assert stored is not None
    assert [r.unbilled_usd for r in stored.balances[0].readings] == [10]


def test_an_invoice_resets_burn_and_explains_a_suspension(world: World) -> None:
    cfg = config(credit=CREDIT)
    world.credit(20, recent=100)
    world.run(cfg, NOW)
    world.credit(0, recent=0, suspended=True)
    status, findings = world.run(cfg, NOW + HOUR)
    assert status == "attention"
    detail = findings["balance:models-credit"]
    assert "suspended" in detail and "invoice took the credit" in detail
    assert "burn" not in detail and "a day" not in detail
    assert world.run(cfg, NOW + HOUR) == (status, findings)
    world.credit(98, recent=2)
    later = NOW + 13 * HOUR
    world.run(cfg, later)
    stored = DocumentStore(cfg, world.s3).load(later)
    assert stored is not None
    assert burn_per_day(stored.balances[0].readings, 6) == 4


def test_old_readings_still_measure_balance_drops_across_the_upgrade() -> None:
    row = BalanceRow.model_validate_json(
        '{"key":"models-credit","label":"Models","status":"ok","error":null,"readings":['
        '{"at":"2031-12-14T03:00:00Z","usd":50,"suspended":false},'
        '{"at":"2031-12-14T15:00:00Z","usd":48,"suspended":false}]}'
    )
    assert burn_per_day(row.readings, 6) == 4
    row.readings.append(BalanceReading(at=NOW + 12 * HOUR, usd=46, suspended=False, unbilled_usd=10))
    assert burn_per_day(row.readings, 6) == 4


@pytest.mark.parametrize("rate", [{}, {"invoice_tax_rate": -0.01}, {"invoice_tax_rate": 0.51}])
def test_config_refuses_missing_or_invalid_invoice_tax_rate(rate: dict[str, float]) -> None:
    with pytest.raises(ValidationError, match="invoice_tax_rate"):
        config(credit={**MEASURED, "meter": "deepinfra_balance", **rate})


def test_a_low_deepseek_balance_alerts_and_a_refused_key_does_not_hide_deepinfra(world: World) -> None:
    cfg = config(
        deepseek={**MEASURED, "meter": "deepseek_balance", "line": "deepseek", "secret": "/example/deepseek"},
        credit=CREDIT,
    )
    world.credit(500)
    world.deepseek = (200, b'{"is_available":true,"balance_infos":[{"currency":"USD","total_balance":"3.00"}]}')
    status, findings = world.run(cfg, NOW)
    assert status == "attention"
    assert "$3.00 left" in findings["balance:deepseek"]

    world.deepseek = (401, b"")
    world.credit(490)
    later = NOW + 4 * HOUR
    status, findings = world.run(cfg, later)
    assert status == "error"
    assert "read too long ago" in findings["balance:deepseek"]
    stored = DocumentStore(cfg, world.s3).load(later)
    assert stored is not None
    deepseek, deepinfra = stored.balances
    assert deepseek.status == "error"
    assert deepseek.readings == readings((0, 3.0))
    assert deepinfra.status == "ok"
    assert [(r.at, r.usd, r.unbilled_usd) for r in deepinfra.readings] == [(NOW, 500, 0), (later, 490, 0)]


def test_a_suspended_account_is_attention_whatever_its_balance(world: World) -> None:
    world.credit(500, suspended=True)
    status, findings = world.run(config(credit=CREDIT), NOW)
    assert status == "attention"
    assert "suspended" in findings["balance:models-credit"]


def test_a_suspended_account_is_not_blamed_on_another_provider() -> None:
    """The same words judge every provider, so only the line's own label may name one."""
    source = DeepSeekBalanceSource.model_validate({**MEASURED, "meter": "deepseek_balance", "label": "DeepSeek credit"})
    reading = BalanceReading(at=NOW, usd=500, suspended=True)
    row = BalanceRow(key=source.line, label=source.label, status="ok", error=None, readings=[reading])
    measurement = state_measured(source, row, NOW)
    assert measurement.state == "attention"
    assert measurement.detail.startswith("DeepSeek credit: the provider has suspended the account; $500.00 left")


def test_a_config_that_asks_for_the_removed_published_balance_stops_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = config(credit=CREDIT).model_dump(mode="json")
    settings["balances"][0]["meter"] = "published_balance"
    path = tmp_path / "spend.yaml"
    path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    assert monitor.main(["--config", str(path), "--publish"]) == 1
    assert json.loads(capsys.readouterr().out) == {"step": "config", "error": "balances.0: union_tag_invalid"}


def readings(*points: tuple[float, float]) -> list[BalanceReading]:
    return [BalanceReading(at=NOW + hours * HOUR, usd=usd, suspended=False) for hours, usd in points]


def test_a_top_up_is_not_negative_spend() -> None:
    # 6 fell in the 11 hours since the top-up; what fell before it says nothing about the credit now.
    assert burn_per_day(readings((0, 10.0), (12, 4.0), (13, 104.0), (24, 98.0)), 6.0) == pytest.approx(6 / 11 * 24)


def test_the_burn_is_measured_after_the_last_top_up() -> None:
    points = ((0, 50.0), (6, 44.0), (7, 140.0), (13, 139.0), (14, 240.0), (26, 237.0))
    assert burn_per_day(readings(*points), 6.0) == pytest.approx(6.0)


def test_a_large_top_up_between_flat_readings_is_an_unknown_burn_not_nothing_spent() -> None:
    """A top-up hides the spend of its interval: flat readings around it do not show that nothing was spent."""
    points = ((0, 50.0), (12, 50.0), (13, 150.0), (25, 150.0), (37, 150.0))
    assert burn_per_day(readings(*points), 6.0) is None
    source = DeepInfraBalanceSource.model_validate(CREDIT)
    row = BalanceRow(key="models-credit", label="Models credit", status="ok", error=None, readings=readings(*points))
    measurement = state_measured(source, row, NOW + 37 * HOUR)
    assert "the burn is not measured yet" in measurement.detail
    assert "nothing was spent" not in measurement.detail
    assert burn_per_day(readings((0, 50.0), (12, 50.0), (24, 50.0)), 6.0) == 0.0  # no top-up: nothing spent


def test_a_top_up_smaller_than_the_spend_reads_as_a_lower_burn() -> None:
    """The known limit, pinned: 6 spent in each 12 hours, with 2 topped up in the second interval, reads as
    16 over 36 hours. Balances alone cannot tell it apart; the floor still catches a credit near empty."""
    points = ((0, 50.0), (12, 44.0), (24, 40.0), (36, 34.0))
    assert burn_per_day(readings(*points), 6.0) == pytest.approx(16 / 36 * 24)


def test_spend_in_the_interval_of_a_top_up_does_not_dilute_the_burn() -> None:
    """Counting the top-up's 12 hours as time without spend would make a 6-a-day burn look like 4."""
    assert burn_per_day(readings((0, 50.0), (12, 47.0), (24, 141.0), (36, 138.0)), 6.0) == pytest.approx(6.0)


def test_a_gap_in_the_readings_counts_its_whole_length() -> None:
    """Missed runs: the fall across the gap is spread over the gap, not over one cadence."""
    assert burn_per_day(readings((0, 50.0), (1, 49.0), (11, 39.0), (12, 38.0)), 6.0) == pytest.approx(24.0)


def test_a_gap_that_holds_a_top_up_does_not_count_toward_a_measured_burn() -> None:
    assert burn_per_day(readings((0, 50.0), (1, 49.0), (11, 139.0)), 6.0) is None
    assert burn_per_day(readings((0, 50.0), (1, 49.0), (11, 139.0), (17, 133.0)), 6.0) == pytest.approx(24.0)


def test_a_burn_that_stays_unknown_past_its_window_is_unknown_not_ok(world: World) -> None:
    """Readings too sparse to measure a burn must not leave a draining credit reading ok for good."""
    cfg = config(credit={**CREDIT, "burn_days": 1.0, "min_burn_hours": 12.0})
    world.credit(500)
    assert world.run(cfg, NOW) == ("ok", {})  # a first reading: the burn is not known yet, and that is fine
    world.credit(None)
    for hours in range(1, 25):  # the key is refused for a day, so that first reading leaves the window
        world.run(cfg, NOW + hours * HOUR)
    world.credit(490)
    status, findings = world.run(cfg, NOW + 25 * HOUR)
    assert status == "error"
    assert (
        "the burn is not measured yet, and has not been since 2031-12-14 15:00 UTC" in findings["balance:models-credit"]
    )
    for hours in range(26, 38):  # read each hour again: after 12 hours of readings the burn is measured
        status, findings = world.run(cfg, NOW + hours * HOUR)
    assert (status, findings) == ("ok", {})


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
    world.credit(500)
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


def test_a_forgotten_record_needs_attention_without_failing_the_check(world: World) -> None:
    status, findings = world.run(config(recorded=RECORDED), NOW + 6 * 24 * HOUR)
    assert status == "attention"
    status, findings = world.run(config(recorded={**RECORDED, "burn_usd_per_day": 0.0}), NOW + 6 * 24 * HOUR)
    assert status == "ok"
    status, findings = world.run(config(recorded=RECORDED), NOW + 9 * 24 * HOUR)
    assert status == "attention"
    assert "11.0 days old" in findings["balance:chat-credit"]
    assert "record it again" in findings["balance:chat-credit"]


def test_a_credit_about_to_expire_is_attention_even_when_full(world: World) -> None:
    cfg = config(recorded={**RECORDED, "burn_usd_per_day": 0.0, "expires_on": "2031-12-16"})
    status, findings = world.run(cfg, NOW)
    assert status == "attention"
    assert "expires on 2031-12-16" in findings["balance:chat-credit"]
    assert config(recorded={**RECORDED, "expires_on": date(2032, 1, 30).isoformat()}).balances


@pytest.mark.parametrize(
    ("warn_days", "expires_on"),
    [(1, "2031-12-15"), (3, "2031-12-17")],
    ids=["warn_days 1, the day before", "exactly warn_days left"],
)
def test_a_credit_expiring_exactly_warn_days_from_now_is_attention(warn_days: int, expires_on: str) -> None:
    """A strict comparison would warn a day late, and with warn_days 1 only on the day it expires."""
    source = RecordedBalanceSource.model_validate(
        {**RECORDED, "warn_days": warn_days, "burn_usd_per_day": 0.0, "expires_on": expires_on}, strict=False
    )
    measurement = state_recorded(source, NOW)
    assert measurement.state == "attention"
    assert f"expires on {expires_on}" in measurement.detail


def test_a_credit_expiring_after_warn_days_is_ok() -> None:
    source = RecordedBalanceSource.model_validate(
        {**RECORDED, "burn_usd_per_day": 0.0, "expires_on": "2031-12-18"}, strict=False
    )
    assert state_recorded(source, NOW).state == "ok"


@pytest.mark.parametrize("min_burn_hours", [168.0, 84.5, 200.0])
def test_a_burn_that_could_never_be_measured_is_refused(min_burn_hours: float) -> None:
    """At the whole window or more, readings never span it (and a late run breaks equality), so the burn would
    never be known and only the floor would ever warn."""
    with pytest.raises(ValidationError, match="min_burn_hours must be at most half of burn_days"):
        config(credit={**CREDIT, "min_burn_hours": min_burn_hours})


def test_a_fractional_warn_days_is_refused() -> None:
    """Expiry is compared in whole days: 2.5 would be read as 2 or 3 depending on the comparison."""
    with pytest.raises(ValidationError, match="warn_days"):
        config(recorded={**RECORDED, "warn_days": 2.5})


def test_a_burn_measured_over_half_its_window_is_accepted() -> None:
    assert config(credit={**CREDIT, "min_burn_hours": 84.0}).balances


def test_a_balance_and_a_budget_line_may_share_a_name(world: World) -> None:
    """The two are different measurements: neither may hide the other."""
    world.cents_spent = 1700
    world.credit(4)
    status, findings = world.run(config(credit={**CREDIT, "line": "models"}), NOW)
    assert status == "attention"
    assert "It passed 80%" in findings["line:models"]
    assert "$4.00 left" in findings["balance:models"]


def test_a_config_written_before_balances_existed_still_loads() -> None:
    cfg = SpendConfig.model_validate(
        {
            "check_id": "example-spend",
            "checks_bucket": "example-bucket",
            "cadence_minutes": 60,
            "grace_minutes": 30,
            "document": "s3://example-bucket/spend/",
            "sources": [LINE],
        }
    )
    assert cfg.balances == []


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
    world.credit(500)
    assert world.run(config(credit=CREDIT), NOW) == ("ok", {})


def test_a_recorded_credit_written_in_yaml_is_read_as_written() -> None:
    """A person records the balance in the deployed YAML; a bare YAML timestamp or date must not be refused."""
    text = (
        "check_id: example-spend\nchecks_bucket: example-bucket\ncadence_minutes: 60\ngrace_minutes: 30\n"
        "document: s3://example-bucket/spend/\nsources: [{meter: deepinfra, line: models, label: Models, "
        "secret: /example/models, budget_usd: 20.0, alert_at_percent: [80.0], max_unread_hours: 3.0}]\n"
        "balances:\n  - {meter: recorded_balance, line: chat-credit, label: Chat credit, warn_days: 3, "
        "floor_usd: 2.0, balance_usd: 40.0, recorded_at: 2031-12-12T15:00:00Z, burn_usd_per_day: 4.0, "
        "max_record_days: 10.0, expires_on: 2032-01-30}\n"
    )
    (credit,) = SpendConfig.model_validate(safe_load_unique(text)).balances
    assert credit.meter == "recorded_balance"
    assert credit.recorded_at == datetime(2031, 12, 12, 15, tzinfo=timezone.utc)


def test_the_burn_history_survives_the_first_of_the_month(world: World) -> None:
    """Each month has its own document: the 1st's run must still measure the burn from last month's readings."""
    cfg = config(credit=CREDIT)
    for at, dollars in (
        (datetime(2031, 12, 31, 18, tzinfo=timezone.utc), 50),
        (datetime(2031, 12, 31, 23, tzinfo=timezone.utc), 45),
        (datetime(2032, 1, 1, 5, tzinfo=timezone.utc), 40),
    ):
        world.credit(dollars, recent=50 - dollars)
        _, findings = world.run(cfg, at)
    assert "$40.00 left, about 1.8 days" in findings["balance:models-credit"]
    january = json.loads(world.s3.get_object(Bucket="example-bucket", Key="spend/2032-01.json")["Body"].read())
    assert len(january["balances"][0]["readings"]) == 3


def test_a_record_written_with_an_offset_is_stated_in_utc(world: World) -> None:
    status, findings = world.run(
        config(recorded={**RECORDED, "recorded_at": "2031-12-12T17:00:00+02:00"}), NOW + 9 * 24 * HOUR
    )
    assert status == "attention"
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


QUIET: dict[str, object] = {**CREDIT, "quiet_until": "2031-12-15", "quiet_why": "kept empty until it is needed"}


def empty_row() -> BalanceRow:
    return BalanceRow(
        key="models-credit",
        label="Models credit",
        status="ok",
        error=None,
        readings=[BalanceReading(at=NOW, usd=0.0, suspended=True)],
    )


def test_a_credit_kept_empty_on_purpose_shows_attention_and_why_without_paging() -> None:
    # Someone stopped topping up a credit on purpose: an hourly page for it would bury every real one.
    source = DeepInfraBalanceSource.model_validate(QUIET)
    measurement = state_measured(source, empty_row(), NOW + HOUR)
    assert measurement.state == "attention"
    assert not measurement.pages
    assert "Not paging through 2031-12-15: kept empty until it is needed" in measurement.detail


def test_a_quiet_credit_pages_again_the_day_after_with_no_config_change() -> None:
    # A quiet window nobody remembers to end would hide the credit for good.
    source = DeepInfraBalanceSource.model_validate(QUIET)
    assert state_measured(source, empty_row(), datetime(2031, 12, 15, 23, 59, tzinfo=timezone.utc)).pages is False
    measurement = state_measured(source, empty_row(), datetime(2031, 12, 16, tzinfo=timezone.utc))
    assert measurement.pages
    assert "Not paging" not in measurement.detail


def test_a_quiet_recorded_credit_does_not_page() -> None:
    source = RecordedBalanceSource.model_validate(
        {**RECORDED, "floor_usd": 50.0, "quiet_until": "2031-12-14", "quiet_why": "paused"}
    )
    measurement = state_recorded(source, NOW)
    assert measurement.state == "attention"
    assert not measurement.pages


@pytest.mark.parametrize("fields", [{"quiet_until": "2031-12-15"}, {"quiet_why": "no date"}])
def test_quiet_without_both_a_day_and_a_reason_is_refused(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="go together"):
        DeepInfraBalanceSource.model_validate({**CREDIT, **fields})
