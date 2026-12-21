"""The one over/under decision, made by ``nousergon_lib.costs.line_verdict``, and what needs a person."""

from __future__ import annotations

from calendar import monthrange
from datetime import datetime, timedelta

from nousergon_lib.costs import line_verdict
from nousergon_lib.spend.models import LastRead, MeteredSource, Reading, Row, Source

OVER = ("over now", "going over")


def project(month_to_date: float, at: datetime) -> float | None:
    """Month end at the month's average rate up to the reading itself. It says nothing about which day
    the money was spent on, so it needs no history and a missed run cannot skew it."""
    elapsed = at - at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if elapsed < timedelta(days=1):
        return None
    return round(month_to_date * (timedelta(days=monthrange(at.year, at.month)[1]) / elapsed), 2)


def grade(source: Source, reading: Reading, previous: Row | None, now: datetime) -> Row:
    """The line's row. Only its last good reading comes from its previous row."""
    cost = reading.BilledCost
    fixed = reading.status == "fixed"
    failed = reading.status == "error"
    projected = cost if fixed or cost is None else project(cost, now)
    last_read = previous.last_read if previous and failed else None
    if reading.status == "ok" and cost is not None:
        last_read = LastRead(at=now, mtd_cost_usd=cost)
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
        last_read=last_read,
    )


def concern(source: MeteredSource, row: Row, now: datetime) -> str | None:
    """What a person must act on, naming the action, or ``None``. An unread line is still judged by its
    last good reading of this month: money spent stays spent, so one failed read is not a recovery."""
    parts: list[str] = []
    last = row.last_read
    if last is not None and (last.at.year, last.at.month) == (now.year, now.month):
        projected = project(last.mtd_cost_usd, last.at)
        verdict = line_verdict(source.budget_usd, last.mtd_cost_usd, projected, last.at.day - 1)
        if verdict in OVER:
            forecast = "" if projected is None else f", forecast ${projected:,.2f}"
            parts.append(f"{verdict}: ${last.mtd_cost_usd:,.2f} of ${source.budget_usd:,.2f}{forecast}, read "
                         f"{last.at:%Y-%m-%d %H:%M} UTC. Stop or slow the line's callers, or raise its budget")
    if row.status == "error" and (last is None or now - last.at > timedelta(hours=source.max_unread_hours)):
        since = "no good reading on record" if last is None else f"not read since {last.at:%Y-%m-%d %H:%M} UTC"
        parts.append(f"spend unknown, {since} ({row.error}). Fix the line's API key or meter")
    return f"{row.label}: {'. '.join(parts)}." if parts else None
