"""Each test is named for the wrong answer it prevents. Fixtures have GitHub's response shape and invented names."""

from __future__ import annotations

import base64
import urllib.error
from datetime import datetime, timedelta, timezone
from email.message import Message
from typing import cast

import pytest

from nousergon_lib import workflow_health
from nousergon_lib.workflow_health import Verdict, build_envelope, check_repo, main

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
REPO = "acme/widgets"
DAILY, WEEKLY, HOURLY = "17 6 * * *", "0 6 * * 1", "5 * * * *"


def _at(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat().replace("+00:00", "Z")


def _runs(conclusions: str, *, step: float = 1.0, newest: float = 0.2) -> list[dict[str, object]]:
    """Newest first: S success, F failure, T timed_out, C cancelled."""
    names = {"S": "success", "F": "failure", "T": "timed_out", "C": "cancelled"}
    return [{"id": i, "event": "schedule", "status": "completed", "conclusion": names[c],
             "created_at": _at(newest + i * step)} for i, c in enumerate(conclusions)]


def _text(cron: str) -> str:
    return f"name: Nightly\non:\n  schedule:\n    - cron: '{cron}'  # comment\njobs: {{}}\n"


RUNS = "/actions/workflows/7/runs?event=schedule&status=completed&per_page=10"


class FakeGitHub:
    def __init__(self, text: str, runs: list[dict[str, object]], *, state: str = "active", registered: bool = True,
                 changed: float = 100, missing: tuple[str, ...] = (), workflow_count: int | None = None,
                 run_count: int | None = None) -> None:
        workflow = {"id": 7, "name": "Nightly", "path": ".github/workflows/nightly.yml", "state": state,
                    "created_at": _at(400)}
        self.missing = missing
        self.routes: dict[str, object] = {
            "/actions/workflows?": {
                "total_count": int(registered) if workflow_count is None else workflow_count,
                "workflows": [workflow] if registered else []},
            "/contents/.github/workflows/nightly.yml": {
                "encoding": "base64", "content": base64.encodebytes(text.encode()).decode()},
            "/contents/.github/workflows": [
                {"path": ".github/workflows/nightly.yml", "type": "file"},
                {"path": ".github/workflows/README.md", "type": "file"}],
            RUNS: {"total_count": len(runs) if run_count is None else run_count, "workflow_runs": runs},
            "/commits?path=": [{"sha": "0" * 40, "commit": {"committer": {"name": "a", "date": _at(changed)}}}],
        }

    def __call__(self, path: str) -> object:
        route = max((r for r in self.routes if path.startswith(f"/repos/{REPO}{r}")), key=len)
        if route in self.missing:
            raise urllib.error.HTTPError(path, 404, "Not Found", Message(), None)
        return self.routes[route]


def _state(github: FakeGitHub) -> str:
    [verdict] = check_repo(REPO, github, NOW)
    return verdict.state


@pytest.mark.parametrize(("cron", "runs", "expected"), [
    pytest.param(DAILY, _runs("SFSSS"), "ok", id="one-recovered-flake-is-not-a-fault"),
    pytest.param(DAILY, _runs("FSSSS"), "ok", id="one-new-flake-is-not-a-fault"),
    pytest.param(DAILY, _runs("SSFFF"), "ok", id="a-repaired-workflow-clears"),
    pytest.param(DAILY, _runs("FTSSS"), "failing", id="a-timeout-counts-as-a-failure"),
    pytest.param(DAILY, _runs("SFFFF"), "failing", id="one-lucky-success-does-not-clear"),
    pytest.param(DAILY, _runs("F"), "failing", id="never-succeeded-is-failing-at-once"),
    pytest.param(WEEKLY, _runs("FSSS", step=7), "failing", id="a-weekly-failure-does-not-wait-a-week"),
    pytest.param(DAILY, _runs("CCCC"), "unknown", id="all-cancelled-is-not-healthy"),
    pytest.param(DAILY, _runs("SSS", newest=2.1), "stopped", id="green-but-no-longer-running"),
    pytest.param(HOURLY, _runs("SSS", newest=0.25), "ok", id="a-late-hourly-start-is-not-stopped"),
    pytest.param("0 6 * * MON-FRI", _runs("SSS", newest=5.9), "ok", id="named-weekdays-over-a-weekend"),
    pytest.param("0 8 1-3 * *", _runs("SSS", newest=30), "ok", id="days-of-the-month-gap-is-not-stopped"),
    pytest.param("0 8 1 */3 *", _runs("SSS", newest=80), "ok", id="a-quarterly-gap-is-not-stopped"),
    pytest.param(DAILY, [], "never_ran", id="zero-runs-is-not-zero-failures"),
])
def test_state_from_runs(cron: str, runs: list[dict[str, object]], expected: str) -> None:
    assert _state(FakeGitHub(_text(cron), runs)) == expected


def test_a_cron_added_to_an_old_workflow_is_not_reported_as_never_ran() -> None:
    assert _state(FakeGitHub(_text(DAILY), [], changed=1)) == "new"


@pytest.mark.parametrize(("state", "expected"), [
    ("disabled_inactivity", "stopped"), ("disabled_manually", "disabled"), ("something_new", "unknown")])
def test_a_schedule_github_switched_off_is_not_read_as_a_persons_choice(state: str, expected: str) -> None:
    assert _state(FakeGitHub(_text(DAILY), [], state=state)) == expected


@pytest.mark.parametrize("github", [
    pytest.param(FakeGitHub("on:\n  schedule:\n", []), id="schedule-without-a-cron"),
    pytest.param(FakeGitHub(_text("0 0 30 2 *"), []), id="cron-that-never-fires"),
    pytest.param(FakeGitHub(_text(DAILY), [], run_count=11), id="empty-run-page-but-runs-counted"),
    pytest.param(FakeGitHub(_text(DAILY), _runs("SSS"), run_count=158), id="short-run-page"),
    pytest.param(FakeGitHub(_text(DAILY), [{"event": "schedule", "status": "queued", "conclusion": None,
                                            "created_at": _at(0)}]), id="run-filter-ignored"),
    pytest.param(FakeGitHub(_text(DAILY), _runs("SSS"), workflow_count=101), id="short-workflow-listing"),
    pytest.param(FakeGitHub(_text(DAILY), [], registered=False, workflow_count=3), id="empty-workflow-listing"),
    pytest.param(FakeGitHub("on: [push", []), id="invalid-yaml"),
    pytest.param(FakeGitHub(_text(DAILY), [], registered=False), id="not-registered-at-github"),
    pytest.param(FakeGitHub(_text(DAILY), [], missing=("/contents/.github/workflows",)), id="files-hidden-from-token"),
    pytest.param(FakeGitHub(_text(DAILY), [], missing=(RUNS,)), id="runs-unreadable"),
])
def test_what_cannot_be_read_is_unknown_and_not_left_out(github: FakeGitHub) -> None:
    assert _state(github) == "unknown"


def test_a_repository_without_workflow_files_has_no_findings() -> None:
    assert check_repo(REPO, FakeGitHub("", [], registered=False, missing=("/contents/.github/workflows",)), NOW) == []


@pytest.mark.parametrize(("states", "status"), [
    ([], "error"), (["unknown"], "error"), (["ok", "unknown"], "attention"), (["ok", "disabled", "new"], "ok"),
    (["disabled"], "error"), (["disabled", "new"], "error"), (["stopped"], "attention")])
def test_the_envelope_is_never_green_over_something_unmeasured(states: list[workflow_health.State], status: str) -> None:
    verdicts = [Verdict(f"{REPO}/{i}.yml", state, "") for i, state in enumerate(states)]
    envelope = build_envelope(verdicts, check_id="c", cadence_minutes=60, now=NOW)
    assert envelope["status"] == status


def test_a_result_that_was_not_published_does_not_exit_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub(_text(DAILY), _runs("SSS"))
    monkeypatch.setenv("GH_TOKEN", "t")
    monkeypatch.setattr(workflow_health, "api_json", lambda _method, path, _token: (github(path), ""))
    monkeypatch.setattr(workflow_health, "check_repo", lambda repo, get, _now: check_repo(repo, get, NOW))
    sent: list[object] = []
    monkeypatch.setattr(workflow_health.fleet_check_result, "emit",
                        lambda _envelope, *, bucket: sent.append(bucket))
    assert main([REPO, "--cadence-minutes", "60", "--bucket", "example-bucket"]) == 2
    assert sent == ["example-bucket"]


def test_a_repository_with_more_workflows_than_one_page_is_read_to_the_end() -> None:
    github = FakeGitHub(_text(DAILY), _runs("SSS"))
    first = [{"id": n, "path": f"dynamic/{n}", "state": "active", "created_at": _at(9)} for n in range(100, 200)]
    last = cast("dict[str, object]", github.routes["/actions/workflows?"])["workflows"]
    github.routes["/actions/workflows?per_page=100&page=1"] = {"total_count": 101, "workflows": first}
    github.routes["/actions/workflows?per_page=100&page=2"] = {"total_count": 101, "workflows": last}
    assert _state(github) == "ok"


def test_a_directory_listing_at_githubs_cap_is_unknown() -> None:
    github = FakeGitHub(_text(DAILY), _runs("SSS"))
    github.routes["/contents/.github/workflows"] = [{"path": f"{n}.txt", "type": "file"} for n in range(1000)]
    assert _state(github) == "unknown"
