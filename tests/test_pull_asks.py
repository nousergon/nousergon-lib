"""The owner's list and its verdict, with GitHub REST replies and a bucket in moto."""

from __future__ import annotations

import json
import urllib.error
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from email.message import Message
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from nousergon_lib import pull_asks
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV
from nousergon_lib.github_http import GitHubApiFault

BUCKET = "example-bucket"
ARGS = ["--owner", "acme", "--label", "ask:merge", "--reviewer", "reviewer", "--bucket", BUCKET,
        "--cadence-minutes", "60", "--grace-minutes", "30", "--publish"]
SHA = "a" * 40
REPO = "/repos/acme/widgets"
RUNS = f"{REPO}/actions/runs"
PULL = f"{REPO}/pulls/1"
URL = "https://github.com/acme/widgets"
SINCE = "2026-01-02T00:00:00Z"
SAY = "A wrong price stops the order."
MERGE = f"Your step: {SAY}"
DECIDE = "Decide which prices count, so that the report can go out."
Replies = dict[str, Any]


def ran(number: int, conclusion: str | None, name: str = "build") -> Replies:
    return {"id": number, "workflow_id": len(name), "name": name, "status": "completed" if conclusion else "in_progress",
            "conclusion": conclusion}


def add_pull(replies: Replies, number: int, **changes: object) -> None:
    replies["/search/issues"].append({"repository_url": f"https://api.github.com{REPO}", "number": number})
    path = f"{REPO}/pulls/{number}"
    replies[path] = {"title": "Change", "body": MERGE, "html_url": f"{URL}/pull/{number}", "head": {"sha": SHA},
                     "draft": False, "mergeable": True, "mergeable_state": "clean", "state": "open", "labels": [{"name": "ask:merge"}], **changes}
    replies[f"{path}/reviews"] = [{"user": {"login": "reviewer"}, "state": "APPROVED", "commit_id": SHA}]
    replies[f"{REPO}/issues/{number}/events"] = [
        {"event": "labeled", "label": {"name": "ask:merge"}, "created_at": SINCE}]


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> Iterator[Replies]:
    replies: Replies = {"/users/acme": {"type": "Organization"}, "/search/issues": [], RUNS: []}
    add_pull(replies, 1)

    def api(method: str, path: str, token: str) -> tuple[object, str]:
        assert method == "GET" and token == "t"
        url = urlsplit(path)
        if url.path not in replies:
            raise urllib.error.HTTPError(path, 403, "secret text", Message(), None)
        data = replies[url.path]
        if not url.query:
            return data, ""
        query = parse_qs(url.query)
        size = int(query["per_page"][0])
        first = (int(query.get("page", ["1"])[0]) - 1) * size
        rows = data[first:first + size]
        link = '<next>; rel="next"' if first + size < len(data) else ""
        if url.path == "/search/issues":
            scope = f"{replies.get('scope', 'org')}:acme is:pr is:open"
            if query["q"] == [f'{scope} draft:false -label:"ask:merge" ("Merge: Brian" OR "Merge: owner") in:body']:
                unlabelled = replies.get("unlabelled", [])
                return {"items": unlabelled, "total_count": len(unlabelled), "incomplete_results": replies.get("half", False)}, ""
            assert query["q"] == [f'{scope} label:"ask:merge"']
            return {"items": rows, "total_count": len(data), "incomplete_results": replies.get("partial", False)}, link
        if url.path == RUNS:
            assert query["head_sha"] == [SHA]
            return {"workflow_runs": data[:size], "total_count": len(data)}, link
        return rows, link

    monkeypatch.setattr(pull_asks, "api_json", api)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket=BUCKET)
        yield replies


def published(name: str) -> Replies:
    key = f"ops/checks/pull-asks/{name}.json"
    return json.loads(boto3.client("s3").get_object(Bucket=BUCKET, Key=key)["Body"].read())


def test_the_list_fails_while_github_still_works_out_whether_a_pull_can_merge(
        github: Replies, monkeypatch: pytest.MonkeyPatch) -> None:
    github[PULL].update(mergeable=None, mergeable_state="unknown")
    monkeypatch.setattr(pull_asks.time, "sleep",
                        lambda _seconds: github[PULL].update(mergeable=True, mergeable_state="clean"))
    assert pull_asks.main(ARGS) == 0
    assert [row["item"] for row in published("rows")["rows"]] == ["widgets#1"]


@pytest.mark.parametrize(("changes", "reason"), [
    ({"draft": True, "mergeable_state": "draft"}, "draft"),
    ({"mergeable": False, "mergeable_state": "dirty"}, "conflict"),
    ({"mergeable_state": "behind"}, "checks"),
    ({"mergeable_state": "blocked"}, "checks"),
    ({}, "missing review"),
])
def test_an_ask_that_cannot_be_merged_gets_a_row_or_the_wrong_reason(
        github: Replies, changes: Replies, reason: str) -> None:
    github[PULL].update(changes)
    github[f"{PULL}/reviews"] = []
    assert pull_asks.main(ARGS) == (0 if reason == "draft" else 3)
    assert published("rows")["rows"] == []
    assert f"1 {reason}" in published("latest")["summary"]


def test_an_approval_of_an_older_version_counts_as_a_review(github: Replies) -> None:
    github[f"{PULL}/reviews"][0]["commit_id"] = "b" * 40
    assert pull_asks.main(ARGS) == 3
    assert published("rows")["rows"] == []
    assert "1 missing review" in published("latest")["summary"]


def test_the_owner_gets_a_button_that_github_refuses(github: Replies) -> None:
    github[RUNS] = [ran(1, "success"), ran(123, "failure", "principles")]
    github[PULL]["mergeable_state"] = "blocked"
    github[PULL]["body"] = "Intro\r\n## Why\r\nThis helps.\r\n\r\nMore.\r\n## How\r\n" + MERGE
    assert pull_asks.main(ARGS) == 0
    command = (f"gh pr comment 1 --repo acme/widgets --body 'approve {SHA}' && gh run rerun 123 --repo acme/widgets --failed"
               " && gh run watch 123 --repo acme/widgets --exit-status"
               f" && gh pr merge 1 --repo acme/widgets --match-head-commit {SHA}")
    assert published("rows")["rows"] == [
        {"kind": "merge", "item": "widgets#1", "url": f"{URL}/pull/1", "title": "Change", "say": SAY, "holds": None, "link": None,
         "why": "This helps.\n\nMore.", "step": "command", "command": command, "since": SINCE,
         "starts": None, "done": None, "agent": False, "back": None}]
    assert published("latest")["findings"] == []


def test_a_hidden_comment_or_a_long_text_fills_the_reason(github: Replies) -> None:
    github[PULL]["labels"].append({"name": "complexity:low"})
    del github[f"{PULL}/reviews"]
    github[PULL]["body"] = "<!-- hidden\ncomment -->\n_Requested by A_\n\n" + "a" * 601 + "\n\nSecond.\n" + MERGE
    assert pull_asks.main(ARGS) == 0
    row, = published("rows")["rows"]
    assert (row["step"], row["why"]) == ("button", "a" * 600)
    assert row["command"] == f"gh pr merge 1 --repo acme/widgets --match-head-commit {SHA}"


def test_the_longest_wait_is_lost_on_page_two_or_a_readded_label_jumps_the_queue(github: Replies) -> None:
    for number in range(2, 101):
        add_pull(github, number, draft=True)
    add_pull(github, 101)
    github[f"{REPO}/issues/1/events"] *= 100
    github[f"{REPO}/issues/1/events"].append(
        {"event": "labeled", "label": {"name": "ask:merge"}, "created_at": "2026-01-03T00:00:00Z"})
    assert pull_asks.main(ARGS) == 0
    assert [row["item"] for row in published("rows")["rows"]] == ["widgets#101", "widgets#1"]


def test_a_repository_that_cannot_be_read_empties_the_list(github: Replies, capsys: pytest.CaptureFixture[str]) -> None:
    assert pull_asks.main(ARGS) == 0
    before = published("rows")
    github["/search/issues"].append({"repository_url": "https://api.github.com/repos/acme/locked", "number": 2})
    assert pull_asks.main(ARGS) == 1
    assert published("rows") == before
    record = published("latest")
    assert record["status"] == "error" and record["findings"][0]["key"] == "acme"
    assert "secret" not in json.dumps(record) + capsys.readouterr().out


def test_an_incomplete_search_publishes_an_empty_list(github: Replies) -> None:
    assert pull_asks.main(ARGS) == 0
    before = published("rows")
    github["/search/issues"] = []
    github["partial"] = True
    assert pull_asks.main(ARGS) == 1
    assert published("rows") == before


@pytest.mark.parametrize("runs", [
    [ran(2, "failure", "principles"), ran(3, "failure")],
    [ran(2, "failure", "principles"), ran(3, None)],
    [ran(2, "failure", "principles"), ran(3, "cancelled", "principles")],
    [ran(2, "skipped"), ran(1, "failure")],
])
def test_a_principles_failure_or_a_skipped_rerun_excuses_an_unfinished_or_failed_run(
        github: Replies, runs: list[Replies]) -> None:
    github[PULL]["mergeable_state"] = "blocked"
    github[RUNS] = runs
    assert pull_asks.main(ARGS) == 3
    assert published("rows")["rows"] == []
    assert "1 checks" in published("latest")["summary"]


@pytest.mark.parametrize(("state", "rows"), [("blocked", 1), ("unstable", 0)])
def test_a_pull_that_waits_for_the_owners_approval_is_lost_or_a_red_status_is_called_ready(
        github: Replies, state: str, rows: int) -> None:
    github[PULL]["mergeable_state"] = state
    github[RUNS] = [ran(1, "failure"), ran(2, "success")]
    assert pull_asks.main(ARGS) == (0 if rows else 3)
    assert len(published("rows")["rows"]) == rows


def test_a_complete_empty_search_keeps_yesterdays_asks(github: Replies) -> None:
    assert pull_asks.main(ARGS) == 0
    finish(github, 1, 1, "pull", pull_request={"merged_at": None})
    github["/search/issues"] = []
    assert pull_asks.main(ARGS) == 0
    assert published("rows")["rows"] == []


@pytest.mark.parametrize("fault", ["removed label", "wrong pull"])
def test_an_inconsistent_github_reply_replaces_good_rows(github: Replies, fault: str) -> None:
    assert pull_asks.main(ARGS) == 0
    before = published("rows")
    if fault == "removed label":
        github[f"{REPO}/issues/1/events"].append(
            {"event": "unlabeled", "label": {"name": "ask:merge"}, "created_at": "2026-01-03T00:00:00Z"})
    else:
        github[PULL]["html_url"] = f"{URL}/pull/2"
    assert pull_asks.main(ARGS) == 1
    assert published("latest")["status"] == "error"
    assert published("rows") == before


def test_a_rejected_owner_leaks_into_the_record_or_exit_text(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        pull_asks.main([*ARGS, "--owner", "secret/value"])
    captured = capsys.readouterr()
    assert "secret" not in captured.err + captured.out


def test_personal_repositories_disappear_from_an_organization_search(github: Replies) -> None:
    github["/users/acme"]["type"] = "User"
    github["scope"] = "user"
    assert pull_asks.main(ARGS) == 0
    assert len(published("rows")["rows"]) == 1


@pytest.mark.parametrize("gone", ["/users/acme", RUNS])
def test_an_unreadable_merge_requirement_clears_the_list(github: Replies, gone: str) -> None:
    assert pull_asks.main(ARGS) == 0
    before = published("rows")
    github[PULL]["mergeable_state"] = "blocked"
    del github[gone]
    assert pull_asks.main(ARGS) == 1
    assert published("rows") == before
    assert "HTTPError 403 at" in published("latest")["summary"]


WITH_ASKS = [*ARGS, "--with-asks", "issues"]
ASK = {"repo": "acme/widgets", "number": 7, "title": "Decide", "outcome": "UNMET", "due": None}


def put_asks(now: datetime, rows: list[Replies], source: str = "issues") -> None:
    body = json.dumps({"generated_utc": now.isoformat(), "rows": rows})
    boto3.client("s3").put_object(Bucket=BUCKET, Key=f"ops/checks/{source}/rows.json", Body=body)


def add_issue(replies: Replies, number: int, body: str | None = f"Your step: {DECIDE}", *, created: str = SINCE) -> None:
    replies[f"{REPO}/issues/{number}"] = {
        "body": body, "created_at": created, "labels": [{"name": "gate:operator"}]}


def fail_step(github: Replies, number: int, at: datetime) -> None:
    path = f"{REPO}/issues/{number}"
    label = {"name": "step-failed"}
    github[PULL if number == 1 else path]["labels"].append(label)
    github.setdefault(f"{path}/events", []).append({"event": "labeled", "label": label, "created_at": at.isoformat()})


def test_a_failed_step_returns_to_the_owner_before_repair_or_without_the_explanation(github: Replies) -> None:
    now = datetime.now(UTC)
    repair = "The script used the wrong sign-in."
    add_issue(github, 7, f"Your step: Make the new key.\r\nRepaired: {repair}\nYour command: bash keys.sh")
    put_asks(now, [ASK])
    fail_step(github, 7, now)
    assert pull_asks.main(WITH_ASKS) == 0
    row = published("rows")["rows"][-1]
    assert (row["agent"], row["back"], row["say"], row["command"]) == (True, None, "Make the new key.", "bash keys.sh")
    github[f"{REPO}/issues/7"]["labels"].pop()
    assert pull_asks.main(WITH_ASKS) == 0
    assert published("rows")["rows"][-1] == {**row, "agent": False, "back": repair}


@pytest.mark.parametrize(("hours", "state"), [(23, "ok"), (24, "ok"), (25, "attention")])
def test_a_failed_step_is_charged_to_the_owner_or_waits_unseen(github: Replies, hours: int, state: str) -> None:
    now = datetime.now(UTC)
    add_issue(github, 7, None)
    put_asks(now, [ASK])
    fail_step(github, 7, now - timedelta(hours=hours))
    result, = pull_asks.measure("acme", "ask:merge", "reviewer", BUCKET, "pull-asks", True, now, "issues")
    assert result.state == state
    assert "0 asks, 0 later, 1 ready, 1 with an agent" in result.detail
    assert "without a sentence" not in result.detail
    assert ("widgets#7" in result.detail) is (state == "attention")


def test_a_relabelled_merge_loses_its_command_or_keeps_the_old_alarm(github: Replies) -> None:
    now = datetime.now(UTC)
    fail_step(github, 1, now - timedelta(days=2))
    events = github[f"{REPO}/issues/1/events"]
    events.append({**events[-1], "event": "unlabeled", "created_at": (now - timedelta(hours=2)).isoformat()})
    events.append({**events[-1], "event": "labeled", "created_at": (now - timedelta(hours=1)).isoformat()})
    assert pull_asks.main(ARGS) == 0
    row, = published("rows")["rows"]
    assert row["agent"] and row["since"] == SINCE
    assert "0 ready, 1 with an agent" in published("latest")["summary"]
    assert row["command"] == f"gh pr merge 1 --repo acme/widgets --match-head-commit {SHA}"


def test_an_unreadable_failure_event_overwrites_the_last_list(github: Replies) -> None:
    now = datetime.now(UTC)
    add_issue(github, 7)
    put_asks(now, [ASK])
    assert pull_asks.main(WITH_ASKS) == 0
    before = published("rows")
    fail_step(github, 7, now)
    del github[f"{REPO}/issues/7/events"]
    assert pull_asks.main(WITH_ASKS) == 1
    assert published("rows") == before


@pytest.mark.parametrize("source", [None, "issues"])
def test_a_merge_is_ready_before_pacific_midnight(github: Replies, source: str | None) -> None:
    github[PULL]["body"] = f"{MERGE}\nDue: 2026-01-02"
    midnight = datetime(2026, 1, 2, 8, tzinfo=UTC)
    if source:
        put_asks(datetime.now(UTC), [])
    for now, starts, counts in [
        (midnight - timedelta(seconds=1), "2026-01-02T00:00:00-08:00", "1 later, 0 ready"),
        (midnight, None, "0 later, 1 ready" if source else "1 ready"),
    ]:
        result, = pull_asks.measure("acme", "ask:merge", "reviewer", BUCKET, "pull-asks", True, now, source)
        assert result.detail == ("0 asks, " if source else "") + counts
        row, = published("rows")["rows"]
        assert row["starts"] == starts
        assert row["command"] == f"gh pr merge 1 --repo acme/widgets --match-head-commit {SHA}"


def test_a_merge_takes_its_date_from_a_body_without_its_step(github: Replies) -> None:
    github[PULL]["body"] = "Due: 2026-01-03\nCloses #6\nCloses #5\nCloses #4\nCloses #3"
    add_issue(github, 4, "Due: 2026-01-04")
    add_issue(github, 5, f"Your step: {DECIDE}\r\nDue: 2026-07-01\r\nHolds up: Orders.")
    add_issue(github, 6, f"{MERGE}\nDue: 2026-01-06")
    add_pull(github, 2, body=f"{MERGE}\nCloses #5")
    now = datetime(2026, 1, 2, 8, tzinfo=UTC)
    result, = pull_asks.measure("acme", "ask:merge", "reviewer", BUCKET, "pull-asks", True, now)
    assert result.detail == "1 later, 1 ready"
    assert [(row["say"], row["holds"], row["starts"]) for row in published("rows")["rows"]] == [
        (DECIDE, "Orders.", "2026-07-01T00:00:00-07:00"), (SAY, None, None)]


def test_an_ask_of_a_later_day_is_lost_or_looks_due(github: Replies) -> None:
    github["/search/issues"] = []
    add_issue(github, 7)
    add_issue(github, 8)
    now = datetime.now(UTC)
    today = now.astimezone(ZoneInfo("America/Los_Angeles")).date()
    tomorrow = today + timedelta(days=1)
    put_asks(now, [{**ASK, "due": today.isoformat()}, {**ASK, "number": 8, "due": tomorrow.isoformat()},
                   {**ASK, "number": 9, "outcome": "MET"}])
    assert pull_asks.main(WITH_ASKS) == 0
    row, later = published("rows")["rows"]
    begins = datetime.fromisoformat(later["starts"])
    assert (later["item"], later["say"]) == ("widgets#8", DECIDE)
    assert begins == datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=ZoneInfo("America/Los_Angeles"))
    assert [row] == [
        {"kind": "ask", "item": "widgets#7", "url": f"{URL}/issues/7", "title": "Decide", "say": DECIDE, "holds": None, "link": None,
         "why": "", "step": "open", "command": None, "since": "2026-01-02T00:00:00+00:00", "starts": None, "done": None, "agent": False, "back": None}]
    assert "1 asks, 1 later, 0 ready" in published("latest")["summary"]


def test_a_bad_date_hides_a_row_or_crossing_midnight_splits_the_list(github: Replies) -> None:
    now = datetime(2026, 1, 2, 7, 59, tzinfo=UTC)
    add_issue(github, 7)
    add_issue(github, 8)
    for number, day in enumerate(["", "bad", "20260103", "2026-02-30", "2026-01-01", "2025-12-31", "2026-01-02"], 11):
        add_pull(github, number, body=f"{MERGE}\nDue: {day}")
    add_issue(github, 10, created="2026-01-02T00:00:01Z")
    read_at = now + timedelta(minutes=1)
    put_asks(read_at - timedelta(hours=1), [{**ASK, "number": 10, "due": "bad"}, ASK, {**ASK, "number": 8, "due": "2026-01-02"}])
    with patch.object(pull_asks, "datetime", wraps=datetime) as clock:
        clock.now.return_value = read_at
        result, = pull_asks.measure("acme", "ask:merge", "reviewer", BUCKET, "pull-asks", True, now, "issues")
    assert result.detail == "2 asks, 2 later, 7 ready"
    assert [(row["item"], row["starts"]) for row in published("rows")["rows"]] == [
        ("widgets#1", None), *((f"widgets#{number}", None) for number in range(11, 17)),
        ("widgets#17", "2026-01-02T00:00:00-08:00"), ("widgets#7", None), ("widgets#8", "2026-01-02T00:00:00-08:00"), ("widgets#10", None)]


@pytest.mark.parametrize(("age", "state"), [
    (timedelta(minutes=1), "ok"),
    (timedelta(0), "ok"),
    (timedelta(seconds=-1), "unknown"),
    (timedelta(minutes=61), "unknown"),
])
def test_time_spent_reading_pulls_distorts_the_age_of_asks(github: Replies, age: timedelta, state: str) -> None:
    add_issue(github, 7)
    read_at = datetime.now(UTC)
    started = read_at - timedelta(minutes=10)
    put_asks(read_at - age, [ASK])
    with patch.object(pull_asks, "datetime", wraps=datetime) as clock:
        clock.now.return_value = read_at
        result, = pull_asks.measure("acme", "ask:merge", "reviewer", BUCKET, "pull-asks", True, started, "issues")
    assert result.state == state


@pytest.mark.parametrize("fault", ["missing", "old", "future", "malformed"])
def test_unreadable_asks_replace_the_last_complete_list(github: Replies, fault: str) -> None:
    assert pull_asks.main(ARGS) == 0
    before = published("rows")
    now = datetime.now(UTC)
    add_issue(github, 7)
    if fault == "malformed":
        put_asks(now, [ASK, {**ASK, "number": "secret"}])
    elif fault != "missing":
        put_asks(now + timedelta(hours=-2 if fault == "old" else 1), [])
    assert pull_asks.main(WITH_ASKS) == 1
    assert published("rows") == before
    record = published("latest")
    assert record["status"] == "error" and record["findings"][0]["key"] == "acme"
    assert "secret" not in json.dumps(record)


@pytest.mark.parametrize("source", ["pull-asks", "secret/path"])
def test_an_invalid_source_passes_as_an_empty_ask_list(github: Replies, source: str) -> None:
    put_asks(datetime.now(UTC), [], "pull-asks")
    before = published("rows")
    if source != "pull-asks":
        put_asks(datetime.now(UTC), [], source)
    assert pull_asks.main([*ARGS, "--with-asks", source]) == 1
    assert "secret" not in json.dumps(published("latest"))
    assert published("rows") == before


def test_an_empty_ask_list_hides_a_ready_merge(github: Replies) -> None:
    put_asks(datetime.now(UTC), [])
    assert pull_asks.main(WITH_ASKS) == 0
    assert "0 asks, 0 later, 1 ready" in published("latest")["summary"]


def test_a_merge_only_run_reads_another_checks_file(github: Replies) -> None:
    reads: list[str] = []
    boto3.DEFAULT_SESSION.events.register("before-call.s3.GetObject", lambda params, **_: reads.append(params["url_path"]))
    assert pull_asks.main(ARGS) == 0
    assert all(path.endswith("ops/checks/pull-asks/rows.json") for path in reads)


def finish(replies: Replies, number: int, hours: float, kind: str = "issues", **changes: object) -> str:
    """Close an item as GitHub's issues endpoint shows it, and give the moment."""
    at = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    merge = {"pull_request": {"merged_at": at}} if kind == "pull" else {}
    replies[f"{REPO}/issues/{number}"] = {**replies.get(f"{REPO}/issues/{number}", {}), "html_url": f"{URL}/{kind}/{number}",
                                         "state": "closed", "state_reason": "completed", "closed_at": at, **merge, **changes}
    return at


def test_a_finished_step_vanishes_or_still_asks_for_something(github: Replies) -> None:
    add_issue(github, 7, f"Your step: {DECIDE}\nHolds up: The report stays out.\nYour command: bash keys.sh")
    fail_step(github, 7, datetime.now(UTC))
    put_asks(datetime.now(UTC), [{**ASK, "due": "2999-01-01"}])
    assert pull_asks.main(WITH_ASKS) == 0
    github["/search/issues"] = []
    merged, closed = finish(github, 1, 2, "pull"), finish(github, 7, 1)
    put_asks(datetime.now(UTC), [])
    for _ in range(2):  # the second run has the finished rows from the first, without another look at GitHub
        assert pull_asks.main(WITH_ASKS) == 0
        ask, merge = published("rows")["rows"]
        assert ask["agent"] is False
        assert (ask["item"], ask["done"], ask["command"], ask["holds"], ask["starts"]) == (
            "widgets#7", closed, "bash keys.sh", None, None)
        assert (merge["item"], merge["done"], merge["command"], merge["say"]) == ("widgets#1", merged, None, SAY)
        assert "0 asks, 0 later, 0 ready" in published("latest")["summary"]
        github[f"{REPO}/issues/1"] = github[f"{REPO}/issues/7"] = None


@pytest.mark.parametrize("end", [
    {"state_reason": "not_planned"}, {"state_reason": None}, {"state": "open", "closed_at": None, "state_reason": "reopened"},
    {"pull_request": {"merged_at": None}}, {"hours": 25},
])
def test_a_step_that_was_not_finished_since_yesterday_is_called_done(github: Replies, end: Replies) -> None:
    add_issue(github, 7)
    put_asks(datetime.now(UTC), [ASK])
    assert pull_asks.main(WITH_ASKS) == 0
    finish(github, 7, **{"hours": 1, **end})
    put_asks(datetime.now(UTC), [])
    assert pull_asks.main(WITH_ASKS) == 0
    assert [row["item"] for row in published("rows")["rows"]] == ["widgets#1"]


def test_a_finished_step_is_lost_while_github_refuses_to_show_it_or_stops_the_list_for_good(github: Replies) -> None:
    add_issue(github, 7, body="No sentence")
    put_asks(datetime.now(UTC), [ASK])
    assert pull_asks.main(WITH_ASKS) == 3
    before = published("rows")
    put_asks(datetime.now(UTC), [])
    del github[f"{REPO}/issues/7"]
    assert pull_asks.main(WITH_ASKS) == 1
    assert published("rows") == before
    closed = finish(github, 7, 1)
    assert pull_asks.main(WITH_ASKS) == 0
    assert [(row["item"], row["done"]) for row in published("rows")["rows"]] == [("widgets#1", None), ("widgets#7", closed)]
    before["generated_utc"] = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
    boto3.client("s3").put_object(Bucket=BUCKET, Key="ops/checks/pull-asks/rows.json", Body=json.dumps(before))
    del github[f"{REPO}/issues/7"]
    assert pull_asks.main(WITH_ASKS) == 0
    assert [row["item"] for row in published("rows")["rows"]] == ["widgets#1"]


def test_an_ask_that_the_token_never_could_open_stops_the_list_once_it_is_gone(github: Replies) -> None:
    put_asks(datetime.now(UTC), [ASK])
    assert pull_asks.main(WITH_ASKS) == 3
    put_asks(datetime.now(UTC), [])
    assert pull_asks.main(WITH_ASKS) == 0


def test_a_reopened_step_stands_twice_or_old_ones_push_out_the_newest(github: Replies) -> None:
    numbers = range(11, 18)
    for number in numbers:
        add_issue(github, number)
    put_asks(datetime.now(UTC), [{**ASK, "number": number} for number in numbers])
    assert pull_asks.main(WITH_ASKS) == 0
    for number in numbers:
        finish(github, number, hours=number)
    put_asks(datetime.now(UTC), [])
    assert pull_asks.main(WITH_ASKS) == 0
    assert [row["item"] for row in published("rows")["rows"]] == ["widgets#1", *(f"widgets#{n}" for n in range(11, 16))]
    add_issue(github, 11)
    put_asks(datetime.now(UTC), [{**ASK, "number": 11}])
    assert pull_asks.main(WITH_ASKS) == 0
    assert [(row["item"], row["done"] is None) for row in published("rows")["rows"]][:3] == [
        ("widgets#1", True), ("widgets#11", True), ("widgets#12", False)]


@pytest.mark.parametrize("content", ["no json", '{"rows": [{"item": "widgets#3"}]}'])
def test_a_broken_last_list_stops_every_later_run(github: Replies, content: str) -> None:
    boto3.client("s3").put_object(Bucket=BUCKET, Key="ops/checks/pull-asks/rows.json", Body=content)
    assert pull_asks.main(ARGS) == 0
    assert [row["item"] for row in published("rows")["rows"]] == ["widgets#1"]


def test_githubs_answer_about_another_item_finishes_a_step(github: Replies) -> None:
    assert pull_asks.main(ARGS) == 0
    github["/search/issues"] = []
    finish(github, 1, 1, "pull", html_url=f"{URL}/pull/2")
    assert pull_asks.main(ARGS) == 0
    assert published("rows")["rows"] == []


@pytest.mark.parametrize(("own", "closed", "say"), [
    (f"Text\r\n{MERGE}\r\nCloses #5", "Your step: Something older is gone for good.", MERGE),
    ("Resolves #404, fixes https://github.com/acme/widgets/issues/5", MERGE, MERGE),
    ("Closes #5", None, None),
    (f"<!-- {MERGE} -->", None, None),
    ("Your step: " + "a" * 301, None, None),
])
def test_the_owner_reads_a_raw_title_or_a_hidden_text(
        github: Replies, own: str, closed: str | None, say: str | None) -> None:
    add_issue(github, 5, closed)
    github[PULL]["body"] = own
    _ = pull_asks.main(ARGS)
    row, = published("rows")["rows"]
    assert row["say"] == (say.removeprefix("Your step: ") if say else None)
    assert ("1 without a sentence for the owner: widgets#1" in published("latest")["summary"]) is (say is None)


def test_an_ask_loses_its_command_or_its_file(github: Replies) -> None:
    add_issue(github, 7, f"Your step: {DECIDE}\r\nYour command: `bash ~/keys.sh`\r\nYour link: https://example.com/keys.sh\r\n")
    put_asks(datetime.now(UTC), [ASK])
    assert pull_asks.main(WITH_ASKS) == 0
    row = published("rows")["rows"][-1]
    assert (row["say"], row["step"], row["command"], row["link"]) == (
        DECIDE, "command", "bash ~/keys.sh", "https://example.com/keys.sh")


def test_a_step_that_holds_up_work_looks_like_any_other_or_gets_the_reason_of_another_step(github: Replies) -> None:
    add_issue(github, 5, f"{MERGE}\nHolds up: Every order waits for it.")
    add_issue(github, 7, f"Your step: {DECIDE}\r\nHolds up: The report stays out.\r\n")
    put_asks(datetime.now(UTC), [ASK])

    def holds(own: str) -> list[str | None]:
        github[PULL]["body"] = own
        assert pull_asks.main(WITH_ASKS) == 0
        return [row["holds"] for row in published("rows")["rows"]]

    assert holds("Closes #5") == ["Every order waits for it.", "The report stays out."]
    assert holds(f"{MERGE}\nCloses #5") == [None, "The report stays out."]


@pytest.mark.parametrize(("hours", "status"), [(5, "ok"), (7, "attention")])
def test_an_item_without_a_sentence_waits_unseen_for_ever(github: Replies, hours: int, status: str) -> None:
    label = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    github[f"{REPO}/issues/1/events"][0]["created_at"] = label
    github[PULL]["body"] = None
    _ = pull_asks.main(ARGS)
    assert published("latest")["status"] == status


def test_a_fault_of_github_turns_every_sentence_off(github: Replies, monkeypatch: pytest.MonkeyPatch) -> None:
    github[PULL]["body"] = "Closes #5"
    reply = pull_asks.api_json

    def api(method: str, path: str, token: str) -> tuple[object, str]:
        if path.endswith("/issues/5"):
            raise GitHubApiFault(path, 404, "gone for now", Message(), None)
        return reply(method, path, token)

    monkeypatch.setattr(pull_asks, "api_json", api)
    assert pull_asks.main(ARGS) == 1
    with pytest.raises(ClientError):
        published("rows")


def test_an_ask_that_the_token_cannot_open_stops_the_whole_list(github: Replies) -> None:
    put_asks(datetime.now(UTC), [ASK])
    assert pull_asks.main(WITH_ASKS) == 3
    assert [(row["item"], row["say"]) for row in published("rows")["rows"]] == [("widgets#1", SAY), ("widgets#7", None)]
    row = published("rows")["rows"][-1]
    assert row["agent"] is False and row["back"] is None
    assert "1 without a sentence for the owner: widgets#7" in str(published("latest")["summary"])


@pytest.mark.parametrize(("hours", "status"), [(5, "ok"), (7, "attention")])
def test_a_merge_that_is_held_back_waits_unnamed_for_ever(github: Replies, hours: int, status: str) -> None:
    add_pull(github, 2, mergeable=False, mergeable_state="dirty")
    add_pull(github, 3, draft=True)
    github[f"{REPO}/issues/2/events"][0]["created_at"] = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    _ = pull_asks.main(ARGS)
    assert [row["item"] for row in published("rows")["rows"]] == ["widgets#1"]
    record = published("latest")
    assert record["status"] == status
    assert "1 conflict, 1 draft, 1 ready; not shown: widgets#2 (conflict)" in record["summary"]


OWNERS = "Merge: Brian red line 3 \u00b7 Operator: none"


def add_unlabelled(replies: Replies, number: int, body: str, **changes: object) -> None:
    add_pull(replies, number, **{"body": body, "labels": [], **changes})
    replies.setdefault("unlabelled", []).append(replies["/search/issues"].pop())


def test_a_merge_that_is_left_to_the_owner_without_the_label_is_missing_from_his_list_in_silence(github: Replies) -> None:
    # Markdown that looks like the start of a comment or of code must not hide the ask behind it.
    add_unlabelled(github, 2, f"```html\r\n<!--\r\n  ```\r\n{OWNERS}\r\n")
    add_unlabelled(github, 3, "Merge: owner, red line 3 (who may merge)")
    assert pull_asks.main(ARGS) == 3
    assert [row["item"] for row in published("rows")["rows"]] == ["widgets#1"]
    assert published("latest")["findings"][0]["detail"] == "1 ready; not shown: widgets#2 (no label), widgets#3 (no label)"


@pytest.mark.parametrize(("body", "changes"), [
    ("He wrote `Merge: Brian` there.", {}), (f"<!-- {OWNERS} -->", {}),
    (OWNERS, {"draft": True}), (OWNERS, {"labels": [{"name": "ask:merge"}]}), (OWNERS, {"state": "closed"}),
])
def test_a_quotation_of_the_line_or_a_late_search_calls_for_a_label(github: Replies, body: str, changes: Replies) -> None:
    add_unlabelled(github, 2, body, **changes)
    assert pull_asks.main(ARGS) == 0


def test_half_a_search_for_missing_labels_passes_as_none_missing(github: Replies) -> None:
    assert pull_asks.main(ARGS) == 0
    before = published("rows")
    github["half"] = True
    assert pull_asks.main(ARGS) == 1
    assert published("rows") == before

@pytest.mark.parametrize(("body", "back"), [
    ("Repaired: Wrong body.", None),
    (f"{MERGE}\nRepaired: " + "x" * 301, None),
    ("Repaired: Wrong body.\nCloses #5", "x" * 300),
])
def test_a_repair_has_no_step_or_comes_from_the_wrong_body(github: Replies, body: str, back: str | None) -> None:
    github[PULL]["body"] = body
    add_issue(github, 5, f"{MERGE}\nRepaired: " + "x" * 300)
    _ = pull_asks.main(ARGS)
    row, = published("rows")["rows"]
    assert row["back"] == back
