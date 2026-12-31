#!/usr/bin/env python3
"""Build and publish the shared fleet check-result envelope.

A shared emitter keeps producers and console readers on one schema instead
of allowing independent implementations to drift. Producers may need to run
on the host whose local facts they measure, so the emitter is a library.
Field changes require paired producer and consumer updates; an incompatible
field name can silently blank a console row.

THE CONTRACT
------------
    s3://<research-bucket>/ops/checks/{check_id}/latest.json

    { "schema_version": 1,
      "check_id":  "lib_pin_drift",              # == the S3 path segment
      "label":     "Lib-pin drift (co-install pair)",
      "ran_at":    "2026-07-29T15:00:00+00:00",  # when the check ACTUALLY ran
      "status":    "ok" | "attention" | "error",
      "summary":   "one line an operator can act on",
      "cadence_minutes": 1440,                   # what it CLAIMS its cadence is
      "valid_until": "2026-07-30T16:00:00+00:00", # optional: stale after this
      "deep_link": "https://…",                  # optional, per-check evidence
      "findings":  [{"key": "...", "detail": "..."}] }

The console discovers producers **by S3 prefix**, so the first successful
publish makes a check visible without a console deploy.

`ran_at` and `cadence_minutes` let the console mark a silent check stale even
if its last status was "ok". Cadence is in minutes: understating it pages
prematurely, while overstating it leaves a stopped check looking healthy.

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
import urllib.error
from collections.abc import Mapping, Sequence

# Use timezone.utc for Python 3.9 compatibility; datetime.UTC requires 3.11.
from datetime import datetime, timedelta, timezone
from typing import Protocol, cast

from nousergon_lib import rehearsal

logger = logging.getLogger(__name__)

RESEARCH_BUCKET = "alpha-engine-research"
CHECKS_PREFIX = "ops/checks/"
SCHEMA_VERSION = 1

STATUS_OK = "ok"
STATUS_ATTENTION = "attention"
STATUS_ERROR = "error"
_VALID = (STATUS_OK, STATUS_ATTENTION, STATUS_ERROR)


class _S3(Protocol):
    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...  # noqa: N803 - boto3's names


def build(
    *,
    check_id: str,
    label: str,
    status: str,
    summary: str,
    cadence_minutes: int | None,
    findings: Sequence[Mapping[str, object]] | None = None,
    deep_link: str | None = None,
    now: datetime | None = None,
    grace_minutes: int | None = None,
) -> dict[str, object]:
    """Build an envelope without publishing it.

    `cadence_minutes` is required: pass a positive number of minutes for a
    scheduled check or `None` for an event-driven check. `None` serializes as
    `"cadence_minutes": null`, preserving the always-present consumer field
    while declaring no freshness input. Inventing a cadence for an unscheduled
    producer would falsely mark a legitimate triggered run as missed.

    `grace_minutes` must be positive and requires a cadence; it adds
    `valid_until` as `now` plus cadence plus grace, using the current time
    when `now` is absent. Without grace, the reader's own stale rule applies.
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
    if grace_minutes is not None and (cadence_minutes is None or grace_minutes <= 0):
        raise ValueError("grace_minutes must be positive and needs a cadence")
    ran_at = now or datetime.now(timezone.utc)
    envelope: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "check_id": check_id,
        "label": label,
        "ran_at": ran_at.isoformat(),
        "status": status,
        "summary": summary,
        "cadence_minutes": cadence_minutes,
        "deep_link": deep_link,
        "findings": list(findings or []),
    }
    if grace_minutes is not None and cadence_minutes is not None:
        envelope["valid_until"] = (ran_at + timedelta(minutes=cadence_minutes + grace_minutes)).isoformat()
    return envelope


def key_for(check_id: str) -> str:
    """Return the S3 key of the check's latest result."""
    return f"{CHECKS_PREFIX}{check_id}/latest.json"


#: Set to "1" only for a deliberate S3 write test against a throwaway bucket.
#: Normal tests must stub publication instead.
ALLOW_TEST_WRITES_ENV = "FLEET_CHECK_RESULT_ALLOW_TEST_WRITES"


def _running_under_test() -> bool:
    """Return whether a test is currently running.

    `PYTEST_CURRENT_TEST` identifies an active test, whereas `sys.modules`
    only shows that pytest was imported. `UNITTEST_CURRENT_TEST` covers
    callers using the stdlib runner.
    """
    return bool(os.environ.get("PYTEST_CURRENT_TEST")
                or os.environ.get("UNITTEST_CURRENT_TEST"))


def emit(envelope: Mapping[str, object], *, dry_run: bool = False, bucket: str | None = None) -> str | None:
    """Publish an envelope and return its S3 URI, or None if unwritten.

    ``bucket`` selects the operator's target. Publication failures preserve
    the check's verdict; missing artifacts remain unreadable in the console.

    An unstubbed test can overwrite a live result with fixture data, causing
    false failures and blocking checks that depend on that result.
    The shared test-write guard protects every producer, including tests whose
    writes would otherwise fail silently on machines without credentials.
    Only deliberate write tests against throwaway buckets should override it.
    """
    # Isolate rehearsals in `ops/.rehearsal/<token>/checks/<id>/latest.json`,
    # outside the `ops/checks/` prefix read by the console and freshness monitor.
    # Sharing the live namespace lets rehearsals overwrite production results.
    key = rehearsal.namespaced_key(
        key_for(cast(str, envelope["check_id"])), rehearsal.rehearsal_token()
    )
    bucket = bucket or RESEARCH_BUCKET
    uri = f"s3://{bucket}/{key}"
    if dry_run:
        logger.info("[dry-run] would publish %s (%s)", uri, envelope["status"])
        return None
    if _running_under_test() and os.environ.get(ALLOW_TEST_WRITES_ENV) != "1":
        logger.warning(
            "REFUSING to publish %s from a test process — %s is a live console "
            "surface. Stub this call in the test, or set %s=1 if the write is "
            "the thing under test.", uri, key, ALLOW_TEST_WRITES_ENV)
        return None
    try:
        import boto3  # pyright: ignore[reportMissingTypeStubs]  # boto3 ships no stubs
        cast("_S3", boto3.client("s3")).put_object(  # pyright: ignore[reportUnknownMemberType]  # boto3 ships no stubs
            Bucket=bucket, Key=key,
            Body=json.dumps(envelope, indent=2).encode(),
            ContentType="application/json",
        )
    except Exception as exc:  # noqa: BLE001 — a failed publish must not fail the check
        logger.warning(
            "could not publish the check result (%s) — the console keeps the previous "
            "record until it is stale, or renders `unreadable`", failure_location(exc))
        return None
    return uri


def failure_location(exc: BaseException) -> str:
    """Return the exception type, an HTTP status and code locations, omitting potentially secret exception text."""
    code = f" {exc.code}" if isinstance(exc, urllib.error.HTTPError) else ""
    frames = reversed(traceback.extract_tb(exc.__traceback__)[-3:])
    return f"{type(exc).__name__}{code} at " + " < ".join(f"{os.path.basename(f.filename)}:{f.lineno}" for f in frames)


def emit_result(
    *,
    check_id: str,
    label: str,
    status: str,
    summary: str,
    cadence_minutes: int | None,
    findings: Sequence[Mapping[str, object]] | None = None,
    deep_link: str | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> str | None:
    """Build and emit a result in one call."""
    return emit(
        build(check_id=check_id, label=label, status=status, summary=summary,
              cadence_minutes=cadence_minutes, findings=findings,
              deep_link=deep_link, now=now),
        dry_run=dry_run,
    )
