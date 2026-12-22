"""Each test is named for the wrong answer it prevents. Fixtures have GitHub's response shape and invented names."""

from __future__ import annotations

import base64
import copy
import json
import urllib.error
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
from typing import cast

import pytest

from nousergon_lib import run_check, workflow_health
from nousergon_lib.github_http import GitHubRateLimitFault
from nousergon_lib.workflow_health import Repository, main, measure_repository

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
REPO = "acme/widgets"
FILE = ".github/workflows/nightly.yml"
DAILY, WEEKLY, HOURLY = "17 6 * * *", "0 6 * * 1", "5 * * * *"
RUNS = "/actions/workflows/7/runs?event=schedule&status=completed&per_page=10&exclude_pull_requests=true"
LIST, TREE, TEXT, COMMITS = ("/actions/workflows?per_page=100&page=1", "/git/trees/HEAD:.github/workflows",
                             f"/contents/{FILE}", f"/commits?path={FILE}&per_page=1")


def _at(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat().replace("+00:00", "Z")


def _runs(conclusions: str, *, step: float = 1.0, newest: float = 0.2) -> dict[str, object]:
    """Newest first: S success, F failure, T timed_out, C cancelled."""
    names = {"S": "success", "F": "failure", "T": "timed_out", "C": "cancelled"}
    return {"total_count": len(conclusions), "workflow_runs": [
        {"id": i, "event": "schedule", "status": "completed", "conclusion": names[c], "created_at": _at(newest + i * step)}
        for i, c in enumerate(conclusions)]}


def _file(text: str) -> dict[str, object]:
    raw = text.encode()
    return {"type": "file", "encoding": "base64", "size": len(raw), "content": base64.encodebytes(raw).decode()}


def _scheduled(cron: str) -> dict[str, object]:
    return _file(f"name: Nightly\non:\n  schedule:\n    - cron: '{cron}'  # comment\njobs: {{}}\n")


def _workflow(**changes: object) -> dict[str, object]:
    return {"id": 7, "name": "Nightly", "path": FILE, "state": "active", "created_at": _at(400), **changes}


Replies = dict[str, object]


def _github(cron: str = DAILY, runs: dict[str, object] | None = None, **changes: object) -> Replies:
    return {
        LIST: {"total_count": 1, "workflows": [_workflow(**changes)]},
        TREE: {"sha": "0" * 40, "truncated": False, "tree": [
            {"path": "nightly.yml", "type": "blob"}, {"path": "README.md", "type": "blob"}]},
        TEXT: _scheduled(cron),
        RUNS: _runs("SSS") if runs is None else runs,
        COMMITS: [{"sha": "0" * 40, "commit": {"committer": {"name": "a", "date": _at(100)}}}],
    }


def _get(replies: Replies) -> Callable[[str], object]:
    def get(path: str) -> object:
        reply = replies.get(path.removeprefix(f"/repos/{REPO}"))
        if reply is None:
            raise urllib.error.HTTPError(path, 404, "Not Found secret-host", Message(), None)
        if isinstance(reply, Exception):
            raise reply
        return copy.deepcopy(reply)
    return get


def _measure(replies: Replies, **known: date) -> run_check.Measurement:
    settings = Repository(known_failing={f"{name}.yml": until for name, until in known.items()})
    return measure_repository(REPO, settings, _get(replies), NOW, timedelta(days=1))


@pytest.mark.parametrize(("cron", "runs", "state", "reported"), [
    pytest.param(DAILY, _runs("SFSSS"), "ok", "1 ok", id="one-recovered-flake-is-not-a-fault"),
    pytest.param(DAILY, _runs("FSSSS"), "ok", "1 ok", id="one-new-flake-is-not-a-fault"),
    pytest.param(DAILY, _runs("SSFFF"), "ok", "1 ok", id="a-repaired-workflow-clears"),
    pytest.param(DAILY, _runs("FTSSS"), "attention", "nightly.yml failing", id="a-timeout-counts-as-a-failure"),
    pytest.param(DAILY, _runs("SFFFF"), "attention", "nightly.yml failing", id="one-lucky-success-does-not-clear"),
    pytest.param(DAILY, _runs("F"), "attention", "nightly.yml failing", id="never-succeeded-is-failing-at-once"),
    pytest.param(WEEKLY, _runs("FSSS", step=7), "attention", "nightly.yml failing", id="a-weekly-failure-does-not-wait"),
    pytest.param(DAILY, _runs("CCCC"), "unknown", "nightly.yml unknown", id="all-cancelled-is-not-healthy"),
    pytest.param(WEEKLY, _runs("CCCCCCCCCS", step=7), "unknown", "nightly.yml unknown", id="an-old-success-behind-cancelled-runs"),
    pytest.param(DAILY, _runs("CCFS"), "unknown", "nightly.yml unknown", id="an-old-failure-behind-cancelled-runs"),
    pytest.param(DAILY, _runs("SSS", newest=2.1), "attention", "nightly.yml stopped", id="green-but-no-longer-running"),
    pytest.param(HOURLY, _runs("SSS", newest=0.25), "ok", "1 ok", id="a-late-hourly-start-is-not-stopped"),
    pytest.param("0 6 * * MON-FRI", _runs("SSS", newest=5.9), "ok", "1 ok", id="named-weekdays-over-a-weekend"),
    pytest.param("0 8 1-3 * *", _runs("SSS", newest=30), "ok", "1 ok", id="days-of-the-month-gap-is-not-stopped"),
    pytest.param(DAILY, _runs(""), "attention", "nightly.yml never_ran", id="zero-runs-is-not-zero-failures"),
])
def test_state_from_runs(cron: str, runs: dict[str, object], state: str, reported: str) -> None:
    measured = _measure(_github(cron, runs))
    assert (measured.state, reported in measured.detail) == (state, True), measured.detail


@pytest.mark.parametrize(("state", "expected"), [
    ("disabled_inactivity", "attention"), ("disabled_manually", "unknown"), ("something_new", "unknown")])
def test_a_schedule_github_switched_off_is_not_read_as_a_persons_choice(state: str, expected: str) -> None:
    measured = _measure(_github(state=state))
    assert measured.state == expected
    assert "something_new" not in measured.detail


def test_a_disabled_or_new_workflow_is_reported_beside_a_healthy_one_without_a_fault() -> None:
    replies = _github()
    other = ".github/workflows/other.yml"
    replies[LIST] = {"total_count": 2, "workflows": [_workflow(), _workflow(id=8, path=other, state="disabled_manually")]}
    cast("list[object]", cast("dict[str, object]", replies[TREE])["tree"]).append({"path": "other.yml", "type": "blob"})
    replies[f"/contents/{other}"] = _scheduled(DAILY)
    measured = _measure(replies)
    assert measured.state == "ok"
    assert "other.yml disabled" in measured.detail


@pytest.mark.parametrize("changed", [{"committed": 1, "registered": 400}, {"committed": 30, "registered": 1}])
def test_a_schedule_merged_yesterday_is_not_reported_as_never_ran(changed: dict[str, float]) -> None:
    replies = _github(runs=_runs(""), created_at=_at(changed["registered"]))
    replies[COMMITS] = [{"commit": {"committer": {"date": _at(changed["committed"])}}}]
    assert "nightly.yml new" in _measure(replies).detail


@pytest.mark.parametrize(("runs", "until", "state"), [
    pytest.param(_runs("FFF"), NOW.date(), "ok", id="accepted-through-its-last-day"),
    pytest.param(_runs("FFF"), NOW.date() - timedelta(days=1), "attention", id="a-fault-again-after-it"),
    pytest.param(_runs("FFF", newest=9), NOW.date(), "attention", id="stopping-is-not-the-declared-failure"),
    pytest.param(_runs("CCC"), NOW.date(), "unknown", id="unreadable-is-not-the-declared-failure"),
])
def test_a_declared_failure_hides_only_that_failure_and_only_until_its_date(
    runs: dict[str, object], until: date, state: str) -> None:
    assert _measure(_github(runs=runs), nightly=until).state == state


@pytest.mark.parametrize("name", ["nightyl", "README"])
def test_a_declared_failure_for_a_workflow_that_does_not_exist_is_not_ignored(name: str) -> None:
    measured = _measure(_github(), **{name: NOW.date()})
    assert (measured.state, f"{name}.yml" in measured.detail) == ("unknown", True)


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
    pytest.param(_changed(RUNS, total_count=158), id="short-run-page"),
    pytest.param({**_github(), RUNS: {"total_count": 11, "workflow_runs": []}}, id="empty-run-page-but-runs-counted"),
    pytest.param({**_github(), RUNS: {"total_count": True, "workflow_runs": _runs("S")["workflow_runs"]}}, id="true-is-not-1"),
    pytest.param(_github(runs=_runs("SSS", newest=-2)), id="a-run-in-the-future"),
    pytest.param(_changed(LIST, total_count=101), id="workflow-list-shorter-than-its-count"),
    pytest.param(_changed(LIST, total_count=3, workflows=[]), id="empty-workflow-list"),
    pytest.param(_changed(LIST, total_count=0, workflows=[]), id="not-registered-at-github"),
    pytest.param(_changed(LIST, total_count=2, workflows=[_workflow(), _workflow(id=8)]), id="two-workflows-for-one-file"),
    pytest.param({**_github(), RUNS: None}, id="runs-unreadable"),
    pytest.param({**_github(), TREE: None}, id="files-hidden-from-the-token"),
    pytest.param({**_github(), RUNS: GitHubRateLimitFault("u", 403, "m", Message(), None)}, id="rate-limited"),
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
UNUSED = {"id", "name", "sha"}


@pytest.mark.parametrize("runs", [_runs("FFF"), _runs("")])
def test_no_missing_reply_field_makes_a_fault_look_healthy(runs: dict[str, object]) -> None:
    faulty = _github(runs=runs)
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
    replies[LIST] = {"total_count": 101, "workflows": first}
    replies["/actions/workflows?per_page=100&page=2"] = {"total_count": 101, "workflows": [_workflow()]}
    assert _measure(replies).state == "ok"


CONFIG = "check_id: workflow-health\nbucket: example-bucket\ncadence_minutes: 60\ngrace_minutes: 30\nrepositories:\n  acme/widgets: {}\n"


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> list[tuple[dict[str, object], str]]:
    records: list[tuple[dict[str, object], str]] = []

    def emit(envelope: dict[str, object], *, bucket: str) -> str:
        records.append((envelope, bucket))
        return "s3://stored"

    monkeypatch.setattr(run_check, "emit", emit)
    monkeypatch.setenv("GH_TOKEN", "t")
    return records


def _run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, replies: Replies, *flags: str, config: str = CONFIG) -> int:
    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
            return NOW

    monkeypatch.setattr(workflow_health, "datetime", Clock)
    monkeypatch.setattr(run_check, "datetime", Clock)
    monkeypatch.setattr(workflow_health, "api_json", lambda _method, path, _token: (_get(replies)(path), ""))
    path = tmp_path / "config.yaml"
    path.write_text(config)
    return main(["--config", str(path), *flags])


@pytest.mark.parametrize(("replies", "status", "code"), [
    (_github(), "ok", 0), (_github(runs=_runs("FFF")), "attention", 1), ({}, "error", 1)])
def test_only_a_published_ok_exits_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stored: list[tuple[dict[str, object], str]],
    replies: Replies, status: str, code: int) -> None:
    assert _run(monkeypatch, tmp_path, replies, "--publish") == code
    [(envelope, bucket)] = stored
    assert (envelope["status"], bucket) == (status, "example-bucket")


def test_a_run_without_publish_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stored: list[tuple[dict[str, object], str]]) -> None:
    assert _run(monkeypatch, tmp_path, _github()) == 1
    assert stored == []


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
