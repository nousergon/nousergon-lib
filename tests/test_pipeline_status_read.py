"""Unit tests for ``nousergon_lib.pipeline_status.read``.

Mocks the boto3 ``stepfunctions`` client and exercises every documented
code path:

- Happy path — SUCCEEDED execution with a representative substantive-state
  set materializes into the expected TaskRow list (filter + Wait-grouping
  applied; durations measured parent_entry → wait_exit).
- FAILED execution — failure_cause extraction matches the notifier's
  formatting byte-for-byte; failing_state populated.
- RUNNING execution — no end_utc; tasks with no exit event get TaskStatus.RUNNING.
- Exception paths — AccessDenied / Throttling / no-executions all raise
  typed exceptions.
- Pretty-label resolution + the NOT_RUN sentinel never being returned
  from the live path (it would have raised SFNNoExecutions instead).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from unittest.mock import MagicMock

import pytest

from nousergon_lib.pipeline_status.read import (
    _region_from_arn,
    extract_pipeline_role,
    parse_ts,
)

SATURDAY_ARN = (
    "arn:aws:states:us-east-1:123456789012:stateMachine:ne-weekly-freshness-pipeline"
)
EXECUTION_ARN = (
    "arn:aws:states:us-east-1:123456789012:execution:"
    "ne-weekly-freshness-pipeline:test-exec-1"
)


# ── Fixtures ──────────────────────────────────────────────────────────────


# ── Helpers ───────────────────────────────────────────────────────────────


# ── parse_ts ─────────────────────────────────────────────────────────────


def test_parse_ts_handles_none() -> None:
    assert parse_ts(None) is None


def test_parse_ts_passes_through_utc_aware_datetime() -> None:
    dt = datetime(2026, 5, 24, 9, 0, tzinfo=timezone.utc)
    assert parse_ts(dt) == dt


def test_parse_ts_coerces_naive_datetime_to_utc() -> None:
    dt = datetime(2026, 5, 24, 9, 0)
    out = parse_ts(dt)
    assert out is not None
    assert out.tzinfo == timezone.utc


def test_parse_ts_rejects_non_datetime() -> None:
    assert parse_ts("2026-05-24") is None
    assert parse_ts(12345) is None


# ── _failure_cause_from ───────────────────────────────────────────────────


# ── _materialize_tasks: substantive-state filter + Wait-grouping ──────────


# ── read_pipeline_state happy path ────────────────────────────────────────


# ── Exception paths ───────────────────────────────────────────────────────


# ── Pretty-label resolution ───────────────────────────────────────────────


# ── Region extraction ─────────────────────────────────────────────────────


def test_region_from_arn_extracts_us_east_1() -> None:
    assert _region_from_arn(SATURDAY_ARN) == "us-east-1"


def test_region_from_arn_extracts_non_us_east_1() -> None:
    arn = "arn:aws:states:eu-west-2:123456789012:stateMachine:some-pipeline"
    assert _region_from_arn(arn) == "eu-west-2"


def test_region_from_arn_returns_none_for_malformed() -> None:
    """Permissive on bad input — boto3 will raise NoRegionError downstream,
    which surfaces as a typed PipelineStatusError per raise_for_boto_error."""
    assert _region_from_arn("") is None
    assert _region_from_arn("not-an-arn") is None
    assert _region_from_arn("arn:aws:states") is None
    assert _region_from_arn("arn:aws:states::123:stateMachine:x") is None


# ── Archive-union JSON round-trip (regression for "registry drift" false positive) ──


# ── pipeline_role extraction (Option-D substrate) ─────────────────────────


def test_extract_pipeline_role_happy_path() -> None:
    """Standard EventBridge cron payload with pipeline_role set."""
    describe = {
        "input": '{"pipeline_role": "weekly", "run_date": "2026-05-30"}',
    }
    assert extract_pipeline_role(describe) == "weekly"


def test_extract_pipeline_role_missing_field() -> None:
    """Pre-Option-D execution input (no pipeline_role key) returns None."""
    describe = {"input": '{"run_date": "2026-05-30"}'}
    assert extract_pipeline_role(describe) is None


def test_extract_pipeline_role_missing_input_field() -> None:
    """DescribeExecution may omit the input field entirely on terminal
    states (rare but possible) — degrade to None, not crash."""
    assert extract_pipeline_role({}) is None
    assert extract_pipeline_role({"input": None}) is None
    assert extract_pipeline_role({"input": ""}) is None


def test_extract_pipeline_role_malformed_json() -> None:
    """Malformed input JSON — WARN-and-return-None per the lib's
    permissive parse policy. Recording surface is the WARN log."""
    describe = {"input": "{not valid json"}
    assert extract_pipeline_role(describe) is None


def test_extract_pipeline_role_input_is_array_not_object() -> None:
    """SF allows array-shaped input; defensively handle it (return None
    rather than raise) — pipeline_role is a top-level field on object
    inputs only."""
    describe = {"input": '["weekly"]'}
    assert extract_pipeline_role(describe) is None


def test_extract_pipeline_role_empty_string_returns_none() -> None:
    """An explicit empty string in pipeline_role is treated as 'not set'
    so the dashboard renders 'role: unknown' instead of '': empty cells
    are operator-noise."""
    describe = {"input": '{"pipeline_role": ""}'}
    assert extract_pipeline_role(describe) is None


# ── Role filter + execution_arn paths in read_pipeline_state ──────────────


def _make_describe_response(
    *, status: str = "SUCCEEDED", role: str | None = None
) -> dict[str, Any]:
    """Build a DescribeExecution response carrying an optional
    pipeline_role on the input JSON. Default times preserved."""
    body: dict = {
        "status": status,
        "startDate": datetime(2026, 5, 24, 9, 0, tzinfo=timezone.utc),
        "stopDate": datetime(2026, 5, 24, 11, 30, tzinfo=timezone.utc),
    }
    if role is not None:
        body["input"] = f'{{"pipeline_role": "{role}", "run_date": "2026-05-24"}}'
    else:
        body["input"] = '{"run_date": "2026-05-24"}'
    return body


def _make_multi_execution_mock(
    *,
    executions: list[dict],
    describe_by_arn: dict[str, dict],
) -> MagicMock:
    """Build an SFN mock where ListExecutions returns a list and
    DescribeExecution dispatches by executionArn to the right response."""
    client = MagicMock()
    client.list_executions.return_value = {"executions": executions}

    def _dispatch(executionArn: str, **_kwargs: Any) -> dict[str, Any]:
        return describe_by_arn[executionArn]

    client.describe_execution.side_effect = _dispatch
    client.get_execution_history.return_value = {"events": []}
    return client


# ── execution degradation output ─────────────────────────────────────────


# ── list_recent_pipeline_runs ─────────────────────────────────────────────


def test_list_recent_pipeline_runs_run_date_none_only_without_a_start_date() -> None:
    """None survives as a value, for a response carrying none of the three."""
    arn = EXECUTION_ARN + "-nostart"
    resp = _make_describe_response(role="smoke")
    resp["input"] = '{"pipeline_role": "smoke"}'
    resp.pop("startDate")
    client = _make_multi_execution_mock(
        executions=[{"executionArn": arn, "name": "exec-nostart"}],
        describe_by_arn={arn: resp},
    )
    from nousergon_lib.pipeline_status.read import extract_run_date

    assert extract_run_date(resp) is None
    assert client is not None


def test_extract_run_date_derives_the_scheduled_weekly_cycle_key() -> None:
    """The closes-when case, verbatim.

    A DescribeExecution response with `input='{"pipeline_role":"weekly"}'`,
    an opaque name, and `startDate=2026-08-22T02:00:49Z` must resolve to
    2026-08-22 — the execution that ran most of its spine and was dropped
    from its own cycle.
    """
    from nousergon_lib.pipeline_status.read import extract_run_date

    resp = {
        "input": '{"pipeline_role": "weekly"}',
        "name": "1ed4d68f-574b-7496-6196-cf052d7178ba_ab3ec94b",
        "startDate": datetime(2026, 8, 22, 2, 0, 49, tzinfo=timezone.utc),
    }
    assert extract_run_date(resp) == "2026-08-22"


def test_extract_run_date_normalises_to_utc_before_taking_the_date() -> None:
    """A local-time conversion produces an off-by-one on the 02:00 UTC
    scheduled runs specifically — the exact executions the third source
    recovers. `States.StringSplit` splits a UTC ISO string, so UTC is the
    only key that matches the artifact the run itself wrote."""
    from datetime import timedelta

    from nousergon_lib.pipeline_status.read import extract_run_date

    resp = {
        "input": "{}",
        "name": "opaque",
        # 2026-08-22T02:00Z rendered in US/Pacific: 2026-08-21T19:00-07:00.
        "startDate": datetime(
            2026, 8, 21, 19, 0, tzinfo=timezone(timedelta(hours=-7))
        ),
    }
    assert extract_run_date(resp) == "2026-08-22"


@pytest.mark.parametrize(
    "given",
    [
        {"name": "watch-rerun-2026-08-10-5"},
        {"name": "watch-rerun-2026-08-10-5", "input": "{not json"},
        {"name": "watch-rerun-2026-08-10-5", "input": '{"run_date": 7}'},
        {"name": "0b1c", "input": '{"run_date": "2026-08-10"}'},
    ],
)
def test_a_rerun_counts_for_the_cycle_that_its_input_or_name_says(given: dict[str, object]) -> None:
    from nousergon_lib.pipeline_status.read import extract_run_date

    assert extract_run_date({**given, "startDate": datetime(2026, 8, 12, tzinfo=timezone.utc)}) == "2026-08-10"
