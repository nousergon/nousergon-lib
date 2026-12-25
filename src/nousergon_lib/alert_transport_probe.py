#!/usr/bin/env python3
"""Probe end-to-end alert-transport liveness across substrates.

An accepted alert write does not prove arrival; each substrate needs its
own end-to-end probe, even when its IAM permissions are configured.

WHAT THIS MODULE DOES AND DOES NOT KNOW
----------------------------------------
It knows nothing about launchd, GitHub Actions, or systemd. It takes a boto3
Session (or a profile name, laptop-side) and three ARNs/paths, and returns
finding dicts in the exact shape every caller already expects:
`{"key": ..., "ok": bool, "detail": ...}`. Cadence, plist/workflow wiring, and
the `fleet_check_result` envelope stay in each substrate's own thin wrapper —
those differ per substrate by construction and do not belong in a shared lib.

COUNTER AND NONCE ARRIVAL PROOFS
------------------------------
`probe_arrival_by_counter` is the ORIGINAL, weaker arrival proof: it watches the
`AWS/Events` `SuccessfulInvocationAttempts` counter on the intake rule move by
at least the number of accepted `PutEvents`. A counter cannot distinguish "our
synthetic event arrived" from "somebody else's real alert arrived in the same
window". It is
kept ONLY as an explicit degraded fallback for a caller that has not yet
provisioned the nonce-exact log-group route (`probe_arrival_by_nonce`), and it
must never be silently preferred when the exact route is configured.
`probe_arrival_by_nonce` reads the event back by its exact nonce from a
CloudWatch Logs group an EventBridge rule delivers into, which is an
exact, unambiguous, per-run proof with no collision window at all.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Literal, Protocol, TypedDict, cast, overload


class _Finding(TypedDict):
    """One probe's finding; the shape every caller already expects."""

    key: str
    ok: bool
    detail: str


class _Readable(Protocol):
    def read(self) -> bytes: ...


class _PutEventsResponse(TypedDict, total=False):
    """Only the ``put_events`` keys this module reads."""

    FailedEntryCount: int
    Entries: list[_EventEntry]


class _EventEntry(TypedDict, total=False):
    """Only the ``Entries`` keys this module reads."""

    EventId: str
    ErrorCode: str
    ErrorMessage: str


class _EventsClient(Protocol):
    def put_events(self, *, Entries: list[dict[str, str]]) -> _PutEventsResponse: ...


class _GetObjectResponse(TypedDict):
    """Only the ``get_object`` key this module reads."""

    Body: _Readable


class _S3Client(Protocol):
    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...

    def get_object(self, *, Bucket: str, Key: str) -> _GetObjectResponse: ...


class _MetricDataResult(TypedDict, total=False):
    """Only the per-query key this module reads."""

    Values: list[float]


class _MetricDataResponse(TypedDict, total=False):
    """Only the ``get_metric_data`` key this module reads."""

    MetricDataResults: list[_MetricDataResult]


class _CloudWatchClient(Protocol):
    def get_metric_data(
        self,
        *,
        MetricDataQueries: list[dict[str, object]],
        StartTime: datetime,
        EndTime: datetime,
    ) -> _MetricDataResponse: ...


class _FilterLogEventsResponse(TypedDict, total=False):
    """Only the ``filter_log_events`` key this module reads."""

    events: list[dict[str, object]]


class _LogsExceptions(Protocol):
    @property
    def ResourceNotFoundException(self) -> type[Exception]: ...


class _LogsClient(Protocol):
    @property
    def exceptions(self) -> _LogsExceptions: ...

    def filter_log_events(
        self, *, logGroupName: str, startTime: int, filterPattern: str
    ) -> _FilterLogEventsResponse: ...


class _Session(Protocol):
    """Only the SDK clients these probes use (a boto3 Session satisfies it)."""

    @overload
    def client(self, service_name: Literal["events"], /) -> _EventsClient: ...

    @overload
    def client(self, service_name: Literal["s3"], /) -> _S3Client: ...

    @overload
    def client(self, service_name: Literal["cloudwatch"], /) -> _CloudWatchClient: ...

    @overload
    def client(self, service_name: Literal["logs"], /) -> _LogsClient: ...

    def client(self, service_name: str, /) -> object: ...


def synthetic_detail(
    *, origin: str, source_suffix: str, nonce: str, extra_body: str = ""
) -> dict[str, object]:
    """A schema-valid `nousergon.alert.v1` detail, marked synthetic.

    Deliberately hand-built rather than imported from `krepis.fleet_events`:
    this probe must keep working when the krepis install on the probed
    substrate is the thing that is broken, and a liveness probe sharing a
    failure mode with the path it probes is not a probe.
    """
    return {
        "schema_version": 1,
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "origin": origin,
        "source": f"{origin}/{source_suffix}",
        "severity": "info",
        "severity_raw": "info",
        "body": (
            f"[SYNTHETIC LIVENESS PROBE - no action] alert transport liveness "
            f"nonce={nonce} identity={source_suffix} {extra_body}".rstrip()
        ),
        "dedup_key": None,
        # None is the v1 contract's "this producer tracks no condition" — NOT
        # "the condition is open". A synthetic probe must never look like an
        # open incident to the drain.
        "state": None,
        "identity_key": f"{origin}/{source_suffix}",
        "channels": None,
        "disable_notification": True,
        "runtime": {"lambda_function_name": None, "hostname": None},
    }


def new_nonce() -> str:
    return uuid.uuid4().hex[:12]


def _entries(answer: _PutEventsResponse) -> list[_EventEntry]:
    """The ``Entries`` of a PutEvents answer, if it returned any."""
    entries = answer.get("Entries")
    return entries if entries is not None else []


def _entry_count(answer: _PutEventsResponse) -> int:
    """The ``FailedEntryCount`` of a PutEvents answer, as the original read it."""
    failed = answer.get("FailedEntryCount")
    return failed if failed is not None else 0


def probe_primary(
    session: _Session, *, bus_name: str, profile_label: str, detail: Mapping[str, object]
) -> _Finding:
    """PutEvents onto the real bus. Returns a finding dict."""
    try:
        resp = session.client("events").put_events(
            Entries=[
                {
                    "Source": "nousergon.krepis",
                    "DetailType": "nousergon.alert.v1",
                    "Detail": json.dumps(detail),
                    "EventBusName": bus_name,
                }
            ]
        )
    except Exception as exc:  # noqa: BLE001 - the exception IS the finding
        return {
            "key": f"primary/{profile_label}",
            "ok": False,
            "detail": f"events:PutEvents raised: {exc!r}",
        }
    failed = _entry_count(resp)
    if failed:
        entry = _entries(resp)[0]
        return {
            "key": f"primary/{profile_label}",
            "ok": False,
            "detail": (
                f"PutEvents rejected the entry: "
                f"{entry.get('ErrorCode')} {entry.get('ErrorMessage')}"
            ),
        }
    return {
        "key": f"primary/{profile_label}",
        "ok": True,
        "detail": f"PutEvents accepted (event id {_entries(resp)[0].get('EventId')})",
    }


def _object_body(response: _GetObjectResponse) -> bytes:
    """The bytes read from a ``GetObject`` answer's ``Body``."""
    return response["Body"].read()


def _parse_document(raw: bytes) -> object:
    """Parse raw JSON into an untyped-by-design ``object``.

    ``json``'s return annotation is ``Any``-like; this narrows it at the one
    boundary where it enters, so every reader below tests the shape it needs.
    """
    parsed: object = json.loads(raw)
    return parsed


def _read_back_body(document: object) -> object:
    """The ``detail.body`` of a fallback object read back from S3.

    The read-back is raw JSON this module wrote itself. A document missing a
    level answers ``None``, which fails the comparison below — the same
    outcome the indexed lookup gave.
    """
    if not isinstance(document, dict):
        return None
    outer = cast("dict[object, object]", document)
    inner = outer.get("detail")
    if not isinstance(inner, dict):
        return None
    level = cast("dict[object, object]", inner)
    return level.get("body")


def probe_fallback(
    session: _Session,
    *,
    bucket: str,
    prefix: str,
    profile_label: str,
    nonce: str,
    detail: Mapping[str, object],
) -> _Finding:
    """Write the real fallback shape, then read it back by exact key.

    No attribution ambiguity: the object is addressed by a key only this run
    knows, so a successful read-back is proof that THIS identity's write
    arrived and nothing else's did the proving.
    """
    now = datetime.now(timezone.utc)
    key = f"{prefix}/{now:%Y-%m-%d}/{now:%H%M%S}-liveness-{profile_label}-{nonce}.json"
    body = json.dumps(
        {"source": "nousergon.krepis", "detail_type": "nousergon.alert.v1", "detail": detail}
    ).encode()
    try:
        s3 = session.client("s3")
        s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType="application/json")
    except Exception as exc:  # noqa: BLE001
        return {
            "key": f"fallback/{profile_label}",
            "ok": False,
            "detail": f"s3:PutObject to {key} raised: {exc!r}",
        }
    try:
        back = _parse_document(_object_body(s3.get_object(Bucket=bucket, Key=key)))
    except Exception as exc:  # noqa: BLE001
        return {
            "key": f"fallback/{profile_label}",
            "ok": False,
            "detail": (
                f"wrote {key} but could not read it back: {exc!r} — a write "
                f"this identity cannot verify is not a proven transport"
            ),
        }
    if _read_back_body(back) != detail["body"]:
        return {
            "key": f"fallback/{profile_label}",
            "ok": False,
            "detail": f"read back {key} but the body did not match the nonce",
        }
    return {"key": f"fallback/{profile_label}", "ok": True, "detail": f"wrote and read back {key}"}


def _metric_values(response: _MetricDataResponse) -> list[float]:
    """The ``Values`` of the first metric query's answer.

    A query that answered nothing yields ``[]``; a result carrying no
    ``Values`` raises, which the caller reports as UNMEASURED — the same
    outcome the indexed lookup gave for such an answer.
    """
    results = response.get("MetricDataResults")
    values = results[0].get("Values") if results else None
    if values is None:
        raise TypeError("get_metric_data answered with no Values for the first query")
    return values


def probe_arrival_by_counter(
    session: _Session,
    *,
    bus_name: str,
    rule_name: str,
    expected: int,
    window_start: datetime,
    timeout_s: int = 300,
    poll_s: int = 20,
) -> _Finding:
    """DEGRADED arrival proof — a counter, not a nonce.

    Keep only as an explicit fallback when the nonce-exact route
    (`probe_arrival_by_nonce`) is not yet provisioned for this bus. A lost
    synthetic event can be masked by a real one arriving in the same window;
    callers that have the log-group route MUST prefer it and must not run
    this as a "second opinion" alongside it — the weaker signal silently
    papering over the stronger one's absence is the failure mode this exists
    to avoid.
    """
    if expected == 0:
        return {
            "key": "arrival/intake-rule",
            "ok": False,
            "detail": (
                "no identity's PutEvents was accepted, so nothing could arrive "
                "— arrival not measured (this is a consequence, not a "
                "second independent failure)"
            ),
        }
    deadline = time.monotonic() + timeout_s
    seen = 0.0
    while time.monotonic() < deadline:
        time.sleep(poll_s)
        try:
            resp = session.client("cloudwatch").get_metric_data(
                MetricDataQueries=[
                    {
                        "Id": "arrivals",
                        "MetricStat": {
                            "Metric": {
                                "Namespace": "AWS/Events",
                                "MetricName": "SuccessfulInvocationAttempts",
                                "Dimensions": [
                                    {"Name": "EventBusName", "Value": bus_name},
                                    {"Name": "RuleName", "Value": rule_name},
                                ],
                            },
                            "Period": 60,
                            "Stat": "Sum",
                        },
                        "ReturnData": True,
                    }
                ],
                StartTime=window_start,
                EndTime=datetime.now(timezone.utc) + timedelta(minutes=1),
            )
            seen = float(sum(_metric_values(resp)))
        except Exception as exc:  # noqa: BLE001
            return {
                "key": "arrival/intake-rule",
                "ok": False,
                "detail": (
                    f"could not read AWS/Events SuccessfulInvocationAttempts on "
                    f"{rule_name}: {exc!r} — arrival is UNMEASURED, which is "
                    f"not the same as not-arrived"
                ),
            }
        if seen >= expected:
            return {
                "key": "arrival/intake-rule",
                "ok": True,
                "detail": (
                    f"{seen:.0f} successful invocation(s) of {rule_name} in the "
                    f"probe window (expected at least {expected}); COUNTER proof "
                    f"only — the counter cannot attribute an arrival to this "
                    f"probe's nonce, so an exact proof needs an event rule, a "
                    f"log group and a resource policy (probe_arrival_by_nonce)"
                ),
            }
    return {
        "key": "arrival/intake-rule",
        "ok": False,
        "detail": (
            f"PutEvents was accepted but only {seen:.0f} of {expected} expected "
            f"invocation(s) of {rule_name} appeared within {timeout_s}s. An "
            f"event accepted onto a bus that no rule matches is discarded "
            f"silently and PutEvents still returns success — check the rule's "
            f"event pattern and its target."
        ),
    }


def probe_arrival_by_nonce(
    session: _Session,
    *,
    log_group: str,
    nonce: str,
    window_start: datetime,
    timeout_s: int = 180,
    poll_s: int = 10,
) -> _Finding:
    """EXACT arrival proof: find OUR nonce.

    Requires an EventBridge rule on the bus routing this probe's synthetic
    events (pattern `detail.origin == <origin>`) into `log_group`, and a
    resource policy on that log group permitting `events.amazonaws.com` to
    `PutLogEvents` — EventBridge-to-Logs delivery fails silently without it.
    """
    logs = session.client("logs")
    deadline = time.monotonic() + timeout_s
    start_ms = int(window_start.timestamp() * 1000)
    last_exc: Exception | None = None
    while time.monotonic() < deadline:
        try:
            resp = logs.filter_log_events(
                logGroupName=log_group, startTime=start_ms, filterPattern=f'"{nonce}"'
            )
            if resp.get("events"):
                return {
                    "key": "arrival/nonce-exact",
                    "ok": True,
                    "detail": (
                        f"nonce {nonce} found in {log_group} — exact, "
                        f"unambiguous end-to-end arrival, no collision window"
                    ),
                }
        except logs.exceptions.ResourceNotFoundException as exc:
            last_exc = exc
            return {
                "key": "arrival/nonce-exact",
                "ok": False,
                "detail": (
                    f"log group {log_group} does not exist — the EventBridge "
                    f"rule, the log group and the resource policy that permit "
                    f"the exact-nonce proof have not been provisioned yet: {exc!r}"
                ),
            }
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            break
        time.sleep(poll_s)
    return {
        "key": "arrival/nonce-exact",
        "ok": False,
        "detail": (
            f"nonce {nonce} not found in {log_group} within {timeout_s}s"
            + (f" (last error: {last_exc!r})" if last_exc else "")
        ),
    }
