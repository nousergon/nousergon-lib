"""Each model's weekly usage reading, one row per model per hour, charted against its backstop.

The readings come from the plan meters' own records; an optional backstop record (refreshed hourly)
carries the backstop line, and a meter's newer reading of a model replaces that model's copy. With no
backstop, each model's reading comes from its meter record alone, and a missing or stale record gives
no row rather than a zero. A new week's earlier nights are filled once from the nightly copies.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from typing import cast
from zoneinfo import ZoneInfo

from nousergon_lib.costs.ledger.config import UsageSpec
from nousergon_lib.costs.ledger.lines import num, ts
from nousergon_lib.costs.ledger.store import (
    USAGE_COLUMNS,
    WEEK,
    WEEK_FIELDS,
    LedgerState,
    Values,
    Week,
    buffer,
    numeric,
)

UTC = timezone.utc
#: The two readers may round the same weekly reset differently.
SAME_WEEK = timedelta(hours=2)
Row = dict[str, object]
ReadJson = Callable[[str], "Mapping[str, object] | None"]


@dataclass(frozen=True)
class Reading:
    model: str
    hour: datetime
    week_resets_at: datetime
    meter_pct: float | None
    backstop_pct: float | None
    night: str
    read_at: datetime


def readings_from(record: Mapping[str, object], models: Mapping[str, str]) -> list[Reading]:
    """One reading per model the record measured, on the hour it was read. A row naming no week is skipped."""
    out: list[Reading] = []
    for raw in cast(list[object], record.get("rows") or []):
        if not isinstance(raw, Mapping):
            continue
        r = cast(Mapping[str, object], raw)
        model = str(r.get("meter") or "")
        resets = ts(r.get("week_resets_at"))
        read_at = ts(r.get("read_at")) or ts(record.get("read_at"))
        if model not in models or resets is None or read_at is None:
            continue
        hour = read_at.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        out.append(
            Reading(
                model,
                hour,
                resets.astimezone(UTC),
                num(r.get("meter_pct")),
                num(r.get("backstop_pct")),
                str(r.get("night") or ""),
                read_at,
            )
        )
    return out


#: The weekly-window record :mod:`nousergon_lib.spend.plan` writes (the Codex plan meter).
WEEKLY_WINDOW_SCHEMA = "codex-usage/1"
#: Every weekly-window record :mod:`nousergon_lib.spend.plan` writes: the Codex and Claude plan meters
#: write the same fields under their own schema names.
WEEKLY_WINDOW_SCHEMAS = frozenset({WEEKLY_WINDOW_SCHEMA, "claude-usage/1"})


def plan_rows(plan: Mapping[str, object]) -> Mapping[str, object]:
    """The record in the plan meters' ``generated_at``/``rows`` shape. Pure.

    A ``codex-usage/1`` or ``claude-usage/1`` record states one weekly window: its ``meter.observed_at`` (or ``utc``) is when
    it was read, ``weekly.used_percent`` and ``weekly.resets_at`` are the reading, and a meter that is
    stale or not ``measured`` gives a stale row, never a reading. Any other record is returned as it is."""
    if plan.get("schema") not in WEEKLY_WINDOW_SCHEMAS:
        return plan
    meter = plan.get("meter")
    empty: Mapping[str, object] = {}
    m = cast(Mapping[str, object], meter) if isinstance(meter, Mapping) else empty
    weekly = plan.get("weekly")
    w = cast(Mapping[str, object], weekly) if isinstance(weekly, Mapping) else None
    row: Row = {
        "weekly_pct": w.get("used_percent") if w is not None else None,
        "weekly_resets_at": w.get("resets_at") if w is not None else None,
        "stale": bool(m.get("stale")) or m.get("confidence") != "measured",
    }
    return {"generated_at": m.get("observed_at") or plan.get("utc"), "rows": [row] if w is not None else []}


def live_pct(plan: Mapping[str, object] | None, now: datetime) -> tuple[float, datetime, datetime] | None:
    """The meter record's newest reading: (``used_percent``, read at, week resets at).

    The first row carrying a reading wins, so an empty row never shadows the one after it. A record
    missing any of them, measured as unmeasured, marked stale, or outside the last two hours of the
    week it states gives ``None``, so stale data never reaches the page as a reading."""
    if plan is None:
        return None
    plan = plan_rows(plan)
    at = ts(plan.get("generated_at"))
    if at is None or plan.get("stale"):
        return None
    for row in cast(list[object], plan.get("rows") or []):
        if not isinstance(row, Mapping):
            continue
        r = cast(Mapping[str, object], row)
        pct, resets = num(r.get("weekly_pct")), ts(r.get("weekly_resets_at"))
        if pct is None or not 0 <= pct <= 100 or resets is None:
            continue
        if r.get("state") == "unmeasured" or r.get("stale"):
            continue
        if not timedelta(0) <= now - at <= timedelta(hours=2) or not resets - WEEK <= now < resets:
            continue
        return pct, at, resets
    return None


def with_live(
    readings: Sequence[Reading], plan: Mapping[str, object] | None, model: str, now: datetime
) -> list[Reading]:
    """Where the live meter's reading is newer and of the same week, it is that model's reading. The
    backstop and the week stay the record's, so the reading lands on the same week's chart."""
    live = live_pct(plan, now)
    if live is None:
        return list(readings)
    pct, at, resets = live
    out: list[Reading] = []
    for rd in readings:
        if rd.model == model and at > rd.read_at and abs(resets - rd.week_resets_at) <= SAME_WEEK:
            rd = replace(
                rd, meter_pct=pct, read_at=at, hour=at.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
            )
        out.append(rd)
    return out


def meter_reading(plan: Mapping[str, object] | None, model: str, spec: UsageSpec, now: datetime) -> Reading | None:
    """The model's reading from its own meter record alone, or ``None``: no backstop copy, so the week's
    window and ``used_percent`` come from the record and ``backstop_pct`` is the configured cap."""
    live = live_pct(plan, now)
    if live is None:
        return None
    pct, at, resets = live
    return Reading(
        model,
        at.astimezone(UTC).replace(minute=0, second=0, microsecond=0),
        resets.astimezone(UTC),
        pct,
        spec.cap_pct,
        "",
        at,
    )


def usage_values(rd: Reading, source: str, now: datetime) -> Values:
    return (
        rd.model,
        rd.hour,
        rd.week_resets_at,
        numeric(rd.meter_pct),
        numeric(rd.backstop_pct),
        rd.night,
        source,
        rd.read_at,
        now,
    )


def pace_pct(
    at: datetime,
    resets: datetime,
    spec: UsageSpec,
    *,
    free_pct: float | None = None,
    reached_at: datetime | None = None,
) -> float | None:
    """The even pace from the week's start, or from the hour its free share was first reached."""
    start = resets - WEEK
    hours = (at - start).total_seconds() / 3600
    if free_pct is None:
        return round(min(spec.cap_pct, max(0.0, spec.cap_pct * hours / spec.pace_hours)), 2)
    if reached_at is None or at < reached_at:
        return None
    if hours >= spec.pace_hours:
        return spec.cap_pct
    free_hours = (reached_at - start).total_seconds() / 3600
    return round(free_pct + (spec.cap_pct - free_pct) * (hours - free_hours) / (spec.pace_hours - free_hours), 2)


def collect_usage(
    state: LedgerState, read: ReadJson, now: datetime, readings: Sequence[Reading], spec: UsageSpec
) -> None:
    tz = ZoneInfo(spec.timezone)
    copied = {(model, resets): rows for model, resets, rows in state.weeks}
    active = {model: resets for model, resets, _ in state.weeks}
    pending = {(r[0], r[1]): r for r in state.usage}
    nights: dict[date, list[Reading]] = {}
    keys = ("model", "hour")
    for rd in readings:
        model, resets = rd.model, rd.week_resets_at
        stored = {(r[0], r[1]): r for r in copied.get((model, resets), [])}
        _ = buffer(
            stored,
            pending,
            [r for r in state.usage if r[0] == model and r[2] == resets],
            USAGE_COLUMNS,
            WEEK_FIELDS,
            keys,
        )
        history: list[Values] = []
        if not stored and spec.backstop_night_key is not None:
            d = (resets - WEEK).astimezone(tz).date()
            while d < now.astimezone(tz).date():
                if d not in nights:
                    doc = read(spec.backstop_night_key.format(night=d.isoformat()))
                    nights[d] = readings_from(doc, spec.labels) if doc is not None else []
                history.extend(
                    usage_values(old, "backfill", now)
                    for old in nights[d]
                    if old.model == model and old.week_resets_at == resets
                )
                d += timedelta(days=1)
        _ = buffer(stored, pending, [*history, usage_values(rd, "reading", now)], USAGE_COLUMNS, WEEK_FIELDS, keys)
        copied[model, resets] = sorted(stored.values(), key=lambda r: cast(datetime, r[1]))
        active[model] = resets
    state.weeks = [(model, resets, copied[model, resets]) for model, resets in active.items()]
    state.usage = list(pending.values())


def _f(v: object) -> float | None:
    return num(float(str(v))) if v is not None else None


def hour_labels(hours: Sequence[datetime], spec: UsageSpec) -> list[str]:
    """One label per UTC hour: its local hour in ``spec.timezone``, as ``"%a %m-%d %H:00"``.

    On the night the clocks fall back two UTC hours share a local hour, so a label that would repeat
    carries the zone abbreviation (``"Sun 11-01 01:00 EDT"``, ``"Sun 11-01 01:00 EST"``) and keeps both
    readings; every other hour keeps the plain form."""
    tz = ZoneInfo(spec.timezone)
    plain = [t.astimezone(tz).strftime("%a %m-%d %H:00") for t in hours]
    repeated = {lab for lab, n in Counter(plain).items() if n > 1}
    return [t.astimezone(tz).strftime("%a %m-%d %H:00 %Z") if lab in repeated else lab for t, lab in zip(hours, plain)]


def usage_row(model: str, resets: datetime, stored: Sequence[Values], now: datetime, spec: UsageSpec) -> Row:
    """One chart per model: the week's hours from its start to now, with the usage reached, each night's
    backstop and the even pace."""
    tz = ZoneInfo(spec.timezone)

    def stamp(t: datetime) -> str:
        return t.astimezone(tz).strftime("%a %m-%d %H:%M %Z")

    by_hour = {cast(datetime, r[1]).astimezone(UTC): r for r in stored}
    start = resets - WEEK
    end = min(now, resets).astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    hours: list[datetime] = []
    t = start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    while t <= end:
        hours.append(t)
        t += timedelta(hours=1)
    # The labels come from the whole list of hours, so a repeated one is known before either is written.
    labels = hour_labels(hours, spec)
    used: dict[str, float | None] = {}
    backstop: dict[str, float | None] = {}
    pace: dict[str, float | None] = {}
    line: float | None = None
    free_pct = spec.free_pct.get(model)
    reached_at: datetime | None = None
    for t, lab in zip(hours, labels):
        rec = by_hour.get(t)
        if rec is not None and rec[4] is not None:
            line = _f(rec[4])
        used_pct = _f(rec[3]) if rec is not None else None
        if free_pct is not None and reached_at is None and used_pct is not None and used_pct >= free_pct:
            reached_at = t
        used[lab] = used_pct
        backstop[lab] = line
        pace[lab] = pace_pct(t, resets, spec, free_pct=free_pct, reached_at=reached_at)
    newest = next((r for r in reversed(stored) if r[3] is not None), None)
    now_pct = _f(newest[3]) if newest is not None else None
    now_line = _f(newest[4]) if newest is not None else None
    room = None if now_pct is None or now_line is None else round(now_line - now_pct, 2)
    read_at = cast(datetime, newest[5]) if newest is not None else None
    if room is None:
        status_text = "No reading of this week's meter yet"
    elif room <= 0:
        status_text = "At its backstop: paused until the next night's line, as planned"
    else:
        status_text = f"{room:g} points below its backstop"
    return {
        "model": model,
        "label": spec.labels[model],
        "week_resets_at": resets.isoformat(),
        "week_resets": stamp(resets),
        "week_started_at": start.isoformat(),
        "used_pct": used,
        "backstop_pct": backstop,
        "pace_pct": pace,
        "meter_pct": now_pct,
        "backstop_now_pct": now_line,
        "pace_now_pct": pace_pct(now, resets, spec, free_pct=free_pct, reached_at=reached_at),
        "room_pct": room,
        "state": "unmeasured" if room is None else "at_backstop" if room <= 0 else "under_backstop",
        "status_text": status_text,
        "last_read": stamp(read_at) if read_at is not None else None,
        "as_of": (read_at or cast(datetime, newest[1])).isoformat() if newest is not None else None,
    }


def usage_rows(weeks: Sequence[Week], now: datetime, spec: UsageSpec) -> list[Row]:
    return [usage_row(model, resets, stored, now, spec) for model, resets, stored in weeks if model in spec.labels]
