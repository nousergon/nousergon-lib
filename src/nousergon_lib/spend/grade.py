"""The one over/under decision, made by ``nousergon_lib.costs`` from a line's reading and history."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta

from nousergon_lib.costs import forecast, line_verdict
from nousergon_lib.spend.models import Reading, Row, Source


def daily_spend(month: date, month_to_date: Mapping[date, float]) -> dict[date, float]:
    """Spend per day from month-to-date readings. A gap's spend is spread evenly over its days, so
    a monitor that starts or stops mid-month neither loses spend nor piles it on one day."""
    spend: dict[date, float] = {}
    last, total = month - timedelta(days=1), 0.0
    for day in sorted(month_to_date):
        gap = (day - last).days
        for offset in range(1, gap + 1):
            spend[last + timedelta(days=offset)] = (month_to_date[day] - total) / gap
        last, total = day, month_to_date[day]
    return spend


def grade(source: Source, reading: Reading, previous: Row | None, now: datetime) -> Row:
    """The line's row. ``previous`` is its last row: the history and when it became unreadable."""
    today = now.date()
    month = today.replace(day=1)
    cost = reading.BilledCost
    fixed = reading.status == "fixed"
    history = {day: value for day, value in previous.daily.items() if day >= month} if previous else {}
    if reading.status == "ok" and cost is not None:
        history[today] = cost
    spend = daily_spend(month, history)
    outlook = forecast(month, spend, spend, billed_mtd=cost, burst=fixed)
    projected = outlook.projected
    if projected is not None and cost is not None:
        projected = max(projected, cost)  # the forecast excludes today, which may already be past it
    failed = reading.status == "error"
    return Row(
        key=source.line,
        label=source.label or source.line,
        status=reading.status,
        mtd_cost_usd=cost,
        budget_usd=source.budget_usd,
        projected_month_end_usd=projected,
        verdict=line_verdict(source.budget_usd, cost, projected, outlook.complete_days, final=fixed),
        error=reading.reason if failed else None,
        note=None if failed else reading.reason,
        daily=history,
        unknown_since=((previous.unknown_since if previous else None) or now) if failed else None,
    )
