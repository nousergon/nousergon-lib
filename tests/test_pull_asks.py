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
from moto import mock_aws

from nousergon_lib import pull_asks
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV

BUCKET = "example-bucket"
ARGS = ["--owner", "acme", "--label", "ask:merge", "--reviewer", "reviewer", "--bucket", BUCKET,
        "--cadence-minutes", "60", "--grace-minutes", "30", "--publish"]
SHA = "a" * 40
REPO = "/repos/acme/widgets"
CHECKS = f"{REPO}/commits/{SHA}/check-runs"
STATUS = f"{REPO}/commits/{SHA}/status"
PROTECTION = f"{REPO}/branches/main/protection"
PULL = f"{REPO}/pulls/1"
URL = "https://github.com/acme/widgets"
SINCE = "2026-01-02T00:00:00Z"
Replies = dict[str, Any]


def check(number: int, conclusion: str | None, name: str = "build") -> Replies:
    return {"id": number, "name": name, "status": "completed" if conclusion else "in_progress",
            "conclusion": conclusion, "details_url": f"{URL}/actions/runs/123/job/{number}"}


def add_pull(replies: Replies, number: int, **changes: object) -> None:
    replies["/search/issues"].append({"repository_url": f"https://api.github.com{REPO}", "number": number})
    path = f"{REPO}/pulls/{number}"
    replies[path] = {"title": "Change", "body": None, "html_url": f"{URL}/pull/{number}", "head": {"sha": SHA},
                     "draft": False, "mergeable": True, "state": "open", "labels": [{"name": "ask:merge"}], **changes}
    replies[f"{path}/reviews"] = [{"user": {"login": "reviewer"}, "state": "APPROVED", "commit_id": SHA}]
    replies[f"{REPO}/issues/{number}/events"] = [
        {"event": "labeled", "label": {"name": "ask:merge"}, "created_at": SINCE}]


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> Iterator[Replies]:
    replies: Replies = {"/users/acme": {"type": "Organization"}, "/search/issues": [], CHECKS: [check(1, "success")],
                        STATUS: [], f"{REPO}/rulesets": [], PROTECTION: {"required_status_checks": {"contexts": ["build"]}}}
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
        first = (int(query["page"][0]) - 1) * size
        rows = data[first:first + size]
        link = '<next>; rel="next"' if first + size < len(data) else ""
        if url.path == "/search/issues":
            scope = replies.get("scope", "org")
            assert query["q"] == [f'{scope}:acme is:pr is:open label:"ask:merge"']
            return {"items": rows, "total_count": len(data), "incomplete_results": replies.get("partial", False)}, link
        if url.path == STATUS:
            return {"statuses": rows, "total_count": len(data)}, link
        if url.path == CHECKS:
            assert query["filter"] == ["all"]
            return {"check_runs": rows, "total_count": len(data)}, link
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
    github[PULL]["mergeable"] = None
    monkeypatch.setattr(pull_asks.time, "sleep", lambda _seconds: github[PULL].update(mergeable=True))
    assert pull_asks.main(ARGS) == 0
    assert [row["item"] for row in published("rows")["rows"]] == ["widgets#1"]


@pytest.mark.parametrize(("changes", "conclusion", "reason"), [
    ({"draft": True, "mergeable": False}, "failure", "draft"),
    ({"mergeable": False}, "failure", "conflict"),
    ({}, "failure", "checks"),
    ({}, None, "checks"),
    ({}, "success", "missing review"),
])
def test_an_ask_that_cannot_be_merged_gets_a_row_or_the_wrong_reason(
        github: Replies, changes: Replies, conclusion: str | None, reason: str) -> None:
    github[PULL].update(changes)
    github[CHECKS] = [check(1, conclusion)]
    github[f"{PULL}/reviews"] = []
    assert pull_asks.main(ARGS) == 0
    assert published("rows")["rows"] == []
    assert f"1 {reason}" in published("latest")["summary"]


def test_an_approval_of_an_older_version_counts_as_a_review(github: Replies) -> None:
    github[f"{PULL}/reviews"][0]["commit_id"] = "b" * 40
    assert pull_asks.main(ARGS) == 0
    assert published("rows")["rows"] == []
    assert "1 missing review" in published("latest")["summary"]


def test_the_owner_gets_a_button_that_github_refuses(github: Replies) -> None:
    github[CHECKS].append(check(2, "failure", "principles"))
    github[PULL]["body"] = "Intro\r\n## Why\r\nThis helps.\r\n\r\nMore.\r\n## How\r\nMerge: Brian red line 3"
    assert pull_asks.main(ARGS) == 0
    command = (f"gh pr comment 1 --repo acme/widgets --body 'approve {SHA}' && gh run rerun 123 --repo acme/widgets --failed"
               " && gh run watch 123 --repo acme/widgets --exit-status"
               f" && gh pr merge 1 --repo acme/widgets --match-head-commit {SHA}")
    assert published("rows")["rows"] == [
        {"kind": "merge", "item": "widgets#1", "url": f"{URL}/pull/1", "title": "Change",
         "why": "This helps.\n\nMore.", "red_line": 3, "step": "command", "command": command, "since": SINCE}]
    assert published("latest")["findings"] == []


def test_an_old_failed_check_hides_a_green_one_on_another_page(github: Replies) -> None:
    github[CHECKS] = [check(101, "success"), *(check(i, "failure") for i in range(1, 101))]
    github[PULL]["labels"].append({"name": "complexity:low"})
    del github[f"{PULL}/reviews"]
    github[PULL]["body"] = "<!-- hidden\ncomment -->\n_Requested by A_\n\n" + "a" * 601 + "\n\nSecond."
    assert pull_asks.main(ARGS) == 0
    row, = published("rows")["rows"]
    assert (row["step"], row["why"], row["red_line"]) == ("button", "a" * 600, None)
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


@pytest.mark.parametrize("other", [check(3, "failure"), check(3, None), check(3, "cancelled", "principles")])
def test_a_principles_failure_excuses_another_failure_or_an_unfinished_check(github: Replies, other: Replies) -> None:
    github[CHECKS] += [check(2, "failure", "principles"), other]
    assert pull_asks.main(ARGS) == 0
    assert published("rows")["rows"] == []
    assert "1 checks" in published("latest")["summary"]


def test_a_missing_workflow_run_becomes_a_merge_button_or_leaks_the_rejected_url(
        github: Replies, capsys: pytest.CaptureFixture[str]) -> None:
    assert pull_asks.main(ARGS) == 0
    before = published("rows")
    github[CHECKS].append({**check(2, "failure", "principles"), "details_url": f"{URL}/actions/runs/123;secret"})
    assert pull_asks.main(ARGS) == 1
    assert published("rows") == before
    assert "secret" not in json.dumps(published("latest")) + capsys.readouterr().out


def test_a_complete_empty_search_keeps_yesterdays_asks(github: Replies) -> None:
    assert pull_asks.main(ARGS) == 0
    github["/search/issues"] = []
    assert pull_asks.main(ARGS) == 0
    assert published("rows")["rows"] == []


@pytest.mark.parametrize("checks", [[], [check(1, "success"), check(1, "success")]])
def test_missing_or_repeated_check_runs_are_read_as_green(github: Replies, checks: list[Replies]) -> None:
    github[CHECKS] = checks
    assert pull_asks.main(ARGS) == 1
    assert published("latest")["status"] == "error"


@pytest.mark.parametrize("fault", ["conclusion", "removed label", "wrong pull"])
def test_an_inconsistent_github_reply_replaces_good_rows(github: Replies, fault: str) -> None:
    assert pull_asks.main(ARGS) == 0
    before = published("rows")
    if fault == "conclusion":
        github[CHECKS][0]["conclusion"] = None
    elif fault == "removed label":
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


@pytest.mark.parametrize("conclusion", ["failure", None])
def test_a_skipped_rerun_hides_a_failed_or_running_build(github: Replies, conclusion: str | None) -> None:
    github[CHECKS] = [check(2, "skipped"), check(1, conclusion)]
    assert pull_asks.main(ARGS) == 0
    assert published("rows")["rows"] == []
    assert "1 checks" in published("latest")["summary"]


@pytest.mark.parametrize("state", ["failure", "pending", "error", None])
def test_a_bad_or_missing_required_status_allows_a_merge(github: Replies, state: str | None) -> None:
    github[PROTECTION]["required_status_checks"]["contexts"].append("external")
    if state:
        github[STATUS] = [{"context": "external", "state": state}]
    assert pull_asks.main(ARGS) == 0
    assert published("rows")["rows"] == []
    assert "1 checks" in published("latest")["summary"]


def test_a_principles_rerun_cannot_fix_a_failed_commit_status(github: Replies) -> None:
    github[CHECKS].append(check(2, "failure", "principles"))
    github[STATUS] = [{"context": "principles", "state": "failure"}]
    assert pull_asks.main(ARGS) == 0
    assert published("rows")["rows"] == []


@pytest.mark.parametrize("path", ["/users/acme", STATUS, PROTECTION, f"{REPO}/rulesets"])
def test_an_unreadable_merge_requirement_clears_the_list(github: Replies, path: str) -> None:
    assert pull_asks.main(ARGS) == 0
    before = published("rows")
    del github[path]
    assert pull_asks.main(ARGS) == 1
    assert published("rows") == before


def test_a_missing_ruleset_context_is_mistaken_for_a_rerunnable_failure(github: Replies) -> None:
    github[f"{REPO}/rulesets"] = [{"id": 7, "enforcement": "active"}]
    github[f"{REPO}/rulesets/7"] = {"rules": [{"type": "required_status_checks",
        "parameters": {"required_status_checks": [{"context": "principles"}]}}]}
    assert pull_asks.main(ARGS) == 0
    assert published("rows")["rows"] == []
    assert "1 checks" in published("latest")["summary"]
    github[STATUS] = [{"context": "principles", "state": "success"}]
    assert pull_asks.main(ARGS) == 0
    assert published("rows")["rows"][0]["step"] == "button"


def test_a_partial_ruleset_silently_drops_required_checks(github: Replies) -> None:
    assert pull_asks.main(ARGS) == 0
    before = published("rows")
    github[f"{REPO}/rulesets"] = [{"id": 7, "enforcement": "active"}]
    github[f"{REPO}/rulesets/7"] = {"rules": [{"type": "required_status_checks"}]}
    assert pull_asks.main(ARGS) == 1
    assert published("rows") == before


WITH_ASKS = [*ARGS, "--with-asks", "issues"]
ASK = {"repo": "acme/widgets", "number": 7, "title": "Decide", "outcome": "UNMET", "due": None}


def put_asks(now: datetime, rows: list[Replies], source: str = "issues") -> None:
    body = json.dumps({"generated_utc": now.isoformat(), "rows": rows})
    boto3.client("s3").put_object(Bucket=BUCKET, Key=f"ops/checks/{source}/rows.json", Body=body)


def test_an_ask_due_today_disappears_without_a_pull_request(github: Replies) -> None:
    github["/search/issues"] = []
    now = datetime.now(UTC)
    today = now.astimezone(ZoneInfo("America/Los_Angeles")).date()
    put_asks(now, [{**ASK, "due": today.isoformat()}, {**ASK, "number": 8, "due": (today + timedelta(days=1)).isoformat()},
                   {**ASK, "number": 9, "outcome": "MET"}])
    assert pull_asks.main(WITH_ASKS) == 0
    assert published("rows")["rows"] == [
        {"kind": "ask", "item": "widgets#7", "url": f"{URL}/issues/7", "title": "Decide",
         "why": "", "red_line": None, "step": "open", "command": None, "since": None}]
    assert "1 asks, 0 ready" in published("latest")["summary"]


def test_a_bad_date_hides_an_ask_or_utc_shows_tomorrows_ask_early(github: Replies) -> None:
    now = datetime(2026, 1, 2, 7, 59, tzinfo=UTC)
    put_asks(now - timedelta(hours=1), [{**ASK, "number": 10, "due": "bad"}, ASK, {**ASK, "number": 8, "due": "2026-01-02"}])
    with patch.object(pull_asks, "datetime") as clock:
        clock.now.return_value = now
        result, = pull_asks.measure("acme", "ask:merge", "reviewer", BUCKET, "pull-asks", True, now, "issues")
    assert result.detail == "2 asks, 1 ready"
    assert [row["item"] for row in published("rows")["rows"]] == ["widgets#1", "widgets#7", "widgets#10"]


@pytest.mark.parametrize(("age", "state"), [
    (timedelta(minutes=1), "ok"),
    (timedelta(0), "ok"),
    (timedelta(seconds=-1), "unknown"),
    (timedelta(minutes=61), "unknown"),
])
def test_time_spent_reading_pulls_distorts_the_age_of_asks(github: Replies, age: timedelta, state: str) -> None:
    read_at = datetime.now(UTC)
    started = read_at - timedelta(minutes=10)
    put_asks(read_at - age, [ASK])
    with patch.object(pull_asks, "datetime") as clock:
        clock.now.return_value = read_at
        result, = pull_asks.measure("acme", "ask:merge", "reviewer", BUCKET, "pull-asks", True, started, "issues")
    assert result.state == state


@pytest.mark.parametrize("fault", ["missing", "old", "future", "malformed"])
def test_unreadable_asks_replace_the_last_complete_list(github: Replies, fault: str) -> None:
    assert pull_asks.main(ARGS) == 0
    before = published("rows")
    now = datetime.now(UTC)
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
    assert "0 asks, 1 ready" in published("latest")["summary"]


def test_a_merge_only_run_reads_the_bucket(github: Replies) -> None:
    reads: list[str] = []
    boto3.DEFAULT_SESSION.events.register("before-call.s3.GetObject", lambda **kwargs: reads.append("read"))
    assert pull_asks.main(ARGS) == 0
    assert reads == []
