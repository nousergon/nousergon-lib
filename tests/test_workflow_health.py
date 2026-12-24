"""Each test is named for the wrong answer it prevents. Fixtures have GitHub's response shape and invented names."""

from __future__ import annotations

import base64
import copy
import itertools
import json
import urllib.error
from collections.abc import Callable, Sequence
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
    Config,
    Repository,
    Schedule,
    declares_push,
    last_fires,
    main,
    measure_owner,
    measure_repository,
    read_schedule,
)

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)  # a Tuesday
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
        if address.startswith("/orgs/"):
            address = f"/orgs/{address.removeprefix('/orgs/').split('/')[0]}"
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


def _owner(listed: object) -> Callable[[str], dict[str, bool]]:
    """A reader of the organisation's repository list, answering as ``list_org_repos_archived_flags`` does."""
    def read(_org: str) -> dict[str, bool]:
        if isinstance(listed, Exception):
            raise listed
        return {cast("str", item["full_name"]): bool(item["archived"])
                for item in copy.deepcopy(cast("list[dict[str, object]]", listed))}
    return read


def _org(*names: str, archived: Sequence[str] = ()) -> list[dict[str, object]]:
    return [{"full_name": name, "archived": name in archived} for name in names]


def test_an_owner_with_a_repository_in_neither_list_is_attention_and_names_it() -> None:
    measured = measure_owner("acme", [REPO], {}, _owner(_org(REPO, "acme/new-thing")), NOW, timedelta(days=1))
    assert measured.state == "attention"
    assert "acme/new-thing" in measured.detail


def test_an_archived_repository_in_neither_list_is_not_reported() -> None:
    listed = _org(REPO, "acme/retired", archived=["acme/retired"])
    measured = measure_owner("acme", [REPO], {}, _owner(listed), NOW, timedelta(days=1))
    assert (measured.state, "retired" in measured.detail) == ("ok", False), measured.detail


def test_an_unwatched_entry_for_a_deleted_repository_is_reported() -> None:
    measured = measure_owner("acme", [REPO], {"acme/gone": "deleted"}, _owner(_org(REPO)), NOW, timedelta(days=1))
    assert measured.state == "attention"
    assert "acme/gone" in measured.detail


def test_an_unwatched_entry_github_archived_is_reported() -> None:
    listed = _org(REPO, "acme/retired", archived=["acme/retired"])
    measured = measure_owner("acme", [REPO], {"acme/retired": "kept for history"}, _owner(listed), NOW,
                             timedelta(days=1))
    assert measured.state == "attention"
    assert "acme/retired" in measured.detail


@pytest.mark.parametrize("read", [
    urllib.error.HTTPError("u", 502, "Not Found secret-host", Message(), None),
    RuntimeError("secret-host"),
    [],
])
def test_an_unreadable_or_empty_repository_list_is_unknown_and_does_not_hide_a_fault(
    read: object, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    stored: list[tuple[dict[str, object], str]]) -> None:
    def api(_method: str, path: str, _token: str) -> tuple[object, str]:
        if path.startswith("/orgs/"):
            if isinstance(read, Exception):
                raise read
            return read, ""
        return _get(_github(runs=_runs("FFF")))(path), ""

    config = f"{CONFIG}unwatched: {{}}\n"
    assert _run(monkeypatch, tmp_path, _github(), "--publish", config=config, api=api) == 1
    [(envelope, _)] = stored
    assert (envelope["status"], str(envelope["summary"]).startswith("0 of 2 ok")) == ("error", True)
    findings = cast("list[dict[str, str]]", envelope["findings"])
    assert {finding["key"] for finding in findings} == {"acme/*", "acme/widgets"}
    # The repository's own fault is still measured and published beside the unknown owner.
    assert "acme/widgets: nightly.yml failing" in str(envelope["summary"])
    assert "secret-host" not in str(envelope)


def test_without_the_key_the_organisation_is_not_asked_for_its_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stored: list[tuple[dict[str, object], str]]) -> None:
    asked: list[str] = []

    def api(method: str, path: str, token: str) -> tuple[object, str]:
        asked.append(path)
        return _get(_github())(path), ""

    assert _run(monkeypatch, tmp_path, _github(), "--publish", api=api) == 0
    assert not [path for path in asked if path.startswith("/orgs/")]
    [(envelope, _)] = stored
    assert str(envelope["summary"]).startswith("1 of 1 ok")


def test_an_empty_unwatched_mapping_adds_one_measurement_for_the_owner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stored: list[tuple[dict[str, object], str]]) -> None:
    replies = {**_github(), "/orgs/acme": _org(REPO, "acme/new-thing")}
    assert _run(monkeypatch, tmp_path, replies, "--publish", config=f"{CONFIG}unwatched: {{}}\n") == ATTENTION_EXIT
    [(envelope, _)] = stored
    assert str(envelope["summary"]).startswith("1 of 2 ok")
    assert "acme/new-thing" in str(envelope["summary"])
    assert set(_states("widgets")) == {"nightly.yml"}  # no row for the owner


def test_an_owner_with_everything_watched_is_ok_beside_a_watched_unwatched_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stored: list[tuple[dict[str, object], str]]) -> None:
    replies = {**_github(), "/orgs/acme": _org(REPO, "acme/experiments")}
    config = CONFIG + "unwatched:\n  Acme/Experiments: no schedules worth grading\n"
    assert _run(monkeypatch, tmp_path, replies, "--publish", config=config) == 0
    [(envelope, _)] = stored
    assert str(envelope["summary"]).startswith("2 of 2 ok")


@pytest.mark.parametrize("line", [
    "unwatched: {acme/widgets: a test fixture}",  # named in both lists
    "unwatched: {acme/widgets: '  '}",  # a reason with nothing in it
    "unwatched: {acme/widgets: 1}",  # not a text
    "unwatched: {other/thing: superseded}",  # an owner repositories does not name
    "unwatched: [acme/other]",  # not a mapping
    "unwatched: {top: reason}",  # not owner/name
])
def test_a_bad_unwatched_entry_stops_the_run_and_is_not_repeated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    stored: list[tuple[dict[str, object], str]], line: str) -> None:
    assert _run(monkeypatch, tmp_path, _github(), "--publish", config=f"{CONFIG}{line}\n") == 1
    printed = capsys.readouterr()
    assert json.loads(printed.out)["step"] == "config"
    assert "acme/widgets" not in printed.out + printed.err
    assert stored == []


def test_the_config_reads_an_unwatched_entry_by_owner_case_insensitively() -> None:
    config = Config.model_validate({
        "check_id": "workflow-health", "bucket": "example-bucket", "cadence_minutes": 60, "grace_minutes": 30,
        "repositories": {"ACME/Widgets": {}}, "unwatched": {"acme/playground": "experiment"}})
    assert config.unwatched == {"acme/playground": "experiment"}
