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
from collections.abc import Callable, Collection, Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Literal, Protocol, cast
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from nousergon_lib.fleet_check_result import (
    STATUS_ATTENTION,
    STATUS_ERROR,
    STATUS_OK,
    build,  # pyright: ignore[reportUnknownVariableType]  # its findings are bare dicts
    failure_location,
    log_failed_publish,
    writable_key,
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
    An ``attention`` stands before ``final_at``, and every finding is kept.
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
    problems = unmeasured + attention
    status = STATUS_ERROR if unmeasured else STATUS_ATTENTION if attention else STATUS_OK
    good = {key for key, _ in healthy} - {key for key, _ in problems}
    details = "; ".join(f"{key}: {detail}" for key, detail in problems + healthy)
    summary = f"{len(good)} of {len(declared)} ok. {details}"
    if len(summary) > SUMMARY_LIMIT:
        summary = summary[: SUMMARY_LIMIT - 1] + "\u2026"
    return status, summary, [{"key": key, "detail": detail} for key, detail in problems]


class _Body(Protocol):
    def read(self) -> bytes: ...


class _S3(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> dict[str, object]: ...
    def put_object(self, **kwargs: object) -> object: ...


class _Held(BaseModel):
    """A published record. Only ``status`` settles an overlap; the other fields are kept as they are."""

    model_config = ConfigDict(extra="allow")

    status: Literal["ok", "attention", "error"]


_WORSE = (STATUS_OK, STATUS_ATTENTION, STATUS_ERROR)

#: Writes tried before giving up; each retry means another run published in between.
PUBLISH_ATTEMPTS = 5


def _error_code(exc: BaseException) -> str:
    """The AWS error code of a boto3 ``ClientError``, or ``""``."""
    response = cast("dict[str, dict[str, object]]", getattr(exc, "response", None) or {})
    return str(response.get("Error", {}).get("Code", ""))


def _read(s3: _S3, bucket: str, key: str) -> tuple[bytes | None, dict[str, str]]:
    """The held record, and the S3 condition that holds only while it is still there. Raises if unreadable."""
    try:
        held = s3.get_object(Bucket=bucket, Key=key)
    except Exception as exc:
        if _error_code(exc) == "NoSuchKey":
            return None, {"IfNoneMatch": "*"}
        raise
    return cast(_Body, held["Body"]).read(), {"IfMatch": str(held["ETag"])}


def _publish(s3: _S3, bucket: str, key: str, record: Mapping[str, object], condition: dict[str, str]) -> bool:
    """Write ``record`` over the one ``condition`` names. ``False`` when an overlapping run's worse verdict stays.

    S3's ETag is a hash of the content, so every write carries its own ``write_id``: no two versions
    look the same. A losing ``attention`` puts its ``write_id`` in the record that stays. Without
    that, an ``ok`` that began before it finished would still find the version it noted, and clear an
    alert it overlapped. A losing ``ok`` changes nothing, so it never keeps an old error standing.
    """
    status, write_id = record["status"], uuid4().hex
    own = body = json.dumps({**record, "write_id": write_id}, indent=2).encode()
    for _ in range(PUBLISH_ATTEMPTS):
        try:
            s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType="application/json", **condition)
            return body is own
        except Exception as exc:
            if _error_code(exc) not in ("PreconditionFailed", "ConditionalRequestConflict", "NoSuchKey"):
                raise
        raw, condition = _read(s3, bucket, key)
        if raw == body:
            return body is own  # this run's own write, whose answer was lost and retried
        body = own
        try:
            held = _Held.model_validate_json(raw or b"")
        except ValidationError:
            continue  # gone or malformed: nothing to keep
        if _WORSE.index(held.status) > _WORSE.index(status):
            if status == STATUS_OK:
                return False
            body = json.dumps({**held.model_dump(), "write_id": write_id}, indent=2).encode()
    raise RuntimeError("the record kept changing")


def run_check(
    check_id: str,
    measure: Callable[[], Iterable[Measurement]],
    *,
    label: str,
    expected: Collection[str],
    bucket: str,
    cadence_minutes: int,
    dry_run: bool = False,
) -> int:
    """Measure, derive the verdict with :func:`derive`, publish it, and return the exit status.

    The caller never states a verdict. ``expected`` comes from its declared configuration, never
    from what ``measure`` found. The one exception is an ``attention`` about something the declaration
    does not require: ``measure`` may add its key to ``expected`` before it returns. The exit status
    is 1 for an ``error`` verdict or a failed publish. After a failed publish the previous record
    stays, and its own ``ran_at`` and ``cadence_minutes`` make it stale, so a cadence is required
    here. This function does not page.

    The run notes the record's version before it measures and replaces only that version. If another
    run published meanwhile, the two overlapped and nothing can say which saw the newer facts, so the
    worse verdict stays (``error``, ``attention``, ``ok``) until a run that starts afterwards. An
    ``ok`` never replaces an alert from a run it overlapped, whichever of them published it or lost.
    The run that lost logs ``superseded``. No clocks are compared; ``ran_at`` only gives the record
    its age. A record that cannot be read is never replaced: the publish fails. The caller's role
    therefore needs ``s3:GetObject`` and ``s3:PutObject``, and ``s3:ListBucket``, without which S3
    answers "denied" instead of "missing" and the first publish fails.

    The log line names the check, its status and the publish outcome. The findings are only in the
    record, which a dry run prints instead of publishing.
    """
    if not re.fullmatch(r"[A-Za-z0-9._-]+", check_id):
        raise ValueError("check_id must be one path segment of letters, digits, '.', '_' and '-'")
    if not bucket:
        raise ValueError("bucket must be named")
    if type(cadence_minutes) is not int or cadence_minutes <= 0:
        raise ValueError("a positive cadence is required: without one an old record never reads as stale")
    started = datetime.now(timezone.utc)
    key = None if dry_run else writable_key(check_id)
    target: tuple[_S3, dict[str, str]] | None = None
    if key is not None:
        try:
            import boto3  # pyright: ignore[reportMissingTypeStubs]

            s3 = cast(_S3, boto3.client("s3"))  # pyright: ignore[reportUnknownMemberType]  # boto3 is untyped
            target = s3, _read(s3, bucket, key)[1]
        except Exception as exc:  # noqa: BLE001 - reported here and in the exit status
            log_failed_publish(exc)
    try:
        measured = list(measure())
        status, summary, findings = derive(measured, expected, datetime.now(timezone.utc))
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - a check that breaks must say so
        status, summary = STATUS_ERROR, f"The check failed before it could measure: {failure_location(exc)}"
        findings = [{"key": "check-failed", "detail": summary}]
    envelope: dict[str, object] = build(  # pyright: ignore[reportUnknownVariableType]  # returns a bare dict
        check_id=check_id, label=label, status=status, summary=summary, cadence_minutes=cadence_minutes,
        findings=findings, now=started,
    )
    outcome = "dry-run" if dry_run else "failed"
    if dry_run:
        print(json.dumps(envelope, indent=2), flush=True)
    if key is not None and target is not None:
        try:
            kept = _publish(target[0], bucket, key, envelope, target[1])
            outcome = "published" if kept else "superseded"
        except Exception as exc:  # noqa: BLE001 - reported here and in the exit status
            log_failed_publish(exc)
    print(json.dumps({"component": check_id, "step": "check", "status": status, "findings": len(findings),
                      "publish": outcome}), flush=True)
    return int(status == STATUS_ERROR or outcome == "failed")
