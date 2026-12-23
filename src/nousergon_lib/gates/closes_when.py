"""The ``Closes-when:`` line: its clause grammar and how each clause is measured.

An operator "ask" issue carries one machine-checkable line, ``Closes-when:``, whose
clauses say when the ask is done.  This module parses that line into
:class:`Condition` values and measures each of them into one
:class:`nousergon_lib.gates.clause.Clause`, so a console can show a last-checked
result for every condition.

Two rules carry the design:

* **A clause that does not parse is a refusal, never a default.**  A dropped clause
  would read as held, so :func:`parse` raises :class:`ClauseMisconfiguredError` and
  never returns a partial list.
* **A failed measurement is UNMEASURABLE, and its detail never carries the
  exception's text.**  A boto3 or urllib exception quotes the ARN, bucket name or
  token that failed, and these clauses are published.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from nousergon_lib import github_http
from nousergon_lib.fleet_check_result import (
    SCHEMA_VERSION,
    STATUS_ATTENTION,
    STATUS_ERROR,
    STATUS_OK,
    failure_location,
    key_for,
)
from nousergon_lib.gates.clause import (
    Clause,
    ClauseMisconfiguredError,
    unmeasurable,
)

__all__ = [
    "KINDS",
    "Condition",
    "LINE",
    "parse",
    "read_latest",
    "measure",
]

#: The one line, at the start of a line, of the form ``Closes-when: <clause> & ...``.
LINE = re.compile(r"^Closes-when:[ \t]*(?P<expr>[^\r\n]*)", re.MULTILINE)

_ISSUE_REF = re.compile(r"[\w.-]+/[\w.-]+#[1-9]\d*")
_CHECK_ID = re.compile(r"[A-Za-z0-9._-]+")

#: An s3-fresh freshness bound: ``<N>h``.
_HOURS = re.compile(r"(\d+)h")

_PULL_REQUEST = "pull_request"
_STATE_CLOSED = "closed"
_STATE_OPEN = "open"
_STATE_OK = "OK"
_NOT_FOUND_CODES = ("404", "NoSuchKey", "NotFound")


@dataclass(frozen=True)
class Condition:
    """One clause of a ``Closes-when:`` line, as it reads."""

    kind: str
    target: str
    param: str = ""

    def render(self) -> str:
        """The clause as written: ``kind:target``, plus ``@param`` when it has one."""
        rendered = f"{self.kind}:{self.target}"
        if self.param:
            rendered += f"@{self.param}"
        return rendered


# --- parsing -----------------------------------------------------------------


def _bad(token: str) -> ClauseMisconfiguredError:
    return ClauseMisconfiguredError(f"unparseable clause {token!r}; kinds are {', '.join(KINDS)}")


def _split(rest: str) -> tuple[str, str]:
    """``target`` and ``@param``, split once from the right; ``("", "")`` when empty."""
    if not rest:
        return "", ""
    target, sep, param = rest.rpartition("@")
    if not sep:
        return rest, ""
    return target, param


def _parse_alarm_ok(rest: str) -> Condition:
    if "@" in rest or " " in rest or not rest:
        raise ClauseMisconfiguredError(f"alarm-ok takes one alarm name, got {rest!r}")
    return Condition("alarm-ok", rest)


def _parse_s3_fresh(rest: str) -> Condition:
    target, param = _split(rest)
    message = f"s3-fresh needs s3://bucket/key@<N>h, got {rest!r}"
    if not target.startswith("s3://") or not param:
        raise ClauseMisconfiguredError(message)
    bucket, sep, key = target[len("s3://") :].partition("/")
    if not sep or not bucket or not key or not _HOURS.fullmatch(param):
        raise ClauseMisconfiguredError(message)
    return Condition("s3-fresh", target, param)


def _parse_sf_succeeded(rest: str) -> Condition:
    target, param = _split(rest)
    message = f"sf-succeeded needs <name>@<ISO-8601 with offset>, got {rest!r}"
    if not target or not param:
        raise ClauseMisconfiguredError(message)
    try:
        when = datetime.fromisoformat(param.replace("Z", "+00:00"))
    except ValueError:
        raise ClauseMisconfiguredError(message) from None
    if when.tzinfo is None:
        raise ClauseMisconfiguredError(message)
    return Condition("sf-succeeded", target, param)


def _parse_issue_closed(rest: str) -> Condition:
    if not _ISSUE_REF.fullmatch(rest):
        raise ClauseMisconfiguredError(f"issue-closed needs owner/repo#N, got {rest!r}")
    return Condition("issue-closed", rest)


def _parse_pr_landed(rest: str) -> Condition:
    if not _ISSUE_REF.fullmatch(rest):
        raise ClauseMisconfiguredError(f"pr-landed needs owner/repo#N, got {rest!r}")
    return Condition("pr-landed", rest)


def _parse_check_ok(rest: str) -> Condition:
    if not _CHECK_ID.fullmatch(rest):
        raise ClauseMisconfiguredError(f"check-ok needs one check id, got {rest!r}")
    return Condition("check-ok", rest)


def parse(body: str) -> list[Condition] | None:
    """The clauses of the body's ``Closes-when:`` line, or ``None`` when it has none.

    Raises :class:`ClauseMisconfiguredError` for two or more lines and for any
    clause that does not parse: a dropped clause must not read as held.
    """
    matches = list(LINE.finditer(body))
    if not matches:
        return None
    if len(matches) > 1:
        raise ClauseMisconfiguredError(f"{len(matches)} Closes-when: lines; exactly one is allowed")
    conditions: list[Condition] = []
    for raw in matches[0].group("expr").split("&"):
        token = raw.strip().strip("`").strip()
        kind, sep, rest = token.partition(":")
        kind = kind.strip()
        rest = rest.strip()
        if not sep or not rest or kind not in _CLAUSES:
            raise _bad(token)
        conditions.append(_CLAUSES[kind][0](rest))
    return conditions


# --- reading the check record ------------------------------------------------


def read_latest(check_id: str, *, s3: object, bucket: str) -> dict[str, Any]:
    """The newest published record for ``check_id``, refused unless it is one.

    Errors from ``s3`` propagate: a failed read is a fact about our reading, not
    about the record.
    """
    raw = s3.get_object(Bucket=bucket, Key=key_for(check_id))["Body"].read()  # type: ignore[attr-defined]
    record = json.loads(raw)
    if not isinstance(record, dict):
        raise ValueError(f"record for {check_id!r} is not an object")
    if record.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"record for {check_id!r} has schema_version {record.get('schema_version')!r}")
    if record.get("check_id") != check_id:
        raise ValueError(f"record for {check_id!r} names check {record.get('check_id')!r}")
    if record.get("status") not in (STATUS_OK, STATUS_ATTENTION, STATUS_ERROR):
        raise ValueError(f"record for {check_id!r} has status {record.get('status')!r}")
    if not isinstance(record.get("ran_at"), str):
        raise ValueError(f"record for {check_id!r} has no ran_at")
    return record


# --- measuring ---------------------------------------------------------------


def _met(condition: Condition, requirement: str, detail: str, *, as_of: str | None = None) -> Clause:
    return Clause(condition.render(), requirement, True, detail, source=condition.kind, as_of=as_of)


def _unmet(condition: Condition, requirement: str, detail: str, *, as_of: str | None = None) -> Clause:
    return Clause(condition.render(), requirement, False, detail, source=condition.kind, as_of=as_of)


def _unmeasurable(condition: Condition, requirement: str, detail: str) -> Clause:
    return unmeasurable(condition.render(), requirement, detail, source=condition.kind)


def _hours(param: str | None) -> int:
    """The hour count of an s3-fresh bound, or 0 when it does not read as one."""
    match = _HOURS.fullmatch(param or "")
    return int(match.group(1)) if match else 0


def _s3_error_code(exc: BaseException) -> str:
    """The ``Error.Code`` of a boto3-shaped error, or ``""`` when it has none."""
    response: Any = getattr(exc, "response", None)
    if isinstance(response, dict):
        error = response.get("Error")
        if isinstance(error, dict):
            code = error.get("Code")
            if isinstance(code, str):
                return code
    return ""


def _hours_text(delta: timedelta) -> str:
    return f"{delta.total_seconds() / 3600:.1f}h"


def _measure_alarm_ok(condition: Condition, *, cloudwatch: object) -> Clause:
    name = condition.target
    requirement = f"alarm {name} is in the OK state"
    response = cloudwatch.describe_alarms(  # type: ignore[attr-defined]
        AlarmNames=[name], AlarmTypes=["MetricAlarm", "CompositeAlarm"]
    )
    alarms = list(response.get("MetricAlarms") or []) + list(response.get("CompositeAlarms") or [])
    if not alarms:
        return _unmeasurable(condition, requirement, f"no alarm named {name} was returned")
    state = alarms[0].get("StateValue")
    if state == _STATE_OK:
        return _met(condition, requirement, f"alarm {name} is OK")
    return _unmet(condition, requirement, f"alarm {name} is in state {state}")


def _measure_s3_fresh(condition: Condition, *, s3: object, now: datetime) -> Clause:
    target = condition.target
    bound = _hours(condition.param)
    requirement = f"{target} was written within the last {bound}h"
    path = target[len("s3://") :]
    bucket, _, key = path.partition("/")
    # The whole body runs inside its own handler: a non-404 error (403/AccessDenied
    # included) is a fact about our reading, so it is UNMEASURABLE here rather than
    # relying on the outer catch-all.
    try:
        head = s3.head_object(Bucket=bucket, Key=key)  # type: ignore[attr-defined]
        last_modified = head["LastModified"]
        age = now - last_modified
        if age <= timedelta(hours=bound):
            return _met(condition, requirement, f"written {_hours_text(age)} ago")
        return _unmet(condition, requirement, f"written {_hours_text(age)} ago, older than {bound}h")
    except Exception as exc:  # noqa: BLE001 - the handler is the point: no exception escapes
        if _s3_error_code(exc) in _NOT_FOUND_CODES:
            return _unmet(condition, requirement, "the object does not exist")
        return _unmeasurable(condition, requirement, f"could not measure: {failure_location(exc)}")


def _state_machine_arn(sfn: object, name: str) -> str | None:
    found: list[str] = []
    next_token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"nextToken": next_token} if next_token else {}
        page = sfn.list_state_machines(**kwargs)  # type: ignore[attr-defined]
        for machine in page.get("stateMachines") or []:
            if machine.get("name") == name:
                arn = machine.get("stateMachineArn")
                if isinstance(arn, str):
                    found.append(arn)
        next_token = page.get("nextToken")
        if not next_token:
            break
    if len(found) != 1:
        return None
    return found[0]


def _measure_sf_succeeded(condition: Condition, *, sfn: object) -> Clause:
    target = condition.target
    requirement = f"the state machine {target} ran successfully after {condition.param}"
    try:
        since = datetime.fromisoformat(condition.param.replace("Z", "+00:00"))
        arn = target if target.startswith("arn:") else _state_machine_arn(sfn, target)
        if not arn:
            return _unmeasurable(condition, requirement, f"no single state machine is named {target}")
        executions = sfn.list_executions(  # type: ignore[attr-defined]
            stateMachineArn=arn, statusFilter="SUCCEEDED", maxResults=20
        ).get("executions") or []
        started = [e["startDate"] for e in executions if isinstance(e.get("startDate"), datetime)]
        if any(start > since for start in started):
            return _met(condition, requirement, f"a run succeeded after {condition.param}")
        return _unmet(condition, requirement, f"no run succeeded after {condition.param}")
    except Exception as exc:  # noqa: BLE001 - the handler is the point: no exception escapes
        return _unmeasurable(condition, requirement, f"could not measure: {failure_location(exc)}")


def _issue_json(target: str, token: str) -> dict[str, Any]:
    owner_repo, _, number = target.rpartition("#")
    payload, _link = github_http.api_json("GET", f"/repos/{owner_repo}/issues/{number}", token)
    if isinstance(payload, list):
        if not payload:
            raise ValueError("the issue call returned no element")
        payload = payload[0]
    if not isinstance(payload, dict):
        raise ValueError("the issue call returned no object")
    return payload


def _measure_issue_closed(condition: Condition, *, token: str) -> Clause:
    target = condition.target
    requirement = f"issue {target} is closed"
    try:
        payload = _issue_json(target, token)
        state = payload.get("state")
        if state == _STATE_CLOSED:
            return _met(condition, requirement, f"{target} is closed")
        if state == _STATE_OPEN:
            return _unmet(condition, requirement, f"{target} is open")
        return _unmeasurable(condition, requirement, f"{target} has state {state}")
    except Exception as exc:  # noqa: BLE001 - the handler is the point: no exception escapes
        return _unmeasurable(condition, requirement, f"could not measure: {failure_location(exc)}")


def _measure_pr_landed(condition: Condition, *, token: str) -> Clause:
    target = condition.target
    requirement = f"pull request {target} has landed"
    try:
        payload = _issue_json(target, token)
        pull_request = payload.get(_PULL_REQUEST)
        if not isinstance(pull_request, dict):
            return _unmeasurable(condition, requirement, f"{target} is not a pull request")
        how = "merged" if pull_request.get("merged_at") else "closed without merging"
        state = payload.get("state")
        if state == _STATE_CLOSED:
            return _met(condition, requirement, f"{target} landed: {how}")
        if state == _STATE_OPEN:
            return _unmet(condition, requirement, f"{target} is open")
        return _unmeasurable(condition, requirement, f"{target} has state {state}")
    except Exception as exc:  # noqa: BLE001 - the handler is the point: no exception escapes
        return _unmeasurable(condition, requirement, f"could not measure: {failure_location(exc)}")


def _overdue(record: dict[str, Any], ran_at: datetime, now: datetime) -> str | None:
    """When the record went stale, or ``None`` while it is current."""
    valid_until = record.get("valid_until")
    if isinstance(valid_until, str) and valid_until:
        try:
            deadline = datetime.fromisoformat(valid_until.replace("Z", "+00:00"))
        except ValueError:
            return valid_until
        if deadline.tzinfo is None:
            return valid_until
        return valid_until if now > deadline else None
    cadence = record.get("cadence_minutes")
    if isinstance(cadence, (int, float)) and not isinstance(cadence, bool):
        deadline_dt = ran_at + timedelta(minutes=2 * cadence)
        if now > deadline_dt:
            return deadline_dt.isoformat()
    return None


def _measure_check_ok(condition: Condition, *, s3: object, checks_bucket: str, now: datetime) -> Clause:
    check_id = condition.target
    requirement = f"check {check_id} ran ok and its record is current"
    try:
        record = read_latest(check_id, s3=s3, bucket=checks_bucket)
        ran_at_text = record["ran_at"]
        ran_at = datetime.fromisoformat(ran_at_text)
        if ran_at.tzinfo is None:
            return _unmeasurable(condition, requirement, "the record's ran_at has no zone")
        if ran_at > now:
            return _unmeasurable(condition, requirement, "the record's ran_at is in the future")
        overdue = _overdue(record, ran_at, now)
        if overdue:
            return _unmeasurable(condition, requirement, f"the record went stale at {overdue}")
        status = record["status"]
        if status == STATUS_OK:
            return _met(condition, requirement, f"the record says ok as of {ran_at_text}", as_of=ran_at_text)
        return _unmet(condition, requirement, f"the record says {status} as of {ran_at_text}", as_of=ran_at_text)
    except Exception as exc:  # noqa: BLE001 - the handler is the point: no exception escapes
        return _unmeasurable(condition, requirement, f"could not measure: {failure_location(exc)}")


#: One table from kind to ``(parse function, measure function)``: ``KINDS`` and the
#: dispatch both read it, so the grammar and the measurements cannot disagree.
_CLAUSES: dict[str, tuple[Callable[[str], Condition], Callable[..., Clause]]] = {
    "alarm-ok": (_parse_alarm_ok, _measure_alarm_ok),
    "s3-fresh": (_parse_s3_fresh, _measure_s3_fresh),
    "sf-succeeded": (_parse_sf_succeeded, _measure_sf_succeeded),
    "issue-closed": (_parse_issue_closed, _measure_issue_closed),
    "pr-landed": (_parse_pr_landed, _measure_pr_landed),
    "check-ok": (_parse_check_ok, _measure_check_ok),
}

#: The clause kinds, in the order the grammar and the dispatch table name them.
KINDS: tuple[str, ...] = tuple(_CLAUSES)


def _requirements(kind: str) -> str:
    return {
        "alarm-ok": "the alarm is in the OK state",
        "s3-fresh": "the object was written within its bound",
        "sf-succeeded": "the state machine ran successfully after the given instant",
        "issue-closed": "the issue is closed",
        "pr-landed": "the pull request has landed",
        "check-ok": "the check's newest record is ok and current",
    }[kind]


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
    """One clause per condition, in order, and never a raised exception.

    Each kind's measure function runs inside its own ``try``/``except Exception``, which
    returns UNMEASURABLE with the exception's type and code location — never its text,
    which can quote an ARN, a bucket name or a token.
    """
    clauses: list[Clause] = []
    for condition in conditions:
        entry = _CLAUSES.get(condition.kind)
        requirement = _requirements(condition.kind) if entry else condition.kind
        if entry is None:
            clauses.append(
                unmeasurable(condition.render(), requirement, f"unknown kind {condition.kind}", source=condition.kind)
            )
            continue
        try:
            clauses.append(
                entry[1](
                    condition,
                    s3=s3,
                    cloudwatch=cloudwatch,
                    sfn=sfn,
                    token=token,
                    checks_bucket=checks_bucket,
                    now=now,
                )
            )
        except Exception as exc:  # noqa: BLE001 - the handler is the point: no exception escapes
            clauses.append(
                unmeasurable(
                    condition.render(),
                    requirement,
                    f"could not measure: {failure_location(exc)}",
                    source=condition.kind,
                )
            )
    return clauses
