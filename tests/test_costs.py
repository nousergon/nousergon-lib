from datetime import date, datetime, timedelta, timezone

import pytest

from nousergon_lib.costs import (
    CostLine,
    aggregate_billing_period,
    close_month,
    forecast,
    forecast_tax,
    line_verdict,
    month_to_date,
    normalize_cur_row,
    spike_verdict,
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
