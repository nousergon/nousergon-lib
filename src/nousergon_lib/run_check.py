"""Run one scheduled check: measure, derive the verdict, publish it, return the exit status.

A check states :class:`Measurement` values and the keys its configuration declares. :func:`derive`
alone turns them into ``ok``, ``attention`` or ``error``, so a check cannot call itself healthy.
The record is :mod:`nousergon_lib.fleet_check_result`'s. This is a separate module because it needs
pydantic, and callers of ``emit`` install that one without dependencies.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from nousergon_lib.fleet_check_result import (
    STATUS_ATTENTION,
    STATUS_ERROR,
    STATUS_OK,
    build,  # pyright: ignore[reportUnknownVariableType]  # its findings are bare dicts
    emit,  # pyright: ignore[reportUnknownVariableType]  # takes a bare dict
    failure_location,
)

#: Clock difference allowed before an ``observed_at`` in the future is refused.
CLOCK_SKEW = timedelta(minutes=5)

#: Longest summary :func:`run_check` publishes. Problems come first, and findings are never cut.
SUMMARY_LIMIT = 1000


class Measurement(BaseModel):
    """One measured fact. ``unknown`` means it could not be measured, never that it looks fine."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    key: str = Field(min_length=1)
    state: Literal["ok", "attention", "unknown"]
    #: One line an operator can act on. It is published: never put a secret or exception text here.
    detail: str
    #: When the data was read or produced, not when the check ran.
    observed_at: AwareDatetime
    #: Older than this, the measurement counts as ``unknown`` whatever its state.
    max_age: timedelta = Field(gt=timedelta(0))
    #: When this can no longer change: the end of the period plus its settling time, or the moment
    #: of reading for a statement about that moment. Until then an ``ok`` counts as ``unknown``.
    final_at: AwareDatetime


def _checked(item: object) -> Measurement | None:
    """``item`` validated again, or ``None``: ``model_copy`` and ``model_construct`` skip validation."""
    if type(item) is not Measurement:
        return None
    try:
        return Measurement.model_validate(dict(vars(item)))
    except ValidationError:
        return None


def derive(
    measured: Collection[object], expected: Collection[str], now: datetime
) -> tuple[str, str, list[dict[str, str]]]:
    """``(status, summary, findings)`` from the measurements and the declared keys. Pure.

    ``error`` when nothing is declared, a declared key was not measured, a key was measured twice or
    was not declared (the declaration and the check disagree, so neither can vouch for the other), an
    item is not a valid :class:`Measurement`, or a measurement is ``unknown``, outside its age, or
    ``ok`` before its ``final_at``. Otherwise ``attention`` if any measurement says so, else ``ok``.
    An ``attention`` stands before ``final_at``, and every finding is kept. The order of the
    measurements does not matter.
    """
    declared = frozenset(expected)
    checked = [_checked(item) for item in measured]
    valid = [item for item in checked if item is not None]
    unmeasured = [] if declared else [("declaration", "no expected key is declared")]
    if len(valid) < len(checked):
        unmeasured.append(("measurement", f"{len(checked) - len(valid)} not a valid Measurement"))
    times = Counter(item.key for item in valid)
    unmeasured += [(key, "expected but not measured") for key in sorted(declared - times.keys())]
    unmeasured += [(key, f"measured {count} times") for key, count in sorted(times.items()) if count > 1]
    attention: list[tuple[str, str]] = []
    healthy: list[tuple[str, str]] = []
    for item in valid:
        if item.key not in declared:
            unmeasured.append((item.key, f"measured but not declared: {item.detail}"))
        elif not -CLOCK_SKEW <= now - item.observed_at <= item.max_age:
            unmeasured.append((item.key, f"out of date (read {item.observed_at.isoformat()}): {item.detail}"))
        elif item.state == "ok" and now < item.final_at:
            unmeasured.append((item.key, f"not final until {item.final_at.isoformat()}: {item.detail}"))
        elif item.state == "ok":
            healthy.append((item.key, item.detail))
        elif item.state == "attention":
            attention.append((item.key, item.detail))
        else:
            unmeasured.append((item.key, item.detail))
    problems = sorted(unmeasured) + sorted(attention)
    status = STATUS_ERROR if unmeasured else STATUS_ATTENTION if attention else STATUS_OK
    good = {key for key, _ in healthy} - {key for key, _ in problems}
    details = "; ".join(f"{key}: {detail}" for key, detail in problems + sorted(healthy))
    summary = f"{len(good)} of {len(declared)} ok. {details}"
    if len(summary) > SUMMARY_LIMIT:
        summary = summary[: SUMMARY_LIMIT - 1] + "\u2026"
    return status, summary, [{"key": key, "detail": detail} for key, detail in problems]


def run_check(
    check_id: str,
    measure: Callable[[], Iterable[Measurement]],
    *,
    label: str,
    expected: tuple[str, ...] | frozenset[str],
    bucket: str,
    cadence_minutes: int,
    grace_minutes: int,
    publish: bool = False,
    on_published: Callable[[], None] | None = None,
) -> int:
    """Measure, derive the verdict with :func:`derive`, publish the record, and return the exit status.

    The exit status is 0 only for an ``ok`` that was published. ``attention``, ``error``, a failed
    publish and a dry run exit 1, so the unit that runs the check fails and its failure hook tells
    someone. The record is a display for the console, not the alarm: this function does not page.

    ``expected`` comes from the caller's declared configuration and is fixed before measuring. The
    record is stale after ``valid_until``: the start plus ``cadence_minutes`` plus ``grace_minutes``.

    Without ``publish`` this is a dry run: the record is printed and nothing is written. Only the
    scheduled unit should publish. Run each check id from one systemd unit, so that a second start
    joins the run in progress. The record is written with one plain put, so two processes that
    publish the same check id at once are not supported: the last one to finish wins.

    ``on_published`` runs once, after the record is stored, whatever its status: a check that reports
    an event once marks it as reported there, so a failure or a kill repeats the event and never
    loses it. If it raises, the exit status is 1.

    The log line names the check, its status and the publish outcome. The findings are only in the
    record.
    """
    if not re.fullmatch(r"[A-Za-z0-9._-]+", check_id):
        raise ValueError("check_id must be one path segment of letters, digits, '.', '_' and '-'")
    if not bucket:
        raise ValueError("bucket must be named")
    if type(expected) not in (tuple, frozenset):
        raise ValueError("expected must be a tuple or a frozenset, so that measuring cannot change it")
    if any(type(minutes) is not int or minutes <= 0 for minutes in (cadence_minutes, grace_minutes)):
        raise ValueError("a positive cadence and grace are required: without them an old record never reads as stale")
    started = datetime.now(timezone.utc)
    try:
        measured = list(measure())
        status, summary, findings = derive(measured, expected, datetime.now(timezone.utc))
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - a check that breaks must say so
        status, summary = STATUS_ERROR, f"The check failed before it could measure: {failure_location(exc)}"
        findings = [{"key": "check-failed", "detail": summary}]
    envelope: dict[str, object] = build(  # pyright: ignore[reportUnknownVariableType]  # returns a bare dict
        check_id=check_id, label=label, status=status, summary=summary, cadence_minutes=cadence_minutes,
        grace_minutes=grace_minutes, findings=findings, now=started,
    )
    if publish:
        outcome = "failed" if emit(envelope, bucket=bucket) is None else "published"
        if outcome == "published" and on_published is not None:
            try:
                on_published()
            except (Exception, SystemExit) as exc:  # noqa: BLE001 - the record stands, but the run failed
                outcome = f"published, then failed: {failure_location(exc)}"
    else:
        outcome = "dry-run"
        print(json.dumps(envelope, indent=2), flush=True)
    print(json.dumps({"component": check_id, "step": "check", "status": status, "findings": len(findings),
                      "publish": outcome}), flush=True)
    return int(status != STATUS_OK or outcome != "published")
