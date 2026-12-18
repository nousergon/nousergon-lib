"""Parse and build labels of the form ``gate:<family>[:<qualifier>]``.

Match labels by the family returned by ``gate_family()``, which includes the
``gate:`` prefix. This keeps a consumer's family set stable when a label carries
a date or another qualifier. The qualifier is the text after the second colon,
and ``gate_date()`` parses a valid ``YYYY-MM-DD`` qualifier as a calendar date.

``gate-due`` is an informational marker outside the ``gate:`` grammar.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date, timedelta

GATE_LABEL_PREFIX = "gate:"

# Step Functions gate labels use a YYYY-MM-DD qualifier for the scheduled run.
SF_GATE_FAMILIES = ("gate:weekly-sf", "gate:preopen-sf", "gate:postclose-sf")

# Milestone qualifiers are identifiers, so that family is outside this set.
DATE_QUALIFIED_FAMILIES = (*SF_GATE_FAMILIES, "gate:date")

# Gate families used on pull requests only.
PR_GATE_FAMILIES = ("gate:authoring",)

_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def is_gate_label(label: str) -> bool:
    """True for any ``gate:*`` label (qualified or bare). ``gate-due`` is not
    one — it has no colon after ``gate``. Pure."""
    return label.startswith(GATE_LABEL_PREFIX)


def parse_gate_label(label: str) -> tuple[str, str | None]:
    """``("gate:<family>", qualifier_or_None)``. Pure / total — a non-gate
    label round-trips unchanged as ``(label, None)`` so callers can pass a
    mixed label set through without pre-filtering.

    >>> parse_gate_label("gate:weekly-sf:2037-07-25")
    ('gate:weekly-sf', '2037-07-25')
    >>> parse_gate_label("gate:dependency")
    ('gate:dependency', None)
    >>> parse_gate_label("gate:milestone:release-1")
    ('gate:milestone', 'release-1')
    >>> parse_gate_label("source:groom")
    ('source:groom', None)
    """
    if not is_gate_label(label):
        return label, None
    parts = label.split(":", 2)
    if len(parts) < 3 or not parts[2]:
        return label, None
    return f"{parts[0]}:{parts[1]}", parts[2]


def gate_family(label: str) -> str:
    """The family half of ``parse_gate_label``. Pure."""
    return parse_gate_label(label)[0]


def gate_qualifier(label: str) -> str | None:
    """The qualifier half of ``parse_gate_label``. Pure."""
    return parse_gate_label(label)[1]


def gate_families(labels: Iterable[str]) -> set[str]:
    """Every gate FAMILY present in ``labels`` (non-gate labels dropped).

    This is the workhorse: a consumer holding a bare-name constant set does
    ``gate_families(labels) & MY_CONSTANTS`` instead of ``labels & MY_CONSTANTS``
    and becomes qualifier-agnostic in one line. Pure."""
    return {gate_family(label) for label in labels if is_gate_label(label)}


def gate_date(label: str) -> date | None:
    """The label's qualifier parsed as a calendar date, or ``None`` when the
    label is bare, the qualifier is not ``YYYY-MM-DD``, or the date is not a
    real calendar date. Pure — never raises, so a hand-typed
    ``gate:weekly-sf:2037-13-99`` degrades to "no date known" (the caller then
    treats the gate as undated) rather than crashing a sweep."""
    qualifier = gate_qualifier(label)
    if qualifier is None or not _DATE_RE.match(qualifier):
        return None
    try:
        return date.fromisoformat(qualifier)
    except ValueError:
        return None


def match_family(label: str, families: Iterable[str]) -> bool:
    """True if ``label``'s family is in ``families``. Pure convenience for
    single-label call sites."""
    return gate_family(label) in set(families)


def next_saturday(today: date | None = None) -> date:
    """The next Saturday strictly after ``today`` (the weekly SF pipeline runs
    Saturday). ``today`` is injectable so this is testable without freezing
    the clock. Pure."""
    today = today or date.today()
    days_ahead = 5 - today.weekday()  # Monday=0 ... Saturday=5
    if days_ahead <= 0:
        days_ahead += 7
    return today + timedelta(days=days_ahead)


def next_trading_day(today: date | None = None) -> date:
    """Return the cadence date for preopen and postclose gates.

    Monday through Thursday use the input date. Friday through Sunday roll
    forward to Monday. Market holidays follow the same weekday rules.
    """
    today = today or date.today()
    weekday = today.weekday()
    if weekday == 4:  # Friday -> Monday
        return today + timedelta(days=3)
    if weekday == 5:  # Saturday -> Monday
        return today + timedelta(days=2)
    if weekday == 6:  # Sunday -> Monday
        return today + timedelta(days=1)
    return today


def sf_gate_label(family: str, today: date | None = None) -> str:
    """The correctly date-bound label for an SF gate ``family`` being applied
    now — ``gate:weekly-sf`` -> ``gate:weekly-sf:<next saturday>``. Raises on a
    non-SF family: silently returning the input would reintroduce exactly the
    deprecated bare label this exists to prevent. Pure."""
    if family not in SF_GATE_FAMILIES:
        raise ValueError(f"sf_gate_label: {family!r} is not an SF gate family ({', '.join(SF_GATE_FAMILIES)})")
    if family == "gate:weekly-sf":
        return f"{family}:{next_saturday(today).isoformat()}"
    return f"{family}:{next_trading_day(today).isoformat()}"


GATE_LABEL_COLOR = "BFBFBF"
GATE_LABEL_DESCRIPTION = "Gate: blocked on next scheduled run (auto-merge-policy §5)"
