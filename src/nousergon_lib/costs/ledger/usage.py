"""Each model's weekly usage reading, one row per model per hour, charted against its backstop.

Readings come from optional backstop records and plan meters. A meter's newer reading replaces
its model's backstop copy. Without a backstop, fresh meters supply the readings themselves.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from typing import cast
from zoneinfo import ZoneInfo

from nousergon_lib.costs.ledger.config import UsageSpec
from nousergon_lib.costs.ledger.lines import num, ts
from nousergon_lib.costs.ledger.store import USAGE_COLUMNS, WEEK_FIELDS, LedgerState, Values, Week, buffer, numeric

UTC = timezone.utc
WEEK = timedelta(hours=168)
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


def live_reading(
    plan: Mapping[str, object] | None, model: str, cap_pct: float, now: datetime | None = None
) -> Reading | None:
    """Read a plan record or the legacy page snapshot; stale data never becomes zero."""
    if plan is None:
        return None
    weekly = plan.get("weekly")
    if isinstance(weekly, Mapping):
        week = cast(Mapping[str, object], weekly)
        pct, at = num(week.get("used_percent")), ts(plan.get("utc"))
        resets, start = ts(week.get("resets_at")), ts(week.get("week_start"))
        meter = plan.get("meter")
        if isinstance(meter, Mapping) and cast(Mapping[str, object], meter).get("stale"):
            return None
        if resets is None or start != resets - WEEK:
            return None
    else:
        rows = plan.get("rows")
        first: object = cast(list[object], rows)[0] if isinstance(rows, list) and rows else None
        if not isinstance(first, Mapping):
            return None
        row = cast(Mapping[str, object], first)
        pct, at = num(row.get("weekly_pct")), ts(plan.get("generated_at"))
        resets = ts(row.get("weekly_resets_at"))
        if row.get("state") == "unmeasured" or row.get("stale"):
            return None
    if pct is None or not 0 <= pct <= 100 or at is None or resets is None or plan.get("stale"):
        return None
    if now is not None and (not timedelta(0) <= now - at <= timedelta(hours=2) or not resets - WEEK <= now < resets):
        return None
    return Reading(
        model,
        at.astimezone(UTC).replace(minute=0, second=0, microsecond=0),
        resets.astimezone(UTC),
        pct,
        cap_pct,
        "",
        at,
    )


def with_live(
    readings: Sequence[Reading], plan: Mapping[str, object] | None, model: str, now: datetime | None = None
) -> list[Reading]:
    """Where the live meter's reading is newer and of the same week, it is that model's reading. The
    backstop and the week stay the record's, so the reading lands on the same week's chart."""
    live = live_reading(plan, model, 0.0, now)
    if live is None:
        return list(readings)
    out: list[Reading] = []
    for rd in readings:
        if (
            rd.model == model
            and live.read_at > rd.read_at
            and abs(live.week_resets_at - rd.week_resets_at) <= SAME_WEEK
        ):
            rd = replace(rd, meter_pct=live.meter_pct, read_at=live.read_at, hour=live.hour)
        out.append(rd)
    return out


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


def pace_pct(at: datetime, resets: datetime, spec: UsageSpec) -> float:
    """Where usage may be at ``at``: the backstop share times the hours since the week started over the pace hours."""
    hours = (at - (resets - WEEK)).total_seconds() / 3600
    return round(min(spec.cap_pct, max(0.0, spec.cap_pct * hours / spec.pace_hours)), 2)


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


def usage_row(model: str, resets: datetime, stored: Sequence[Values], now: datetime, spec: UsageSpec) -> Row:
    """One chart per model: the week's hours from its start to now, with the usage reached, each night's
    backstop and the even pace."""
    tz = ZoneInfo(spec.timezone)

    def label(t: datetime) -> str:
        return t.astimezone(tz).strftime("%a %m-%d %H:00")

    def stamp(t: datetime) -> str:
        return t.astimezone(tz).strftime("%a %m-%d %H:%M %Z")

    by_hour = {cast(datetime, r[1]).astimezone(UTC): r for r in stored}
    start = resets - WEEK
    end = min(now, resets).astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    used: dict[str, float | None] = {}
    backstop: dict[str, float | None] = {}
    pace: dict[str, float | None] = {}
    line: float | None = None
    t = start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    while t <= end:
        rec = by_hour.get(t)
        if rec is not None and rec[4] is not None:
            line = _f(rec[4])
        used[label(t)] = _f(rec[3]) if rec is not None else None
        backstop[label(t)] = line
        pace[label(t)] = pace_pct(t, resets, spec)
        t += timedelta(hours=1)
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
        "pace_now_pct": pace_pct(now, resets, spec),
        "room_pct": room,
        "state": "unmeasured" if room is None else "at_backstop" if room <= 0 else "under_backstop",
        "status_text": status_text,
        "last_read": stamp(read_at) if read_at is not None else None,
        "as_of": (read_at or cast(datetime, newest[1])).isoformat() if newest is not None else None,
    }


def usage_rows(weeks: Sequence[Week], now: datetime, spec: UsageSpec) -> list[Row]:
    return [usage_row(model, resets, stored, now, spec) for model, resets, stored in weeks if model in spec.labels]
