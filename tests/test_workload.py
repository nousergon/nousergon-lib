"""The workload figures and their verdict, with GitHub REST replies and a bucket in moto."""

from __future__ import annotations

import json
import urllib.error
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
from moto import mock_aws

from nousergon_lib import workflow_health, workload
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV, build, key_for

BUCKET = "example-bucket"
HEAD, OLD = "a" * 40, "b" * 40
REPO = "/repos/acme/widgets"
BOT = {"login": "reviewer[bot]"}
KEYS = ["review_wait", "owner_asks", "finished_unmerged", "red_second_day"]
Replies = dict[str, Any]


def ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def review(commit: str = HEAD, state: str = "APPROVED", hours: float = 1) -> Replies:
    return {"user": BOT, "state": state, "commit_id": commit, "submitted_at": ago(hours)}


def comment(body: str, login: str = "reviewer[bot]") -> Replies:
    return {"user": {"login": login}, "body": body, "created_at": ago(1), "updated_at": ago(1), "performed_via_github_app": None}


def add_pull(replies: Replies, number: int, hours: float, *reviews: Replies, labelled: bool = True) -> None:
    hit = {"repository_url": f"https://api.github.com{REPO}", "number": number}
    replies["all"].append(hit)
    if labelled:
        replies["labelled"].append(hit)
    sha = HEAD[:-3] + f"{number:03}"
    replies[f"{REPO}/pulls/{number}"] = {"state": "open", "draft": False, "head": {"sha": sha}}
    replies[f"{REPO}/pulls/{number}/reviews"] = [
        {**one, "commit_id": sha if one["commit_id"] == HEAD else one["commit_id"]} for one in reviews]
    replies[f"{REPO}/issues/{number}/comments"] = []
    replies[f"{REPO}/commits/{sha}"] = {"commit": {"committer": {"date": ago(hours)}}}


def put(key: str, document: object) -> None:
    boto3.client("s3").put_object(Bucket=BUCKET, Key=key, Body=json.dumps(document))


def put_asks(*rows: Replies, hours: float = 0) -> None:
    put("ops/checks/asks/rows.json", {"generated_utc": ago(hours), "rows": [
        {"kind": "merge", "since": ago(1), "starts": None, "done": None, **row} for row in rows]})


def put_red(*findings: Replies, status: str = "attention", hours: float = 0) -> None:
    put(key_for("red"), build(check_id="red", label="Red", status=status, summary="", cadence_minutes=60, grace_minutes=30,
                              findings=findings, now=datetime.now(UTC) - timedelta(hours=hours)))


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> Iterator[Replies]:
    replies: Replies = {"/users/acme": {"type": "Organization"}, "all": [], "labelled": []}

    def api(method: str, path: str, token: str) -> tuple[object, str]:
        assert method == "GET" and token == "t"
        url = urlsplit(path)
        if url.path == "/search/issues":
            query, = parse_qs(url.query)["q"]
            name = {'label:"review:bot"': "labelled", "-author:app/dependabot": "all"}[
                query.removeprefix("org:acme is:pr is:open draft:false ")]
            return {"items": replies[name], "total_count": len(replies[name]),
                    "incomplete_results": replies.get("partial") == name}, ""
        if url.path not in replies:
            raise urllib.error.HTTPError(path, 403, "secret text", Message(), None)
        return replies[url.path], ""

    monkeypatch.setattr(workload, "api_json", api)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket=BUCKET)
        put_asks()
        put_red(status="ok")
        yield replies


@pytest.fixture
def config(tmp_path: Path) -> str:
    path = tmp_path / "workload.yaml"
    path.write_text("check_id: workload\nbucket: example-bucket\ncadence_minutes: 1440\ngrace_minutes: 360\nowner: acme\n"
                    "label: review:bot\nreviewer: reviewer[bot]\nreader_sources: {asks: asks, red: red}\n")
    return str(path)


def stored(name: str) -> Replies:
    return json.loads(boto3.client("s3").get_object(Bucket=BUCKET, Key=f"ops/checks/workload/{name}.json")["Body"].read())


def run(config: str) -> tuple[dict[str, str], Replies]:
    """Each finding's text, and the day's figures."""
    _ = workload.main(["--config", config, "--publish"])
    record = stored("latest")
    return {one["key"]: one["detail"] for one in record["findings"]}, record.get("rows", [{}])[0]


def test_a_change_that_the_reviewer_answered_or_gave_up_on_counts_as_waiting(
        github: Replies, config: str, capsys: pytest.CaptureFixture[str]) -> None:
    add_pull(github, 1, 90, review())
    add_pull(github, 2, 80, review(), review(state="COMMENTED"))
    add_pull(github, 3, 70)
    github[f"{REPO}/issues/3/comments"] = [comment("Two refused versions: no further review.")]
    assert workload.main(["--config", config]) == 1  # a dry run is never a success
    printed = capsys.readouterr().out
    assert "4 of 4 ok" in printed and "0 wait for a review" in printed
    assert all(f'"{key}": 0.0' in printed for key in KEYS)


def test_a_change_whose_newest_version_has_no_review_is_not_seen_waiting(github: Replies, config: str) -> None:
    add_pull(github, 1, 5, review(OLD))
    assert run(config)[1]["review_wait"] == 5.0
    add_pull(github, 2, 7, review(state="DISMISSED"))
    github[f"{REPO}/issues/2/comments"] = [comment("No further review, please", "somebody")]
    add_pull(github, 3, 99)
    github[f"{REPO}/pulls/3"]["draft"] = True
    findings, row = run(config)
    assert findings == {"review_wait": "2 wait for a review; widgets#2 7.0 hours; widgets#1 5.0 hours"}
    assert row["review_wait"] == 7.0


def test_finished_or_later_steps_count_for_the_owner_or_an_old_one_is_missed(github: Replies, config: str) -> None:
    put_asks({}, {"since": ago(99), "done": ago(1)}, {"since": ago(99), "starts": ago(-5)})
    findings, row = run(config)
    assert (findings, row["owner_asks"]) == ({}, 1.0)
    for rows in ([{"since": ago(49)}], [{"since": None}], [{}] * 6):
        put_asks(*rows)
        findings, row = run(config)
        assert list(findings) == ["owner_asks"] and row["owner_asks"] == len(rows)


def test_a_finished_change_is_not_counted_or_a_fresh_or_outdated_approval_is(github: Replies, config: str) -> None:
    for number in range(1, 21):
        add_pull(github, number, 90, review(hours=49), labelled=False)
    add_pull(github, 21, 90, review(hours=47), labelled=False)
    add_pull(github, 22, 90, review(OLD, hours=60), labelled=False)
    add_pull(github, 23, 90, review(hours=60), review(state="CHANGES_REQUESTED", hours=59), labelled=False)
    findings, row = run(config)
    assert (findings, row["finished_unmerged"]) == ({}, 20.0)
    add_pull(github, 24, 90, review(hours=50), labelled=False)
    findings, row = run(config)
    assert list(findings) == ["finished_unmerged"] and row["finished_unmerged"] == 21.0


def test_a_red_branch_without_a_start_reads_as_ok(github: Replies, config: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def finding(state: str) -> Replies:
        monkeypatch.setattr(workflow_health, "_grade_files", lambda *_: iter([("ci.yml", state, "push failure 2.0 days ago")]))
        now = datetime.now(UTC)
        made, _ = workflow_health.measure_repository(
            "acme/widgets", workflow_health.Repository(), lambda _: None, now, timedelta(hours=1))
        return {"key": made.key, "detail": made.detail}

    put_red(finding("failing"))
    assert run(config)[1]["red_second_day"] == 0.0
    put_red(finding("red"))
    findings, row = run(config)
    assert findings == {"red_second_day": "the red check does not report since when 1 of 1 are red"}
    assert "red_second_day" not in row
    put_red({**finding("red"), "red_since": ago(25)}, {**finding("red"), "red_since": ago(23)})
    findings, row = run(config)
    assert list(findings) == ["red_second_day"] and row["red_second_day"] == 1.0


@pytest.mark.parametrize(("fault", "broken"), [
    ("partial search", ["review_wait"]), ("403", ["review_wait"]), ("no token", ["review_wait", "finished_unmerged"]),
    ("bad asks", ["owner_asks"]), ("old asks", ["owner_asks"]), ("old red", ["red_second_day"]), ("red error", ["red_second_day"]),
])
def test_missing_data_reads_as_zero_or_stops_the_other_figures(
        github: Replies, config: str, monkeypatch: pytest.MonkeyPatch, fault: str, broken: list[str]) -> None:
    add_pull(github, 1, 1)
    if fault == "partial search":
        github["partial"] = "labelled"
    elif fault == "403":
        del github[f"{REPO}/issues/1/comments"]
    elif fault == "no token":
        monkeypatch.delenv("GITHUB_TOKEN")
    elif fault == "bad asks":
        put("ops/checks/asks/rows.json", {"generated_utc": ago(0), "rows": [{"since": "secret"}]})
    elif fault == "old asks":
        put_asks(hours=3)
    elif fault == "old red":
        put_red(status="ok", hours=3)
    else:
        put_red(status="error")
    findings, row = run(config)
    assert sorted(findings) == sorted(broken)
    assert [key for key in KEYS if key not in row] == broken
    assert stored("latest")["status"] == "error" and "secret" not in json.dumps(stored("latest"))


def test_a_second_run_in_a_day_loses_yesterdays_figures_or_this_mornings(github: Replies, config: str) -> None:
    today = datetime.now(UTC).date()
    days = [(today - timedelta(days=back)).isoformat() for back in (2, 1)]
    put("ops/checks/workload/rows.json", {"generated_utc": ago(24), "rows": [
        {"day": days[0], "review_wait": 1.0}, {"day": days[1], "review_wait": 9.5, "owner_asks": 3}]})
    for wait in (7, 8):
        add_pull(github, wait, wait)
        assert run(config)[0]["review_wait"].endswith("; yesterday: 9.5")
    github["partial"] = "labelled"
    assert run(config)[0]["review_wait"].endswith("; yesterday: 9.5")
    before, now = stored("rows")["rows"]
    assert before == {"day": days[1], "review_wait": 9.5, "owner_asks": 3.0}
    assert now == {"day": today.isoformat(), **dict.fromkeys(KEYS, 0.0), "review_wait": 8.0}


def test_a_broken_own_file_stops_every_later_run(github: Replies, config: str) -> None:
    put("ops/checks/workload/rows.json", {"rows": "none"})
    assert workload.main(["--config", config, "--publish"]) == 0
    assert len(stored("rows")["rows"]) == 1
