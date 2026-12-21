"""Run one scheduled check: measure, derive the verdict, publish it, return the exit status.

A check states :class:`Measurement` values and the keys its configuration declares. :func:`derive`
alone turns them into ``ok``, ``attention`` or ``error``, so a check cannot call itself healthy.
The record is :mod:`nousergon_lib.fleet_check_result`'s. This is a separate module because it needs
pydantic, and callers of ``emit`` install that one without dependencies.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Collection, Iterable
from datetime import datetime, timedelta, timezone
from typing import Literal, Protocol, cast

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

logger = logging.getLogger(__name__)

#: Clock difference allowed before an ``observed_at`` in the future is refused.
CLOCK_SKEW = timedelta(minutes=5)

#: Longest summary :func:`run_check` publishes. Problems come first, and findings are never cut.
SUMMARY_LIMIT = 1000


class Measurement(BaseModel):
    """One measured fact. ``unknown`` means it could not be measured, never that it looks fine."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str = Field(min_length=1)
    state: Literal["ok", "attention", "unknown"]
    #: One line an operator can act on. It is published: never put a secret or exception text here.
    detail: str
    #: When the data was read or produced, not when the check ran.
    observed_at: AwareDatetime
    #: Older than this, the measurement counts as ``unknown`` whatever its state.
    max_age: timedelta = Field(gt=timedelta(0))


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

    ``error`` when nothing is declared, a declared key was not measured, a measured key was not
    declared (the declaration and the check disagree, so neither can vouch for the other), an item
    is not a valid :class:`Measurement`, or a measurement is ``unknown`` or outside its age.
    Otherwise ``attention`` if any measurement says so, else ``ok``. A key measured twice counts by
    its worst state, and every finding is kept.
    """
    declared = frozenset(expected)
    checked = [_checked(item) for item in measured]
    valid = [item for item in checked if item is not None]
    unmeasured = [] if declared else [("declaration", "no expected key is declared")]
    if len(valid) < len(checked):
        unmeasured.append(("measurement", f"{len(checked) - len(valid)} not a valid Measurement"))
    unmeasured += [(key, "expected but not measured") for key in sorted(declared - {item.key for item in valid})]
    attention: list[tuple[str, str]] = []
    healthy: list[tuple[str, str]] = []
    for item in valid:
        if item.key not in declared:
            unmeasured.append((item.key, f"measured but not declared: {item.detail}"))
        elif not -CLOCK_SKEW <= now - item.observed_at <= item.max_age:
            unmeasured.append((item.key, f"out of date (read {item.observed_at.isoformat()}): {item.detail}"))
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
    """The one field of a published record that orders runs."""

    ran_at: AwareDatetime


#: Reads of the held record before giving up; each retry means another run published in between.
PUBLISH_ATTEMPTS = 5


def _error_code(exc: BaseException) -> str:
    """The AWS error code of a boto3 ``ClientError``, or ``""``."""
    response = cast("dict[str, dict[str, object]]", getattr(exc, "response", None) or {})
    return str(response.get("Error", {}).get("Code", ""))


def _publish_in_order(s3: _S3, bucket: str, key: str, body: bytes, started: datetime) -> bool:
    """Write ``body`` unless a run that started later holds the record. ``False`` when one does.

    A conditional write (S3 ``If-Match`` / ``If-None-Match``) closes the gap between the read and
    the write. A held record that was read but is not a valid record, or is dated in the future,
    orders nothing and is replaced. One that cannot be read raises: it may be a newer alert.
    """
    for _ in range(PUBLISH_ATTEMPTS):
        condition = {"IfNoneMatch": "*"}
        try:
            held = s3.get_object(Bucket=bucket, Key=key)
        except Exception as exc:
            if _error_code(exc) != "NoSuchKey":
                raise
        else:
            raw = cast(_Body, held["Body"]).read()
            condition = {"IfMatch": str(held["ETag"])}
            try:
                ran_at = _Held.model_validate_json(raw).ran_at
            except ValidationError:
                ran_at = None
                logger.warning("the record at s3://%s/%s is malformed and will be replaced", bucket, key)
            if ran_at is not None and started <= ran_at <= datetime.now(timezone.utc) + CLOCK_SKEW:
                # The same bytes are this run's own write, whose answer was lost and retried.
                return raw == body
        try:
            s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType="application/json", **condition)
            return True
        except Exception as exc:
            if _error_code(exc) not in ("PreconditionFailed", "ConditionalRequestConflict", "NoSuchKey"):
                raise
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
    from what ``measure`` found. The exit status is 1 for an ``error`` verdict or a failed publish.
    After a failed publish the previous record stays, and its own ``ran_at`` and ``cadence_minutes``
    make it stale, so a cadence is required here. This function does not page.

    ``ran_at`` is when this run started measuring. When two runs overlap, the one that started later
    keeps the record whichever finishes first; the other logs ``superseded``. A record that cannot be
    read could be a newer alert, so it is not replaced: the publish fails. The caller's role therefore
    needs ``s3:GetObject`` and ``s3:PutObject``, and ``s3:ListBucket``, without which S3 answers
    "denied" instead of "missing" and the first publish fails.

    Hosts that publish the same record must keep their clocks synchronized. With a clock that runs
    fast by up to :data:`CLOCK_SKEW`, a run holds the record against later runs for that long; by
    more, its record is replaced by any run. A run on a slow clock can be superseded by an older one.
    """
    if not check_id or "/" in check_id:
        raise ValueError("check_id must be a single path segment")
    if not bucket:
        raise ValueError("bucket must be named")
    if not cadence_minutes or cadence_minutes < 0:
        raise ValueError("a positive cadence is required: without one an old record never reads as stale")
    started = datetime.now(timezone.utc)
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
    key = writable_key(check_id, status, bucket, dry_run=dry_run)
    outcome = "dry-run" if dry_run else "failed"
    if key is not None:
        try:
            import boto3  # pyright: ignore[reportMissingTypeStubs]

            s3 = cast(_S3, boto3.client("s3"))  # pyright: ignore[reportUnknownMemberType]  # boto3 is untyped
            body = json.dumps(envelope, indent=2).encode()
            outcome = "published" if _publish_in_order(s3, bucket, key, body, started) else "superseded"
        except Exception as exc:  # noqa: BLE001 - reported below and in the exit status
            log_failed_publish(f"s3://{bucket}/{key}", exc)
    print(json.dumps({"component": check_id, "step": "check", "status": status, "summary": summary,
                      "findings": findings, "publish": outcome}), flush=True)
    return int(status == STATUS_ERROR or outcome == "failed")
