"""Read a GitHub Actions workflow's cron schedule and the longest gap it leaves.

The gap answers "how long until this SHOULD have fired once" — the input to a
staleness threshold. It is not a scheduler. The gap is exact or ``None``, never an estimate.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import cast

import yaml

from nousergon_lib.yaml_strict import safe_load_unique

__all__ = ["cron_interval_minutes", "read_schedule", "schedule_crons"]

_MONTHS = {name: n for n, name in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), start=1)}
_WEEKDAYS = {name: n for n, name in enumerate("SUN MON TUE WED THU FRI SAT".split())}

#: Eight years from a leap year: every weekday/date combination, and 29 February twice.
_CALENDAR = [date(2024, 1, 1) + timedelta(days=n) for n in range(8 * 366)]


def read_schedule(text: str) -> list[str]:
    """Every cron expression a workflow file declares; ``[]`` when it has no schedule.

    Raises ``ValueError`` or ``yaml.YAMLError`` when the file, or a schedule in it, cannot
    be read: that is a different condition from having none.
    """
    loaded = safe_load_unique(text)
    if not isinstance(loaded, dict):
        raise ValueError("the workflow file is not a YAML mapping")
    doc = cast("dict[object, object]", loaded)
    trigger = doc.get("on", doc.get(True))  # YAML 1.1 reads a bare `on` key as True
    if trigger == "schedule" or (isinstance(trigger, list) and "schedule" in trigger):
        raise ValueError("the file declares a schedule without a cron")
    if not isinstance(trigger, dict) or "schedule" not in trigger:
        return []
    entries = cast("dict[object, object]", trigger)["schedule"]
    crons = [cast("dict[object, object]", entry).get("cron") if isinstance(entry, dict) else None
             for entry in cast("list[object]", entries)] if isinstance(entries, list) else []
    readable = [cron for cron in crons if isinstance(cron, str)]
    if not readable or len(readable) != len(crons):
        raise ValueError("the file declares a schedule with an entry that has no readable cron")
    return readable


def schedule_crons(text: str) -> list[str]:
    """:func:`read_schedule`, with ``[]`` instead of an exception for a schedule it cannot read.

    For callers that find out by other means that a file declares a schedule and report an
    empty list as unreadable. New code uses :func:`read_schedule`, which tells the two apart.
    """
    try:
        return read_schedule(text)
    except (ValueError, yaml.YAMLError):
        return []


def _field_values(field: str, low: int, high: int, names: Mapping[str, int] | None = None) -> set[int] | None:
    """The exact values one cron field selects in ``[low, high]``, or None when it cannot be read.

    Handles ``*``, ``*/N``, ``a``, ``a-b``, ``a-b/N``, ``a/N`` and comma lists of those,
    with month or weekday names where ``names`` gives them.
    """
    def number(token: str, names: Mapping[str, int] | None = None) -> int:
        if names and token.upper() in names:
            return names[token.upper()]
        if not (token.isascii() and token.isdigit()):  # int() alone also takes "+5", "1_0" and other scripts
            raise ValueError("not a number")
        return int(token)

    values: set[int] = set()
    for part in field.split(","):
        base, slash, step_text = part.partition("/")
        try:
            step = number(step_text) if slash else 1
            if base == "*":
                first, last = low, high
            elif "-" in base:
                start, _, end = base.partition("-")
                first, last = number(start, names), number(end, names)
            else:
                first = number(base, names)
                last = high if slash else first
        except ValueError:
            return None
        if step < 1 or first < low or last > high or first > last:
            return None
        values.update(range(first, last + 1, step))
    return values


class _Cron:
    """One expression: the minutes of the day it fires, and on which dates."""

    def __init__(self, expr: str) -> None:
        fields = expr.split()
        if len(fields) != 5:
            raise ValueError("not a five-field cron")
        minutes, hours = _field_values(fields[0], 0, 59), _field_values(fields[1], 0, 23)
        days, months = _field_values(fields[2], 1, 31), _field_values(fields[3], 1, 12, _MONTHS)
        weekdays = _field_values(fields[4], 0, 7, _WEEKDAYS)
        if minutes is None or hours is None or days is None or months is None or weekdays is None:
            raise ValueError("unreadable cron")
        self.minutes = frozenset(hour * 60 + minute for hour in hours for minute in minutes)
        self._days, self._months = days, months
        self._weekdays = {weekday % 7 for weekday in weekdays}  # cron's 7 is Sunday, same as 0
        # POSIX: when both day fields are restricted, either one matching is enough.
        self._either_day = not fields[2].startswith("*") and not fields[4].startswith("*")

    def fires_on(self, day: date) -> bool:
        in_month, in_week = day.day in self._days, day.isoweekday() % 7 in self._weekdays
        return day.month in self._months and (in_month or in_week if self._either_day else in_month and in_week)


def cron_interval_minutes(crons: Sequence[str]) -> int | None:
    """The LONGEST gap between consecutive fires of a workflow's crons together, in minutes.

    Measured by walking the calendar, so weekday names, days of the month and months are
    exact. None when there is no expression, when any one is unreadable, or when they
    never fire (30 February).
    """
    try:
        parsed = [_Cron(expr) for expr in crons]
    except ValueError:
        return None
    longest = 0
    previous: int | None = None
    shapes: dict[tuple[bool, ...], tuple[int, int, int] | None] = {}  # first, last, longest gap in one day
    for index, day in enumerate(_CALENDAR):
        firing = tuple(cron.fires_on(day) for cron in parsed)
        if firing not in shapes:
            fires = sorted({minute for cron, on in zip(parsed, firing) if on for minute in cron.minutes})
            gaps = (later - earlier for earlier, later in zip(fires, fires[1:]))
            shapes[firing] = (fires[0], fires[-1], max(gaps, default=0)) if fires else None
        shape = shapes[firing]
        if shape is not None:
            first, last, inside = shape
            across = 0 if previous is None else index * 1440 + first - previous
            longest, previous = max(longest, inside, across), index * 1440 + last
    return longest or None
