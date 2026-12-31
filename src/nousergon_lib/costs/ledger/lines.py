"""Cost lines from their sources, each with a month-end forecast at its recent pace and its credit split.

A line's forecast is :func:`nousergon_lib.costs.forecast_line` over its complete days: the mean of
its recent days, not the month average, so a burst early in the month does not carry to the end.
Fixed fees (subscriptions, commitments) and configured one-off days count in the month to date and
never in the pace; a stopped lane holds its month to date. A credit pays a line's spend first
(:func:`nousergon_lib.costs.split_credit`): what it paid is never cash, and an unknown split is
unknown, never zero.
"""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from math import fsum, isfinite
from typing import cast

from nousergon_lib.costs import Credit, forecast_line, month_to_date, split_credit
from nousergon_lib.costs.ledger.config import LineSpec
from nousergon_lib.costs.ledger.store import numeric

UTC = timezone.utc


def num(v: object) -> float | None:
    """A finite figure, or ``None``: a string, a bool, ``NaN`` and the infinities are not readings."""
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return None
    f = float(v)
    return f if isfinite(f) else None


def ts(v: object) -> datetime | None:
    """An aware time from ISO text; a naive or unreadable one is ``None``."""
    if not isinstance(v, str) or not v:
        return None
    try:
        t = datetime.fromisoformat(v)
    except ValueError:
        return None
    return t if t.tzinfo is not None else None


def day_of(v: object) -> date | None:
    if not isinstance(v, str) or not v:
        return None
    try:
        return date.fromisoformat(v[:10])
    except ValueError:
        return None


def month_end(month: date) -> date:
    return month.replace(day=monthrange(month.year, month.month)[1])


@dataclass(frozen=True)
class Line:
    """One line's reading. ``mtd_usd`` and ``forecast_usd`` are gross; ``credit_usd`` is what credit paid."""

    line_id: str
    provider: str
    label: str
    budget_usd: float | None
    mtd_usd: float | None
    forecast_usd: float | None
    data_days: int | None
    data_through: date | None = None
    credit_usd: float | None = 0.0
    paid_forecast_usd: float | None = None


# ----------------------------------------------------------------------------- forecast


def line_forecast(
    daily: Mapping[date, float | None],
    month: date,
    through: date | None,
    mtd: float | None,
    spec: LineSpec,
    *,
    one_off: set[date] | None = None,
) -> float | None:
    """The line's month-end spend. ``through`` is its last complete day; ``mtd`` may include today.

    Never below the month to date. A fixed fee is at least the fee; a stopped lane is its month to date.
    """
    if mtd is None:
        return None
    held = {d for d in daily if d.day in spec.one_off_days} | (one_off or set())
    if spec.fixed is not None:
        held |= set(daily)
    base = None
    if through is not None and through.replace(day=1) == month:
        base = forecast_line(daily, month, through, one_off=held, stopped=spec.stopped)
    if spec.fixed is not None:
        fee = spec.fixed.monthly_usd
        if fee is None:
            fee = cast(float, spec.fixed.daily_usd) * monthrange(month.year, month.month)[1]
        return round(max(mtd, fee, base or 0.0), 2)
    if spec.stopped:
        return round(mtd, 2)
    return None if base is None else round(max(base, mtd), 2)


def recent_pace(
    daily: Mapping[date, float | None], through: date | None, spec: LineSpec, pace_days: int = 7
) -> float | None:
    """The mean of the last paced days the forecast used, for the page's 'recent daily' figure."""
    if through is None:
        return None
    paced = [v for d, v in sorted(daily.items()) if d <= through and d.day not in spec.one_off_days]
    if spec.fixed is not None or not paced or any(v is None for v in paced[-pace_days:]):
        return None
    window = cast(list[float], paced[-pace_days:])
    return round(fsum(window) / len(window), 2)


# ----------------------------------------------------------------------------- credit


@dataclass(frozen=True)
class Split:
    credit_usd: float | None
    paid_forecast_usd: float | None


def credit_split(
    daily: Mapping[date, float | None], spec: LineSpec, month: date, forecast: float | None, mtd: float | None
) -> Split:
    """What the line's credits paid this month, and its paid (cash) forecast.

    ``daily`` runs through the newest day read. Credits are consumed in the order listed. Credit
    still left at the newest day is expected to pay the rest of the month's spend, in proportion to
    the days the credit still covers.
    """
    if not spec.credits:
        return Split(0.0, forecast)
    if not daily:
        return Split(None, None) if mtd else Split(0.0, forecast)
    series: Mapping[date, float | None] = daily
    used: list[float] = []
    left: list[tuple[float, date | None]] = []
    for c in spec.credits:
        s = split_credit(series, Credit(c.amount_usd, c.start, c.end, c.remaining_usd))
        if s.credit_usd is None:
            return Split(None, None)
        used.append(s.credit_usd)
        opening = c.remaining_usd if c.start < min(series) and c.remaining_usd is not None else c.amount_usd
        left.append((max(0.0, opening - s.credit_usd), c.end))
        series = s.paid_daily
    credit = round(fsum(used), 2)
    if forecast is None or mtd is None:
        return Split(credit, None)
    last, end = max(daily), month_end(month)
    remaining_days = (end - last).days
    future = max(0.0, forecast - mtd)
    future_credit = 0.0
    for balance, until in left:
        if balance <= 0 or remaining_days <= 0 or (until is not None and until <= last):
            continue
        covered = ((min(until, end) - last).days if until is not None else remaining_days) / remaining_days
        take = min(balance, future * covered)
        future_credit += take
        future -= take
    return Split(credit, round(forecast - credit - future_credit, 2))


def paid_series(daily: Mapping[date, float | None], spec: LineSpec) -> dict[date, float | None]:
    """Each day's paid (cash) spend after every credit; ``None`` where the split is unknown."""
    series: Mapping[date, float | None] = daily
    for c in spec.credits:
        if not series:
            break
        series = split_credit(series, Credit(c.amount_usd, c.start, c.end, c.remaining_usd)).paid_daily
    return dict(series)


# ----------------------------------------------------------------------------- trend lines


#: How far a month to date may fall below the last one before that day reads as unknown, not a refund.
FALL_TOLERANCE_USD = 0.01
#: The reconciliation's tolerance, ``max($1, 2%)`` (:mod:`.trust`). A month to date that falls further
#: than this below the last good one is a bad source read, shown stale; a smaller fall (a refund, a
#: balance-difference source revising down) is shown as read.
RECON_MIN_USD = 1.0
RECON_PCT = 0.02


def tolerance_usd(reference: float) -> float:
    return max(RECON_MIN_USD, RECON_PCT * abs(reference))


def trend_daily(trend: Mapping[date, float | None]) -> dict[date, float | None]:
    """Spend per day from a month-to-date trend: a day less the day before; unknown on either side is unknown.

    A month to date that falls more than a cent below the last one is a bad read, not negative spend,
    so that day is unknown and the next day is compared with the last month to date that did not fall:
    one bad read makes one unknown day, never two wrong ones.
    """
    out: dict[date, float | None] = {}
    before: float | None = 0.0
    for d in sorted(trend):
        mtd = trend[d]
        if mtd is not None and before is not None and mtd < before - FALL_TOLERANCE_USD:
            out[d] = None
            continue
        out[d] = None if mtd is None or before is None else round(mtd - before, 2)
        before = mtd
    return out


def fell_from(trend: Mapping[date, float | None], day: date) -> tuple[date, float] | None:
    """The last good month to date before ``day``, as (day, value), when ``day``'s fell more than
    :func:`tolerance_usd` of it below it: a bad source read, such as a provider meter dropping to 0
    mid-month.

    A day is good unless it fell more than that same tolerance below the good day before it, so a run
    of downward revisions each within it (a refund, a balance-difference source) is a chain of good
    days, each compared with the one before; an unknown day leaves nothing to compare with. ``None``
    when ``day``'s month to date did not fall that far, or is unknown. :func:`trend_daily` keeps its
    one-cent rule, for daily spend only.
    """
    before: tuple[date, float] | None = None
    for d in sorted(trend):
        if d >= day:
            break
        mtd = trend[d]
        if mtd is None:
            before = None
        elif before is None or not _fell(mtd, before[1]):
            before = (d, mtd)
    now = trend.get(day)
    if now is None or before is None or not _fell(now, before[1]):
        return None
    return before


def _fell(mtd: float, good: float) -> bool:
    """A month to date more than :func:`tolerance_usd` below the good one before it: a bad read."""
    return mtd < good - tolerance_usd(good) - 1e-9


def trend_line(line: Line, trend: Mapping[date, float | None], day: date, spec: LineSpec) -> Line:
    """A line known only by its month to date on each day it was read (other providers, meters).

    Each stored day is that day's last reading, so the day's spend is its month to date less the
    day before's. Today is partial, so the pace runs through yesterday. A first stored day after the
    1st holds every earlier day's spend too, so it counts in the month to date and never in the pace.

    A month to date that fell below the last good one (:func:`fell_from`) is kept as read, so the
    stored day records what the source said, but the forecast and the credit split work from the
    last good month to date; the page shows that figure as stale (:func:`.page.page_rows`).
    """
    month = day.replace(day=1)
    full = {d: v for d, v in trend.items() if month <= d < day}
    full[day] = line.mtd_usd
    good = fell_from(full, day)
    mtd = line.mtd_usd
    if good is not None:
        mtd = full[day] = good[1]
    daily = trend_daily(full)
    first = min(daily)
    one_off: set[date] = {first} if first.day != 1 else set()
    through = day - timedelta(days=1) if day > month else None
    forecast = line_forecast(daily, month, through, mtd, spec, one_off=one_off)
    split = credit_split(daily, spec, month, forecast, mtd)
    return Line(
        line.line_id,
        line.provider,
        line.label,
        line.budget_usd,
        line.mtd_usd,
        forecast,
        line.data_days,
        line.data_through,
        split.credit_usd,
        split.paid_forecast_usd,
    )


# ----------------------------------------------------------------------------- sources


def aws_label(key: str) -> str:
    return key if key.startswith(("AWS", "Amazon")) else f"AWS {key}"


def providers_through(doc: Mapping[str, object], monitor: Mapping[str, object] | None) -> date | None:
    """The date the provider rows run through: the monitor's ``expenses_as_of``, never later than the
    document's own reading (the document copied the monitor's rows when it ran)."""
    as_of = ts(monitor.get("expenses_as_of")) if monitor is not None else None
    read = ts(doc.get("checked_at"))
    if as_of is None:
        return None
    return min(as_of, read).astimezone(UTC).date() if read is not None else as_of.astimezone(UTC).date()


def aws_export_through(doc: Mapping[str, object]) -> date | None:
    """The last complete day of the AWS billing export the document carries, or None when it has none."""
    totals = doc.get("totals")
    return day_of(cast(Mapping[str, object], totals).get("through")) if isinstance(totals, Mapping) else None


def lines_from(
    doc: Mapping[str, object], today: date, budgets: Mapping[str, LineSpec], provider_through: date | None = None
) -> list[Line]:
    """Every line the AWS document carries, then each other provider the monitor's rows carry.

    AWS lines arrive forecast and split (see ``cur.aws_document``). Other providers carry only their
    month to date here; :func:`trend_line` forecasts them from the stored days. Budgets come from
    the operator's file only, never from the source documents.
    """
    totals = doc.get("totals")
    empty: Mapping[str, object] = {}
    tot = cast(Mapping[str, object], totals) if isinstance(totals, Mapping) else empty
    aws_days, aws_through = num(tot.get("complete_days")), aws_export_through(doc)
    out: list[Line] = []
    for raw in cast(list[object], doc.get("services") or []):
        if not isinstance(raw, Mapping):
            continue
        r = cast(Mapping[str, object], raw)
        key = str(r.get("key") or "")
        if key:
            out.append(
                Line(
                    f"aws:{key}",
                    "aws",
                    aws_label(key),
                    num(r.get("budget_usd")),
                    num(r.get("mtd_usd")),
                    num(r.get("projected_usd")),
                    None if aws_days is None else int(aws_days),
                    aws_through,
                    num(r.get("credit_usd")),
                    num(r.get("paid_projected_usd")),
                )
            )
    elapsed = (today - today.replace(day=1)).days
    for raw in cast(list[object], doc.get("providers") or []):
        if not isinstance(raw, Mapping):
            continue
        r = cast(Mapping[str, object], raw)
        key = str(r.get("key") or "")
        if not key or key == "aws":
            continue
        spec = budgets.get(key, LineSpec())
        days = num(r.get("complete_days"))
        out.append(
            Line(
                key,
                key,
                spec.label or str(r.get("label") or key),
                spec.monthly_budget_usd,
                num(r.get("mtd_usd")),
                None,
                elapsed if days is None else int(days),
                provider_through,
            )
        )
    return out


def aws_backfill(doc: Mapping[str, object]) -> dict[str, list[tuple[date, float]]]:
    """line_id -> (day, month to date through that day), from the AWS document's daily series."""
    out: dict[str, list[tuple[date, float]]] = {}
    for raw in cast(list[object], doc.get("daily_charts") or []):
        if not isinstance(raw, Mapping):
            continue
        r = cast(Mapping[str, object], raw)
        daily: dict[date, float] = {}
        for p in cast(list[object], r.get("daily_usd") or []):
            if not isinstance(p, Mapping):
                continue
            pt = cast(Mapping[str, object], p)
            usd, d = num(pt.get("usd")), day_of(pt.get("date"))
            if usd is not None and d is not None:
                daily[d] = usd
        if r.get("key"):
            out[f"aws:{r['key']}"] = list(month_to_date(daily).items())
    return out


def provider_backfill(snapshot: Mapping[str, object]) -> dict[str, float]:
    """provider key -> month to date, from one dated monitor snapshot."""
    out: dict[str, float] = {}
    for raw in cast(list[object], snapshot.get("providers") or []):
        if isinstance(raw, Mapping):
            r = cast(Mapping[str, object], raw)
            mtd = num(r.get("mtd_usd"))
            if r.get("key") and r.get("key") != "aws" and mtd is not None:
                out[str(r["key"])] = mtd
    return out


def spend_document_lines(
    document: Mapping[str, object] | None, period: str, budgets: Mapping[str, LineSpec]
) -> list[tuple[Line, datetime]]:
    """Metered lines from a ``nousergon_lib.spend`` document: each row's last good reading of this
    month, and when it was read. A row with no reading this month is a gap, never zero. A line whose
    settings state no budget carries the one the spend monitor read it against."""
    if document is None or document.get("period") != period:
        return []
    out: list[tuple[Line, datetime]] = []
    for raw in cast(list[object], document.get("providers") or []):
        if not isinstance(raw, Mapping):
            continue
        r = cast(Mapping[str, object], raw)
        last = r.get("last_read")
        key = str(r.get("key") or "")
        if not key or not isinstance(last, Mapping):
            continue
        lr = cast(Mapping[str, object], last)
        at, mtd = ts(lr.get("at")), num(lr.get("mtd_cost_usd"))
        if at is None or mtd is None or at.astimezone(UTC).strftime("%Y-%m") != period:
            continue
        spec = budgets.get(key, LineSpec())
        day = at.astimezone(UTC).date()
        out.append(
            (
                Line(
                    key,
                    key,
                    spec.label or str(r.get("label") or key),
                    num(lr.get("budget_usd")) if spec.monthly_budget_usd is None else spec.monthly_budget_usd,
                    mtd,
                    None,
                    (day - day.replace(day=1)).days,
                    day,
                ),
                at,
            )
        )
    return out


def uncapped_windows(config: Mapping[str, object] | None, now: datetime) -> dict[str, str]:
    """provider -> its open ``uncapped_until``. A malformed, naive or past window is not open."""
    models = config.get("models") if config is not None else None
    out: dict[str, str] = {}
    for raw in cast(Mapping[str, object], models).values() if isinstance(models, Mapping) else ():
        if not isinstance(raw, Mapping):
            continue
        spec = cast(Mapping[str, object], raw)
        until, provider = ts(spec.get("uncapped_until")), spec.get("provider")
        if until is not None and now < until and isinstance(provider, str) and provider:
            out[provider] = until.isoformat()
    return out


def reading_rows(
    lines: Sequence[Line], period: str, day: date, read_at: datetime, now: datetime
) -> list[tuple[object, ...]]:
    """Insert values in ``store.COLUMNS`` order."""
    return [
        (
            period,
            day,
            ln.line_id,
            ln.provider,
            ln.label,
            numeric(ln.budget_usd),
            numeric(ln.mtd_usd),
            numeric(ln.forecast_usd),
            ln.data_days,
            "reading",
            read_at,
            now,
            ln.data_through,
            numeric(ln.credit_usd),
            numeric(ln.paid_forecast_usd),
        )
        for ln in lines
    ]


def backfill_rows(
    lines: Sequence[Line],
    period: str,
    aws: Mapping[str, list[tuple[date, float]]],
    providers: Mapping[date, Mapping[str, float]],
    stored: set[tuple[str, date]],
    before: date,
    now: datetime,
) -> list[tuple[object, ...]]:
    """Filled days for every line, only on days before ``before`` that the table does not hold."""
    out: list[tuple[object, ...]] = []
    for ln in lines:
        if ln.provider == "aws":
            points = aws.get(ln.line_id, [])
        else:
            points = [(d, vals[ln.line_id]) for d, vals in sorted(providers.items()) if ln.line_id in vals]
        for d, mtd in points:
            if d < before and (ln.line_id, d) not in stored:
                out.append(
                    (
                        period,
                        d,
                        ln.line_id,
                        ln.provider,
                        ln.label,
                        numeric(ln.budget_usd),
                        numeric(mtd),
                        None,
                        None,
                        "backfill",
                        now,
                        now,
                        d,
                        None,
                        None,
                    )
                )
    return out
