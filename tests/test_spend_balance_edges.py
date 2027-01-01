"""Edge cases of the spend monitor's balances and budget lines. Each test names the production failure it catches.
All names and figures are invented."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from nousergon_lib.spend import balance, monitor
from nousergon_lib.spend.balance import burn_per_day, read_balance, state_deepinfra, state_recorded
from nousergon_lib.spend.models import (
    BalanceReading,
    BalanceRow,
    DeepInfraBalanceSource,
    DeepInfraSource,
    LastRead,
    RecordedBalanceSource,
    Row,
    SpendError,
)
from tests.test_spend_balance import CREDIT, HOUR, LINE, NOW, RECORDED

LINE_TWO_ALERTS: dict[str, object] = {**LINE, "alert_at_percent": [80.0, 100.0]}


def readings(*points: tuple[float, float]) -> list[BalanceReading]:
    return [BalanceReading(at=NOW + hours * HOUR, usd=usd, suspended=False) for hours, usd in points]


def test_burn_needs_a_positive_span_and_at_least_the_shortest_time() -> None:
    """Two readings a few minutes apart must not give a burn of thousands of dollars a day, or none at all."""
    same_moment = readings((0, 50.0), (0, 44.0))
    assert burn_per_day(same_moment, 0.0) is None
    assert burn_per_day(same_moment, 6.0) is None
    almost = timedelta(hours=6) - timedelta(seconds=1)
    under = [
        BalanceReading(at=NOW, usd=50.0, suspended=False),
        BalanceReading(at=NOW + almost, usd=44.0, suspended=False),
    ]
    assert burn_per_day(under, 6.0) is None
    exact = [
        BalanceReading(at=NOW, usd=50.0, suspended=False),
        BalanceReading(at=NOW + timedelta(hours=6), usd=44.0, suspended=False),
    ]
    assert burn_per_day(exact, 6.0) == pytest.approx(24.0)


def test_read_balance_keeps_unknown_since_until_a_burn_is_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    source = DeepInfraBalanceSource.model_validate(CREDIT)
    answers = iter([(50.0, False, 0.0), (49.0, False, 1.0), (48.0, False, 2.0)])
    monkeypatch.setattr(balance, "deepinfra_balance", lambda source, secret: next(answers))
    first = read_balance(source, None, NOW, lambda name: "secret")
    assert (first.status, first.error, first.burn_unknown_since) == ("ok", None, NOW)
    second = read_balance(source, first, NOW + HOUR, lambda name: "secret")
    assert second.burn_unknown_since == NOW
    assert [reading.usd for reading in second.readings] == [50.0, 49.0]
    measured = read_balance(source, second, NOW + 6 * HOUR, lambda name: "secret")
    assert measured.burn_unknown_since is None
    assert [reading.usd for reading in measured.readings] == [50.0, 49.0, 48.0]


def test_a_failed_read_keeps_its_reason_and_the_readings_before_it(monkeypatch: pytest.MonkeyPatch) -> None:
    source = DeepInfraBalanceSource.model_validate(CREDIT)
    before = BalanceRow(
        key="models-credit",
        label="Models credit",
        status="ok",
        error=None,
        readings=readings((0, 50.0)),
        burn_unknown_since=NOW,
    )

    def refuse(source: DeepInfraBalanceSource, secret: object) -> tuple[float, bool, float]:
        raise SpendError("the key is refused")

    monkeypatch.setattr(balance, "deepinfra_balance", refuse)
    row = read_balance(source, before, NOW + HOUR, lambda name: "secret")
    assert row.status == "error"
    assert row.error == "the key is refused"
    assert row.readings == before.readings
    assert row.burn_unknown_since == NOW


def test_a_reason_keeps_our_own_text_and_hides_another_errors_text(monkeypatch: pytest.MonkeyPatch) -> None:
    source = DeepInfraBalanceSource.model_validate(CREDIT)

    def own(source: DeepInfraBalanceSource, secret: object) -> tuple[float, bool, float]:
        raise SpendError("the key is refused")

    monkeypatch.setattr(balance, "deepinfra_balance", own)
    row = read_balance(source, None, NOW, lambda name: "secret")
    assert row.error == "the key is refused"

    def other(source: DeepInfraBalanceSource, secret: object) -> tuple[float, bool, float]:
        raise ValueError("do-not-publish")

    monkeypatch.setattr(balance, "deepinfra_balance", other)
    row = read_balance(source, None, NOW, lambda name: "secret")
    assert row.error is not None
    assert row.error.startswith("ValueError at ")
    assert "do-not-publish" not in row.error


def test_state_deepinfra_turns_an_unknown_burn_unknown_after_the_window_but_not_under_the_floor() -> None:
    source = DeepInfraBalanceSource.model_validate({**CREDIT, "burn_days": 1.0, "min_burn_hours": 12.0})
    late = NOW + timedelta(days=1, seconds=1)
    row = BalanceRow(
        key="models-credit",
        label="Models credit",
        status="ok",
        error=None,
        readings=readings((0, 500.0)),
        burn_unknown_since=NOW,
    )
    measurement = state_deepinfra(source, row, late)
    assert measurement.state == "unknown"
    assert "has not been since 2031-12-14 15:00 UTC" in measurement.detail
    under_floor = row.model_copy(update={"readings": readings((0, 4.0))})
    measurement = state_deepinfra(source, under_floor, late)
    assert measurement.state == "attention"
    assert "Top it up" in measurement.detail


def test_state_deepinfra_does_not_turn_a_measured_burn_unknown_for_an_old_unknown_stamp() -> None:
    source = DeepInfraBalanceSource.model_validate(CREDIT)
    row = BalanceRow(
        key="models-credit",
        label="Models credit",
        status="ok",
        error=None,
        readings=readings((0, 500.0), (6, 480.0)),
        burn_unknown_since=NOW,
    )
    measurement = state_deepinfra(source, row, NOW + 8 * 24 * HOUR)
    assert measurement.state == "ok"
    assert "has not been since" not in measurement.detail


def test_state_deepinfra_says_when_the_last_reading_failed() -> None:
    source = DeepInfraBalanceSource.model_validate(CREDIT)
    row = BalanceRow(
        key="models-credit",
        label="Models credit",
        status="error",
        error="HTTP 401",
        readings=readings((0, 500.0)),
        burn_unknown_since=NOW,
    )
    measurement = state_deepinfra(source, row, NOW + HOUR)
    assert "not read (HTTP 401); at 2031-12-14 15:00 UTC:" in measurement.detail
    good = row.model_copy(update={"status": "ok", "error": None})
    measurement = state_deepinfra(source, good, NOW + HOUR)
    assert "not read" not in measurement.detail


def test_a_recorded_balance_far_in_the_future_is_unknown_but_a_little_is_not() -> None:
    future = RecordedBalanceSource.model_validate(
        {**RECORDED, "recorded_at": (NOW + 2 * HOUR).isoformat(), "burn_usd_per_day": 0.0}
    )
    assert state_recorded(future, NOW).state == "unknown"
    near = RecordedBalanceSource.model_validate(
        {**RECORDED, "recorded_at": (NOW + timedelta(minutes=30)).isoformat(), "burn_usd_per_day": 0.0}
    )
    assert state_recorded(near, NOW).state == "ok"


def test_zero_burn_text_differs_for_measured_and_stated() -> None:
    source = DeepInfraBalanceSource.model_validate(CREDIT)
    row = BalanceRow(
        key="models-credit",
        label="Models credit",
        status="ok",
        error=None,
        readings=readings((0, 500.0), (12, 500.0)),
        burn_unknown_since=None,
    )
    measured = state_deepinfra(source, row, NOW + 12 * HOUR)
    assert "nothing was spent" in measured.detail
    assert "no burn is expected" not in measured.detail
    recorded = RecordedBalanceSource.model_validate({**RECORDED, "burn_usd_per_day": 0.0})
    stated = state_recorded(recorded, NOW)
    assert "no burn is expected" in stated.detail
    assert "nothing was spent" not in stated.detail


def test_passed_needs_a_reading_from_this_month_and_reports_each_threshold_once() -> None:
    source = DeepInfraSource.model_validate(LINE_TWO_ALERTS)
    row = Row(
        key="models",
        label="Models",
        status="ok",
        mtd_cost_usd=None,
        budget_usd=20.0,
        error=None,
        last_read=None,
        reported_percent=0.0,
    )
    assert monitor.passed(source, row, NOW) == []
    previous = LastRead(at=datetime(2031, 11, 30, 23, tzinfo=timezone.utc), mtd_cost_usd=21.0, budget_usd=20.0)
    row_previous = row.model_copy(update={"last_read": previous})
    assert monitor.passed(source, row_previous, NOW) == []
    exact = LastRead(at=NOW, mtd_cost_usd=16.0, budget_usd=20.0)
    row_exact = row.model_copy(update={"last_read": exact, "reported_percent": 0.0})
    assert monitor.passed(source, row_exact, NOW) == [80.0]
    row_reported = row_exact.model_copy(update={"reported_percent": 80.0})
    assert monitor.passed(source, row_reported, NOW) == []


def test_read_line_marks_a_failed_read_error_and_a_good_one_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    source = DeepInfraSource.model_validate(LINE_TWO_ALERTS)
    monkeypatch.setattr(monitor, "deepinfra", lambda source, now, secret: 2.5)
    good = monitor.read_line(source, None, NOW, lambda name: "secret")
    assert (good.status, good.error) == ("ok", None)

    def own(source: DeepInfraSource, now: datetime, secret: object) -> float:
        raise SpendError("the key is refused")

    monkeypatch.setattr(monitor, "deepinfra", own)
    row = monitor.read_line(source, good, NOW + HOUR, lambda name: "secret")
    assert (row.status, row.error) == ("error", "the key is refused")
    assert row.last_read == good.last_read

    def other(source: DeepInfraSource, now: datetime, secret: object) -> float:
        raise ValueError("do-not-publish")

    monkeypatch.setattr(monitor, "deepinfra", other)
    row = monitor.read_line(source, good, NOW + HOUR, lambda name: "secret")
    assert row.status == "error"
    assert row.error is not None
    assert row.error.startswith("ValueError at ")
    assert "do-not-publish" not in row.error


def test_state_line_says_when_the_last_reading_failed() -> None:
    source = DeepInfraSource.model_validate(LINE_TWO_ALERTS)
    last = LastRead(at=NOW, mtd_cost_usd=1.0, budget_usd=20.0)
    failed = Row(
        key="models",
        label="Models",
        status="error",
        mtd_cost_usd=None,
        budget_usd=20.0,
        error="HTTP 401",
        last_read=last,
        reported_percent=0.0,
    )
    measurement = monitor.state_line(source, failed, NOW + HOUR, comparable=True)
    assert "not read (HTTP 401); at 2031-12-14 15:00 UTC it was" in measurement.detail
    good = failed.model_copy(update={"status": "ok", "error": None, "mtd_cost_usd": 1.0})
    measurement = monitor.state_line(source, good, NOW + HOUR, comparable=True)
    assert "not read" not in measurement.detail
