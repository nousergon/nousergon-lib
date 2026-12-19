"""FOCUS cost lines and pure billing-period calculations."""

from __future__ import annotations

from calendar import monthrange
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from math import fsum, isfinite
from types import MappingProxyType

HOLD_DAYS = 7
CENT = 0.005


@dataclass(frozen=True)
class CostLine:
    """FOCUS 1.x column subset with optional effective cost for limited exports."""

    BilledCost: float
    EffectiveCost: float | None
    ChargePeriodStart: datetime
    ChargePeriodEnd: datetime
    BillingPeriodStart: datetime
    ServiceName: str
    ProviderName: str
    ChargeCategory: str
    usage_type: str
    source_type: str


_AWS_SERVICE_NAMES = MappingProxyType(
    {
        "AmazonS3": "Amazon Simple Storage Service",
        "AWSStepFunctions": "AWS Step Functions",
        "AmazonCloudWatch": "AmazonCloudWatch",
        "AWSCostExplorer": "AWS Cost Explorer",
        "AmazonVPC": "Amazon Virtual Private Cloud",
        "AmazonECR": "Amazon EC2 Container Registry (ECR)",
        "AWSSystemsManager": "AWS Systems Manager",
        "AmazonDynamoDB": "Amazon DynamoDB",
        "AWSLambda": "AWS Lambda",
        "AmazonSNS": "Amazon Simple Notification Service",
        "AWSQueueService": "Amazon Simple Queue Service",
        "AWSEvents": "CloudWatch Events",
        "awskms": "AWS Key Management Service",
        "AWSCloudTrail": "AWS CloudTrail",
        "AWSBudgets": "AWS Budgets",
        "AmazonCloudFront": "Amazon CloudFront",
        "AWSResourceGroupsTaggingAPI": "AWS Resource Groups Tagging API",
        "AmazonEventBridgeScheduler": "Amazon EventBridge Scheduler",
        "CodeBuild": "CodeBuild",
        "AWSCodeBuild": "CodeBuild",
        "AmazonSES": "Amazon Simple Email Service",
        "AmazonPolly": "Amazon Polly",
        "AWSFIS": "AWS Fault Injection Simulator",
        "ComputeSavingsPlans": "Savings Plans for AWS Compute usage",
        "AmazonStates": "AWS Step Functions",
    }
)

_CATEGORIES = {
    "Credit": "Credit",
    "Refund": "Credit",
    "Tax": "Tax",
    "Discount": "Adjustment",
    "BundledDiscount": "Adjustment",
    "EdpDiscount": "Adjustment",
    "PrivateRateDiscount": "Adjustment",
    "Fee": "Purchase",
    "RIFee": "Purchase",
    "SavingsPlanRecurringFee": "Purchase",
    "SavingsPlanUpfrontFee": "Purchase",
    "SavingsPlanNegation": "Adjustment",
}
_COMPUTE_USAGE = ("BoxUsage", "SpotUsage", "DedicatedUsage", "HostUsage", "ReservedHostUsage", "UnusedBox")
_COMMITMENT_TYPES = {
    "DiscountedUsage",
    "RIFee",
    "SavingsPlanCoveredUsage",
    "SavingsPlanNegation",
    "SavingsPlanRecurringFee",
    "SavingsPlanUpfrontFee",
}


def _timestamp(value: object) -> datetime:
    timestamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc)


def _cost(value: object) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError("Expected a finite cost")
    amount = float(str(value))
    if not isfinite(amount):
        raise ValueError("Expected a finite cost")
    return amount


def normalize_cur_row(
    row: Mapping[str, object],
    *,
    service_names: Mapping[str, str] = _AWS_SERVICE_NAMES,
    daily_export: bool = False,
) -> CostLine:
    """Normalize a decoded CUR 2.0 row. Hourly exports must include charge end.

    Service aliases are configurable so consumer budgets can retain their keys.
    Commitment rows with incomplete amortization data have unknown EffectiveCost.
    BilledCost retains negative charges, including Savings Plan offsets.
    """
    start = _timestamp(row["line_item_usage_start_date"])
    end_value = row.get("line_item_usage_end_date")
    if end_value is None and not daily_export:
        raise ValueError("Charge period end is required for a non-daily export")
    end = _timestamp(end_value) if end_value is not None else start + timedelta(days=1)
    if end <= start:
        raise ValueError("Charge period end must be after charge period start")

    source_type = str(row.get("line_item_line_item_type") or "")
    usage_type = str(row.get("line_item_usage_type") or "(none)")
    product = str(row.get("line_item_product_code") or "(none)")
    service = str(row.get("product_service_name") or product)
    if source_type == "Tax":
        service = "Tax"
    elif source_type == "SavingsPlanRecurringFee":
        service = service_names.get("ComputeSavingsPlans", "ComputeSavingsPlans")
    elif product == "AmazonEC2":
        compute = any(marker in usage_type for marker in _COMPUTE_USAGE)
        service = "Amazon Elastic Compute Cloud - Compute" if compute else "EC2 - Other"
    else:
        service = service_names.get(product, service)

    billed = _cost(row["line_item_unblended_cost"])
    effective = _effective_cost(row, source_type, billed)
    return CostLine(
        billed,
        effective,
        start,
        end,
        _timestamp(row["bill_billing_period_start_date"]),
        service,
        "AWS",
        _CATEGORIES.get(source_type, "Usage"),
        usage_type,
        source_type,
    )


def _effective_cost(row: Mapping[str, object], source_type: str, billed: float) -> float | None:
    if source_type == "SavingsPlanCoveredUsage":
        value = row.get("savings_plan_net_savings_plan_effective_cost")
        if value is None:
            value = row.get("savings_plan_savings_plan_effective_cost")
    elif source_type == "DiscountedUsage":
        value = row.get("reservation_net_effective_cost")
        if value is None:
            value = row.get("reservation_effective_cost")
    elif source_type in {"SavingsPlanNegation", "SavingsPlanUpfrontFee"}:
        return 0.0
    elif source_type in _COMMITMENT_TYPES:
        return None
    else:
        value = row.get("line_item_net_unblended_cost")
        if value is None:
            return billed
    return _cost(value) if value is not None else None


@dataclass(frozen=True)
class BillingPeriod:
    """Service totals, daily usage and invoice reconciliation for one month."""

    billed_total: float
    services: Mapping[str, float]
    daily: Mapping[str, Mapping[date, float]]
    meters: Mapping[str, Mapping[str, float]]
    meter_daily: Mapping[str, Mapping[str, Mapping[date, float]]]
    usage_days: tuple[date, ...]
    charge_types: Mapping[str, float]


def aggregate_billing_period(
    lines: Iterable[CostLine],
    month: date,
    *,
    include_adjustments: bool = False,
) -> BillingPeriod:
    """Aggregate service spend with paired Savings Plan usage and negations netted.

    Closed-period reports include adjustments posted against outside usage dates.
    The billed total always includes every line billed in the requested month.
    """
    if month.day != 1:
        raise ValueError("Billing month must begin on the first")
    charges: defaultdict[str, list[float]] = defaultdict(list)
    totals: defaultdict[str, list[float]] = defaultdict(list)
    days: defaultdict[str, defaultdict[date, list[float]]] = defaultdict(lambda: defaultdict(list))
    meters: defaultdict[str, defaultdict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    meter_days: defaultdict[str, defaultdict[str, defaultdict[date, list[float]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(list))
    )
    usage_days: set[date] = set()
    for line in lines:
        if line.BillingPeriodStart.date() != month:
            continue
        cost = line.BilledCost
        charges[line.source_type].append(cost)
        if line.source_type in {"SavingsPlanCoveredUsage", "SavingsPlanNegation"}:
            continue
        day = line.ChargePeriodStart.date()
        in_month = day.replace(day=1) == month
        if not in_month and not include_adjustments:
            continue
        service = line.ServiceName
        totals[service].append(cost)
        meters[service][line.usage_type].append(cost)
        if in_month:
            days[service][day].append(cost)
            meter_days[service][line.usage_type][day].append(cost)
            if line.source_type == "Usage":
                usage_days.add(day)
    charge_types = {key: fsum(values) for key, values in charges.items()}
    return BillingPeriod(
        fsum(charge_types.values()),
        {key: fsum(values) for key, values in totals.items()},
        {key: {day: fsum(values) for day, values in series.items()} for key, series in days.items()},
        {key: {meter: fsum(values) for meter, values in usage.items()} for key, usage in meters.items()},
        {
            key: {meter: {day: fsum(values) for day, values in series.items()} for meter, series in usage.items()}
            for key, usage in meter_days.items()
        },
        tuple(sorted(usage_days)),
        charge_types,
    )


def month_to_date(daily: Mapping[date, float]) -> dict[date, float]:
    """Return cumulative spend on each supplied day, including credits."""
    return {day: round(fsum(daily[d] for d in daily if d <= day), 2) for day in sorted(daily)}


@dataclass(frozen=True)
class Forecast:
    projected: float | None
    recent_daily: float | None
    complete_days: int
    through: date | None


def forecast(
    month: date,
    daily: Mapping[date, float],
    usage_days: Iterable[date],
    *,
    billed_mtd: float | None,
    burst: bool = False,
    recent_days: int = 3,
) -> Forecast:
    """Forecast using complete days, excluding the newest observed usage day."""
    if recent_days < 1:
        raise ValueError("Recent window must contain at least one day")
    complete = sorted({day for day in usage_days if day.replace(day=1) == month})[:-1]
    count = len(complete)
    through = complete[-1] if complete else None
    if billed_mtd is None:
        return Forecast(None, None, count, through)
    recent = (
        fsum(daily.get(day, 0.0) for day in complete[-recent_days:]) / recent_days if (count >= recent_days) else None
    )
    if burst or not complete:
        return Forecast(round(billed_mtd, 2) if burst else None, recent, count, through)
    actual = fsum(daily.get(day, 0.0) for day in complete)
    remaining = monthrange(month.year, month.month)[1] - count
    rate = actual / count if recent is None else recent
    return Forecast(round(actual + remaining * rate, 2), recent, count, through)


def forecast_tax(tax_mtd: float, subtotal_mtd: float, subtotal_forecast: float) -> float | None:
    """Apply the observed effective tax rate to the pre-tax projection."""
    return round(tax_mtd * subtotal_forecast / subtotal_mtd, 2) if subtotal_mtd > 0 else None


def line_verdict(
    budget: float | None,
    mtd: float | None,
    projected: float | None,
    days: int | None,
    uncapped_until: str | None = None,
    *,
    final: bool = False,
) -> str:
    """Apply actual budget breaches immediately and hold forecast verdicts for seven days."""
    if uncapped_until is not None:
        return "uncapped trial"
    if budget is None:
        return "no budget"
    if mtd is None:
        return "unknown"
    if mtd > budget + CENT:
        return "over now"
    if final:
        return "on track"
    if days is None or days < HOLD_DAYS or projected is None:
        return "too early"
    if projected > budget + CENT:
        return "going over"
    return "on track"


def spike_verdict(
    spend: float,
    trailing_month_total: float | None,
    *,
    minimum: float,
    share: float,
) -> str:
    """Classify one day's service spend against the account's trailing month."""
    if spend <= 0:
        return "OK"
    if trailing_month_total is None or trailing_month_total <= 0:
        return "UNCONFIGURED"
    if spend >= minimum and spend / trailing_month_total >= share:
        return "CRITICAL"
    return "OK"


@dataclass(frozen=True)
class MonthClose:
    status: str
    reason: str
    unattributed: float | None = None


def close_month(
    billed_total: float,
    *,
    invoice_net: float | None,
    invoice_issued: datetime | None,
    export_updated: datetime | None = None,
    matching_currency: bool = True,
    frozen_gap_limit: float,
) -> MonthClose:
    """A valid invoice confirms closure at cent parity or a small frozen-export gap."""
    if not matching_currency:
        return MonthClose("PRELIMINARY", "currency_mismatch")
    if invoice_net is None or invoice_issued is None:
        return MonthClose("PRELIMINARY", "invoice_unavailable")
    gap = round(round(invoice_net, 2) - round(billed_total, 2), 2)
    if abs(gap) < 0.01:
        return MonthClose("FINAL", "matched")
    if export_updated is not None and export_updated < invoice_issued and abs(gap) < frozen_gap_limit:
        return MonthClose("FINAL", "export_frozen", gap)
    return MonthClose("PRELIMINARY", "export_invoice_mismatch")
