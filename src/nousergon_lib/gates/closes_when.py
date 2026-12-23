"""The ``Closes-when:`` line: one grammar, one measurement per clause.

An operator "ask" issue carries exactly one machine-checkable line,

    Closes-when: check-ok:lib_pin_drift & s3-fresh:s3://bucket/x.json@6h

and every clause on it must hold before the ask is done. This module is the
library half of that contract, beside the gate engine: it parses the line into
:class:`Condition` values and measures each one into a
:class:`nousergon_lib.gates.clause.Clause`, so a console can render a
last-checked state per condition.

**Never return a partial list.** A clause that could not be parsed is a
misconfiguration, not something to drop: dropping it is exactly how a clause
that was never read renders as one that held. The same rule reaches measurement:
a read that raised is UNMEASURABLE, never MET, and never UNMET.

**The published clause carries no exception text.** These clauses are rendered on
a console, and an exception's message can hold an ARN, a bucket name or a token.
The failure detail is built from
:func:`nousergon_lib.fleet_check_result.failure_location` — exception type and
code locations, never the text — and :func:`nousergon_lib.gates.clause.contained`
is deliberately NOT used here, because it interpolates the exception's own text
into the clause it returns.

**The clients are structural, not botocore.** Each one is declared as a
:class:`Protocol` covering the two or three calls this module makes, and what is
read off a response is declared as a ``TypedDict`` — the key names, and only the
keys, this module relies on. So a test's small fake satisfies the same types a
boto3 client does, the module imports no AWS SDK, and the repository's strict
type check has nothing untyped to complain about.

One table, :data:`_KINDS`, holds each kind's parse function and its measure
function; :data:`KINDS` and the dispatch both read from it, so the grammar and
the code cannot disagree about what a kind is. ``drift-ok`` is *not* a kind: the
sweep this replaces carried it, and it is not ported.

Nothing here writes, closes an issue, or runs a subprocess.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, TypedDict, cast

from nousergon_lib import github_http
from nousergon_lib.fleet_check_result import (
    SCHEMA_VERSION,
    STATUS_ATTENTION,
    STATUS_ERROR,
    STATUS_OK,
    failure_location,
    key_for,
)
from nousergon_lib.gates.clause import Clause, ClauseMisconfiguredError, unmeasurable

__all__ = [
    "KINDS",
    "LINE",
    "Condition",
    "measure",
    "parse",
    "read_latest",
]

#: The one line, at the start of a line. Two or more matches is a misconfiguration.
LINE = re.compile(r"^Closes-when:[ \t]*(?P<expr>[^\r\n]*)", re.MULTILINE)

_S3_SCHEME = "s3://"
_HOURS = re.compile(r"\d+h")
_REPO_ITEM = re.compile(r"[\w.-]+/[\w.-]+#[1-9]\d*")
_CHECK_ID = re.compile(r"[A-Za-z0-9._-]+")

#: S3 codes that mean "the object is not there" rather than "we may not look".
_ABSENT_CODES = frozenset({"404", "NoSuchKey", "NotFound"})


# --------------------------------------------------------------------------- #
# The shape of what is read — key names only, never a guess at the values
# --------------------------------------------------------------------------- #


class S3Body(Protocol):
    """The ``Body`` of an S3 ``get_object`` answer: a stream, ``read()`` by us."""

    def read(self) -> bytes: ...


class S3GetAnswer(TypedDict):
    """Only the one key this module reads off a ``get_object`` answer."""

    Body: S3Body


class HeadObjectAnswer(TypedDict, total=False):
    """The one key this module reads off a ``head_object`` answer."""

    LastModified: dt.datetime


class S3Client(Protocol):
    """The two S3 calls a ``Closes-when:`` reading makes."""

    def get_object(self, *, Bucket: str, Key: str) -> S3GetAnswer: ...  # noqa: N803 - boto3's names

    def head_object(self, *, Bucket: str, Key: str) -> HeadObjectAnswer: ...  # noqa: N803 - boto3's names


class AlarmAnswer(TypedDict, total=False):
    """The one key this module reads off one alarm."""

    StateValue: str


class DescribeAlarmsAnswer(TypedDict, total=False):
    """The two lists this module reads off ``describe_alarms``."""

    MetricAlarms: Sequence[AlarmAnswer]
    CompositeAlarms: Sequence[AlarmAnswer]


class CloudWatchClient(Protocol):
    """The one CloudWatch call a ``Closes-when:`` reading makes."""

    def describe_alarms(
        self,
        *,
        AlarmNames: Sequence[str],  # noqa: N803 - boto3's names
        AlarmTypes: Sequence[str],  # noqa: N803 - boto3's names
    ) -> DescribeAlarmsAnswer: ...


class StateMachineAnswer(TypedDict, total=False):
    """The two keys this module reads off one state machine."""

    name: str
    stateMachineArn: str


class ListStateMachinesAnswer(TypedDict, total=False):
    """The page shape ``list_state_machines`` returns."""

    stateMachines: Sequence[StateMachineAnswer]
    nextToken: str


class ExecutionAnswer(TypedDict, total=False):
    """The one key this module reads off one execution."""

    startDate: dt.datetime


class ListExecutionsAnswer(TypedDict, total=False):
    """The page shape ``list_executions`` returns."""

    executions: Sequence[ExecutionAnswer]


class StepFunctionsClient(Protocol):
    """The two Step Functions calls a ``Closes-when:`` reading makes."""

    def list_state_machines(
        self, *, nextToken: str | None = None  # noqa: N803 - boto3's names
    ) -> ListStateMachinesAnswer: ...

    def list_executions(
        self,
        *,
        stateMachineArn: str,  # noqa: N803 - boto3's names
        statusFilter: str,  # noqa: N803 - boto3's names
        maxResults: int,  # noqa: N803 - boto3's names
    ) -> ListExecutionsAnswer: ...


@dataclass(frozen=True)
class Condition:
    """One clause of a ``Closes-when:`` line, before it is measured."""

    kind: str
    target: str
    param: str = ""

    def render(self) -> str:
        """The clause as the line spells it, which is also the clause's ``name``."""
        text = f"{self.kind}:{self.target}"
        return text if not self.param else f"{text}@{self.param}"


@dataclass(frozen=True)
class _Outcome:
    """What one measure function read: the clause's detail and its verdict.

    ``met is None`` is the third state — "the read happened and cannot answer" —
    which :func:`_one` renders as UNMEASURABLE rather than as UNMET.
    """

    detail: str
    met: bool | None
    as_of: str | None = None


@dataclass(frozen=True)
class _Reads:
    """The clients and the two facts every measure function may draw on."""

    s3: S3Client
    cloudwatch: CloudWatchClient
    sfn: StepFunctionsClient
    token: str
    checks_bucket: str
    now: dt.datetime


class _Unreadable(Exception):
    """A record read that failed inside a measure function; never leaves this module."""


_Measure = Callable[[Condition, _Reads], _Outcome]


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


def _unparseable(token: str) -> ClauseMisconfiguredError:
    """The one message an unknown kind or a missing ``:`` gets."""
    return ClauseMisconfiguredError(f"unparseable clause {token!r}; kinds are {', '.join(KINDS)}")


def _parse_alarm_ok(rest: str) -> Condition:
    """``alarm-ok:<name>`` — one alarm name, no ``@``, no space."""
    if not rest or "@" in rest or " " in rest:
        raise ClauseMisconfiguredError(f"alarm-ok takes one alarm name, got {rest!r}")
    return Condition("alarm-ok", rest)


def _parse_s3_fresh(rest: str) -> Condition:
    """``s3-fresh:s3://<bucket>/<key>@<N>h``."""
    message = f"s3-fresh needs s3://bucket/key@<N>h, got {rest!r}"
    target, _, param = rest.rpartition("@")
    if not _HOURS.fullmatch(param) or not target.startswith(_S3_SCHEME):
        raise ClauseMisconfiguredError(message)
    bucket, slash, key = target[len(_S3_SCHEME) :].partition("/")
    if not bucket or not slash or not key:
        raise ClauseMisconfiguredError(message)
    return Condition("s3-fresh", target, param)


def _parse_sf_succeeded(rest: str) -> Condition:
    """``sf-succeeded:<name-or-arn>@<ISO-8601 with an offset>``."""
    message = f"sf-succeeded needs <name>@<ISO-8601 with offset>, got {rest!r}"
    target, _, param = rest.rpartition("@")
    if not target or not param:
        raise ClauseMisconfiguredError(message)
    try:
        stamp = _instant(param)
    except ValueError:
        raise ClauseMisconfiguredError(message) from None
    if stamp is None:
        raise ClauseMisconfiguredError(message)
    return Condition("sf-succeeded", target, param)


def _parse_issue_closed(rest: str) -> Condition:
    """``issue-closed:<owner>/<repo>#<N>``."""
    if not _REPO_ITEM.fullmatch(rest):
        raise ClauseMisconfiguredError(f"issue-closed needs owner/repo#N, got {rest!r}")
    return Condition("issue-closed", rest)


def _parse_pr_landed(rest: str) -> Condition:
    """``pr-landed:<owner>/<repo>#<N>``."""
    if not _REPO_ITEM.fullmatch(rest):
        raise ClauseMisconfiguredError(f"pr-landed needs owner/repo#N, got {rest!r}")
    return Condition("pr-landed", rest)


def _parse_check_ok(rest: str) -> Condition:
    """``check-ok:<check_id>``."""
    if not _CHECK_ID.fullmatch(rest):
        raise ClauseMisconfiguredError(f"check-ok needs one check id, got {rest!r}")
    return Condition("check-ok", rest)


def parse(body: str) -> list[Condition] | None:
    """The conditions on the body's ``Closes-when:`` line, or ``None`` if there is none.

    Raises :class:`ClauseMisconfiguredError` for two or more lines and for any
    clause that does not parse. It never returns a partial list: a clause dropped
    for being unreadable would read as a clause that held.
    """
    found = list(LINE.finditer(body))
    if not found:
        return None
    if len(found) > 1:
        raise ClauseMisconfiguredError(
            f"{len(found)} Closes-when: lines; an ask carries exactly one, and every clause on it must hold"
        )
    conditions: list[Condition] = []
    for token in found[0].group("expr").split("&"):
        stripped = token.strip().strip("`").strip()
        kind, colon, rest = stripped.partition(":")
        if not colon or not rest:
            raise _unparseable(stripped)
        entry = _KINDS.get(kind)
        if entry is None:
            raise _unparseable(stripped)
        conditions.append(entry[0](rest))
    return conditions


# --------------------------------------------------------------------------- #
# Values read off the clients
# --------------------------------------------------------------------------- #


def _instant(text: str) -> dt.datetime | None:
    """An ISO-8601 value as an aware instant, or ``None`` when it carries no zone.

    Raises ``ValueError`` when it does not parse at all. ``Z`` is accepted as UTC
    because GitHub and AWS both emit it.
    """
    stamp = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    return None if stamp.tzinfo is None else stamp


def _or_utc(stamp: dt.datetime) -> dt.datetime:
    """A datetime from an SDK, taken as UTC when it declares no zone.

    Only ever applied to a value about which the QUESTION is "how recent", never
    to a value about which it is "was it stamped at all" — that distinction is
    what makes a zoneless ``ran_at`` unmeasurable.
    """
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=dt.timezone.utc)


def _bucket_and_key(target: str) -> tuple[str, str]:
    """``s3://bucket/key`` split into its two parts (already validated by the parser)."""
    bucket, _, key = target[len(_S3_SCHEME) :].partition("/")
    return bucket, key


def _s3_error_code(exc: BaseException) -> str | None:
    """A botocore ``ClientError``'s error code, or ``None`` for any other exception.

    Read structurally, so this module imports no botocore and a test's fake
    exception carries the same shape.
    """
    response = getattr(exc, "response", None)
    if not isinstance(response, Mapping):
        return None
    error = cast("Mapping[str, object]", response).get("Error")
    if not isinstance(error, Mapping):
        return None
    code = cast("Mapping[str, object]", error).get("Code")
    return None if code is None else str(code)


def _number(value: object) -> float | None:
    """A JSON number as a float; a string, a null or a bool is not a number here."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _span(delta: dt.timedelta) -> str:
    """A duration as ``<h>h<m>m``, for a detail that names what it read."""
    minutes = max(int(delta.total_seconds() // 60), 0)
    return f"{minutes // 60}h{minutes % 60:02d}m"


# --------------------------------------------------------------------------- #
# Measuring, one function per kind
# --------------------------------------------------------------------------- #


def _measure_alarm_ok(cond: Condition, reads: _Reads) -> _Outcome:
    """MET only while the alarm's state is OK *now*; the old flap count is not ported."""
    described = reads.cloudwatch.describe_alarms(
        AlarmNames=[cond.target], AlarmTypes=["MetricAlarm", "CompositeAlarm"]
    )
    alarms = [*described.get("MetricAlarms", ()), *described.get("CompositeAlarms", ())]
    if not alarms:
        return _Outcome("no such alarm", None)
    state = alarms[0].get("StateValue", "unknown")
    return _Outcome(f"state {state}", state == "OK")


def _measure_s3_fresh(cond: Condition, reads: _Reads) -> _Outcome:
    """MET while the object's ``LastModified`` is within the declared hours."""
    bucket, key = _bucket_and_key(cond.target)
    try:
        head = reads.s3.head_object(Bucket=bucket, Key=key)
    except Exception as exc:  # noqa: BLE001 - a failed read is this clause's reading, not the caller's crash
        if _s3_error_code(exc) not in _ABSENT_CODES:
            # Any other code, 403 and AccessDenied included, is "we may not see
            # it" — re-raised for the caller's one handler, which renders it
            # UNMEASURABLE. Only a genuine absence is a fact about the object.
            raise
        return _Outcome("the object does not exist", False)
    modified = head.get("LastModified")
    if modified is None:
        return _Outcome("the object carries no LastModified", None)
    age = reads.now - _or_utc(modified)
    allowed = dt.timedelta(hours=int(cond.param[:-1]))
    return _Outcome(f"last modified {_span(age)} ago, allowed {cond.param}", age <= allowed)


def _machine_arn(cond: Condition, reads: _Reads) -> str | None:
    """The state machine's ARN, by ARN or by exactly one name match; otherwise ``None``."""
    if cond.target.startswith("arn:"):
        return cond.target
    matches: list[str] = []
    next_token: str | None = None
    while True:
        page = reads.sfn.list_state_machines(**({"nextToken": next_token} if next_token else {}))
        for machine in page.get("stateMachines", ()):
            if machine.get("name") == cond.target:
                matches.append(machine.get("stateMachineArn", ""))
        next_token = page.get("nextToken")
        if not next_token:
            break
    return matches[0] if len(matches) == 1 else None


def _started_after(execution: ExecutionAnswer, wanted: dt.datetime | None) -> bool:
    """Whether this execution began strictly after the declared instant."""
    started = execution.get("startDate")
    return wanted is not None and started is not None and _or_utc(started) > wanted


def _measure_sf_succeeded(cond: Condition, reads: _Reads) -> _Outcome:
    """MET when a SUCCEEDED execution started after the declared instant."""
    arn = _machine_arn(cond, reads)
    if arn is None:
        return _Outcome(f"state machine {cond.target} names no single ARN", None)
    page = reads.sfn.list_executions(stateMachineArn=arn, statusFilter="SUCCEEDED", maxResults=20)
    wanted = _instant(cond.param)
    later = sum(1 for execution in page.get("executions", ()) if _started_after(execution, wanted))
    return _Outcome(f"{later} succeeded run(s) started after {cond.param}", later > 0)


def _github_item(cond: Condition, reads: _Reads) -> Mapping[str, object] | None:
    """The issue object behind one target — element ``[0]`` of the one call made."""
    owner_repo, _, number = cond.target.partition("#")
    data, _link = github_http.api_json("GET", f"/repos/{owner_repo}/issues/{number}", reads.token)
    if not isinstance(data, list):
        return None
    answer = cast("list[object]", data)
    return cast("Mapping[str, object]", answer[0]) if answer else None


def _measure_issue_closed(cond: Condition, reads: _Reads) -> _Outcome:
    """MET when the issue's state is ``closed``."""
    item = _github_item(cond, reads)
    if item is None:
        return _Outcome("the issue could not be read", None)
    state = str(item.get("state", "unknown"))
    return _Outcome(f"issue state {state}", {"closed": True, "open": False}.get(state))


def _measure_pr_landed(cond: Condition, reads: _Reads) -> _Outcome:
    """MET when the pull request closed — merged, or closed without merging."""
    item = _github_item(cond, reads)
    if item is None:
        return _Outcome("the pull request could not be read", None)
    pull_request = item.get("pull_request")
    if not isinstance(pull_request, Mapping):
        return _Outcome("not a pull request", None)
    merged = cast("Mapping[str, object]", pull_request).get("merged_at")
    how = "merged" if merged else "closed without merging"
    state = str(item.get("state", "unknown"))
    if state == "closed":
        return _Outcome(how, True)
    if state == "open":
        return _Outcome(f"open, not {how}", False)
    return _Outcome(f"pull request state {state}", None)


def _stale_because(record: Mapping[str, object], now: dt.datetime) -> str | None:
    """Why the record is overdue, or ``None`` while it is current."""
    valid_until = record.get("valid_until")
    if valid_until is not None:
        try:
            limit = _instant(str(valid_until))
        except ValueError:
            return "its valid_until does not parse"
        if limit is None:
            return "its valid_until carries no zone"
        return "it is past its valid_until" if now > limit else None
    cadence = _number(record.get("cadence_minutes"))
    if cadence is None:
        # A null cadence is an event-driven producer: it declares no clock, so
        # there is no threshold to have passed.
        return None
    ran_at = _instant(str(record["ran_at"]))
    if ran_at is None:
        return "its ran_at carries no zone"
    return "it is past twice its cadence" if now > ran_at + dt.timedelta(minutes=2 * cadence) else None


def _measure_check_ok(cond: Condition, reads: _Reads) -> _Outcome:
    """MET only for an ``ok`` record that is current; an overdue record is UNMEASURABLE."""
    try:
        record = read_latest(cond.target, s3=reads.s3, bucket=reads.checks_bucket)
    except Exception:  # noqa: BLE001 - a missing or malformed record leaves nothing to grade
        raise _Unreadable("the check record could not be read") from None
    ran_at_text = str(record["ran_at"])
    ran_at = _instant(ran_at_text)
    if ran_at is None:
        return _Outcome("its ran_at carries no zone", None)
    if ran_at > reads.now:
        return _Outcome("its ran_at is in the future", None)
    stale = _stale_because(record, reads.now)
    if stale is not None:
        return _Outcome(f"overdue: {stale}, whatever its status", None)
    status = str(record["status"])
    return _Outcome(f"status {status}, ran at {ran_at_text}", status == STATUS_OK, as_of=ran_at_text)


#: The ONE table: each kind's parse function and its measure function. ``KINDS``
#: and the dispatch both read from it, so the grammar and the code cannot disagree.
_KINDS: dict[str, tuple[Callable[[str], Condition], _Measure]] = {
    "alarm-ok": (_parse_alarm_ok, _measure_alarm_ok),
    "s3-fresh": (_parse_s3_fresh, _measure_s3_fresh),
    "sf-succeeded": (_parse_sf_succeeded, _measure_sf_succeeded),
    "issue-closed": (_parse_issue_closed, _measure_issue_closed),
    "pr-landed": (_parse_pr_landed, _measure_pr_landed),
    "check-ok": (_parse_check_ok, _measure_check_ok),
}

#: The six kinds, in the order the table declares them.
KINDS: tuple[str, ...] = tuple(_KINDS)

_REQUIREMENT: dict[str, str] = {
    "alarm-ok": "{target} must be in the OK state",
    "s3-fresh": "{target} must have been modified within {param}",
    "sf-succeeded": "a SUCCEEDED execution of {target} must have started after {param}",
    "issue-closed": "{target} must be closed",
    "pr-landed": "{target} must have landed",
    "check-ok": "{target} must have published an ok result that is not overdue",
}


# --------------------------------------------------------------------------- #
# Reading a fleet check record
# --------------------------------------------------------------------------- #


def _as_text(body: object) -> str:
    """The stored body as text; anything that is neither bytes nor text is refused."""
    if isinstance(body, (bytes, bytearray)):
        return bytes(body).decode("utf-8")
    if isinstance(body, str):
        return body
    raise ValueError(f"a check record read as {type(body).__name__}, not bytes")


def read_latest(check_id: str, *, s3: object, bucket: str) -> dict[str, object]:
    """The check's latest published record, refused unless it is one this reader trusts.

    Every refusal is a ``ValueError``: not an object, another schema version,
    another check's record, a status outside the envelope's three, or a
    ``ran_at`` that is not a string. A record the reader does not trust is never
    graded, whatever it says. Errors from ``s3`` itself propagate, because a read
    that failed is the caller's UNMEASURABLE.
    """
    key = key_for(check_id)
    # Reached through `getattr`, so the parameter stays `object` as the signature
    # says and nothing here needs a botocore type: the tests pass fakes.
    get_object = getattr(s3, "get_object")  # noqa: B009 - the object is boto3-shaped, untyped
    body: object = get_object(Bucket=bucket, Key=key)["Body"].read()
    record: object = json.loads(_as_text(body))
    if not isinstance(record, dict):
        raise ValueError(f"{key} does not hold a JSON object")
    fields = cast("Mapping[str, object]", record)
    if fields.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"{key} is schema_version {fields.get('schema_version')!r}, not {SCHEMA_VERSION}")
    if fields.get("check_id") != check_id:
        raise ValueError(f"{key} is a record of {fields.get('check_id')!r}, not {check_id!r}")
    if fields.get("status") not in (STATUS_OK, STATUS_ATTENTION, STATUS_ERROR):
        raise ValueError(f"{key} has status {fields.get('status')!r} outside the three the envelope allows")
    if not isinstance(fields.get("ran_at"), str):
        raise ValueError(f"{key} has no ran_at string")
    return dict(fields)


# --------------------------------------------------------------------------- #
# Measuring
# --------------------------------------------------------------------------- #


def measure(
    conditions: Sequence[Condition],
    *,
    s3: object,
    cloudwatch: object,
    sfn: object,
    token: str,
    checks_bucket: str,
    now: dt.datetime,
) -> list[Clause]:
    """One :class:`~nousergon_lib.gates.clause.Clause` per condition, in order.

    Never raises on a reading: each kind's measure function runs inside one
    ``try``, and a failure there is that clause's UNMEASURABLE, built from
    :func:`failure_location` — exception type and code locations, never text.
    """
    reads = _Reads(
        s3=cast(S3Client, s3),
        cloudwatch=cast(CloudWatchClient, cloudwatch),
        sfn=cast(StepFunctionsClient, sfn),
        token=token,
        checks_bucket=checks_bucket,
        now=now,
    )
    return [_one(condition, reads) for condition in conditions]


def _one(condition: Condition, reads: _Reads) -> Clause:
    """One condition, measured. The one place a measure failure becomes UNMEASURABLE."""
    kind = condition.kind
    name = condition.render()
    requirement = _REQUIREMENT.get(kind, "{target} must hold").format(
        target=condition.target, param=condition.param
    )
    entry = _KINDS.get(kind)
    if entry is None:
        return unmeasurable(name, requirement, f"{kind} is not a kind this reader measures", source=kind)
    try:
        outcome = entry[1](condition, reads)
    except _Unreadable as exc:
        return unmeasurable(name, requirement, f"could not measure: {exc}", source=kind)
    except Exception as exc:  # noqa: BLE001 - one reading among many; the others must survive
        # `failure_location`, never `contained`: these clauses are published, and
        # an exception's text can carry an ARN, a bucket name or a token.
        return unmeasurable(name, requirement, f"could not measure: {failure_location(exc)}", source=kind)
    if outcome.met is None:
        return unmeasurable(name, requirement, outcome.detail, source=kind)
    return Clause(name, requirement, outcome.met, outcome.detail, source=kind, as_of=outcome.as_of)
