"""The one over/under decision, made by ``nousergon_lib.costs.line_verdict`` from this run's reading."""

from __future__ import annotations

from calendar import monthrange
from datetime import datetime, timedelta

from nousergon_lib.costs import line_verdict
from nousergon_lib.spend.models import Reading, Row, Source


def project(month_to_date: float, now: datetime) -> float | None:
    """Month end at the month's average rate up to the reading itself. It says nothing about which day
    the money was spent on, so it needs no history and a missed run cannot skew it."""
    elapsed = now - now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if elapsed < timedelta(days=1):
        return None
    return round(month_to_date * (timedelta(days=monthrange(now.year, now.month)[1]) / elapsed), 2)


def grade(source: Source, reading: Reading, previous: Row | None, now: datetime) -> Row:
    """The line's row. Only how long the line has been unreadable comes from its previous row."""
    cost = reading.BilledCost
    fixed = reading.status == "fixed"
    failed = reading.status == "error"
    projected = cost if fixed or cost is None else project(cost, now)
    return Row(
        key=source.line,
        label=source.label or source.line,
        status=reading.status,
        mtd_cost_usd=cost,
        budget_usd=source.budget_usd,
        projected_month_end_usd=projected,
        verdict=line_verdict(source.budget_usd, cost, projected, now.day - 1, final=fixed),
        error=reading.reason if failed else None,
        note=None if failed else reading.reason,
        unknown_since=((previous.unknown_since if previous else None) or now) if failed else None,
    )
