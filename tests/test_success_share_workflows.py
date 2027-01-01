"""The GitHub Actions side of ``success_share``, against a fake API.

Every answer is faked: a test that reaches the network is a test failure, not a slow pass.
"""

from __future__ import annotations

import base64
import urllib.parse
from datetime import date, datetime, timedelta, timezone

import pytest

from nousergon_lib import success_share
from nousergon_lib.success_share import Counts, Grade

T0 = datetime(2030, 3, 1, tzinfo=timezone.utc)
DAY = timedelta(days=1)
D0 = date(2030, 3, 1)
SCHEDULE = "on:\n  schedule:\n    - cron: '0 6 * * *'\n"


@pytest.fixture(autouse=True)
def _api_is_faked(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may fall through to the real GitHub client."""
    def refuse(*_args):
        raise AssertionError("the test did not replace api_json")

    monkeypatch.setattr(success_share, "api_json", refuse)


def _run_payload(
    number: int,
    created: datetime,
    *,
    conclusion: str | None = "success",
    status: str | None = None,
    attempt: int = 1,
    run_id: int | None = None,
) -> dict[str, object]:
    return {
        "id": number if run_id is None else run_id,
        "event": "schedule",
        "created_at": f"{created:%Y-%m-%dT%H:%M:%SZ}",
        "status": status if status is not None else ("completed" if conclusion is not None else "in_progress"),
        "conclusion": conclusion,
        "run_attempt": attempt,
    }


def _fake_api(monkeypatch: pytest.MonkeyPatch, answer) -> list[str]:
    calls: list[str] = []

    def api(method: str, path: str, token: str):
        assert method == "GET"
        assert token == "t"
        calls.append(path)
        return answer(path), ""

    monkeypatch.setattr(success_share, "api_json", api)
    return calls


def _page(path: str) -> int:
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
    return int(query["page"][0])


@pytest.mark.parametrize(("created", "accepted"), [
    (T0, True),
    (T0 - timedelta(seconds=1), False),
    (T0 + DAY, False),
])
def test_workflow_runs_accepts_only_runs_inside_the_days_asked_for(monkeypatch, created, accepted):
    run = _run_payload(1, created)
    _fake_api(monkeypatch, lambda _path: {"total_count": 1, "workflow_runs": [run]})
    if accepted:
        found = success_share._workflow_runs("acme/widgets", "links.yml", T0, T0 + DAY, "t")
        assert [item.id for item in found] == [1]
    else:
        with pytest.raises(ValueError, match="own count"):
            success_share._workflow_runs("acme/widgets", "links.yml", T0, T0 + DAY, "t")


@pytest.mark.parametrize(("pages", "wanted"), [
    ({1: [_run_payload(1, T0 + 7 * timedelta(hours=1))]}, [1]),
    ({1: [_run_payload(1, T0 + 7 * timedelta(hours=1)), _run_payload(2, T0 + 8 * timedelta(hours=1))],
      2: [_run_payload(3, T0 + 9 * timedelta(hours=1))]}, [1, 2, 3]),
], ids=["stops-when-every-run-was-read", "reads-the-second-page"])
def test_workflow_runs_reads_every_page_and_stops_when_it_has_every_run(monkeypatch, pages, wanted):
    requested: list[int] = []

    def answer(path: str):
        page = _page(path)
        requested.append(page)
        assert page in pages, f"asked for page {page} after every run was read"
        return {"total_count": len(wanted), "workflow_runs": pages[page]}

    _fake_api(monkeypatch, answer)
    found = success_share._workflow_runs("acme/widgets", "links.yml", T0, T0 + DAY, "t")
    assert sorted(item.id for item in found) == wanted
    assert requested == sorted(pages)


def test_attempts_returns_every_attempt_oldest_first(monkeypatch):
    latest = success_share._WorkflowRun.model_validate(_run_payload(5, T0 + 7 * timedelta(hours=1), attempt=2, conclusion="failure"))
    earlier = _run_payload(5, T0 + 7 * timedelta(hours=1), attempt=1)
    _fake_api(monkeypatch, lambda _path: earlier)
    found = success_share._attempts("acme/widgets", latest, "t")
    assert [(item.id, item.run_attempt) for item in found] == [(5, 1), (5, 2)]


@pytest.mark.parametrize("answer", [
    _run_payload(6, T0 + 7 * timedelta(hours=1), attempt=1),
    _run_payload(5, T0 + 7 * timedelta(hours=1), attempt=2),
], ids=["another-run", "another-attempt"])
def test_attempts_refuses_another_run_or_another_attempt(monkeypatch, answer):
    latest = success_share._WorkflowRun.model_validate(_run_payload(5, T0 + 7 * timedelta(hours=1), attempt=2))
    _fake_api(monkeypatch, lambda _path: answer)
    with pytest.raises(ValueError, match="another attempt"):
        success_share._attempts("acme/widgets", latest, "t")


@pytest.mark.parametrize(("status", "conclusion", "outcome"), [
    ("queued", None, None),
    ("in_progress", None, None),
    ("completed", "success", "good"),
    ("completed", "skipped", "skipped"),
    ("completed", "failure", "bad"),
    ("completed", "cancelled", "bad"),
])
def test_outcome_counts_only_finished_runs(status, conclusion, outcome):
    attempt = success_share._WorkflowRun.model_validate(
        _run_payload(1, T0 + 7 * timedelta(hours=1), status=status, conclusion=conclusion))
    assert success_share._outcome(attempt) == outcome


def test_workflow_days_refuses_a_workflow_without_a_schedule(monkeypatch):
    def answer(path: str):
        if "/contents/" in path:
            content = base64.b64encode(b"on:\n  push:\n").decode()
            return {"content": content, "encoding": "base64"}
        return {"total_count": 0, "workflow_runs": []}

    _fake_api(monkeypatch, answer)
    with pytest.raises(ValueError, match="no schedule"):
        success_share.workflow_days("acme/widgets", "links.yml", T0, T0 + DAY, "t")


def _schedule_only(monkeypatch, text: str) -> None:
    content = base64.b64encode(text.encode()).decode()
    _fake_api(monkeypatch, lambda path: {"content": content, "encoding": "base64"} if "/contents/" in path
              else {"total_count": 0, "workflow_runs": []})


def test_a_run_due_near_midnight_in_another_timezone_counts_for_the_wrong_day(monkeypatch):
    """23:30 in Los Angeles is the next UTC day, both before and after the clocks go forward on 10 March 2030."""
    _schedule_only(monkeypatch, "on:\n  schedule:\n    - {cron: '30 23 8-11 3 *', timezone: America/Los_Angeles}\n")
    schedule, days = success_share.workflow_days(
        "acme/widgets", "links.yml", T0 + 7 * DAY, T0 + 13 * DAY, "t")
    assert schedule == "30 23 8-11 3 * America/Los_Angeles"
    assert {day.day: counts.due for day, counts in days.items()} == {8: 0, 9: 1, 10: 1, 11: 1, 12: 1, 13: 0}


def test_two_schedules_in_different_timezones_are_both_counted_within_the_window(monkeypatch):
    _schedule_only(monkeypatch, "on:\n  schedule:\n    - {cron: '0 0 * * *', timezone: Asia/Tokyo}\n    - cron: '0 0 * * *'\n")
    schedule, days = success_share.workflow_days("acme/widgets", "links.yml", T0, T0 + 2 * DAY, "t")
    assert schedule == "0 0 * * *; 0 0 * * * Asia/Tokyo"
    assert days == {D0: Counts(due=2), D0 + DAY: Counts(due=2)}


@pytest.mark.parametrize("text", [
    "on:\n  schedule:\n", "on:\n  schedule:\n    - cron: '0 7 * * *\n",
    "on:\n  schedule:\n    - {cron: '0 7 * * *', timezone: Mars/Olympus}\n",
])
def test_a_schedule_that_cannot_be_read_counts_as_nothing_due(monkeypatch, text):
    _schedule_only(monkeypatch, text)
    with pytest.raises(ValueError, match="without a cron|not readable YAML|unknown timezone"):
        success_share.workflow_days("acme/widgets", "links.yml", T0, T0 + DAY, "t")


def test_a_skipped_run_takes_one_off_the_runs_due_that_day(monkeypatch):
    run = _run_payload(1, T0 + 7 * timedelta(hours=1), conclusion="skipped")

    def answer(path: str):
        if "/contents/" in path:
            content = base64.b64encode(SCHEDULE.encode()).decode()
            return {"content": content, "encoding": "base64"}
        assert "/attempts/" not in path
        return {"total_count": 1, "workflow_runs": [run]}

    _fake_api(monkeypatch, answer)
    schedule, days = success_share.workflow_days("acme/widgets", "links.yml", T0, T0 + DAY, "t")
    assert schedule == "0 6 * * *"
    assert days == {D0: Counts()}


def test_describe_names_no_run_yet_and_only_reports_unmeasured_days_when_there_are_some():
    assert success_share._describe(Grade("unknown", None, 0, 0, 0, 0, 0), 0.99, "web") == (
        "no run found yet; owner web")
    complete = success_share._describe(Grade("ok", 99.0, 99, 1, 0, 0, 0), 0.99, "web")
    assert complete == (
        "99% of 100 finished correctly, target 99%: 1 failed, 0 without a result, 0 needed a rerun; owner web")
    missing = success_share._describe(Grade("unknown", 99.0, 99, 1, 0, 0, 2), 0.99, "web")
    assert missing == (
        "99% of 100 finished correctly, target 99%: 1 failed, 0 without a result, 0 needed a rerun, "
        "2 days not measured; owner web")


def _config(**changes):
    data = {
        "check_id": "success-share",
        "bucket": "example-bucket",
        "cadence_minutes": 1440,
        "grace_minutes": 60,
        "target": 0.99,
        "components": {"report": {"owner": "reports", "timer": "report.timer"}},
    }
    data.update(changes)
    return data


@pytest.mark.parametrize(("changes", "match"), [
    ({"components": {"links": {"owner": "web", "repository": "acme/widgets"}}}, "name either"),
    ({"components": {"links": {"owner": "web", "workflow": "links.yml"}}}, "name either"),
    ({"components": {"links": {"owner": "web", "timer": "links.timer", "repository": "acme/widgets"}}}, "name either"),
    ({"components": {"links": {"owner": "web", "timer": "links.timer", "workflow": "links.yml"}}}, "name either"),
    ({"not_counted": {"one.timer": "runs once, by hand"}}, "not_counted needs releases"),
    ({"components": {success_share.UNDECLARED: {"owner": "ops", "timer": "report.timer"}}}, "may not be named"),
], ids=["repository-without-workflow", "workflow-without-repository", "timer-and-repository", "timer-and-workflow",
        "not-counted-without-releases", "reserved-component-name"])
def test_config_refuses_half_a_workflow_or_an_unexplained_exception(changes, match):
    with pytest.raises(ValueError, match=match):
        success_share.Config.model_validate(_config(**changes))
