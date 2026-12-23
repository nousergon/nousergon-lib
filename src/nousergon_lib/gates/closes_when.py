"""Parse and measure an ask's Closes-when line without publishing exception text."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Protocol, cast

from botocore.exceptions import ClientError

from nousergon_lib import github_http
from nousergon_lib.fleet_check_result import SCHEMA_VERSION, failure_location, key_for
from nousergon_lib.gates.clause import Clause, ClauseMisconfiguredError, unmeasurable

LINE = re.compile(r"^Closes-when:[ \t]*(?P<expr>[^\r\n]*)", re.MULTILINE)
_ISSUE_REF = re.compile(r"[\w.-]+/[\w.-]+#[1-9]\d*")


@dataclass(frozen=True)
class Condition:
    """One parsed clause, retaining its spelling for publication."""

    kind: str
    target: str
    param: str = ""

    def render(self) -> str:
        return f"{self.kind}:{self.target}" + (f"@{self.param}" if self.param else "")


def _parse_alarm(rest: str) -> Condition:
    if "@" in rest or " " in rest:
        raise ClauseMisconfiguredError(f"alarm-ok takes one alarm name, got {rest!r}")
    return Condition("alarm-ok", rest)


def _parse_s3(rest: str) -> Condition:
    target, _, param = rest.rpartition("@")
    bucket, slash, key = target.removeprefix("s3://").partition("/")
    if not target.startswith("s3://") or not bucket or not slash or not key or not re.fullmatch(r"\d+h", param):
        raise ClauseMisconfiguredError(f"s3-fresh needs s3://bucket/key@<N>h, got {rest!r}")
    return Condition("s3-fresh", target, param)


def _parse_sf(rest: str) -> Condition:
    target, _, param = rest.rpartition("@")
    try:
        if not target or datetime.fromisoformat(param.replace("Z", "+00:00")).tzinfo is None:
            raise ValueError("a target and an offset are required")
    except ValueError:
        raise ClauseMisconfiguredError(f"sf-succeeded needs <name>@<ISO-8601 with offset>, got {rest!r}") from None
    return Condition("sf-succeeded", target, param)


def _parse_issue(rest: str) -> Condition:
    if not _ISSUE_REF.fullmatch(rest):
        raise ClauseMisconfiguredError(f"issue-closed needs owner/repo#N, got {rest!r}")
    return Condition("issue-closed", rest)


def _parse_pr(rest: str) -> Condition:
    if not _ISSUE_REF.fullmatch(rest):
        raise ClauseMisconfiguredError(f"pr-landed needs owner/repo#N, got {rest!r}")
    return Condition("pr-landed", rest)


def _parse_check(rest: str) -> Condition:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", rest):
        raise ClauseMisconfiguredError(f"check-ok needs one check id, got {rest!r}")
    return Condition("check-ok", rest)


def parse(body: str) -> list[Condition] | None:
    """Return every condition, or refuse the entire line if any clause is invalid."""
    matches = list(LINE.finditer(body))
    if not matches:
        return None
    if len(matches) != 1:
        raise ClauseMisconfiguredError(f"{len(matches)} Closes-when: lines; exactly one is allowed")
    result: list[Condition] = []
    for raw in matches[0].group("expr").split("&"):
        token = raw.strip().strip("`")
        kind, sep, rest = token.partition(":")
        if not sep or not rest or kind not in _KINDS:
            raise ClauseMisconfiguredError(f"unparseable clause {token!r}; kinds are {', '.join(KINDS)}")
        result.append(_KINDS[kind][0](rest))
    return result


# The public API accepts object so callers need no boto3 stubs. These structural
# interfaces describe only the SDK methods used here, including test doubles.
class _S3(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> dict[str, object]: ...
    def head_object(self, *, Bucket: str, Key: str) -> dict[str, object]: ...


class _Body(Protocol):
    def read(self) -> bytes: ...


class _CloudWatch(Protocol):
    def describe_alarms(self, *, AlarmNames: list[str], AlarmTypes: list[str]) -> dict[str, object]: ...


class _Sfn(Protocol):
    def list_state_machines(self, **kwargs: str) -> dict[str, object]: ...
    def list_executions(self, *, stateMachineArn: str, statusFilter: str, maxResults: int) -> dict[str, object]: ...


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return cast("dict[str, object]", value)


def _objects(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise ValueError("expected an array")
    return [_object(item) for item in cast("list[object]", value)]


def _time(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("expected a timestamp")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.utcoffset() is None:
        raise ValueError("timestamp has no offset")
    return result


def read_latest(check_id: str, *, s3: object, bucket: str) -> dict[str, object]:
    """Read and validate the check envelope; storage and decoding errors propagate."""
    response = cast(_S3, s3).get_object(Bucket=bucket, Key=key_for(check_id))
    raw = cast(_Body, response["Body"]).read()
    record = _object(cast(object, json.loads(raw)))
    if record.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("unexpected schema_version")
    if record.get("check_id") != check_id:
        raise ValueError("unexpected check_id")
    if record.get("status") not in ("ok", "attention", "error"):
        raise ValueError("unexpected status")
    if not isinstance(record.get("ran_at"), str):
        raise ValueError("missing ran_at timestamp")
    return record


@dataclass(frozen=True)
class _Context:
    s3: object
    cloudwatch: object
    sfn: object
    token: str
    checks_bucket: str
    now: datetime


def _result(c: Condition, requirement: str, met: bool, detail: str) -> Clause:
    return Clause(c.render(), requirement, met, detail, source=c.kind)


def _unknown(c: Condition, requirement: str, detail: str) -> Clause:
    return unmeasurable(c.render(), requirement, detail, source=c.kind)


def _failed(c: Condition, requirement: str, exc: Exception) -> Clause:
    return _unknown(c, requirement, f"could not measure: {failure_location(exc)}")


def _measure_alarm(c: Condition, ctx: _Context) -> Clause:
    requirement = f"alarm {c.target} is in the OK state"
    try:
        response = cast(_CloudWatch, ctx.cloudwatch).describe_alarms(
            AlarmNames=[c.target], AlarmTypes=["MetricAlarm", "CompositeAlarm"]
        )
        alarms = _objects(response.get("MetricAlarms", [])) + _objects(response.get("CompositeAlarms", []))
        if not alarms:
            return _unknown(c, requirement, "no alarm was returned")
        state = alarms[0].get("StateValue")
        return _result(c, requirement, state == "OK", f"alarm state is {state}")
    except Exception as exc:
        return _failed(c, requirement, exc)


def _measure_s3(c: Condition, ctx: _Context) -> Clause:
    requirement = f"{c.target} was written within the last {c.param}"
    try:
        bucket, _, key = c.target.removeprefix("s3://").partition("/")
        head = cast(_S3, ctx.s3).head_object(Bucket=bucket, Key=key)
        modified = head["LastModified"]
        if not isinstance(modified, datetime) or modified.utcoffset() is None:
            raise ValueError("LastModified must be an aware datetime")
        age = ctx.now - modified
        return _result(
            c,
            requirement,
            age <= timedelta(hours=int(c.param[:-1])),
            f"written {age.total_seconds() / 3600:.1f}h ago",
        )
    except Exception as exc:
        if isinstance(exc, ClientError):
            response = _object(cast(object, exc.response))
            error = response.get("Error")
            if isinstance(error, dict) and cast("dict[str, object]", error).get("Code") in (
                "404",
                "NoSuchKey",
                "NotFound",
            ):
                return _result(c, requirement, False, "the object does not exist")
        return _failed(c, requirement, exc)


def _state_machine_arn(sfn: _Sfn, target: str) -> str | None:
    found: list[str] = []
    next_token = ""
    while True:
        page = sfn.list_state_machines(**({"nextToken": next_token} if next_token else {}))
        for machine in _objects(page.get("stateMachines", [])):
            if machine.get("name") == target:
                arn = machine["stateMachineArn"]
                if not isinstance(arn, str):
                    raise ValueError("invalid state machine ARN")
                found.append(arn)
        token = page.get("nextToken")
        if not token:
            break
        if not isinstance(token, str):
            raise ValueError("invalid pagination token")
        next_token = token
    return found[0] if len(found) == 1 else None


def _measure_sf(c: Condition, ctx: _Context) -> Clause:
    requirement = f"state machine {c.target} succeeded after {c.param}"
    try:
        sfn = cast(_Sfn, ctx.sfn)
        arn = c.target if c.target.startswith("arn:") else _state_machine_arn(sfn, c.target)
        if arn is None:
            return _unknown(c, requirement, "no single state machine has that name")
        response = sfn.list_executions(stateMachineArn=arn, statusFilter="SUCCEEDED", maxResults=20)
        since = _time(c.param)
        starts: list[datetime] = []
        for execution in _objects(response.get("executions", [])):
            start = execution["startDate"]
            if not isinstance(start, datetime) or start.utcoffset() is None:
                raise ValueError("startDate must be an aware datetime")
            starts.append(start)
        met = any(start > since for start in starts)
        return _result(c, requirement, met, f"{'a' if met else 'no'} run succeeded after {c.param}")
    except Exception as exc:
        return _failed(c, requirement, exc)


def _issue(target: str, token: str) -> dict[str, object]:
    repo, _, number = target.rpartition("#")
    return _object(github_http.api_json("GET", f"/repos/{repo}/issues/{number}", token)[0])


def _measure_issue(c: Condition, ctx: _Context) -> Clause:
    requirement = f"issue {c.target} is closed"
    try:
        state = _issue(c.target, ctx.token).get("state")
        if state not in ("open", "closed"):
            return _unknown(c, requirement, "the issue has no recognized state")
        return _result(c, requirement, state == "closed", f"issue is {state}")
    except Exception as exc:
        return _failed(c, requirement, exc)


def _measure_pr(c: Condition, ctx: _Context) -> Clause:
    requirement = f"pull request {c.target} has landed"
    try:
        payload = _issue(c.target, ctx.token)
        if "pull_request" not in payload:
            return _unknown(c, requirement, "not a pull request")
        pull = _object(payload["pull_request"])
        state = payload.get("state")
        if state not in ("open", "closed"):
            return _unknown(c, requirement, "the pull request has no recognized state")
        detail = "merged" if pull.get("merged_at") else "closed without merging"
        return _result(c, requirement, state == "closed", detail if state == "closed" else "pull request is open")
    except Exception as exc:
        return _failed(c, requirement, exc)


def _measure_check(c: Condition, ctx: _Context) -> Clause:
    requirement = f"check {c.target} ran ok and its record is current"
    try:
        record = read_latest(c.target, s3=ctx.s3, bucket=ctx.checks_bucket)
        ran_at_text = cast(str, record["ran_at"])
        ran_at = _time(ran_at_text)
        if ran_at > ctx.now:
            return replace(_unknown(c, requirement, "the record's ran_at is in the future"), as_of=ran_at_text)
        deadline: datetime | None = None
        valid_until = record.get("valid_until")
        if valid_until is not None:
            deadline = _time(valid_until)
        else:
            cadence = record.get("cadence_minutes")
            if cadence is not None:
                if isinstance(cadence, bool) or not isinstance(cadence, (int, float)):
                    raise ValueError("invalid cadence_minutes")
                deadline = ran_at + timedelta(minutes=2 * cadence)
        if deadline is not None and ctx.now > deadline:
            clause = _unknown(c, requirement, f"the record went stale at {deadline.isoformat()}")
        else:
            status = record["status"]
            clause = _result(c, requirement, status == "ok", f"the record says {status}")
        return replace(clause, as_of=ran_at_text)
    except Exception as exc:
        return _failed(c, requirement, exc)


# One home for the grammar, advertised kinds, and measurement dispatch.
_KINDS: dict[str, tuple[Callable[[str], Condition], Callable[[Condition, _Context], Clause]]] = {
    "alarm-ok": (_parse_alarm, _measure_alarm),
    "s3-fresh": (_parse_s3, _measure_s3),
    "sf-succeeded": (_parse_sf, _measure_sf),
    "issue-closed": (_parse_issue, _measure_issue),
    "pr-landed": (_parse_pr, _measure_pr),
    "check-ok": (_parse_check, _measure_check),
}
KINDS = tuple(_KINDS)


def measure(
    conditions: Sequence[Condition],
    *,
    s3: object,
    cloudwatch: object,
    sfn: object,
    token: str,
    checks_bucket: str,
    now: datetime,
) -> list[Clause]:
    """Return one reading per condition, in order; failed reads are UNMEASURABLE."""
    ctx = _Context(s3, cloudwatch, sfn, token, checks_bucket, now)
    return [
        _KINDS[c.kind][1](c, ctx)
        if c.kind in _KINDS
        else _unknown(c, "the condition kind is supported", f"unknown kind {c.kind}")
        for c in conditions
    ]
