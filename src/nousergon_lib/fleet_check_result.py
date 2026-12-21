#!/usr/bin/env python3
"""The fleet check-result envelope: one shape every scheduled check publishes,
and one console surface renders (config-I5548 / I5507).

WHY A SHARED EMITTER RATHER THAN A COPY PER CHECK
-------------------------------------------------
`check_iam_grant_usage.py` built the envelope inline as the first producer.
This is adoption two through four (`check_scheduled_workflow_health`,
`deploy_release_standard_sweep`, `lib_pin_drift_sweep`) — the second adoption is
the fleet's consolidation trigger, and four hand-rolled copies of a schema the
console parses is exactly how a contract drifts into four dialects.

WHY IT LIVES IN THE LIB (2026-07-31, alpha-engine-config-I5863)
---------------------------------------------------------------
It was a module inside `alpha-engine-config/scripts/`, which was correct while
every producer lived in that one repo. `crucible-dashboard` is now a producer
too — the dashboard box publishes its own memory-headroom check, and cgroup
facts exist only on the box, so that producer cannot be re-homed into a GHA
sweep beside its siblings. A second REPO is `shared-code-policy.md` §2's lift
trigger: "copy once; on the second consumer, lift it."

`alpha-engine-config` still carries its own copy for now. Its five production
checks run on bare runners with no lib install, so making them import this
would mean adding a network install to five scheduled workflows in the same
change that ships a new check — staged deliberately rather than silently, per
`principles.md` §2.4, and the interim duplication is held legitimate by a
contract test in that repo asserting the two modules still agree on the
envelope they produce (`shared-code-policy.md` §5.1's fork-detection backstop).
Migration is tracked in alpha-engine-config-I5865.

THIS MODULE IS THE PRODUCER HALF OF A CROSS-REPO CONTRACT. The consumer is
`crucible-dashboard/loaders/fleet_checks_loader.py`. Changing a field name here
without a paired dashboard change silently blanks a console row.

THE CONTRACT
------------
    s3://alpha-engine-research/ops/checks/{check_id}/latest.json

    { "schema_version": 1,
      "check_id":  "lib_pin_drift",              # == the S3 path segment
      "label":     "Lib-pin drift (co-install pair)",
      "ran_at":    "2026-07-29T15:00:00+00:00",  # when the check ACTUALLY ran
      "status":    "ok" | "attention" | "error",
      "summary":   "one line an operator can act on",
      "cadence_minutes": 1440,                   # what it CLAIMS its cadence is
      "deep_link": "https://…",                  # optional, per-check evidence
      "findings":  [{"key": "...", "detail": "..."}] }

The console (`crucible-dashboard` `loaders/fleet_checks_loader.py`) discovers
producers **by S3 prefix**, so a check appears on its first successful publish
with no console deploy. That is the whole point: checks reported to Telegram
only because surfacing one used to cost a dashboard PR.

`ran_at` + `cadence_minutes` are what let the console mark a check STALE when
it stops publishing, whatever status it last wrote — the last thing a dying
check writes is almost always "ok". Emitting an honest `cadence_minutes` is
therefore not decoration; understating it makes a check page early, overstating
it lets a dead check read healthy for longer.

WHY EMISSION NEVER RAISES
-------------------------
A check's job is its check. If S3 is unavailable, the right outcome is a logged
warning and the check's own verdict still reaching its exit code and logs — not
a green check turned red by its telemetry. The console renders a missing
artifact as `unreadable`, never `ok`, so a silent emit failure degrades to a
visible gap rather than a false all-clear.
"""

from __future__ import annotations

import json
import logging
import os
import traceback
from collections.abc import Callable, Collection, Iterable

# `datetime.UTC` is 3.11+, and this package declares requires-python >=3.9.
# The alpha-engine-config original could use it because that repo runs 3.12
# only; the lib's CI matrix starts at 3.9, which is where it broke on the lift.
from datetime import datetime, timedelta, timezone
from typing import Literal, Protocol, cast

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from nousergon_lib import rehearsal

logger = logging.getLogger(__name__)

RESEARCH_BUCKET = "alpha-engine-research"
CHECKS_PREFIX = "ops/checks/"
SCHEMA_VERSION = 1

STATUS_OK = "ok"
STATUS_ATTENTION = "attention"
STATUS_ERROR = "error"
_VALID = (STATUS_OK, STATUS_ATTENTION, STATUS_ERROR)


def build(
    *,
    check_id: str,
    label: str,
    status: str,
    summary: str,
    cadence_minutes: int | None,
    findings: list[dict] | None = None,
    deep_link: str | None = None,
    now: datetime | None = None,
) -> dict:
    """The envelope. Pure — every producer's tests assert against this.

    `cadence_minutes=None` is the honest declaration for an EVENT-DRIVEN
    producer — one with no clock, only a trigger (a merge, a queue message,
    an EventBridge event pattern) — and is not a default anyone falls into by
    omission: every existing call site names a number
    (`alpha-engine-config-I9033`). The console's `checks-envelope` adapter
    already treats a missing `cadence_minutes` as "no freshness input" and
    skips staleness entirely rather than computing one against a manufactured
    number — the alternative, flooring an unscheduled workflow's cadence to
    this publisher's own 4-hour observation interval, downgrades it to
    `MISSED` a few hours after every legitimate merge-triggered run, which is
    the false positive this parameter exists to prevent. `None` still writes
    the key (`"cadence_minutes": null`) rather than omitting it — the
    consumer contract enumerates the field as always-present.
    """
    if status not in _VALID:
        raise ValueError(f"status must be one of {_VALID}, got {status!r}")
    if not check_id or "/" in check_id:
        raise ValueError(f"check_id must be a single path segment, got {check_id!r}")
    if cadence_minutes is not None and cadence_minutes <= 0:
        raise ValueError(
            f"cadence_minutes must be positive or None, got {cadence_minutes!r} "
            f"— the console derives its staleness threshold from it, and a "
            f"zero or negative cadence makes every publish instantly stale"
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "check_id": check_id,
        "label": label,
        "ran_at": (now or datetime.now(timezone.utc)).isoformat(),
        "status": status,
        "summary": summary,
        "cadence_minutes": cadence_minutes,
        "deep_link": deep_link,
        "findings": list(findings or []),
    }


def key_for(check_id: str) -> str:
    return f"{CHECKS_PREFIX}{check_id}/latest.json"


#: Set to "1" to let a test process actually publish. The ONLY legitimate user
#: is a test that is deliberately exercising this function's S3 write against a
#: throwaway bucket; nothing in a normal suite should need it.
ALLOW_TEST_WRITES_ENV = "FLEET_CHECK_RESULT_ALLOW_TEST_WRITES"


def _running_under_test() -> bool:
    """Is this process a test runner?

    `PYTEST_CURRENT_TEST` is set by pytest for the duration of every test and
    unset outside one, so it answers "am I inside a test right now", not the
    weaker "was this interpreter started by pytest" that `sys.modules` would
    answer. `UNITTEST_CURRENT_TEST` covers the stdlib runner some box scripts
    still use.
    """
    return bool(os.environ.get("PYTEST_CURRENT_TEST")
                or os.environ.get("UNITTEST_CURRENT_TEST"))


def emit(envelope: dict, *, dry_run: bool = False, bucket: str | None = None) -> str | None:
    """Publish an envelope. Returns the s3:// URI, or None if nothing was
    written. ``bucket`` is the operator's target, when the caller supplies one.

    Never raises — see the module docstring. A check must not go red because
    its telemetry did.

    A TEST PROCESS NEVER WRITES (alpha-engine-config-I9052). `ops/checks/<id>/
    latest.json` is a single mutable production object that the console reads
    as a component's live state, so a producer test that reaches this function
    unstubbed does not fail — it silently republishes its own fixture as the
    fleet's truth. That is what happened on 2026-08-31: nous-ergon-ops'
    `test_a_failed_restore_keeps_the_deadman_armed` drove
    `router_degraded_mode_drill.main([])` with `restore_router` raising, and
    the real `emit_check_envelope` published `status: error`, `summary:
    "CRITICAL: restore failed: did not come back"`, `deep_link: "s3://test"`
    over the genuine 2026-08-25 drill run. The console rendered the drill
    FAILED, which withheld `ARMED` from the Lambda probe row anchored to it and
    held the fleet transparency gap at 1.

    The guard lives HERE rather than in each producer's tests because the
    exposure is the whole class: every `emit`/`emit_result` call site in every
    repo, present and future, is one unstubbed test away from the same write,
    and the `except Exception` below means it fails silently and invisibly on
    any machine WITHOUT credentials — so the defect is undetectable exactly
    where it is harmless and lands in production exactly where it is not.
    Stubbing the two known tests fixes two tests; this fixes the class.
    """
    bucket = bucket or RESEARCH_BUCKET
    key = _writable_key(cast(str, envelope["check_id"]), bucket, dry_run=dry_run)
    if key is None:
        return None
    try:
        import boto3
        boto3.client("s3").put_object(
            Bucket=bucket, Key=key,
            Body=json.dumps(envelope, indent=2).encode(),
            ContentType="application/json",
        )
    except Exception as exc:  # noqa: BLE001 — a failed publish must not fail the check
        _log_failed_publish(f"s3://{bucket}/{key}", exc)
        return None
    return f"s3://{bucket}/{key}"


def _writable_key(check_id: str, bucket: str, *, dry_run: bool) -> str | None:
    """The record's key, or ``None`` when this process must not write it (dry run, or a test)."""
    # alpha-engine-config-I12351: a rehearsal's row goes to its own namespace
    # (`ops/.rehearsal/<token>/checks/<id>/latest.json`), outside the
    # `ops/checks/` listing the console and the freshness monitor enumerate.
    # `rehearsal-2026-10-16-2` overwrote ops/checks/ae-research-self-test.
    key = rehearsal.namespaced_key(
        key_for(check_id), rehearsal.rehearsal_token()
    )
    uri = f"s3://{bucket}/{key}"
    if dry_run:
        logger.info("[dry-run] would publish %s", uri)
        return None
    if _running_under_test() and os.environ.get(ALLOW_TEST_WRITES_ENV) != "1":
        logger.warning(
            "REFUSING to publish %s from a test process — %s is a live console "
            "surface. Stub this call in the test, or set %s=1 if the write is "
            "the thing under test.", uri, key, ALLOW_TEST_WRITES_ENV)
        return None
    return key


def _log_failed_publish(uri: str, exc: BaseException) -> None:
    logger.warning(
        "could not publish check result to %s (%s) — the console will render this "
        "check as `unreadable` or stale (never a fresh `ok`), so the gap is visible", uri, _failure(exc))


def _failure(exc: BaseException) -> str:
    """Exception type and innermost code locations. Never its text, which can hold a secret or a host."""
    frames = reversed(traceback.extract_tb(exc.__traceback__)[-3:])
    return f"{type(exc).__name__} at " + " < ".join(f"{os.path.basename(f.filename)}:{f.lineno}" for f in frames)


def emit_result(
    *,
    check_id: str,
    label: str,
    status: str,
    summary: str,
    cadence_minutes: int | None,
    findings: list[dict] | None = None,
    deep_link: str | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> str | None:
    """build + emit, for the common one-line call site."""
    return emit(
        build(check_id=check_id, label=label, status=status, summary=summary,
              cadence_minutes=cadence_minutes, findings=findings,
              deep_link=deep_link, now=now),
        dry_run=dry_run,
    )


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
    the write. A held record that is not a valid record, or is dated in the future, orders nothing
    and is replaced. One that cannot be read at all is replaced without a condition.
    """
    for _ in range(PUBLISH_ATTEMPTS):
        condition: dict[str, str] = {}
        try:
            held = s3.get_object(Bucket=bucket, Key=key)
            raw = cast(_Body, held["Body"]).read()
            condition = {"IfMatch": str(held["ETag"])}
        except Exception as exc:  # noqa: BLE001 - any unreadable record must not block a fresh one
            raw = b""
            if _error_code(exc) == "NoSuchKey":
                condition = {"IfNoneMatch": "*"}
            else:
                logger.warning("could not read s3://%s/%s (%s): publishing without checking for a newer run",
                               bucket, key, _failure(exc))
        try:
            ran_at = _Held.model_validate_json(raw).ran_at
        except ValidationError:
            ran_at = None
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
    keeps the record whichever finishes first; the other logs ``superseded``. So the caller's role
    needs to read the record as well as write it (``s3:GetObject`` and ``s3:PutObject``, and
    ``s3:ListBucket`` for S3 to say "missing" rather than "denied"). Without them the record is
    still written, but a warning says the order was not checked.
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
        status, summary = STATUS_ERROR, f"The check failed before it could measure: {_failure(exc)}"
        findings = [{"key": "check-failed", "detail": summary}]
    envelope: dict[str, object] = build(  # pyright: ignore[reportUnknownVariableType]  # returns a bare dict
        check_id=check_id, label=label, status=status, summary=summary, cadence_minutes=cadence_minutes,
        findings=findings, now=started,
    )
    key = _writable_key(check_id, bucket, dry_run=dry_run)
    outcome = "dry-run" if dry_run else "failed"
    if key is not None:
        try:
            import boto3  # pyright: ignore[reportMissingTypeStubs]

            s3 = cast(_S3, boto3.client("s3"))  # pyright: ignore[reportUnknownMemberType]  # boto3 is untyped
            body = json.dumps(envelope, indent=2).encode()
            outcome = "published" if _publish_in_order(s3, bucket, key, body, started) else "superseded"
        except Exception as exc:  # noqa: BLE001 - reported below and in the exit status
            _log_failed_publish(f"s3://{bucket}/{key}", exc)
    print(json.dumps({"component": check_id, "step": "check", "status": status, "summary": summary,
                      "findings": findings, "publish": outcome}), flush=True)
    return int(status == STATUS_ERROR or outcome == "failed")
