"""Parse and read the six Closes-when conditions, without writes or subprocesses.

Read failures are separate from negative observations. Published failures use
failure_location rather than exception text, which may contain credentials.
Client protocols describe only the boto3 operations this reader needs.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, cast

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

LINE = re.compile(r"^Closes-when:[ \t]*(?P<expr>[^\r\n]*)", re.MULTILINE)


class _Body(Protocol):
    def read(self) -> bytes: ...


class _S3(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, _Body]: ...

    def head_object(self, *, Bucket: str, Key: str) -> Mapping[str, object]: ...


class _CloudWatch(Protocol):
    def describe_alarms(self, *, AlarmNames: list[str], AlarmTypes: list[str]) -> Mapping[str, object]: ...


class _SFN(Protocol):
    def list_state_machines(self, *, nextToken: str = "") -> Mapping[str, object]: ...

    def list_executions(self, *, stateMachineArn: str, statusFilter: str, maxResults: int) -> Mapping[str, object]: ...


@dataclass(frozen=True)
class Condition:
    """One parsed clause; render is also its measurement name."""

    kind: str
    target: str
    param: str = ""

    def render(self) -> str:
        return f"{self.kind}:{self.target}" + (f"@{self.param}" if self.param else "")


@dataclass(frozen=True)
class _Reads:
    s3: _S3
    cloudwatch: _CloudWatch
    sfn: _SFN
    token: str
    checks_bucket: str
    now: dt.datetime


@dataclass(frozen=True)
class _Outcome:
    met: bool | None
    detail: str
    as_of: str | None = None


def _instant(value: object) -> dt.datetime:
    if not isinstance(value, str):
        raise ValueError("timestamp is not a string")
    stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("timestamp has no offset")
    return stamp


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError("response is not an object")
    return cast("Mapping[str, object]", value)


def _items(value: object) -> list[Mapping[str, object]]:
    if not isinstance(value, list):
        raise ValueError("response is not a list")
    return [_mapping(item) for item in cast("list[object]", value)]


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
        _instant(param)
        if not target:
            raise ValueError("empty target")
    except ValueError:
        raise ClauseMisconfiguredError(f"sf-succeeded needs <name>@<ISO-8601 with offset>, got {rest!r}") from None
    return Condition("sf-succeeded", target, param)


def _parse_repo_item(kind: str, rest: str) -> Condition:
    if not re.fullmatch(r"[\w.-]+/[\w.-]+#[1-9]\d*", rest):
        raise ClauseMisconfiguredError(f"{kind} needs owner/repo#N, got {rest!r}")
    return Condition(kind, rest)


def _parse_issue(rest: str) -> Condition:
    return _parse_repo_item("issue-closed", rest)


def _parse_pr(rest: str) -> Condition:
    return _parse_repo_item("pr-landed", rest)


def _parse_check(rest: str) -> Condition:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", rest):
        raise ClauseMisconfiguredError(f"check-ok needs one check id, got {rest!r}")
    return Condition("check-ok", rest)


def parse(body: str) -> list[Condition] | None:
    """Read exactly one line, refusing the entire expression if any clause is invalid."""
    lines = list(LINE.finditer(body))
    if not lines:
        return None
    if len(lines) != 1:
        raise ClauseMisconfiguredError("an ask must carry exactly one Closes-when: line")
    conditions: list[Condition] = []
    for raw in lines[0].group("expr").split("&"):
        token = raw.strip().strip("`").strip()
        kind, colon, rest = token.partition(":")
        if not colon or not rest or kind not in _KINDS:
            raise ClauseMisconfiguredError(f"unparseable clause {token!r}; kinds are {', '.join(KINDS)}")
        conditions.append(_KINDS[kind][0](rest))
    return conditions


def read_latest(check_id: str, *, s3: object, bucket: str) -> dict[str, object]:
    """Read a trusted check envelope; S3 errors propagate and invalid envelopes raise ValueError."""
    body = cast(_S3, s3).get_object(Bucket=bucket, Key=key_for(check_id))["Body"].read()
    decoded: object = json.loads(body)
    if not isinstance(decoded, dict):
        raise ValueError("check record is not an object")
    record = cast("dict[str, object]", decoded)
    if record.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("unsupported check schema")
    if record.get("check_id") != check_id:
        raise ValueError("record names another check")
    if record.get("status") not in (STATUS_OK, STATUS_ATTENTION, STATUS_ERROR):
        raise ValueError("invalid check status")
    if not isinstance(record.get("ran_at"), str):
        raise ValueError("record has no ran_at string")
    return record


def _alarm(cond: Condition, reads: _Reads) -> _Outcome:
    result = reads.cloudwatch.describe_alarms(AlarmNames=[cond.target], AlarmTypes=["MetricAlarm", "CompositeAlarm"])
    alarms = _items(result.get("MetricAlarms", [])) + _items(result.get("CompositeAlarms", []))
    if not alarms:
        return _Outcome(None, "no such alarm")
    state = alarms[0].get("StateValue")
    return _Outcome(state == "OK", f"state {state}")


def _s3(cond: Condition, reads: _Reads) -> _Outcome:
    bucket, _, key = cond.target.removeprefix("s3://").partition("/")
    try:
        result = reads.s3.head_object(Bucket=bucket, Key=key)
    except Exception as exc:
        response: object = getattr(exc, "response", {})
        code = _mapping(_mapping(response).get("Error", {})).get("Code")
        if code in ("404", "NoSuchKey", "NotFound"):
            return _Outcome(False, "the object does not exist")
        raise
    modified = result.get("LastModified")
    if not isinstance(modified, dt.datetime):
        return _Outcome(None, "the object carries no LastModified")
    age = reads.now - modified
    return _Outcome(age <= dt.timedelta(hours=int(cond.param[:-1])), f"last modified {age.total_seconds()} seconds ago")


def _sf(cond: Condition, reads: _Reads) -> _Outcome:
    arn = cond.target
    if not arn.startswith("arn:"):
        matches: list[object] = []
        next_token = ""
        while True:
            page = reads.sfn.list_state_machines(**({"nextToken": next_token} if next_token else {}))
            matches.extend(
                item.get("stateMachineArn")
                for item in _items(page.get("stateMachines", []))
                if item.get("name") == cond.target
            )
            token = page.get("nextToken")
            if not token:
                break
            if not isinstance(token, str):
                raise ValueError("invalid page token")
            next_token = token
        if len(matches) != 1 or not isinstance(matches[0], str) or not matches[0]:
            return _Outcome(None, "state machine names no single ARN")
        arn = matches[0]
    result = reads.sfn.list_executions(stateMachineArn=arn, statusFilter="SUCCEEDED", maxResults=20)
    wanted = _instant(cond.param)
    starts = [item.get("startDate") for item in _items(result.get("executions", []))]
    if any(not isinstance(start, dt.datetime) for start in starts):
        return _Outcome(None, "execution carries no startDate")
    later = sum(isinstance(start, dt.datetime) and start > wanted for start in starts)
    return _Outcome(later > 0, f"{later} succeeded run(s) started after {cond.param}")


def _github_item(cond: Condition, reads: _Reads) -> Mapping[str, object]:
    owner_repo, _, number = cond.target.partition("#")
    # api_json's first tuple element is the decoded OBJECT, not a list of issues.
    data, _link = github_http.api_json("GET", f"/repos/{owner_repo}/issues/{number}", reads.token)
    return _mapping(data)


def _issue(cond: Condition, reads: _Reads) -> _Outcome:
    state = _github_item(cond, reads).get("state")
    return _Outcome(True if state == "closed" else False if state == "open" else None, f"issue state {state}")


def _pr(cond: Condition, reads: _Reads) -> _Outcome:
    item = _github_item(cond, reads)
    if "pull_request" not in item:
        return _Outcome(None, "not a pull request")
    pull = _mapping(item["pull_request"])
    how = "merged" if pull.get("merged_at") else "closed without merging"
    state = item.get("state")
    met = True if state == "closed" else False if state == "open" else None
    return _Outcome(met, how if met else f"state {state}; not {how}")


def _check(cond: Condition, reads: _Reads) -> _Outcome:
    record = read_latest(cond.target, s3=reads.s3, bucket=reads.checks_bucket)
    ran_at = _instant(record["ran_at"])
    as_of = str(record["ran_at"])
    if ran_at > reads.now:
        return _Outcome(None, "ran_at is in the future", as_of)
    valid_until = record.get("valid_until")
    cadence = record.get("cadence_minutes")
    deadline: dt.datetime | None = None
    if valid_until is not None:
        deadline = _instant(valid_until)
    elif isinstance(cadence, (int, float)) and not isinstance(cadence, bool):
        deadline = ran_at + dt.timedelta(minutes=2 * cadence)
    if deadline is not None and reads.now > deadline:
        return _Outcome(None, "record is overdue, whatever its status", as_of)
    status = record["status"]
    return _Outcome(status == STATUS_OK, f"status {status}, ran at {as_of}", as_of)


_KINDS: dict[str, tuple[Callable[[str], Condition], Callable[[Condition, _Reads], _Outcome]]] = {
    "alarm-ok": (_parse_alarm, _alarm),
    "s3-fresh": (_parse_s3, _s3),
    "sf-succeeded": (_parse_sf, _sf),
    "issue-closed": (_parse_issue, _issue),
    "pr-landed": (_parse_pr, _pr),
    "check-ok": (_parse_check, _check),
}
KINDS = tuple(_KINDS)

_REQUIREMENTS = {
    "alarm-ok": "{target} must be OK now.",
    "s3-fresh": "{target} must have been modified within {param}.",
    "sf-succeeded": "A SUCCEEDED execution of {target} must have started after {param}.",
    "issue-closed": "{target} must be closed.",
    "pr-landed": "{target} must be merged or closed without merging.",
    "check-ok": "{target} must have a current ok result.",
}


def _one(cond: Condition, reads: _Reads) -> Clause:
    name = cond.render()
    requirement = _REQUIREMENTS.get(cond.kind, "{target} must hold.").format(target=cond.target, param=cond.param)
    try:
        outcome = _KINDS[cond.kind][1](cond, reads)
    except Exception as exc:
        return unmeasurable(name, requirement, f"could not measure: {failure_location(exc)}", source=cond.kind)
    return Clause(
        name,
        requirement,
        outcome.met is True,
        outcome.detail,
        unmeasurable=outcome.met is None,
        source=cond.kind,
        as_of=outcome.as_of,
    )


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
    """Return one observation per condition, containing each read failure independently."""
    reads = _Reads(cast(_S3, s3), cast(_CloudWatch, cloudwatch), cast(_SFN, sfn), token, checks_bucket, now)
    return [_one(cond, reads) for cond in conditions]
