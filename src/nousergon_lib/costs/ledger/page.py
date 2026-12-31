"""The cost page's one table, projected from the ledger's stored rows.

Every row's ``mtd_usd`` and ``forecast_usd`` are paid (cash) spend: what a credit paid is shown in
``credit_usd`` beside the gross figures, never counted as spend. The first row is the total over
every line, paid only; the second is the AWS subtotal. A verdict comes from the stored row, once:

- ``over now``       month to date already exceeds the budget;
- ``going over``     the forecast exceeds the budget, with at least ``HOLD_DAYS`` days of data;
- ``too early``      fewer days than that and not over yet;
- ``on track``       the forecast is inside the budget;
- ``no budget``      the line has no budget;
- ``unknown``        its paid month to date is unknown;
- ``uncapped trial`` its provider runs a dated uncapped window: the budget is shown, not graded;
- ``stale``          its source data is more than ``STALE_AFTER_DAYS`` days old, or its newest month to
                     date fell below the last good one (a bad source read): the row shows that last
                     good figure and the day it ran through.
"""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date, datetime
from math import fsum
from typing import cast

from nousergon_lib.costs import HOLD_DAYS, LineSpend, aws_subtotal, fleet_paid_total, line_verdict
from nousergon_lib.costs.ledger.config import LineSpec
from nousergon_lib.costs.ledger.lines import fell_from, num, paid_series, trend_daily
from nousergon_lib.costs.ledger.store import (
    BUDGET,
    CREDIT,
    DAY,
    DAYS,
    FORECAST,
    LABEL,
    LINE,
    MTD,
    PAID_FORECAST,
    PROVIDER,
    READ_AT,
    SOURCE,
    THROUGH,
    Values,
)

Row = dict[str, object]
STALE_AFTER_DAYS = 2
TOTAL_ID = "total"
AWS_SUBTOTAL_ID = "aws-subtotal"

#: Stale lines first (no verdict can be trusted), then over lines, then the lines to watch, then the
#: rest; within a group the largest first.
GROUP = {
    "unknown": 0,
    "stale": 0,
    "over now": 1,
    "going over": 2,
    "uncapped trial": 3,
    "no budget": 4,
    "too early": 5,
    "on track": 6,
}
VERDICT = {
    "stale": "Stale data",
    "over now": "Over budget now",
    "going over": "Going over",
    "no budget": "No budget",
    "unknown": "Spend unavailable",
    "too early": "Too early to tell",
    "on track": "On track",
    "uncapped trial": "Uncapped trial",
}
STATE = {
    "unknown": "DEGRADED",
    "stale": "FAILED",
    "over now": "DEGRADED",
    "going over": "DEGRADED",
    "no budget": "DEGRADED",
    "too early": "HEALTHY",
    "on track": "HEALTHY",
    "uncapped trial": "HEALTHY",
}


def is_stale(through: date | None, today: date) -> bool:
    """Data more than STALE_AFTER_DAYS days old; a line with no date at all is stale too."""
    return through is None or (today - through).days > STALE_AFTER_DAYS


def note(
    st: str,
    days: int | None,
    budget: float | None,
    mtd: float | None,
    forecast: float | None,
    uncapped_until: str | None = None,
    through: date | None = None,
    today: date | None = None,
    label: str | None = None,
) -> str:
    if st == "unknown":
        return "paid month-to-date spend is unavailable"
    if st == "stale":
        if through is None:
            return "its source gives no date its data runs through; no budget verdict"
        age = (today - through).days if today is not None else 0
        return (
            f"data runs through {through.isoformat()[5:]}, {age} days old; no budget verdict "
            f"on data over {STALE_AFTER_DAYS} days old"
        )
    if st == "uncapped trial":
        return (
            f"uncapped trial until {(uncapped_until or '')[5:10]}: spend is measured daily and not capped; "
            f"${budget or 0:,.0f} budget returns after the trial"
        )
    if st == "over now":
        return f"${(mtd or 0) - (budget or 0):,.0f} over its ${budget or 0:,.0f} budget already"
    if st == "going over":
        return f"forecast ${(forecast or 0) - (budget or 0):,.0f} over its budget"
    if st == "too early":
        if forecast is None and mtd is not None and days is not None and days >= HOLD_DAYS:
            return f"forecast unknown: {label or 'this line'} is missing a day of data"
        return f"{days or 0} of {HOLD_DAYS} days of data; no verdict yet"
    if st == "no budget":
        return "spending with no budget line"
    return f"${(budget or 0) - (forecast if forecast is not None else (mtd or 0)):,.0f} to spare"


def daily_spend(trend: Mapping[str, float | None]) -> dict[str, float | None]:
    """Spend per stored day, as :func:`.lines.trend_daily` gives it: a falling month to date is unknown."""
    daily = trend_daily({date.fromisoformat(day): mtd for day, mtd in trend.items()})
    return {day.isoformat(): spend for day, spend in daily.items()}


def _paid(mtd: float | None, credit: float | None, credited: bool) -> float | None:
    """Paid month to date: gross less credit. A credited line with no recorded split is unknown."""
    if mtd is None:
        return None
    if credit is None:
        return None if credited else mtd
    return round(mtd - credit, 2)


def _row(
    line_id: str,
    provider: str,
    label: str,
    budget: float | None,
    mtd: float | None,
    forecast: float | None,
    days: int | None,
    trend: Mapping[str, float | None],
    as_of: date,
    period: str,
    uncapped_until: str | None = None,
    through: date | None = None,
    today: date | None = None,
    *,
    stale: bool = False,
) -> Row:
    """``stale`` marks the row stale whatever its date says, as a fallen month to date does."""
    stale = stale or (today is not None and is_stale(through, today))
    st = "stale" if stale else line_verdict(budget, mtd, forecast, days, uncapped_until)
    daily = daily_spend(trend)
    verdict = VERDICT[st] + (f" until {uncapped_until[5:10]}" if uncapped_until and not stale else "")
    return {
        "line_id": line_id,
        "service": label,
        "provider": provider,
        "billing_period": period,
        "budget_usd": budget,
        "mtd_usd": mtd,
        "forecast_usd": forecast,
        "mtd_trend": dict(trend),
        "daily_usd": daily,
        "day_usd": daily.get(as_of.isoformat()),
        "data_days": days,
        "status": st,
        "uncapped_until": uncapped_until,
        "state": STATE[st],
        "verdict": verdict,
        "data_through": through.isoformat() if through is not None else None,
        "note": note(st, days, budget, mtd, forecast, uncapped_until, through, today, label),
        "as_of": as_of.isoformat(),
    }


def _order(r: Row) -> tuple[int, float, str]:
    size = num(r.get("forecast_usd")) or num(r.get("mtd_usd")) or 0.0
    return GROUP[str(r["status"])], -size, str(r["service"])


def _paid_trend(recs: Sequence[Values], spec: LineSpec | None) -> dict[str, float | None]:
    gross = {cast(date, r[DAY]): num(r[MTD]) for r in recs}
    if spec is None:
        return {d.isoformat(): v for d, v in gross.items()}
    paid = paid_series(trend_daily(gross), spec)
    out: dict[str, float | None] = {}
    running: float | None = 0.0
    for d in sorted(gross):
        value = paid.get(d)
        running = None if running is None or value is None else round(running + value, 2)
        out[d.isoformat()] = running
    return out


def page_rows(
    stored: Sequence[Values],
    period: str,
    uncapped: Mapping[str, str] | None = None,
    today: date | None = None,
    credits: Mapping[str, LineSpec] | None = None,
    missing: Sequence[tuple[str, str]] = (),
    *,
    aws_through: date | None = None,
) -> list[Row]:
    """The page's rows from the stored month: each line's newest reading, its paid month to date,
    paid forecast and paid spend per day, then a total row and an AWS subtotal row in front.

    ``credits`` maps each line with a credit to its settings. Its newest row's stored split gives its
    paid figures, and its paid trend comes from splitting the stored days again: a day whose split
    cannot be known is unknown, never counted as cash.

    ``missing`` names the month's required sources that gave nothing, as (scope, name): a missing
    ``aws`` source makes the AWS subtotal unknown, and any missing source makes the total unknown.
    A total built from the other lines would understate the month.
    """
    by_line: dict[str, list[Values]] = {}
    for r in stored:
        by_line.setdefault(str(r[LINE]), []).append(r)
    # The AWS billing export is one document for every service: a service that stops appearing in an export
    # that keeps arriving has had no new charges, and one still in it is as fresh as the export. So every AWS
    # line runs to ``aws_through``, the cutoff of the export this run read, earlier or later than its own rows:
    # a replacement export that moves the cutoff back moves every line back with it. It comes from the
    # document, not the stored rows: a row equal but for its read time is not rewritten, so the stored rows
    # cannot tell which export is the newest. Without a cutoff each line keeps its own.
    rows: list[Row] = []
    for line_id, recs in by_line.items():
        recs = sorted(recs, key=lambda r: cast(date, r[DAY]))
        readings = [r for r in recs if r[SOURCE] == "reading"]
        last = readings[-1] if readings else recs[-1]
        spec = (credits or {}).get(line_id)
        has_credit = spec is not None
        gross, credit = num(last[MTD]), num(last[CREDIT])
        mtd = _paid(gross, credit, has_credit)
        gross_forecast = num(last[FORECAST])
        forecast = num(last[PAID_FORECAST]) if (has_credit or last[PAID_FORECAST] is not None) else gross_forecast
        days = int(cast(int, last[DAYS])) if last[DAYS] is not None else None
        trend = _paid_trend(recs, spec)
        stored_through = last[THROUGH]
        through: date = stored_through if isinstance(stored_through, date) else cast(date, last[DAY])
        if str(last[PROVIDER]) == "aws" and aws_through is not None:
            through = aws_through
        # A month to date that fell below the last good one is a bad read: show the good one, as stale.
        good = None
        if str(last[PROVIDER]) != "aws":
            good = fell_from({cast(date, r[DAY]): num(r[MTD]) for r in recs}, cast(date, last[DAY]))
        fallen = gross
        if good is not None:
            good_row = next(r for r in recs if r[DAY] == good[0])
            gross = good[1]
            mtd = _paid(gross, credit, has_credit)
            good_through = good_row[THROUGH]
            through = good_through if isinstance(good_through, date) else good[0]
            # A fallen read with no forecast takes the good day's, so the total still has a forecast.
            # The row stays stale, and the total names it as short of today.
            good_gross = num(good_row[FORECAST])
            good_paid = (
                num(good_row[PAID_FORECAST]) if (has_credit or good_row[PAID_FORECAST] is not None) else good_gross
            )
            if forecast is None and good_paid is not None:
                gross_forecast, forecast = good_gross, good_paid
        row = _row(
            line_id,
            str(last[PROVIDER]),
            str(last[LABEL]),
            num(last[BUDGET]),
            mtd,
            forecast,
            days,
            trend,
            cast(date, last[DAY]),
            period,
            (uncapped or {}).get(str(last[PROVIDER])),
            through,
            today,
            stale=good is not None,
        )
        if good is not None:
            row["note"] = (
                f"month to date read ${fallen or 0:,.2f} on {cast(date, last[DAY]).isoformat()[5:]}, below the "
                f"${good[1]:,.2f} of {good[0].isoformat()[5:]}: a bad source read. Showing the last good figure, "
                f"through {through.isoformat()[5:]}; no budget verdict"
            )
        row.update(
            gross_mtd_usd=gross,
            credit_usd=credit if credit is not None else (None if has_credit else 0.0),
            gross_forecast_usd=gross_forecast,
            read_at=cast(datetime, last[READ_AT]).isoformat(),
        )
        rows.append(row)
    rows.sort(key=_order)
    lines = list(rows)
    aws = [r for r in lines if r["provider"] == "aws"]
    aws_missing = [name for scope, name in missing if scope == "aws"]
    if aws or aws_missing:
        subtotal = (
            _sum_row(aws, period, AWS_SUBTOTAL_ID, "aws", "AWS (subtotal)", aws_subtotal)
            if aws
            else _row(AWS_SUBTOTAL_ID, "aws", "AWS (subtotal)", None, None, None, None, {}, today or date.min, period)
        )
        rows.insert(0, _unknown(subtotal, aws_missing) if aws_missing else subtotal)
    if lines or missing:
        total = (
            _sum_row(lines, period, TOTAL_ID, "all", "All services (total)", fleet_paid_total)
            if lines
            else _row(TOTAL_ID, "all", "All services (total)", None, None, None, None, {}, today or date.min, period)
        )
        rows.insert(0, _unknown(total, [name for _, name in missing]) if missing else total)
    for i, r in enumerate(rows):
        r["rank"] = i
    return rows


def _unknown(row: Row, sources: Sequence[str]) -> Row:
    """A sum missing a whole source: its figures are unknown, never the sum of what did arrive."""
    trend = cast(Mapping[str, object], row["mtd_trend"])
    row.update(
        mtd_usd=None,
        forecast_usd=None,
        gross_mtd_usd=None,
        credit_usd=None,
        gross_forecast_usd=None,
        mtd_trend=dict.fromkeys(trend),
        daily_usd=dict.fromkeys(trend),
        day_usd=None,
        status="unknown",
        state=STATE["unknown"],
        verdict=VERDICT["unknown"],
        note=f"unknown: no figures from {' or '.join(sources)}, so a sum of the other lines would understate it",
    )
    return row


def _sum_row(
    rows: Sequence[Row],
    period: str,
    line_id: str,
    provider: str,
    label: str,
    summed: Callable[[Iterable[LineSpend]], float | None],
) -> Row:
    """Lines together, paid only. A day's figure carries each line's latest month to date up to that
    day, so a line that started reporting later never makes the sum dip; an unknown one is unknown."""

    def paid(field: str) -> float | None:
        return summed([LineSpend(str(r["provider"]), num(r.get(field))) for r in rows])

    days_all = sorted({d for r in rows for d in cast(Mapping[str, object], r["mtd_trend"])})
    trend: dict[str, float | None] = {}
    for d in days_all:
        latest: list[float | None] = []
        for r in rows:
            seen = [v for k, v in sorted(cast(Mapping[str, float | None], r["mtd_trend"]).items()) if k <= d]
            latest.append(seen[-1] if seen else 0.0)
        trend[d] = None if None in latest else round(fsum(cast(list[float], latest)), 2)
    day_counts = [cast(int, r["data_days"]) for r in rows if r.get("data_days") is not None]
    budgets = [num(r.get("budget_usd")) for r in rows]
    budget = None if any(b is None for b in budgets) else round(fsum(cast(list[float], budgets)), 2)
    mtd, forecast = paid("mtd_usd"), paid("forecast_usd")
    gross = [num(r.get("gross_mtd_usd")) for r in rows]
    credit = [num(r.get("credit_usd")) for r in rows]
    out = _row(
        line_id,
        provider,
        label,
        budget,
        mtd,
        forecast,
        min(day_counts) if day_counts else None,
        trend,
        max(date.fromisoformat(str(r["as_of"])) for r in rows),
        period,
    )
    out.update(
        gross_mtd_usd=None if None in gross else round(fsum(cast(list[float], gross)), 2),
        credit_usd=None if None in credit else round(fsum(cast(list[float], credit)), 2),
        gross_forecast_usd=None,
    )
    if budget is None:
        missing = [str(r["service"]) for r in rows if num(r.get("budget_usd")) is None]
        out["note"] = f"{len(missing)} line(s) without a budget: {', '.join(missing[:5])}"
        summed_budget = round(fsum(num(r.get("budget_usd")) or 0.0 for r in rows), 2)
        out["budget_usd"] = summed_budget
        st = line_verdict(summed_budget, mtd, forecast, cast("int | None", out["data_days"]))
        out.update(status=st, state=STATE[st], verdict=VERDICT[st])
    unknown = [str(r["service"]) for r in rows if r.get("forecast_usd") is None and r.get("mtd_usd") is not None]
    if forecast is None and unknown:
        named = f"{', '.join(unknown[:5])}{' and more' if len(unknown) > 5 else ''}"
        lead = f"forecast unknown: {len(unknown)} line{'s' if len(unknown) != 1 else ''} missing a day of data: {named}"
        out["note"] = lead if budget is not None else f"{lead}. {out['note']}"
    over = [str(r["service"]) for r in rows if r["status"] in ("over now", "going over")]
    if over:
        out["note"] = (
            f"{len(over)} line{'s' if len(over) != 1 else ''} over or going over: "
            f"{', '.join(over[:5])}{' and more' if len(over) > 5 else ''}. " + str(out["note"])
        )
    stale = [str(r["service"]) for r in rows if r["status"] == "stale"]
    if stale:
        out["note"] = (
            f"{len(stale)} line{'s' if len(stale) != 1 else ''} on stale data, so this total is short "
            f"of today: {', '.join(stale[:5])}{' and more' if len(stale) > 5 else ''}. " + str(out["note"])
        )
    throughs = [str(r["data_through"]) for r in rows if r.get("data_through")]
    out["data_through"] = min(throughs) if throughs else None
    return out


PACE = {
    "on track": "under",
    "going over": "over",
    "over now": "over",
    "no budget": "unbudgeted",
    "uncapped trial": "fixed",
    "too early": "no_period_yet",
    "unknown": "no_period_yet",
    "stale": "error",
}


def console_spend(rows: Sequence[Row], doc: Mapping[str, object], now: datetime) -> Row:
    """The spend panes the page shows beside the table: AWS services, providers and fleet totals, paid."""
    details = {str(r["key"]): r for r in cast(list[Row], doc.get("services") or [])}
    lines = [r for r in rows if r["line_id"] not in (TOTAL_ID, AWS_SUBTOTAL_ID)]
    services: list[Row] = []
    for row in lines:
        if row["provider"] == "aws":
            key = str(row["line_id"]).removeprefix("aws:")
            extra = details.get(key, {})
            services.append(
                {
                    **row,
                    "key": key,
                    "pace": PACE.get(str(row["status"])),
                    "projected_usd": row["forecast_usd"],
                    "top_usage_types": extra.get("top_usage_types"),
                    "recent_daily_usd": extra.get("recent_daily_usd"),
                    "why": row["note"],
                }
            )
    by_service = {str(r["key"]): r for r in services}
    n_days = monthrange(now.year, now.month)[1]
    daily: list[Row] = []
    for chart in cast(list[Row], doc.get("daily_charts") or []):
        row = by_service.get(str(chart["key"]))
        if row is None:
            continue
        budget = num(row["budget_usd"])
        daily_budget = budget / n_days if budget is not None else None
        values = [float(cast(float, p["usd"])) for p in cast(list[Row], chart["daily_usd"])]
        daily.append(
            {
                **row,
                **chart,
                "through": row["data_through"],
                "daily_budget_usd": daily_budget,
                "peak_day_usd": max(values, default=None),
                "days_over_daily_budget": (
                    sum(v > daily_budget + 1e-9 for v in values) if daily_budget is not None else None
                ),
            }
        )
    subtotal = next((r for r in rows if r["line_id"] == AWS_SUBTOTAL_ID), None)
    totals = cast(Row, doc.get("totals") or {})
    providers: list[Row] = [
        {
            "key": "aws",
            "label": "AWS (billing export)",
            "mtd_usd": subtotal["mtd_usd"] if subtotal else None,
            "projected_usd": subtotal["forecast_usd"] if subtotal else None,
            "budget_usd": totals.get("budget_usd"),
            "complete_days": totals.get("complete_days"),
            "through": totals.get("through"),
            "pace": PACE.get(str(subtotal["status"]), "no_period_yet") if subtotal else "no_period_yet",
            "status": "ok" if totals else "no_period_yet",
        }
    ]
    for row in lines:
        if row["provider"] != "aws":
            providers.append(
                {
                    "key": row["line_id"],
                    "label": row["service"],
                    "mtd_usd": row["mtd_usd"],
                    "projected_usd": row["forecast_usd"],
                    "budget_usd": row["budget_usd"],
                    "pace": PACE.get(str(row["status"])),
                    "why": row["note"],
                }
            )
    fleet: Row = {"providers": len(providers)}
    for name, missing_name in (
        ("mtd_usd", "missing_mtd"),
        ("projected_usd", "missing_projection"),
        ("budget_usd", "missing_budget"),
    ):
        values = {str(r["key"]): num(r.get(name)) for r in providers}
        missing = sorted(k for k, v in values.items() if v is None)
        fleet[name] = None if missing else round(fsum(v for v in values.values() if v is not None), 2)
        fleet[missing_name] = missing
    fleet_budget, fleet_projection = num(fleet["budget_usd"]), num(fleet["projected_usd"])
    fleet["pace"] = (
        None if not fleet_budget or fleet_projection is None else "over" if fleet_projection > fleet_budget else "under"
    )
    return {"services": services, "providers": providers, "daily_charts": daily, "fleet_totals": fleet}


def artifact(rows: Sequence[Row], usage: Sequence[Row], doc: Mapping[str, object], now: datetime, source: str) -> Row:
    """``table.json``: the same top-level fields the page reads from the ops ledger."""
    return {
        "schema_version": 1,
        "generated_utc": now.isoformat(),
        "source": source,
        "rows": list(rows),
        "usage": list(usage),
        "billing_period": doc.get("billing_period"),
        "aws": doc.get("totals"),
        **console_spend(rows, doc, now),
        "checked_at": now.isoformat(),
    }
