"""Each test names the failure it prevents. All names and text are invented."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from email.message import Message
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
from moto import mock_aws

from nousergon_lib import public_texts
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV
from nousergon_lib.issue_rules import Stopped

BUCKET = "example-bucket"
ROWS = "ops/checks/public-texts/rows.json"
RECORD = "ops/checks/public-texts/latest.json"
ARGS = ["--owner", "acme", "--bucket", BUCKET, "--cadence-minutes", "60", "--grace-minutes", "30"]
ROOT = "/repos/acme/a"
COMMENTS = ROOT + "/issues/comments"
SECRET = "invented private phrase"
FOUND = ["private-name in line 1"]
UPDATED = "2026-01-02T00:00:00Z"


def comment(number: int, body: str = SECRET) -> dict[str, object]:
    return {"html_url": f"https://github.com/acme/a/issues/7#issuecomment-{number}",
            "updated_at": UPDATED, "body": body}


def read(key: str) -> dict[str, Any]:
    return json.loads(boto3.client("s3").get_object(Bucket=BUCKET, Key=key)["Body"].read())


def save(document: object) -> None:
    boto3.client("s3").put_object(Bucket=BUCKET, Key=ROWS, Body=json.dumps(document).encode())


class GitHub:
    def __init__(self) -> None:
        self.answers: dict[str, Any] = {ROOT: {"private": False}, ROOT + "/issues": [], COMMENTS: [],
                                       ROOT + "/pulls/comments": []}
        self.calls: list[str] = []
        self.since: list[datetime] = []
        self.scanned: list[str] = []

    def api(self, method: str, path: str, token: str) -> tuple[object, str]:
        assert method == "GET" and token
        url = urlsplit(path)
        self.calls.append(url.path)
        answer = self.answers[url.path]
        if isinstance(answer, int):
            raise HTTPError(path, answer, SECRET, Message(), None)
        if url.query:
            query = parse_qs(url.query)
            if url.path.endswith("/issues"):
                assert query["state"] == ["all"]
            self.since.append(datetime.fromisoformat(query["since"][0]))
            assert query["per_page"] == ["100"]
            start = (int(query["page"][0]) - 1) * 100
            if isinstance(answer, list):
                answer = answer[start:start + 100]
        return answer, ""

    def scan(self, text: str) -> None:
        self.scanned.append(text)
        if SECRET in text:
            raise Stopped("refused", "private_text", found=FOUND)


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> Iterator[GitHub]:
    github = GitHub()
    monkeypatch.setattr(public_texts, "api_json", github.api)
    monkeypatch.setattr(public_texts, "check_text", github.scan)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket=BUCKET)
        yield github


def run(repo: str = "a", *extra: str) -> int:
    return public_texts.main([*ARGS, "--publish", "--repo", repo, *extra])


def test_private_text_written_past_the_bot_is_not_noticed(github: GitHub) -> None:
    github.answers[COMMENTS] = [comment(1)]
    assert run() == 3
    stored = read(ROWS)
    assert stored["rows"] == [{"repo": "a", "url": comment(1)["html_url"], "kind": "comment", "found": FOUND}]
    assert read(RECORD)["status"] == "attention"
    assert "1" in read(RECORD)["findings"][0]["detail"]
    start = datetime.fromisoformat(stored["generated_utc"]).replace(microsecond=0)
    assert github.since == [start - timedelta(days=1)] * 3
    assert run() == 3
    assert github.since[3:] == [start - timedelta(hours=1)] * 3
    assert read(ROWS)["rows"] == stored["rows"]


def test_a_finding_disappears_though_the_text_is_still_there(github: GitHub) -> None:
    github.answers[COMMENTS] = [comment(42)]
    assert run() == 3
    previous = read(ROWS)
    github.answers[COMMENTS] = []
    github.answers[COMMENTS + "/42"] = comment(42)
    assert run() == 3
    assert read(ROWS)["rows"] == previous["rows"]
    assert github.scanned == [SECRET, SECRET]


def test_a_broken_scanner_reads_as_clean(github: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    github.answers[COMMENTS] = [comment(1)]
    assert run() == 3
    previous = read(ROWS)

    def unavailable(text: str) -> None:
        raise Stopped("failed", "scan_unavailable")

    monkeypatch.setattr(public_texts, "check_text", unavailable)
    assert run() == 1
    assert read(RECORD)["status"] == "error"
    assert read(RECORD)["findings"][0]["key"] == "a"
    assert read(ROWS) == previous


def test_a_busy_hour_is_read_only_in_part(github: GitHub) -> None:
    github.answers[COMMENTS] = [comment(i, "clean") for i in range(1, 101)] + [comment(101)]
    assert run() == 3
    assert read(ROWS)["rows"][0]["url"] == comment(101)["html_url"]
    assert len(github.scanned) == 101


def test_the_record_repeats_the_private_text(github: GitHub, capsys: pytest.CaptureFixture[str],
                                            caplog: pytest.LogCaptureFixture) -> None:
    github.answers[COMMENTS] = [comment(1)]
    assert run() == 3
    assert SECRET not in json.dumps([read(ROWS), read(RECORD)])
    github.answers[COMMENTS] = 403
    assert run() == 1
    assert SECRET not in json.dumps(read(RECORD))
    assert SECRET not in str(capsys.readouterr()) + caplog.text


def test_a_private_repository_is_scanned_as_if_it_were_public(github: GitHub) -> None:
    github.answers[ROOT] = {"private": True}
    assert run() == 0
    assert github.calls == [ROOT]
    assert "private" in read(RECORD)["summary"]


def test_pull_titles_or_review_comments_escape_the_scan(github: GitHub) -> None:
    pull = "https://github.com/acme/a/pull/7"
    issue = {"html_url": pull, "updated_at": UPDATED, "title": SECRET, "body": "description"}
    review = {"html_url": pull + "#discussion_r88", "updated_at": UPDATED, "body": SECRET}
    github.answers[ROOT + "/issues"] = [issue]
    github.answers[ROOT + "/pulls/comments"] = [review]
    assert run() == 3
    assert github.scanned == [SECRET + "\ndescription", SECRET]
    assert [row["kind"] for row in read(ROWS)["rows"]] == ["issue", "review_comment"]
    github.answers[ROOT + "/issues"] = github.answers[ROOT + "/pulls/comments"] = []
    github.answers[ROOT + "/issues/7"] = dict(issue, title=None, body=None)
    github.answers[ROOT + "/pulls/comments/88"] = dict(review, body=None)
    assert run() == 0
    assert read(ROWS)["rows"] == []


@pytest.mark.parametrize("status", [404, 410])
def test_a_deleted_comment_stays_on_the_list(github: GitHub, status: int) -> None:
    github.answers[COMMENTS] = [comment(1)]
    assert run() == 3
    github.answers[COMMENTS] = []
    github.answers[COMMENTS + "/1"] = status
    assert run() == 0
    assert read(ROWS)["rows"] == []


@pytest.mark.parametrize("bad", [{}, [{"title": "title", "body": SECRET, "updated_at": UPDATED}],
                                 [{"html_url": "https://github.com/acme/b/issues/1", "title": "title", "body": SECRET}], 404])
def test_a_partial_read_moves_the_start_past_unread_text(github: GitHub, bad: object) -> None:
    assert run() == 0
    previous = read(ROWS)
    github.answers[COMMENTS] = [comment(1)]
    github.answers["/repos/acme/b"] = {"private": False}
    github.answers["/repos/acme/b/issues"] = bad
    github.answers["/repos/acme/b/issues/comments"] = []
    github.answers["/repos/acme/b/pulls/comments"] = []
    assert run("a", "--repo", "b") == 1
    assert read(ROWS) == previous
    assert {row["key"] for row in read(RECORD)["findings"]} == {"a", "b"}


def test_a_retired_repository_blocks_the_remaining_scans(github: GitHub) -> None:
    save({"generated_utc": UPDATED, "rows": [
        {"repo": "old", "url": "https://github.com/acme/old/issues/1", "kind": "issue", "found": FOUND},
    ]})
    github.answers[COMMENTS] = [comment(1)]
    assert run() == 3
    assert [row["repo"] for row in read(ROWS)["rows"]] == ["a"]
    assert github.since == [datetime.fromisoformat(UPDATED) - timedelta(hours=1)] * 3


def test_a_transferred_issue_freezes_the_scan_window(github: GitHub) -> None:
    issue = {"html_url": "https://github.com/acme/a/issues/7", "updated_at": UPDATED, "title": SECRET, "body": None}
    github.answers[ROOT + "/issues"] = [issue]
    assert run() == 3
    github.answers[ROOT + "/issues"] = []
    github.answers[ROOT + "/issues/7"] = dict(issue, html_url="https://github.com/acme/b/issues/9")
    assert run() == 0
    assert read(ROWS)["rows"] == []
    assert github.scanned == [SECRET]


@pytest.mark.parametrize("url", ["https://github.com/acme/a/issues/8", "https://example.org/acme/b/issues/9"])
def test_a_bad_recheck_is_mistaken_for_a_transfer(github: GitHub, url: str) -> None:
    save({"generated_utc": UPDATED, "rows": [
        {"repo": "a", "url": "https://github.com/acme/a/issues/7", "kind": "issue", "found": FOUND},
    ]})
    previous = read(ROWS)
    github.answers[ROOT + "/issues/7"] = {"html_url": url, "updated_at": UPDATED, "title": SECRET, "body": None}
    assert run() == 1
    assert read(ROWS) == previous


@pytest.mark.parametrize("row", [{}, {"repo": "old", "url": comment(1)["html_url"], "kind": "comment", "found": FOUND}])
def test_unreadable_rows_are_treated_as_the_first_run(github: GitHub, row: dict[str, object]) -> None:
    save({"generated_utc": UPDATED, "rows": [row]})
    assert run() == 1
    assert read(ROWS)["rows"] == [row]
    assert not github.calls


def test_denied_access_resets_the_window_to_one_day(github: GitHub) -> None:
    s3 = boto3.client("s3")
    save({"generated_utc": UPDATED, "rows": []})
    s3.put_bucket_policy(Bucket=BUCKET, Policy=json.dumps({
        "Version": "2012-10-17", "Statement": [{"Effect": "Deny", "Principal": "*", "Action": "s3:GetObject",
                                                "Resource": f"arn:aws:s3:::{BUCKET}/{ROWS}"}],
    }))
    assert run() == 1
    assert not github.calls
    s3.delete_bucket_policy(Bucket=BUCKET)
    assert read(ROWS)["generated_utc"] == UPDATED
