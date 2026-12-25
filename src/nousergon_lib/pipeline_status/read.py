"""Read one Step Functions execution: its client, its history, its role and the run date that names its cycle.

Every error path raises a subclass of :class:`PipelineStatusError` (access denied, throttled, no executions), so a
failure always names a cause. The projections of a run are in ``cycle_shape`` and ``work``.
"""

from __future__ import annotations

import importlib
import json
import logging
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, NoReturn, Protocol, cast

if TYPE_CHECKING:  # pragma: no cover — type-only import
    from mypy_boto3_stepfunctions.client import SFNClient


logger = logging.getLogger(__name__)


class _Boto3Module(Protocol):
    def client(self, service_name: str, *, region_name: str | None) -> object: ...


# ``getExecutionHistory`` page size; 1000 is the API's MaxResults cap. A clean
# run emits a few hundred events, so one page normally covers it.
_HISTORY_PAGE_SIZE = 1000


# ── Status enums ──────────────────────────────────────────────────────────


class RunStatus(str, Enum):
    """Terminal status of a Step Functions execution.

    Mirrors the API ``status`` field verbatim. ``NOT_RUN`` is lib-internal: it
    means the state machine has no executions at all.

    The ``str`` mixin makes ``RunStatus.SUCCEEDED == "SUCCEEDED"`` true, which
    callers rely on.
    """

    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    TIMED_OUT = "TIMED_OUT"
    ABORTED = "ABORTED"
    NOT_RUN = "NOT-RUN"


# ── Exception types ───────────────────────────────────────────────────────


class PipelineStatusError(Exception):
    """Base class for all read-side errors."""


class SFNAccessDenied(PipelineStatusError):
    """IAM is missing one of states:DescribeExecution / GetExecutionHistory /
    ListExecutions; the message names the action.
    """


class SFNThrottled(PipelineStatusError):
    """SF API rate-limited. Caller falls back to the last-good cache."""


class SFNNoExecutions(PipelineStatusError):
    """The state machine has no executions at all, so there is nothing to show."""



# ── Helpers ───────────────────────────────────────────────────────────────


def _region_from_arn(state_machine_arn: str) -> str | None:
    """Extract the AWS region from a Step Functions ARN.

    ARN shape: ``arn:aws:states:<region>:<account>:stateMachine:<name>``.
    Returns None when the ARN does not parse, and boto3 then resolves the
    region the usual way and fails loud if it cannot.

    The ARN always carries the region, while a host may declare none and boto3
    raises ``NoRegionError`` for a regional service without one.
    """
    if not state_machine_arn or not state_machine_arn.startswith("arn:"):
        return None
    parts = state_machine_arn.split(":")
    if len(parts) < 4 or not parts[3]:
        return None
    return parts[3]


def sfn_client(any_sfn_arn: str) -> SFNClient:
    """The one place the boto3 Step Functions client is built.

    The region comes from the ARN rather than the environment: every ARN
    carries one, and boto3 raises ``NoRegionError`` when it finds none.
    """
    # mypy-boto3-stepfunctions is a stub-only package (no runtime overloads
    # for boto3.client's service-name dispatch), so the cast tells the type
    # checker what boto3 actually hands back at runtime.
    boto3 = cast(_Boto3Module, importlib.import_module("boto3"))
    return cast(
        "SFNClient",
        boto3.client("stepfunctions", region_name=_region_from_arn(any_sfn_arn)),
    )


def paged_execution_history(client: SFNClient, execution_arn: str) -> list[Mapping[str, object]]:
    """Every history event for one execution, following ``nextToken`` to the end.

    One page is not the history: a long run carries thousands of events, so a
    single page can stop mid-state and makes the execution look like it did
    nothing. There is no partial-read mode — a caller that cannot afford the
    pages must not claim what the execution did.
    """
    events: list[Mapping[str, object]] = []
    token: str | None = None
    while True:
        try:
            if token:
                resp = client.get_execution_history(
                    executionArn=execution_arn,
                    maxResults=_HISTORY_PAGE_SIZE,
                    reverseOrder=False,
                    nextToken=token,
                )
            else:
                resp = client.get_execution_history(
                    executionArn=execution_arn,
                    maxResults=_HISTORY_PAGE_SIZE,
                    reverseOrder=False,
                )
        except Exception as exc:  # noqa: BLE001 — narrow + re-raise typed
            raise_for_boto_error(exc, "GetExecutionHistory")
        events.extend(resp.get("events") or [])
        token = resp.get("nextToken")
        if not token:
            return events


def parse_ts(value: object) -> datetime | None:
    """Normalize boto3's datetimes to UTC.

    A naive value is taken as UTC; None passes through.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return None


def _mapping(value: object) -> Mapping[str, object]:
    """Narrow an untrusted JSON value to a string-keyed mapping."""
    return cast(Mapping[str, object], value) if isinstance(value, Mapping) else {}


def _text(value: object) -> str:
    """Return a string JSON value, or the empty string for another shape."""
    return value if isinstance(value, str) else ""


# ── Role-filter helpers (Option-D execution-picker substrate) ─────────────


def extract_pipeline_role(describe_resp: Mapping[str, object]) -> str | None:
    """Parse ``input.pipeline_role`` from a DescribeExecution response.

    ``input`` is a JSON-encoded string. Cron-triggered and ad-hoc executions
    alike carry ``pipeline_role`` at the top level of it.

    Returns None when ``input`` is missing, is not JSON, or carries no
    ``pipeline_role``. A parse failure is logged and returns None rather than
    raising: the input is operator-controlled and a role is not worth losing
    the whole page over.
    """
    raw_input = describe_resp.get("input")
    if not raw_input or not isinstance(raw_input, str):
        return None
    try:
        parsed: object = json.loads(raw_input)
    except (ValueError, TypeError) as exc:
        logger.warning("Could not parse SF execution input JSON; pipeline_role=None: %s", exc)
        return None
    if not isinstance(parsed, Mapping):
        return None
    role = cast(Mapping[str, object], parsed).get("pipeline_role")
    return role if isinstance(role, str) and role else None


# ── Public entry point ────────────────────────────────────────────────────


_ASSUMED_ROLE_RE = re.compile(r"assumed-role/([^/\s]+)/")
_IAM_ROLE_RE = re.compile(r":role/([^/\s]+)")


def _denied_role_hint(exc: Exception) -> str:
    """Name the denied principal's role, read from a boto3 ``AccessDenied``
    message, e.g.::

        User: arn:aws:sts::123456789012:assumed-role/example-evaluator-role/example-evaluator
        is not authorized to perform: states:GetExecutionHistory ...

    The role is taken from the message rather than hardcoded, because IAM names
    the actual principal and the caller is not always the same role. Falls back
    to a role-agnostic phrase when the message does not match.
    """
    text = str(exc)
    m = _ASSUMED_ROLE_RE.search(text) or _IAM_ROLE_RE.search(text)
    if m:
        return f"the calling role ({m.group(1)})"
    return "the calling role (see the boto3 detail below for which one)"


def raise_for_boto_error(exc: Exception, action: str) -> NoReturn:
    """Translate a boto3 exception into a typed PipelineStatusError.

    Switches on ``ClientError.response["Error"]["Code"]``; any other code
    becomes :class:`PipelineStatusError` with the boto3 cause attached.
    """
    code = ""
    response = _mapping(getattr(exc, "response", None))
    error_dict = _mapping(response.get("Error"))
    code = _text(error_dict.get("Code"))

    if code in ("AccessDeniedException", "AccessDenied"):
        role_hint = _denied_role_hint(exc)
        raise SFNAccessDenied(
            f"states:{action} denied — add the action to {role_hint}'s inline policy. Boto3 detail: {exc}"
        ) from exc
    if code in ("ThrottlingException", "Throttling", "TooManyRequestsException"):
        raise SFNThrottled(f"states:{action} rate-limited; page falls back to last-good cache.") from exc
    if code in ("StateMachineDoesNotExist", "ExecutionDoesNotExist"):
        raise SFNNoExecutions(f"states:{action} returned {code}: {exc}") from exc
    raise PipelineStatusError(
        f"Unexpected boto3 error on states:{action}: {code or type(exc).__name__}: {exc}"
    ) from exc


# ── Cycle-level reliability ───────────────────────────────────────────────


_RUN_DATE_IN_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})")


def extract_run_date(describe_resp: Mapping[str, object]) -> str | None:
    """The cycle key: ``input.run_date``, else the execution name, else
    ``startDate`` in UTC.

    All three sources are needed. A trigger passes ``run_date`` in the input
    only sometimes, and an operator rerun is named ``watch-rerun-2026-08-10-5``
    without necessarily threading the field, so the input alone drops every
    rerun out of its cycle and wrecks the attempts-per-cycle count.

    The third source is not a guess. A weekly execution carries no
    ``run_date`` in its input (EventBridge passes none) and its name is an
    opaque UUID; the state machine's own ``InitializeInput`` state stamps it
    from ``$$.Execution.StartTime``, i.e. ``date($$.Execution.StartTime)``. The
    value lives in the execution's state, so deriving it from ``startDate``
    reproduces the same derivation over the same field. It must be normalised
    to UTC first, because that expression splits a UTC ISO string and a
    local-time conversion shifts runs that start near midnight UTC onto the
    previous day.

    Returns None only when the response carries no ``startDate``; a real
    DescribeExecution response always does.
    """
    explicit = _explicit_run_date(describe_resp)
    if explicit:
        return explicit
    start = parse_ts(describe_resp.get("startDate"))
    if start is not None:
        return start.astimezone(timezone.utc).date().isoformat()
    return None


def _explicit_run_date(describe_resp: Mapping[str, object]) -> str | None:
    """The run date the execution declares: the input field, else its name.

    Separate from :func:`extract_run_date` so a caller can ask for the declared
    date without the ``startDate`` fallback. The reliability window needs that
    distinction: an untagged execution that names its cycle belongs to the
    window, one identifiable only by when it started does not.
    """
    raw_input = describe_resp.get("input")
    if isinstance(raw_input, str) and raw_input:
        try:
            parsed: object = json.loads(raw_input)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, Mapping):
            value = cast(Mapping[str, object], parsed).get("run_date")
            if isinstance(value, str) and _RUN_DATE_IN_NAME.fullmatch(value):
                return value
    name = describe_resp.get("name")
    if isinstance(name, str):
        match = _RUN_DATE_IN_NAME.search(name)
        if match:
            return match.group(1)
    return None


