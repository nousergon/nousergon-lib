from datetime import date, datetime, timedelta, timezone

import pytest

from nousergon_lib.costs import (
    CostLine,
    Credit,
    LineSpend,
    aggregate_billing_period,
    aws_subtotal,
    close_month,
    fleet_paid_total,
    forecast,
    forecast_line,
    forecast_tax,
    line_verdict,
    month_to_date,
    normalize_cur_row,
    spike_verdict,
    split_credit,
)

MONTH = date(2026, 4, 1)


def cur(
    amount: float,
    *,
    start: str = "2026-04-01",
    charge_type: str = "Usage",
    product: str = "ExampleProduct",
    usage: str = "Requests",
    **columns: object,
) -> CostLine:
    return normalize_cur_row(
        {
            "line_item_usage_start_date": start,
            "bill_billing_period_start_date": MONTH,
            "line_item_unblended_cost": amount,
            "line_item_line_item_type": charge_type,
            "line_item_product_code": product,
            "line_item_usage_type": usage,
            **columns,
        },
        service_names={"ExampleProduct": "Example Service"},
        daily_export=True,
    )


def test_normalizes_focus_columns_and_separates_billed_from_effective_cost() -> None:
    line = cur(10, start="2026-04-01T00:00:00Z", line_item_net_unblended_cost="8.50")
    assert line.BilledCost == 10
    assert line.EffectiveCost == 8.5
    assert line.ServiceName == "Example Service"
    assert line.ProviderName == "AWS"
    assert line.ChargeCategory == "Usage"
    assert line.ChargePeriodStart == line.BillingPeriodStart == datetime(2026, 4, 1, tzinfo=timezone.utc)
    assert line.ChargePeriodEnd == line.ChargePeriodStart + timedelta(days=1)
    covered = cur(10, charge_type="SavingsPlanCoveredUsage", savings_plan_savings_plan_effective_cost=3)
    assert covered.BilledCost == 10
    assert covered.EffectiveCost == 3
    assert cur(7, charge_type="SavingsPlanRecurringFee").EffectiveCost is None


def test_tax_compute_and_unknown_services_keep_budget_identity() -> None:
    assert cur(2, charge_type="Tax").ServiceName == "Tax"
    assert cur(2, charge_type="Tax").ChargeCategory == "Tax"
    assert cur(2, product="AmazonEC2", usage="Regional-SpotUsage:small").ServiceName.endswith(" - Compute")
    assert cur(2, product="AmazonEC2", usage="EBS:VolumeUsage").ServiceName == "EC2 - Other"
    assert cur(2, product="Unmapped").ServiceName == "Unmapped"
    with pytest.raises(ValueError, match="finite cost"):
        cur(float("nan"))
    with pytest.raises(ValueError, match="after charge period start"):
        cur(2, line_item_usage_end_date=MONTH)


def test_closed_period_includes_prior_period_credit_without_adding_a_usage_day() -> None:
    lines = [
        cur(40),
        cur(10, charge_type="SavingsPlanCoveredUsage"),
        cur(-10, charge_type="SavingsPlanNegation"),
        cur(-2, charge_type="Credit", start="2026-03-30"),
        cur(100, bill_billing_period_start_date="2026-03-01"),
    ]
    current = aggregate_billing_period(lines, MONTH)
    closed = aggregate_billing_period(lines, MONTH, include_adjustments=True)
    assert current.services == {"Example Service": 40}
    assert closed.services == {"Example Service": 38}
    assert closed.billed_total == current.billed_total == 38
    assert closed.usage_days == (MONTH,)
    assert closed.daily == {"Example Service": {MONTH: 40}}
    assert closed.meter_daily == {"Example Service": {"Requests": {MONTH: 40}}}
    assert closed.charge_types["SavingsPlanNegation"] == -10


def test_partial_day_is_posted_in_mtd_but_excluded_from_forecast() -> None:
    days = tuple(MONTH + timedelta(days=i) for i in range(8))
    daily = {days[0]: 12, days[-3]: 3, days[-2]: 6, days[-1]: 50}
    assert month_to_date(daily)[days[-1]] == 71
    result = forecast(MONTH, daily, days, billed_mtd=71)
    assert result.complete_days == 7
    assert result.through == days[-2]
    assert result.recent_daily == 3
    assert result.projected == 21 + 23 * 3
    assert forecast_tax(7.1, 71, result.projected) == 9
    assert forecast(MONTH, daily, days[:1], billed_mtd=12).projected is None
    assert forecast(MONTH, daily, days[:2], billed_mtd=12).projected == 360
    assert forecast(MONTH, daily, days, billed_mtd=71, burst=True).projected == 71


def test_budget_holds_forecast_until_seven_complete_days() -> None:
    assert line_verdict(20, 10, 200, 6) == "too early"
    assert line_verdict(20, 10, 200, 7) == "going over"
    assert line_verdict(20, 21, 200, 1) == "over now"
    assert line_verdict(0, 0.01, None, 0) == "over now"
    assert line_verdict(None, 100, 200, 30) == "no budget"
    assert line_verdict(20, None, None, 30) == "unknown"
    assert line_verdict(20, 20, 30, 30, final=True) == "on track"


def test_spike_requires_both_thresholds_and_a_baseline_for_positive_spend() -> None:
    assert spike_verdict(12, 24, minimum=12, share=0.5) == "CRITICAL"
    assert spike_verdict(12, 25, minimum=12, share=0.5) == "OK"
    assert spike_verdict(11, 22, minimum=12, share=0.5) == "OK"
    assert spike_verdict(1, None, minimum=12, share=0.5) == "UNCONFIGURED"
    assert spike_verdict(0, None, minimum=12, share=0.5) == "OK"


def test_finality_requires_issued_invoice_and_limits_frozen_export_exception() -> None:
    issued = datetime(2026, 5, 1, tzinfo=timezone.utc)
    older = issued - timedelta(days=1)
    assert close_month(50, invoice_net=50, frozen_gap_limit=2.0, invoice_issued=None).status == "PRELIMINARY"
    assert (
        close_month(50, invoice_net=50, frozen_gap_limit=2.0, invoice_issued=issued, matching_currency=False).status
        == "PRELIMINARY"
    )
    assert close_month(50, invoice_net=50, frozen_gap_limit=2.0, invoice_issued=issued).status == "FINAL"
    frozen = close_month(50, invoice_net=51.99, frozen_gap_limit=2.0, invoice_issued=issued, export_updated=older)
    assert frozen.status == "FINAL"
    assert frozen.unattributed == 1.99
    assert (
        close_month(50, invoice_net=52, frozen_gap_limit=2.0, invoice_issued=issued, export_updated=older).status
        == "PRELIMINARY"
    )
    assert (
        close_month(50, invoice_net=51.99, frozen_gap_limit=2.0, invoice_issued=issued, export_updated=issued).status
        == "PRELIMINARY"
    )


# A synthetic line: a promotional credit covers its first eight days, then it slows down.
VENDOR_A_CREDITED = [10.0] * 8
VENDOR_A_AFTER = [0, 0, 6, 4, 2, 1, 1, 1, 1, 1, 1, 1, 1]
VENDOR_A_DAILY = {MONTH + timedelta(days=1 + i): v for i, v in enumerate(VENDOR_A_CREDITED + VENDOR_A_AFTER)}
THROUGH = date(2026, 4, 22)
NEXT_MONTH = date(2026, 5, 1)


def day(n: int) -> date:
    return MONTH.replace(day=n)


def test_slowed_line_is_projected_at_its_recent_pace_not_its_month_average() -> None:
    # The month average ($100 over 21 days) would project about $143; its last 7 days cost $7.
    assert forecast_line(VENDOR_A_DAILY, MONTH, THROUGH) == 108.0
    assert forecast_line(VENDOR_A_DAILY, MONTH, THROUGH, stopped=True) == 100.0
    assert forecast_line({**VENDOR_A_DAILY, THROUGH: 3.0}, MONTH, THROUGH, pace_days=1) == 102.0 + 8 * 3
    idle = {**VENDOR_A_DAILY, **{day(d): 0.0 for d in range(16, 23)}}
    assert forecast_line(idle, MONTH, THROUGH) == 93.0


def test_young_line_holds_month_to_date_until_it_has_enough_days() -> None:
    young = {day(20): 2.0, day(21): 4.0}
    assert forecast_line(young, MONTH, day(21)) == 6.0
    assert forecast_line(young, MONTH, day(21), min_days=2) == 33.0


def test_line_that_started_after_through_holds_what_it_has_charged() -> None:
    later = {day(23): 1.5, day(24): 0.5}
    assert forecast_line(later, MONTH, THROUGH) == 2.0
    assert forecast_line(later, MONTH, THROUGH, stopped=True) == 2.0
    assert forecast_line(later, MONTH, THROUGH, min_days=2) == 2.0
    assert forecast_line({day(23): 1.5, day(24): None}, MONTH, THROUGH) is None
    assert forecast_line({day(23): 0.005}, MONTH, THROUGH) == 0.01
    assert forecast_line({}, MONTH, THROUGH) is None
    next_month = {NEXT_MONTH: 5.0}
    assert forecast_line(next_month, MONTH, THROUGH) is None
    assert forecast_line({**later, day(23): 1.0}, MONTH, day(22)) == 1.5


def test_gap_or_unknown_day_gives_no_forecast_rather_than_a_low_one() -> None:
    gap = {d: v for d, v in VENDOR_A_DAILY.items() if d != day(15)}
    assert forecast_line(gap, MONTH, THROUGH) is None
    assert forecast_line({**VENDOR_A_DAILY, THROUGH: None}, MONTH, THROUGH) is None
    with pytest.raises(ValueError, match="finite cost"):
        forecast_line({**VENDOR_A_DAILY, THROUGH: float("inf")}, MONTH, THROUGH)
    with pytest.raises(ValueError, match="first"):
        forecast_line(VENDOR_A_DAILY, THROUGH, THROUGH)
    with pytest.raises(ValueError, match="inside"):
        forecast_line(VENDOR_A_DAILY, MONTH, NEXT_MONTH)
    with pytest.raises(ValueError, match="at least one day"):
        forecast_line(VENDOR_A_DAILY, MONTH, THROUGH, pace_days=0)
    with pytest.raises(ValueError, match="at least one day"):
        forecast_line(VENDOR_A_DAILY, MONTH, THROUGH, min_days=0)


def test_day_one_subscription_is_in_month_to_date_but_not_in_the_pace() -> None:
    # A $200 fee on the 1st, then $2 a day: pacing on the fee would project it past $1,000.
    daily = {MONTH: 202.0, **{day(d): 2.0 for d in range(2, 7)}}
    assert forecast_line(daily, MONTH, day(6)) == 1060.0
    assert forecast_line(daily, MONTH, day(6), one_off={MONTH}) == 260.0
    # A $100 fee and one $1 day: one paced day is too few to project from.
    assert forecast_line({MONTH: 100.0, day(2): 1.0}, MONTH, day(2)) == 101.0
    assert forecast_line(daily, MONTH, day(6), one_off=set(daily)) == 212.0


def test_promotional_credit_is_not_counted_as_paid() -> None:
    expired = split_credit(VENDOR_A_DAILY, Credit(100, day(2), day(9)))
    assert expired.credit_usd == 80
    assert expired.paid_usd == 20
    assert expired.paid_daily[day(9)] == 0
    assert expired.paid_daily[day(12)] == 6
    assert forecast_line(expired.paid_daily, MONTH, THROUGH) == 28.0

    open_ended = split_credit(VENDOR_A_DAILY, Credit(85, day(2)))
    assert open_ended.credit_usd == 85
    assert open_ended.paid_usd == 15
    assert open_ended.credit_daily[day(12)] == 5
    assert open_ended.paid_daily[day(12)] == 1


def test_unknown_day_inside_credit_window_leaves_the_split_unknown() -> None:
    days = {day(1): 5.0, day(2): None, day(3): 5.0, day(9): 5.0}
    split = split_credit(days, Credit(20, day(1), day(5)))
    assert split.credit_daily[day(1)] == 5
    assert split.paid_daily[day(3)] is None
    assert split.paid_daily[day(9)] == 5
    assert split.paid_usd is None
    assert split.credit_usd is None
    refund = split_credit({day(1): -3.0}, Credit(20, day(1)))
    assert (refund.paid_usd, refund.credit_usd) == (-3, 0)
    with pytest.raises(ValueError, match="end on or after"):
        split_credit({}, Credit(1, THROUGH, MONTH))
    with pytest.raises(ValueError, match="not be negative"):
        split_credit({}, Credit(-1, MONTH))


def test_fleet_total_counts_paid_spend_only_and_fails_closed() -> None:
    vendor_a = split_credit(VENDOR_A_DAILY, Credit(100, day(2), day(9)))
    lines = [LineSpend("vendor_a", vendor_a.paid_usd), LineSpend("aws", 100.0), LineSpend("AWS", 0.5)]
    assert fleet_paid_total(lines) == 120.5
    assert aws_subtotal(lines) == 100.5
    assert fleet_paid_total([*lines, LineSpend("vendor_b", None)]) is None
    assert aws_subtotal([LineSpend("aws", None)]) is None
    assert aws_subtotal([LineSpend("vendor_a", 1.0)]) is None
    assert fleet_paid_total([]) is None


def test_missing_day_inside_credit_window_leaves_split_unknown() -> None:
    days = {day(1): 5.0, day(3): 5.0, day(9): 5.0}
    split = split_credit(days, Credit(20, day(1), day(5)))
    assert split.credit_daily[day(1)] == 5
    assert split.paid_daily[day(2)] is None
    assert split.credit_daily[day(3)] is None
    assert day(7) not in split.paid_daily
    assert split.paid_daily[day(9)] == 5
    assert (split.paid_usd, split.credit_usd) == (None, None)
    empty = split_credit({}, Credit(20, MONTH))
    assert (empty.paid_usd, empty.credit_usd) == (None, None)


def test_credit_started_before_the_series_needs_its_opening_balance() -> None:
    next_month = {NEXT_MONTH: 5.0, NEXT_MONTH.replace(day=2): 5.0}
    unknown = split_credit(next_month, Credit(100, day(2)))
    assert (unknown.paid_usd, unknown.credit_usd) == (None, None)
    opened = split_credit(next_month, Credit(100, day(2), remaining_usd=3))
    assert opened.credit_usd == 3
    assert opened.paid_usd == 7
    ended = split_credit(next_month, Credit(100, day(2), day(9)))
    assert (ended.paid_usd, ended.credit_usd) == (10, 0)
    with pytest.raises(ValueError, match="between zero"):
        split_credit(next_month, Credit(100, day(2), remaining_usd=101))


def test_refund_inside_credit_window_returns_credit_before_reducing_paid() -> None:
    days = {day(1): 30.0, day(2): -25.0, day(3): 4.0}
    split = split_credit(days, Credit(20, day(1)))
    assert split.credit_daily[day(1)] == 20
    assert split.paid_daily[day(1)] == 10
    assert split.credit_daily[day(2)] == -20
    assert split.paid_daily[day(2)] == -5
    assert split.credit_daily[day(3)] == 4
    assert (split.paid_usd, split.credit_usd) == (5, 4)


def test_day_before_credit_start_uses_no_credit_even_when_unknown() -> None:
    split = split_credit({day(1): None, day(2): 3.0}, Credit(20, day(2)))
    assert split.paid_daily[day(1)] is None
    assert split.credit_daily[day(1)] == 0
    assert split.credit_usd == 3
    assert split.paid_usd is None
