"""Read a GitHub Actions workflow's schedule, and when it should have fired.

``cronsim`` reads the cron expressions; this module reads the workflow file around them.
"""

from __future__ import annotations

import heapq
from collections.abc import Sequence
from datetime import datetime, timedelta
from itertools import groupby, islice, pairwise, takewhile
from typing import NamedTuple, cast
from zoneinfo import ZoneInfo

from cronsim import CronSim, CronSimError

from nousergon_lib.yaml_strict import safe_load_unique

__all__ = ["Schedule", "cron_interval_minutes", "last_fires", "read_schedule", "schedule_crons"]


class Schedule(NamedTuple):
    """One entry of a workflow's ``schedule`` trigger."""

    cron: str
    timezone: str = "UTC"


def _entry(value: object) -> Schedule:
    if isinstance(value, dict):
        entry = cast("dict[object, object]", value)
        cron, timezone = entry.get("cron"), entry.get("timezone", "UTC")
        if isinstance(cron, str) and isinstance(timezone, str):
            return Schedule(cron, timezone)
    raise ValueError("a schedule entry has no readable cron or timezone")


def read_schedule(text: str) -> list[Schedule]:
    """Every schedule a workflow file declares; ``[]`` when it has none.

    Raises ``ValueError``, and nothing else, when the file or a schedule in it cannot be read.
    """
    try:
        loaded = safe_load_unique(text)
    except Exception:  # noqa: BLE001 - PyYAML lets KeyError, RecursionError and others out for bad input
        raise ValueError("the workflow file is not readable YAML") from None
    if not isinstance(loaded, dict):
        raise ValueError("the workflow file is not a YAML mapping")
    doc = cast("dict[object, object]", loaded)
    trigger = doc.get("on", doc.get(True))  # YAML 1.1 reads a bare `on` key as True
    if trigger == "schedule" or (isinstance(trigger, list) and "schedule" in trigger):
        raise ValueError("the file declares a schedule without a cron")
    if not isinstance(trigger, dict) or "schedule" not in trigger:
        return []
    entries = cast("dict[object, object]", trigger)["schedule"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("the file declares a schedule without a cron")
    return [_entry(value) for value in cast("list[object]", entries)]


def schedule_crons(text: str) -> list[str]:
    """The cron expressions of :func:`read_schedule`, or ``[]`` where that raises.

    For callers that find out by other means that a file declares a schedule and report an
    empty list as unreadable. New code uses :func:`read_schedule`, which tells the two apart.
    """
    try:
        return [schedule.cron for schedule in read_schedule(text)]
    except ValueError:
        return []


def _simulate(cron: str, start: datetime, *, reverse: bool = False) -> CronSim:
    if len(cron.split()) != 5:  # cronsim also reads a sixth field, seconds; GitHub does not
        raise ValueError("not a five-field cron")
    try:
        return CronSim(cron, start, reverse=reverse)
    except (CronSimError, AssertionError):  # it asserts on some forms GitHub does not have, such as "5L/2"
        raise ValueError("unreadable cron") from None


def last_fires(schedules: Sequence[Schedule], before: datetime, count: int) -> list[datetime]:
    """The ``count`` latest times before ``before`` at which any of ``schedules`` fires, newest first.

    Raises ``ValueError`` for an unreadable cron or timezone, or when it does not fire that often.
    """
    try:
        zones = [ZoneInfo(schedule.timezone) for schedule in schedules]
    except (KeyError, ValueError, OSError):
        raise ValueError("unknown timezone") from None
    fires = heapq.merge(*(_simulate(schedule.cron, before.astimezone(zone), reverse=True)
                          for schedule, zone in zip(schedules, zones)), reverse=True)
    latest = list(islice((fire for fire, _ in groupby(fires)), count))
    if len(latest) < count:
        raise ValueError("the schedule does not fire often enough")
    return latest


def cron_interval_minutes(crons: Sequence[str]) -> int | None:
    """The LONGEST gap between consecutive fires of ``crons`` together, in minutes (UTC).

    None when there is no expression, when any one is unreadable, or when they never fire.
    """
    start = datetime(2024, 1, 1)  # a leap year: eight years hold every date and weekday pair, and two 29 Februaries
    weekly = all(cron.split()[2:4] == ["*", "*"] for cron in crons)
    end = start + timedelta(days=15 if weekly else 8 * 366)
    try:
        fires = heapq.merge(*(takewhile(lambda fire: fire < end, _simulate(cron, start)) for cron in crons))
        gaps = [later - earlier for earlier, later in pairwise(fires)]
    except ValueError:
        return None
    return max(gaps) // timedelta(minutes=1) if gaps else None
