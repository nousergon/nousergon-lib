"""Each test is named for the wrong answer it prevents. Fixtures have GitHub's response shape and invented names."""

from __future__ import annotations

import base64
import copy
import itertools
import json
import urllib.error
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
from typing import ClassVar, cast
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
from hypothesis import given
from hypothesis import strategies as st

from nousergon_lib import run_check, workflow_health
from nousergon_lib.github_http import GitHubRateLimitFault
from nousergon_lib.run_check import ATTENTION_EXIT
from nousergon_lib.workflow_health import (
    Repository,
    Schedule,
    declares_push,
    last_fires,
    main,
    measure_repository,
    read_schedule,
)

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)  # a Tuesday
DAY = timedelta(days=1)
REPO = "acme/widgets"
FILE = ".github/workflows/nightly.yml"
DAILY, WEEKLY, HOURLY, WEEKDAYS = "17 4 * * *", "0 4 * * 1", "5 * * * *", "0 4 * * MON-FRI"
LIST, TREE, TEXT, RUNS, COMMITS, OLD = (
    "/actions/workflows", "/git/trees/HEAD:.github/workflows", f"/contents/{FILE}?ref=HEAD", "/actions/workflows/7/runs",
    "/commits", f"/contents/{FILE}?ref={'a' * 40}")
PUSHES = f"{RUNS}?event=push&branch=main&per_page=10&exclude_pull_requests=true"
SUCCESS = f"{RUNS}?branch=main&status=success&per_page=1&exclude_pull_requests=true"
PUSH_AND_SCHEDULE = f"on:\n  push:\n  schedule:\n    - cron: '{DAILY}'\n"


def _at(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat().replace("+00:00", "Z")


NAMES = {"S": "success", "F": "failure", "T": "timed_out", "C": "cancelled", "K": "skipped"}


def _runs(conclusions: str, *, step: float = 1.0, newest: float = 0.2) -> list[tuple[float, str]]:
    """``(age in days, conclusion)``, newest first, one letter of :data:`NAMES` each."""
    return [(newest + i * step, NAMES[c]) for i, c in enumerate(conclusions)]


def _file(text: str) -> dict[str, object]:
    raw = text.encode()
    return {"type": "file", "encoding": "base64", "size": len(raw), "content": base64.encodebytes(raw).decode()}


def _scheduled(cron: str) -> dict[str, object]:
    return _file(f"name: Nightly\non:\n  schedule:\n    - cron: '{cron}'  # comment\njobs: {{}}\n")


def _workflow(**changes: object) -> dict[str, object]:
    return {"id": 7, "name": "Nightly", "path": FILE, "state": "active", "created_at": _at(400), **changes}


Replies = dict[str, object]


def _run_page(runs: list[tuple[float, str]], path: str) -> dict[str, object]:
    """What GitHub answers: only runs with the asked status, newest first, and the count of all of them."""
    query = parse_qs(urlsplit(path).query)
    [status] = query["status"]
    if "created" in query:
        limit = datetime.fromisoformat(query["created"][0].removeprefix("<").replace("Z", "+00:00"))
        runs = [run for run in runs if NOW - timedelta(days=run[0]) < limit]
    found = [{"id": i, "event": query["event"][0], "status": "completed", "conclusion": conclusion, "created_at": _at(age)}
             for i, (age, conclusion) in enumerate(sorted(runs)) if status in ("completed", conclusion)]
    return {"total_count": len(found), "workflow_runs": found[:int(query["per_page"][0])]}


def _push(conclusion: str | None = "success", age: float = 0.2, **changes: object) -> dict[str, object]:
    return {"event": "push", "status": "completed", "conclusion": conclusion,
            "created_at": _at(age), "updated_at": _at(age), **changes}


def _event_run(event: str = "workflow_dispatch", conclusion: str | None = "success",
               age: float = 0.2, **changes: object) -> dict[str, object]:
    return {"event": event, "status": "completed", "conclusion": conclusion, "created_at": _at(age), **changes}


def _event_runs(workflow_id: int) -> str:
    return f"/actions/workflows/{workflow_id}/runs?per_page=10&exclude_pull_requests=true"


def _with_workflow(replies: Replies, name: str, workflow_id: int, text: str) -> None:
    workflows = cast("list[object]", cast("dict[str, object]", replies[LIST])["workflows"])
    workflows.append(_workflow(id=workflow_id, path=f".github/workflows/{name}"))
    cast("dict[str, object]", replies[LIST])["total_count"] = len(workflows)
    tree = cast("list[object]", cast("dict[str, object]", replies[TREE])["tree"])
    tree.append({"path": name, "type": "blob"})
    replies[f"/contents/.github/workflows/{name}?ref=HEAD"] = _file(text)
    replies[f"/actions/workflows/{workflow_id}/runs?event=push&branch=main&per_page=10&exclude_pull_requests=true"] = {
        "total_count": 0, "workflow_runs": []}


def _github(cron: str = DAILY, runs: list[tuple[float, str]] | None = None,
            pushes: list[dict[str, object]] | None = None, **changes: object) -> Replies:
    return {
        LIST: {"total_count": 1, "workflows": [_workflow(**changes)]},
        TREE: {"sha": "0" * 40, "truncated": False, "tree": [
            {"path": "nightly.yml", "type": "blob"}, {"path": "README.md", "type": "blob"}]},
        TEXT: _scheduled(cron),
        RUNS: _runs("SSS") if runs is None else runs,
        PUSHES: [_push()] if pushes is None else pushes,
        COMMITS: [{"sha": "a" * 40}],
        OLD: _scheduled(cron),
    }


def _get(replies: Replies) -> Callable[[str], object]:
    def get(path: str) -> object:
        address = path.removeprefix(f"/repos/{REPO}").removeprefix("/repos/acme/gadgets")
        if not address:
            return {"default_branch": "main"}
        reply = replies.get(address, replies.get(address.split("?")[0]))
        if reply is None:
            raise urllib.error.HTTPError(path, 404, "Not Found secret-host", Message(), None)
        if isinstance(reply, Exception):
            raise reply
        if address.startswith(RUNS) and isinstance(reply, list):
            query = parse_qs(urlsplit(path).query)
            if query.get("event") == ["push"]:
                assert "status" not in query
                return {"total_count": len(reply),
                        "workflow_runs": copy.deepcopy(reply[:int(query["per_page"][0])])}
            if "event" not in query and "status" not in query:
                limit = int(query["per_page"][0])
                found = [_event_run(conclusion=conclusion, age=age)
                         for age, conclusion in sorted(reply)[:limit]]
                return {"total_count": len(reply), "workflow_runs": found}
            return _run_page(cast("list[tuple[float, str]]", reply), path)
        return copy.deepcopy(reply)
    return get


def _measure(replies: Replies, **known: date) -> run_check.Measurement:
    settings = Repository(known_failing={f"{name}.yml": until for name, until in known.items()})
    return measure_repository(REPO, settings, _get(replies), NOW, timedelta(days=1))[0]


@pytest.mark.parametrize(("cron", "runs", "state", "reported"), [
    pytest.param(DAILY, _runs("FSSSS"), "ok", "1 ok", id="one-flake-is-not-a-fault"),
    pytest.param("0 11 * * *", _runs("FS", newest=1), "ok", "1 ok", id="one-failure-while-todays-run-is-pending"),
    pytest.param("0 11 * * *", _runs("FFS", newest=1), "attention", "nightly.yml failing", id="two-failures-before-it"),
    pytest.param(DAILY, _runs("SFFFF"), "ok", "1 ok", id="a-repaired-workflow-clears"),
    pytest.param(DAILY, _runs("FTSSS"), "attention", "nightly.yml failing", id="a-timeout-counts-as-a-failure"),
    pytest.param(DAILY, _runs("F"), "attention", "nightly.yml failing", id="never-succeeded"),
    pytest.param(DAILY, _runs("FCCCCCCCCS"), "attention", "nightly.yml failing", id="old-success-behind-cancelled-runs"),
    pytest.param(DAILY, _runs("CFS"), "attention", "nightly.yml failing", id="success-just-too-old"),
    pytest.param(WEEKLY, _runs("CCCCCCCCCS", step=7), "attention", "nightly.yml no_result", id="only-cancelled-runs"),
    pytest.param(DAILY, _runs("KKKK"), "attention", "nightly.yml no_result", id="only-skipped-runs"),
    pytest.param(DAILY, _runs("SSS", newest=2.3), "attention", "nightly.yml stopped", id="green-but-no-longer-running"),
    pytest.param(DAILY, [], "attention", "nightly.yml never_ran", id="zero-runs-is-not-zero-failures"),
    pytest.param(HOURLY, _runs("SSS", newest=0.25), "ok", "1 ok", id="a-late-hourly-start-is-not-stopped"),
    pytest.param(WEEKDAYS, _runs("SSS", newest=1.2), "ok", "1 ok", id="named-weekdays"),
    pytest.param(WEEKDAYS, _runs("FS", step=3, newest=1.2), "attention", "nightly.yml failing", id="friday-is-too-old"),
    pytest.param("0 8 1-3 * *", _runs("SSS", newest=7.1), "ok", "1 ok", id="days-of-the-month-gap-is-not-stopped"),
])
def test_state_from_runs(cron: str, runs: list[tuple[float, str]], state: str, reported: str) -> None:
    measured = _measure(_github(cron, runs))
    assert (measured.state, reported in measured.detail) == (state, True), measured.detail


@pytest.mark.parametrize(("pushes", "accepted", "state", "reported"), [
    pytest.param([_push(), _push("failure", 1)], False, "ok", "1 green",
                 id="a-repaired-default-branch-clears-the-old-failure"),
    pytest.param([_push("failure"), _push(age=1)], False, "attention", "nightly.yml red",
                 id="an-old-success-does-not-hide-a-red-default-branch"),
    pytest.param([_push("timed_out")], False, "attention", "nightly.yml red",
                 id="a-push-timeout-is-red"),
    pytest.param([_push("skipped"), _push("failure", 1)], False, "attention", "nightly.yml red",
                 id="a-skipped-push-does-not-clear-a-failure"),
    pytest.param([_push(None, status="in_progress"), _push("failure", 1)], False, "attention", "nightly.yml red",
                 id="an-unfinished-push-does-not-clear-a-failure"),
    pytest.param([_push(None, status="in_progress", created_at=_at(0.5 - 2 / 1440)),
                  _push("cancelled", 1, updated_at=_at(0.5)), _push(age=2)],
                 False, "ok", "1 green", id="a-replacement-run-clears-the-cancelled-one"),
    pytest.param([_push("cancelled"), _push(age=1)], False, "attention", "nightly.yml red",
                 id="a-cancelled-run-without-a-replacement-is-red"),
    pytest.param([_push("failure")], True, "ok", "nightly.yml known",
                 id="an-accepted-red-is-not-a-fault-until-tomorrow"),
])
def test_state_of_the_default_branch(
    pushes: list[dict[str, object]], accepted: bool, state: str, reported: str) -> None:
    known = {"nightly": NOW.date()} if accepted else {}
    measured = _measure({**_github(pushes=pushes), TEXT: _file(PUSH_AND_SCHEDULE)}, **known)
    assert (measured.state, reported in measured.detail) == (state, True), measured.detail
    assert "nightly.yml green" not in measured.detail
    if any(push["conclusion"] == "cancelled" for push in pushes) and state == "attention":
        assert "cancelled" in measured.detail and "time limit" in measured.detail


def _dispatch_replies(name: str = "dispatch.yml", workflow_id: int = 8) -> Replies:
    replies = _github()
    _with_workflow(replies, name, workflow_id, "on:\n  workflow_dispatch:\n")
    return replies


def _row_for(rows: list[workflow_health.Row], name: str) -> workflow_health.Row:
    return next(row for row in rows if row["origin"].endswith(f"/{name}"))


def test_a_dispatched_workflow_whose_newest_run_succeeded_has_an_ok_row() -> None:
    replies = _dispatch_replies()
    replies[_event_runs(8)] = {"total_count": 1, "workflow_runs": [_event_run(age=3.0)]}
    measured, rows = measure_repository(REPO, Repository(), _get(replies), NOW, DAY)
    row = _row_for(rows, "dispatch.yml")
    assert (measured.state, row["state"]) == ("ok", "ok")
    assert "ran: workflow_dispatch succeeded 3.0 days ago" in row["detail"]
    assert "1 ran" in measured.detail and "dispatch.yml ran:" in measured.detail


def test_a_dispatched_workflow_whose_newest_run_failed_has_an_attention_row_and_the_repository_stays_ok() -> None:
    replies = _dispatch_replies()
    replies[_event_runs(8)] = {
        "total_count": 1, "workflow_runs": [_event_run(conclusion="failure", age=3.0)]}
    measured, rows = measure_repository(REPO, Repository(), _get(replies), NOW, DAY)
    row = _row_for(rows, "dispatch.yml")
    assert (measured.state, row["state"]) == ("ok", "attention")
    assert "ran_red: workflow_dispatch failure 3.0 days ago" in row["detail"]
    assert "1 ran_red" in measured.detail and "dispatch.yml ran_red:" in measured.detail


@pytest.mark.parametrize("trigger", ["pull_request", "pull_request_target", "merge_group"])
def test_a_workflow_for_pull_requests_gets_no_row_and_costs_no_extra_run_request(trigger: str) -> None:
    replies = _dispatch_replies("pull.yml")
    replies["/contents/.github/workflows/pull.yml?ref=HEAD"] = _file(f"on:\n  {trigger}:\n")
    asked: list[str] = []

    def get(path: str) -> object:
        asked.append(path)
        return _get(replies)(path)

    _, rows = measure_repository(REPO, Repository(), get, NOW, DAY)
    assert all(not row["origin"].endswith("/pull.yml") for row in rows)
    assert _event_runs(8) not in asked


@pytest.mark.parametrize("conclusion", ["cancelled", "skipped", "neutral", "stale"])
def test_a_cancelled_newest_run_is_passed_over_for_the_one_before_it(conclusion: str) -> None:
    replies = _dispatch_replies()
    replies[_event_runs(8)] = {"total_count": 2, "workflow_runs": [
        _event_run(conclusion=conclusion, age=0.2), _event_run(conclusion="success", age=1.2)]}
    _, rows = measure_repository(REPO, Repository(), _get(replies), NOW, DAY)
    row = _row_for(rows, "dispatch.yml")
    assert row["state"] == "ok"
    assert "workflow_dispatch succeeded 1.2 days ago" in row["detail"]


def test_a_run_list_that_disagrees_with_its_count_makes_the_file_unknown() -> None:
    replies = _dispatch_replies()
    replies[_event_runs(8)] = {"total_count": 2, "workflow_runs": [_event_run()]}
    measured, rows = measure_repository(REPO, Repository(), _get(replies), NOW, DAY)
    row = _row_for(rows, "dispatch.yml")
    assert (measured.state, row["state"]) == ("unknown", "error")
    assert "unknown: could not be read" in row["detail"]


def test_a_run_from_the_future_makes_a_dispatched_file_unknown() -> None:
    replies = _dispatch_replies()
    replies[_event_runs(8)] = {"total_count": 1, "workflow_runs": [_event_run(age=-2)]}
    measured, rows = measure_repository(REPO, Repository(), _get(replies), NOW, DAY)
    assert (measured.state, _row_for(rows, "dispatch.yml")["state"]) == ("unknown", "error")


@pytest.mark.parametrize(("until", "accepted"), [(NOW.date(), True), (NOW.date() - timedelta(days=1), False)])
def test_a_declared_dispatch_failure_is_known_until_its_day(until: date, accepted: bool) -> None:
    replies = _dispatch_replies()
    replies[_event_runs(8)] = {"total_count": 1, "workflow_runs": [_event_run(conclusion="failure")]}
    measured, rows = measure_repository(REPO, Repository(known_failing={"dispatch.yml": until}),
                                        _get(replies), NOW, DAY)
    row = _row_for(rows, "dispatch.yml")
    assert measured.state == "ok" and row["state"] == ("ok" if accepted else "attention")
    assert ("known: workflow_dispatch failure" in row["detail"]) == accepted


def _newest_success(age: float) -> dict[str, object]:
    return {"total_count": 9, "workflow_runs": [{"event": "schedule", "conclusion": "success", "created_at": _at(age)}]}


@pytest.mark.parametrize("conclusion", ["failure", "cancelled"])
def test_a_push_failure_that_no_push_can_clear_ends_with_a_later_success(conclusion: str) -> None:
    measured = _measure({**_github(pushes=[_push(conclusion, 200)]), SUCCESS: _newest_success(0.2)})
    assert (measured.state, "red" in measured.detail) == ("ok", False), measured.detail


@pytest.mark.parametrize(("changes", "state"), [
    pytest.param({SUCCESS: _newest_success(1.2)}, "attention", id="a-success-before-the-failure"),
    pytest.param({SUCCESS: {"total_count": 0, "workflow_runs": []}}, "attention", id="no-success-at-all"),
    pytest.param({SUCCESS: _newest_success(0.2), TEXT: _file(PUSH_AND_SCHEDULE)}, "attention", id="a-file-that-runs-on-pushes"),
    pytest.param({SUCCESS: {"total_count": 1, "workflow_runs": []}}, "unknown", id="an-answer-cut-short"),
    pytest.param({SUCCESS: _newest_success(-2)}, "unknown", id="a-success-in-the-future"),
    pytest.param({SUCCESS: {"total_count": 1, "workflow_runs": [_push("failure", 0.2)]}}, "unknown", id="status-filter-ignored"),
])
def test_a_push_failure_stays_without_a_later_success_that_counts(changes: Replies, state: str) -> None:
    measured = _measure({**_github(pushes=[_push("failure", 1)]), **changes})
    assert measured.state == state, measured.detail


@pytest.mark.parametrize(("text", "expected"), [
    ("on: push\n", True), ("on: [pull_request, push]\n", True), ("'on':\n  push:\n    branches: [main]\n", True),
    ("on: workflow_dispatch\n", False), ("on: [pull_request]\n", False), ("on:\n  pull_request:\n    branches: [push]\n", False)])
def test_every_spelling_of_a_push_trigger_is_read(text: str, expected: bool) -> None:
    assert declares_push(text) is expected


@pytest.mark.parametrize(("scheduled", "pushes", "state"), [
    pytest.param(False, [_push()], "ok", id="a-push-only-repository-can-be-healthy"),
    pytest.param(False, [], "unknown", id="no-push-result-is-not-healthy"),
    pytest.param(True, [_push()], "unknown", id="a-green-push-does-not-replace-a-required-schedule"),
    pytest.param(True, [], "unknown", id="no-schedule-and-no-push-is-not-healthy"),
])
def test_a_repository_without_schedules_is_graded_by_its_default_branch(
    scheduled: bool, pushes: list[dict[str, object]], state: str) -> None:
    replies = {**_github(pushes=pushes), TEXT: _file("on: push\n")}
    settings = Repository() if scheduled else Repository(scheduled=False)
    measured = measure_repository(REPO, settings, _get(replies), NOW, timedelta(days=1))[0]
    assert measured.state == state, measured.detail


#: The longest time between two fires of each, in days.
GAPS = {DAILY: 1, WEEKLY: 7, HOURLY: 1 / 24, WEEKDAYS: 3, "*/5 * * * *": 1 / 288, "0 8 1-3 * *": 29, "0 8 1 */3 *": 92}


@given(cron=st.sampled_from(list(GAPS)),
       runs=st.lists(st.tuples(st.floats(0, 200), st.sampled_from(list(NAMES.values()))), max_size=25))
def test_ok_always_means_a_recent_success(cron: str, runs: list[tuple[float, str]]) -> None:
    gap = timedelta(days=GAPS[cron])
    successes = [timedelta(days=age) for age, conclusion in runs if conclusion == "success"]
    if _measure(_github(cron, runs)).state == "ok":
        assert successes and min(successes) <= 2 * gap + timedelta(hours=6)


@pytest.mark.parametrize(("state", "expected"), [
    ("disabled_inactivity", "attention"), ("disabled_manually", "unknown"), ("something_new", "unknown")])
def test_a_schedule_github_switched_off_is_not_read_as_a_persons_choice(state: str, expected: str) -> None:
    measured = _measure(_github(state=state))
    assert measured.state == expected
    assert "something_new" not in measured.detail


def test_a_disabled_workflow_is_reported_beside_a_healthy_one_without_a_fault() -> None:
    replies = _github()
    other = ".github/workflows/other.yml"
    replies[LIST] = {"total_count": 2, "workflows": [_workflow(), _workflow(id=8, path=other, state="disabled_manually")]}
    cast("list[object]", cast("dict[str, object]", replies[TREE])["tree"]).append({"path": "other.yml", "type": "blob"})
    replies[f"/contents/{other}?ref=HEAD"] = _scheduled(DAILY)
    measured = _measure(replies)
    assert measured.state == "ok"
    assert "other.yml disabled" in measured.detail


@pytest.mark.parametrize(("changes", "reported"), [
    pytest.param({LIST: {"total_count": 1, "workflows": [_workflow(created_at=_at(1))]}}, "new", id="new-workflow"),
    pytest.param({OLD: _file("on: push\n")}, "new", id="schedule-added-to-an-old-workflow"),
    pytest.param({COMMITS: []}, "new", id="file-newer-than-its-workflow"),
    pytest.param({}, "never_ran", id="an-edit-that-keeps-the-schedule-gives-no-grace"),
    pytest.param({OLD: _scheduled(WEEKLY)}, "never_ran", id="a-changed-schedule-gives-no-grace"),
])
def test_grace_is_only_for_a_schedule_that_did_not_exist_yet(changes: Replies, reported: str) -> None:
    assert f"nightly.yml {reported}" in _measure({**_github(runs=[]), **changes}).detail


def test_a_missing_history_is_not_a_new_schedule_when_older_runs_exist() -> None:
    replies = {**_github(HOURLY, _runs("F" * 20, step=0.04)), COMMITS: []}  # more failures than one page since the deadline
    assert "nightly.yml unknown" in _measure(replies).detail


def test_a_weekly_schedule_made_daily_is_not_stopped_at_once() -> None:
    replies = _github(DAILY, _runs("SS", step=7, newest=8.2))
    assert _measure({**replies, OLD: _scheduled(WEEKLY)}).state == "ok"
    assert _measure(replies).state == "attention"


@pytest.mark.parametrize(("runs", "until", "state"), [
    pytest.param(_runs("FFF"), NOW.date(), "ok", id="accepted-through-its-last-day"),
    pytest.param(_runs("FFF"), NOW.date() - timedelta(days=1), "attention", id="a-fault-again-after-it"),
    pytest.param(_runs("FFF", newest=9), NOW.date(), "attention", id="stopping-is-not-the-declared-failure"),
    pytest.param(_runs("CCC"), NOW.date(), "attention", id="no-result-is-not-the-declared-failure"),
])
def test_a_declared_failure_hides_only_that_failure_and_only_until_its_date(
    runs: list[tuple[float, str]], until: date, state: str) -> None:
    assert _measure(_github(runs=runs), nightly=until).state == state


@pytest.mark.parametrize("name", ["hunter2", "README"])
def test_a_declared_failure_for_a_workflow_that_does_not_exist_is_reported_by_position(name: str) -> None:
    measured = _measure(_github(), nightly=NOW.date(), **{name: NOW.date()})
    assert (measured.state, "known_failing entry 2 " in measured.detail) == ("unknown", True)
    assert name not in measured.detail


QUERY = "/runs?event=schedule&status=success&per_page=1"


def _changed(address: str, **fields: object) -> Replies:
    replies = _github()
    replies[address] = {**cast("dict[str, object]", replies[address]), **fields}
    return replies


@pytest.mark.parametrize("replies", [
    pytest.param({**_github(), TEXT: _file("on:\n  schedule:\n")}, id="schedule-without-a-cron"),
    pytest.param(_github("0 0 30 2 *"), id="cron-that-never-fires"),
    pytest.param({**_github(), TEXT: _file("on: [push")}, id="invalid-yaml"),
    pytest.param({**_github(), TEXT: _file("on: push\n")}, id="no-schedule-left-to-grade"),
    pytest.param(_changed(TEXT, size=9999), id="file-cut-short"),
    pytest.param(_changed(TEXT, encoding="none", content=""), id="file-too-large-to-send"),
    pytest.param(_changed(TREE, truncated=True), id="file-list-cut-short"),
    pytest.param({**_github(), RUNS: {"total_count": 0, "workflow_runs": _run_page(_runs("S"), QUERY)["workflow_runs"]}},
                 id="more-runs-than-counted"),
    pytest.param({**_github(), RUNS: _run_page(_runs("F"), QUERY.replace("success", "completed"))}, id="status-filter-ignored"),
    pytest.param({**_github(runs=[]), COMMITS: None}, id="history-unreadable"),
    pytest.param({**_github(), TEXT: _file("a: !!timestamp zz\n")}, id="yaml-that-breaks-its-parser"),
    pytest.param({**_github(), RUNS: {"total_count": 11, "workflow_runs": []}}, id="empty-run-page-but-runs-counted"),
    pytest.param({**_github(), RUNS: {"total_count": True, "workflow_runs": _run_page(_runs("S"), QUERY)["workflow_runs"]}}, id="true-is-not-1"),
    pytest.param(_github(runs=_runs("SSS", newest=-2)), id="a-run-in-the-future"),
    pytest.param(_changed(LIST, total_count=101), id="workflow-list-shorter-than-its-count"),
    pytest.param(_changed(LIST, total_count=3, workflows=[]), id="empty-workflow-list"),
    pytest.param(_changed(LIST, total_count=0, workflows=[]), id="not-registered-at-github"),
    pytest.param(_changed(LIST, total_count=2, workflows=[_workflow(), _workflow(id=8)]), id="two-workflows-for-one-file"),
    pytest.param({**_github(), RUNS: None}, id="runs-unreadable"),
    pytest.param({**_github(), TREE: None}, id="files-hidden-from-the-token"),
    pytest.param({**_github(), RUNS: GitHubRateLimitFault("u", 403, "m", Message(), None)}, id="rate-limited"),
    pytest.param({**_github(), PUSHES: {"total_count": 1, "workflow_runs": []}}, id="push-page-cut-short"),
    pytest.param(_github(pushes=[_push(age=-2)]), id="push-created-in-the-future"),
    pytest.param(_github(pushes=[_push(event="workflow_dispatch")]), id="push-event-filter-ignored"),
    pytest.param({**_github(), PUSHES: GitHubRateLimitFault("u", 403, "m", Message(), None)}, id="pushes-rate-limited"),
])
def test_an_incomplete_or_unreadable_answer_is_unknown(replies: Replies) -> None:
    measured = _measure(replies)
    assert measured.state == "unknown", measured.detail
    assert "secret-host" not in measured.detail


def _paths(value: object, at: tuple[str | int, ...] = ()) -> list[tuple[str | int, ...]]:
    if isinstance(value, dict):
        items = cast("dict[str, object]", value).items()
        return [found for key, inner in items for found in [(*at, key), *_paths(inner, (*at, key))]]
    if isinstance(value, list):
        return [found for i, inner in enumerate(cast("list[object]", value)) for found in _paths(inner, (*at, i))]
    return []


#: Reply fields this check does not read, so their absence changes nothing.
UNUSED = {"id", "name"}


@pytest.mark.parametrize("runs", ["FFF", "CC", ""])
def test_no_missing_reply_field_makes_a_fault_look_healthy(runs: str) -> None:
    faulty = _github()
    for status, count in (("success", 1), ("completed", 10)):
        query = f"?event=schedule&status={status}&per_page={count}&exclude_pull_requests=true"
        faulty[RUNS + query] = _run_page(_runs(runs), query)
    del faulty[RUNS]
    for address, *path in _paths(faulty):
        if not path or path[-1] in UNUSED:
            continue
        damaged = copy.deepcopy(faulty)
        parent = damaged[cast(str, address)]
        for step in path[:-1]:
            parent = cast("dict[str | int, object]", parent)[step]
        del cast("dict[str | int, object]", parent)[path[-1]]
        assert _measure(damaged).state in ("unknown", "attention"), path


def test_a_repository_with_more_workflows_than_one_page_is_read_to_the_end() -> None:
    replies = _github()
    first = [{"id": n, "path": "dynamic/x", "state": "active", "created_at": _at(9)} for n in range(100, 200)]
    replies[f"{LIST}?per_page=100&page=1"] = {"total_count": 101, "workflows": first}
    replies[f"{LIST}?per_page=100&page=2"] = {"total_count": 101, "workflows": [_workflow()]}
    assert _measure(replies).state == "ok"


CONFIG = "check_id: workflow-health\nbucket: example-bucket\ncadence_minutes: 60\ngrace_minutes: 30\nrepositories:\n  acme/widgets: {}\n"


class Bucket:
    """Keeps what was put, by key."""

    kept: ClassVar[dict[str, dict[str, object]]] = {}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:  # noqa: N803
        assert (Bucket, ContentType) == ("example-bucket", "application/json")
        self.kept[Key] = json.loads(Body)


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> list[tuple[dict[str, object], str]]:
    records: list[tuple[dict[str, object], str]] = []
    Bucket.kept.clear()

    def emit(envelope: dict[str, object], *, bucket: str) -> str:
        records.append((envelope, bucket))
        return "s3://stored"

    monkeypatch.setattr(run_check, "emit", emit)
    monkeypatch.setattr(boto3, "client", lambda _: Bucket())
    monkeypatch.setenv("GH_TOKEN", "t")
    return records


def _run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, replies: Replies, *flags: str, config: str = CONFIG,
         api: Callable[[str, str, str], tuple[object, str]] | None = None) -> int:
    seconds = itertools.count()

    class Clock(datetime):  # moves on at every reading, as a real one does
        @classmethod
        def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
            return NOW + timedelta(seconds=next(seconds))

    monkeypatch.setattr(workflow_health, "datetime", Clock)
    monkeypatch.setattr(run_check, "datetime", Clock)
    monkeypatch.setattr(workflow_health, "api_json", api or (lambda _method, path, _token: (_get(replies)(path), "")))
    path = tmp_path / "config.yaml"
    path.write_text(config)
    return main(["--config", str(path), *flags])


@pytest.mark.parametrize(("replies", "status", "code"), [
    (_github(), "ok", 0), (_github(runs=_runs("FFF")), "attention", ATTENTION_EXIT), ({}, "error", 1)])
def test_the_exit_status_is_the_published_verdict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stored: list[tuple[dict[str, object], str]],
    replies: Replies, status: str, code: int) -> None:
    assert _run(monkeypatch, tmp_path, replies, "--publish", config=f"{CONFIG}  acme/gadgets: {{}}\n") == code
    [(envelope, bucket)] = stored
    assert (envelope["status"], bucket) == (status, "example-bucket")
    assert str(envelope["summary"]).startswith(f"{2 if status == 'ok' else 0} of 2 ok")


def test_a_run_without_publish_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stored: list[tuple[dict[str, object], str]]) -> None:
    assert _run(monkeypatch, tmp_path, _github()) == 1
    assert (stored, Bucket.kept) == ([], {})


def _states(name: str, rows: str = "ops/checks/workflow-health/rows.json") -> dict[str, str]:
    found = cast("list[dict[str, str]]", Bucket.kept[rows]["rows"])
    assert [row["origin"] for row in found] == sorted(row["origin"] for row in found)
    return {row["origin"].removeprefix(f"{name}/.github/workflows/"): row["state"] for row in found}


@pytest.mark.parametrize(("push", "known", "expected"), [
    ("failure", "{}", "attention"), ("failure", "{other.yml: 2026-03-10}", "ok"),
    ("failure", "{other.yml: 2026-03-09}", "attention"), (None, "{}", "error")])
@pytest.mark.usefixtures("stored")
def test_one_red_workflow_does_not_color_the_others_and_is_not_hidden_by_its_schedule(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, push: str | None, known: str, expected: str) -> None:
    replies, other = _github(), ".github/workflows/other.yml"
    replies[LIST] = {"total_count": 2, "workflows": [_workflow(), _workflow(id=8, path=other)]}
    tree = cast("list[object]", cast("dict[str, object]", replies[TREE])["tree"])
    tree += [{"path": name, "type": "blob"} for name in ("other.yml", "ungraded.yml")]
    replies[f"/contents/{other}?ref=HEAD"] = _file(PUSH_AND_SCHEDULE)
    replies["/contents/.github/workflows/ungraded.yml?ref=HEAD"] = _file("on: workflow_dispatch\n")
    for query, runs in (("event=schedule&status=success&per_page=1", [{"event": "schedule", "status": "completed",
                                                                         "conclusion": "success", "created_at": _at(0.2)}]),
                        ("event=push&branch=main&per_page=10", [_push(push)] if push else [])):
        replies[f"/actions/workflows/8/runs?{query}&exclude_pull_requests=true"] = {"total_count": 1, "workflow_runs": runs}
    config = CONFIG.replace("widgets: {}", f"widgets: {{known_failing: {known}}}")
    _ = _run(monkeypatch, tmp_path, replies, "--publish", config=config)
    assert _states("widgets") == {"nightly.yml": "ok", "other.yml": expected}


def test_a_failed_write_of_the_rows_fails_the_run_and_keeps_the_verdict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stored: list[tuple[dict[str, object], str]]) -> None:
    def refuse(*_: object, **__: object) -> None:
        raise PermissionError("secret-host")

    monkeypatch.setattr(Bucket, "put_object", refuse)
    assert _run(monkeypatch, tmp_path, _github(), "--publish") == 1
    assert [envelope["status"] for envelope, _ in stored] == ["ok"]


@pytest.mark.usefixtures("stored")
def test_an_unreadable_repository_has_no_rows_and_costs_the_others_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    good, down = _get(_github()), "/repos/acme/gadgets/git/trees"

    def api(_method: str, path: str, _token: str) -> tuple[object, str]:
        if path.startswith(down):
            raise urllib.error.HTTPError(path, 502, "", Message(), None)
        return good(path), ""

    config = f"{CONFIG}  acme/gadgets: {{}}\n"
    assert _run(monkeypatch, tmp_path, _github(), "--publish", config=config, api=api) == 1
    assert _states("widgets") == {"nightly.yml": "ok"}


def test_a_missing_token_is_published_as_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stored: list[tuple[dict[str, object], str]]) -> None:
    monkeypatch.delenv("GH_TOKEN")
    assert _run(monkeypatch, tmp_path, _github(), "--publish") == 1
    assert stored[0][0]["status"] == "error"


@pytest.mark.parametrize("line", [
    "  acme/gadgets: {known_failing: {a.yml: true}}", "  acme/gadgets: {known_failing: {a.yml: hunter2}}",
    "  acme/gadgets: {known_failing: [a.yml]}", "  acme/gadgets: {known_failing: {a.yml: 2099-01-01}}", "  gadgets: {}", "  acme/widgets: {}", "hunter2: 1", "grace_minutes: 0"])
def test_a_bad_config_line_stops_the_run_and_is_not_repeated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    stored: list[tuple[dict[str, object], str]], line: str) -> None:
    assert _run(monkeypatch, tmp_path, _github(), "--publish", config=f"{CONFIG}{line}\n") == 1
    printed = capsys.readouterr()
    assert json.loads(printed.out)["step"] == "config"
    assert "hunter2" not in printed.out + printed.err
    assert stored == []


@pytest.mark.parametrize("text", [
    "on:\n  schedule:\n    - cron: '0 7 * * *'  # daily\n",
    "on:\n  schedule:\n    - cron: 0 7 * * * # daily\n",
    "'on':\n  schedule:\n  -   cron: \"0 7 * * *\"\n",
    "on: {schedule: [{cron: '0 7 * * *'}]}\n",
    "on:\n  schedule:\n    - timezone: Europe/Paris\n      cron: '0 7 * * *'\n",
    "on:\n  schedule:\n    -\n      cron: >-\n        0 7 * * *\n",
    "on:\n  schedule: &s\n    - cron: '0 7 * * *'\n",
])
def test_every_yaml_spelling_of_a_schedule_is_read(text: str) -> None:
    assert [schedule.cron for schedule in read_schedule(text)] == ["0 7 * * *"]


@pytest.mark.parametrize("text", [
    "on: push\n", "on: [push, pull_request]\n", "on:\n  pull_request:\n", "on:\n",
    "on:\n  push:\n# - cron: '0 7 * * *'\njobs:\n  a:\n    schedule:\n      - cron: '0 7 * * *'\n",
])
def test_a_workflow_without_a_schedule_trigger_declares_none(text: str) -> None:
    assert read_schedule(text) == []


@pytest.mark.parametrize("text", [
    "", "- a\n", "on: schedule\n", "on: [push, schedule]\n", "on:\n  schedule:\n", "on:\n  schedule: []\n",
    "on:\n  schedule:\n    cron: '0 7 * * *'\n", "on:\n  schedule:\n    - cron: '0 7 * * *'\n    - corn: x\n",
    "on:\n  schedule:\n    - cron: '0 7 * * *\n",
    "on:\n  schedule:\n    - cron: '0 7 * * *'\non: push\n",
    "on:\n  schedule:\n    - {cron: '0 7 * * *', timezone: 5}\n",
    # Each of these makes PyYAML raise something other than a YAMLError.
    "a: !!bool zz\n", "a: !!int ''\n", "a: !!timestamp zz\n", "a: " + "[" * 3000 + "]" * 3000,
])
def test_an_unreadable_schedule_raises_only_value_error(text: str) -> None:
    with pytest.raises(ValueError):
        read_schedule(text)


def test_fires_follow_the_declared_timezone_across_daylight_saving() -> None:
    text = "on:\n  schedule:\n    - {cron: '30 5 * * *', timezone: America/New_York}\n    - cron: '0 12 9 * *'\n"
    schedules = read_schedule(text)
    assert schedules == [Schedule("30 5 * * *", "America/New_York"), Schedule("0 12 9 * *")]
    # Clocks went forward on 8 March 2026: 05:30 is 10:30 UTC before and 09:30 UTC from then on.
    fires = last_fires(schedules, datetime(2026, 3, 9, 13, tzinfo=timezone.utc), 4)
    assert [fire.astimezone(timezone.utc).strftime("%d %H:%M") for fire in fires] == [
        "09 12:00", "09 09:30", "08 09:30", "07 10:30"]


@pytest.mark.parametrize("schedule", [
    Schedule("nonsense"), Schedule("0 0 30 2 *"), Schedule("0 7 * * *", "Mars/Olympus"), Schedule("0 7 * * *", "../x"),
    Schedule("0 0 7 * * *")])
def test_a_schedule_that_cannot_be_followed_raises(schedule: Schedule) -> None:
    with pytest.raises(ValueError):
        last_fires([schedule], datetime(2026, 3, 9, tzinfo=timezone.utc), 1)


def test_new_repositories_in_neither_list_are_named_in_sorted_order() -> None:
    measured = workflow_health.measure_owner(
        "acme", [REPO], {}, lambda _: {REPO: False, "acme/zebra": False, "acme/alpha": False}, NOW, DAY)
    assert measured.state == "attention"
    assert measured.detail == "not covered by the config: acme/alpha, acme/zebra; 3 non-archived repositories listed"
    assert (measured.key, measured.observed_at, measured.final_at, measured.max_age) == ("acme/*", NOW, NOW, DAY)


@pytest.mark.parametrize("watched", [[REPO], []])
def test_archived_repositories_are_neither_reported_nor_counted_as_live(watched: list[str]) -> None:
    listed = {REPO: False, "acme/retired": True} if watched else {"acme/retired": True}
    measured = workflow_health.measure_owner("acme", watched, {}, lambda _: listed, NOW, DAY)
    assert measured.state == "ok"
    assert measured.detail == f"{len(watched)} non-archived repositories listed"


@pytest.mark.parametrize("archived", [True, None])
def test_deleted_or_archived_unwatched_entries_are_reported(archived: bool | None) -> None:
    listed = {REPO: False}
    if archived is not None:
        listed["acme/retired"] = archived
    measured = workflow_health.measure_owner(
        "acme", [REPO], {"ACME/Retired": "history"}, lambda _: listed, NOW, DAY)
    assert measured.state == "attention"
    assert "ACME/Retired" in measured.detail


@pytest.mark.parametrize("reply", [[], RuntimeError("secret-host"),
                                  urllib.error.HTTPError("u", 502, "secret-host", Message(), None)])
def test_an_unreadable_or_empty_inventory_does_not_hide_repository_faults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stored: list[tuple[dict[str, object], str]], reply: object,
) -> None:
    replies = {**_github(runs=_runs("FFF")), "/users/acme": {"type": "Organization"}, "/orgs/acme/repos": reply}
    assert _run(monkeypatch, tmp_path, replies, "--publish", config=CONFIG + "unwatched: {}\n") == 1
    [(envelope, _)] = stored
    assert envelope["status"] == "error"
    findings = cast("list[dict[str, str]]", envelope["findings"])
    assert {finding["key"] for finding in findings} == {"acme/*", REPO}
    assert "nightly.yml failing" in str(envelope["summary"])
    assert "secret-host" not in str(envelope)
    assert _states("widgets") == {"nightly.yml": "attention"}


def test_omitting_unwatched_makes_no_inventory_request_or_extra_measurement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stored: list[tuple[dict[str, object], str]],
) -> None:
    asked: list[str] = []

    def api(_method: str, path: str, _token: str) -> tuple[object, str]:
        asked.append(path)
        return _get(_github())(path), ""

    assert _run(monkeypatch, tmp_path, _github(), "--publish", api=api) == 0
    assert all(path.startswith(f"/repos/{REPO}/") or path == f"/repos/{REPO}" for path in asked)
    assert str(stored[0][0]["summary"]).startswith("1 of 1 ok")


@pytest.mark.parametrize(("account", "path"), [("Organization", "/orgs/acme/repos"), ("User", "/users/acme/repos")])
def test_empty_unwatched_adds_an_expected_owner_measurement_but_no_workflow_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stored: list[tuple[dict[str, object], str]], account: str, path: str,
) -> None:
    replies = {**_github(), "/users/acme": {"type": account}, path: [
        {"full_name": REPO, "archived": False}, {"full_name": "acme/new", "archived": False}]}
    assert _run(monkeypatch, tmp_path, replies, "--publish", config=CONFIG + "unwatched: {}\n") == ATTENTION_EXIT
    assert str(stored[0][0]["summary"]).startswith("1 of 2 ok")
    assert stored[0][0]["findings"] == [{
        "key": "acme/*", "detail": "not covered by the config: acme/new; 2 non-archived repositories listed"}]
    assert _states("widgets") == {"nightly.yml": "ok"}


def test_owner_case_variants_are_measured_once_and_unwatched_entries_stay_with_their_owner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stored: list[tuple[dict[str, object], str]],
) -> None:
    asked: list[str] = []

    def api(_method: str, path: str, _token: str) -> tuple[object, str]:
        if path.startswith("/users/"):
            return {"type": "Organization"}, ""
        if path.startswith("/orgs/"):
            asked.append(path)
            owner = path.split("/")[2].lower()
            return [{"full_name": f"{owner}/{name}", "archived": False} for name in ("widgets", "lab")], ""
        normalized = path.replace("/repos/ACME/gadgets", f"/repos/{REPO}")
        normalized = normalized.replace("/repos/other/widgets", f"/repos/{REPO}")
        return _get(_github())(normalized), ""

    config = (CONFIG + "  ACME/gadgets: {}\n  other/widgets: {}\nunwatched:\n"
              "  Acme/Lab: experiment\n  OTHER/LAB: experiment\n")
    assert _run(monkeypatch, tmp_path, _github(), "--publish", config=config, api=api) == 0
    assert asked == ["/orgs/acme/repos?per_page=100&page=1", "/orgs/other/repos?per_page=100&page=1"]
    assert str(stored[0][0]["summary"]).startswith("5 of 5 ok")


@pytest.mark.parametrize("value", [
    "{ACME/Widgets: duplicate}", "{other/lab: experiment}", "{acme/lab: '  '}",
    "{acme/lab: '\u2003'}", "{acme/lab: 1}", "{lab: reason}", "[acme/lab]", "null",
])
def test_invalid_unwatched_config_is_refused_before_publishing_without_repeating_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    stored: list[tuple[dict[str, object], str]], value: str,
) -> None:
    assert _run(monkeypatch, tmp_path, _github(), "--publish", config=CONFIG + f"unwatched: {value}\n") == 1
    printed = capsys.readouterr()
    assert json.loads(printed.out)["step"] == "config"
    assert value not in printed.out + printed.err
    assert stored == []
