"""GitHub REST answers after redirects, with invented names and real S3 record formats."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import boto3
import pytest
from moto import mock_aws

from nousergon_lib import env, issue_rules, public_texts
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV, key_for
from nousergon_lib.run_check import rows_key
from tests.test_env import registry_document

BUCKET = "example-bucket"
CHECK = "public-texts"
ROWS = rows_key(CHECK, "rows")
AT = "2026-03-08T07:30:00Z"
PRIVATE = "internal wording"
FOUND = ["private-name in line 1"]


def item(page: str, body: str | None = PRIVATE, *, owner: str = "acme", **extra: object) -> dict[str, Any]:
    return {"html_url": f"https://github.com/{owner}/{page}", "updated_at": AT, "body": body, **extra}


def row(page: str = "a/issues/7", kind: str = "issue", *, owner: str = "acme") -> dict[str, object]:
    return {"repo": page.split("/")[0], "url": item(page, owner=owner)["html_url"], "kind": kind, "found": FOUND}


def put(data: object) -> None:
    boto3.client("s3").put_object(Bucket=BUCKET, Key=ROWS, Body=json.dumps(data).encode())


def read(key: str = ROWS) -> dict[str, Any]:
    return json.loads(boto3.client("s3").get_object(Bucket=BUCKET, Key=key)["Body"].read())


def run(*names: str, owner: str = "acme", check_id: str = CHECK, bucket: str | None = BUCKET) -> int:
    target = [] if bucket is None else ["--bucket", bucket]
    return public_texts.main(["--owner", owner, *(arg for name in names for arg in ("--repo", name)),
                              "--check-id", check_id, *target, "--cadence-minutes", "60", "--grace-minutes", "30", "--publish"])


class GitHub:
    def __init__(self) -> None:
        self.answers: dict[str, Any] = {
            "a": {"id": 1, "full_name": "acme/a", "private": False},
            "b": {"id": 2, "full_name": "acme/b", "private": False},
        }
        self.calls: list[str] = []
        self.since: list[str] = []
        self.scanned: list[str] = []

    def get(self, method: str, path: str, token: str) -> tuple[object, str]:
        url = urlsplit(path)
        assert method == "GET" and url.path.startswith("/repos/")
        full = url.path.removeprefix("/repos/")
        key = full.removeprefix("acme/")
        self.calls.append(key)
        if url.query:
            query = parse_qs(url.query)
            assert full.split("/", 2)[2] in ("issues", "issues/comments", "pulls/comments")
            if key.endswith("/issues"):
                assert query["state"] == ["all"]
            self.since.extend(query["since"])
            size = int(query["per_page"][0])
            start = (int(query["page"][0]) - 1) * size
            return self.answers.get(key, [])[start:start + size], ""
        answer = self.answers.get(key, 404)
        if isinstance(answer, int):
            raise HTTPError(path, answer, "withheld error", Message(), None)
        return answer, ""


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[GitHub]:
    github = GitHub()
    names = tmp_path / "names"
    names.write_text(PRIVATE)
    monkeypatch.setenv("AGENT_PR_PRIVATE_NAMES", str(names))
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setattr(public_texts, "api_json", github.get)
    # Exercise check_text's private-name rule even on runners without the Gitleaks CLI.
    monkeypatch.setattr(issue_rules, "_gitleaks", lambda text, publication: [])
    check = issue_rules.check_text

    def scan(text: str) -> None:
        github.scanned.append(text)
        check(text)

    monkeypatch.setattr(issue_rules, "check_text", scan)
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket=BUCKET)
        yield github


def test_omitted_bucket_rechecks_and_publishes_in_selected_environment(
        gh: GitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    registry = registry_document()
    registry["environments"]["staging"]["buckets"]["research"] = BUCKET
    path = tmp_path / "registry.yaml"
    path.write_text(json.dumps(registry))
    monkeypatch.setenv(env.REGISTRY_VAR, str(path))
    monkeypatch.setenv(env.ENV_VAR, "staging")
    put({"generated_utc": AT, "rows": [row()]})
    gh.answers["a/issues/7"] = item("a/issues/7", title=None)
    assert run("a", bucket=None) == 3
    assert read(key_for(CHECK))["status"] == "attention"
    gh.answers["a/issues/7"]["body"] = None
    assert run("a", bucket=None) == 0
    assert read()["rows"] == [] and read(key_for(CHECK))["status"] == "ok"


def test_unreadable_registry_requires_explicit_bucket(
        gh: GitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv(env.REGISTRY_VAR, str(tmp_path / "private-path"))
    with pytest.raises(SystemExit) as refused:
        run("a", bucket=None)
    assert refused.value.code == 2 and not gh.calls
    assert "private-path" not in capsys.readouterr().err
    assert run("a") == 0


@pytest.mark.parametrize("repos", [("a",), ("renamed",), ("a", "renamed")])
def test_quiet_rename_keeps_the_issue_until_clean(gh: GitHub, repos: tuple[str, ...]) -> None:
    put({"generated_utc": AT, "rows": [row()]})
    gh.answers["a"] = gh.answers["renamed"] = {"id": 1, "full_name": "acme/renamed", "private": False}
    gh.answers["renamed/issues/7"] = item("renamed/issues/7", title=None)
    assert run(*repos) == 3
    assert read()["rows"] == [row("renamed/issues/7")]
    assert datetime.fromisoformat(read()["generated_utc"]) > datetime.fromisoformat(AT)
    assert gh.calls.count("renamed/issues/7") == gh.calls.count("renamed/issues") == 1
    assert {f["key"] for f in read(key_for(CHECK))["findings"]} == set(repos)
    gh.answers["renamed/issues/7"]["body"] = None
    assert run(*repos) == 0
    assert read()["rows"] == []


def test_updated_owner_rechecks_saved_issue_by_repository_id(gh: GitHub) -> None:
    put({"generated_utc": AT, "rows": [row()]})
    gh.answers["a"] = gh.answers["neworg/a"] = {"id": 1, "full_name": "neworg/a", "private": False}
    gh.answers["neworg/a/issues/7"] = item("a/issues/7", owner="neworg", title=None)
    assert run("a", owner="neworg") == 3
    assert read()["rows"] == [row(owner="neworg")] and read()["generated_utc"] != AT
    assert gh.calls.count("a") == gh.calls.count("neworg/a/issues/7") == 1


@pytest.mark.parametrize("failed_lookup", [False, True])
def test_retired_or_unavailable_transfer_does_not_block_other_rechecks(gh: GitHub, failed_lookup: bool) -> None:
    saved = {"generated_utc": AT, "rows": [row(owner="neworg"), row("b/issues/3")]}
    put(saved)
    gh.answers["neworg/a"] = {"id": 1, "full_name": "neworg/a", "private": False}
    gh.answers["b/issues/3"] = item("b/issues/3", None, title=None)
    if failed_lookup:
        gh.answers["a"] = 503
        assert run("a", "b") == 1 and read() == saved
        assert [f["key"] for f in read(key_for(CHECK))["findings"]] == ["a"]
    else:
        assert run("b") == 0 and read()["rows"] == []
    assert "neworg/a" in gh.calls and "neworg/a/issues/7" not in gh.calls
    assert "b/issues/3" in gh.calls


def test_alias_and_listing_do_not_duplicate_saved_comment_or_fetch_it_twice(gh: GitHub) -> None:
    old = row("a/pull/7#issuecomment-88", "comment")
    put({"generated_utc": AT, "rows": [old, old]})
    gh.answers["a"] = gh.answers["new"] = {"id": 1, "full_name": "acme/New", "private": False}
    page = "New/pull/7#issuecomment-88"
    gh.answers["New/issues/comments"] = [item(page)]
    assert run("a", "new") == 3
    assert read()["rows"] == [row(page, "comment")]
    assert gh.scanned == [PRIVATE]
    gh.answers["New/issues/comments"] = []
    gh.answers["New/issues/comments/88"] = item(page, None)
    assert run("a") == 0
    assert read()["rows"] == []


@pytest.mark.parametrize("repos", [("a", "new"), ("new", "a")])
def test_conflicting_visibility_neither_reads_private_text_nor_clears_history(
        gh: GitHub, repos: tuple[str, ...]) -> None:
    saved = {"generated_utc": AT, "rows": [row()]}
    put(saved)
    gh.answers["a"]["full_name"] = "acme/new"
    gh.answers["new"] = {**gh.answers["a"], "private": True}
    assert run(*repos, "b") == 1 and read() == saved
    assert not any(path.startswith(("a/", "new/")) for path in gh.calls)
    assert "b/pulls/comments" in gh.calls
    assert {f["key"] for f in read(key_for(CHECK))["findings"]} == set(repos)


@pytest.mark.parametrize("old", [404, 410, {"id": 3, "full_name": "acme/other", "private": False}])
def test_transfer_and_retired_repository_leave_only_independent_finding(gh: GitHub, old: object) -> None:
    put({"generated_utc": AT, "rows": [row(), row("old/issues/7")]})
    gh.answers["old"] = old
    gh.answers["a/issues/7"] = item("destination/issues/9", "transferred text", title=None)
    gh.answers["b/issues"] = [item("b/issues/3", title=None)]
    assert run("a", "b") == 3
    assert read()["generated_utc"] != AT and read()["rows"] == [row("b/issues/3")]
    assert gh.scanned == [PRIVATE]
    assert "destination" not in json.dumps(read(key_for(CHECK)))
    assert "other/issues/7" not in gh.calls and "old/issues/7" not in gh.calls


@pytest.mark.parametrize("change", [
    {"a": {"id": True, "full_name": "acme/a", "private": False}},
    {"a": {"id": 0, "full_name": "acme/a", "private": False}},
    {"a": {"id": 1, "full_name": "acme/..", "private": False}},
    {"a": {"id": 1, "full_name": "acme/" + "a" * 101, "private": False}},
    {"a": {"id": 1, "full_name": "a" * 40 + "/a", "private": False}},
    {"a": {"id": 1, "full_name": "acme/a", "private": 0}},
    {"a": 404}, {"old": 503},
    {"a/issues/7": item("a/issues/9", title=None)},
    {"a/issues/7": item("other/issues/9#issuecomment-4", title=None)},
    {"a/issues/7": item("other/issues/9?bad", title=None)},
    {"a/issues": [item("b/issues/7", title=None)]},
    {"a/issues": [item("a/pull/7")]},
    {"a/issues/comments": [{"html_url": item("a/issues/7#issuecomment-4")["html_url"], "body": None}]},
    {"a/issues/comments": [{"updated_at": AT, "body": None}]},
])
def test_incomplete_read_preserves_checkpoint_and_reads_next_repo(gh: GitHub, change: dict[str, Any]) -> None:
    saved = {"generated_utc": AT, "rows": [row(), row("old/issues/7")]}
    put(saved)
    gh.answers.update({"old": 404, "a/issues/7": 410, **change})
    assert run("a", "b") == 1
    assert read() == saved and "b/pulls/comments" in gh.calls
    record = read(key_for(CHECK))
    assert record["status"] == "error" and "a" in {f["key"] for f in record["findings"]}
    assert "withheld error" not in json.dumps(record)


def test_unavailable_scanner_cannot_clear_a_finding(gh: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = {"generated_utc": AT, "rows": [row()]}
    put(saved)
    monkeypatch.delenv("AGENT_PR_PRIVATE_NAMES")
    gh.answers["a/issues/7"] = item("a/issues/7", title=None)
    assert run("a", "b") == 1
    assert read() == saved and "b/issues" in gh.calls
    assert read(key_for(CHECK))["findings"][0]["key"] == "a"


@pytest.mark.parametrize("bad", [{}, {"generated_utc": "invalid"}, {"generated_utc": AT[:-1]},
                                 {"generated_utc": "2999-01-01T00:00:00Z"}, {"generated_utc": AT, "rows": [{}]}])
def test_bad_history_is_not_a_first_run(gh: GitHub, bad: dict[str, Any]) -> None:
    saved = {"rows": [], **bad}
    put(saved)
    assert run("a") == 1 and read() == saved


def test_first_run_looks_back_an_elapsed_day_and_overlap_crosses_dst(gh: GitHub) -> None:
    now = datetime(2026, 3, 8, 5, tzinfo=ZoneInfo("America/New_York"))
    public_texts.measure("acme", ["a"], BUCKET, CHECK, now, [])
    assert gh.since == ["2026-03-07T09:00:00Z"] * 3
    put({"generated_utc": "2026-03-08T03:30:00-04:00", "rows": []})
    public_texts.measure("acme", ["a"], BUCKET, CHECK, now + timedelta(hours=1), [])
    assert gh.since[3:] == ["2026-03-08T06:30:00Z"] * 3


@pytest.mark.parametrize("code", [404, 410])
def test_deleted_review_comment_and_private_repo_are_skipped(gh: GitHub, code: int) -> None:
    put({"generated_utc": AT, "rows": [row("a/pull/7#discussion_r123", "review-comment"), row("b/issues/1")]})
    gh.answers["a/pulls/comments/123"] = code
    gh.answers["b"]["private"] = True
    assert run("a", "b") == 0 and read()["rows"] == []
    assert "a/pulls/comments/123" in gh.calls and not any(path.startswith("b/") for path in gh.calls)
    assert "b: private" in read(key_for(CHECK))["summary"]


def test_page_two_pull_title_and_review_are_found_without_printing_text(gh: GitHub, capsys: pytest.CaptureFixture[str]) -> None:
    gh.answers["a/issues"] = [item("a/pull/7", None, title=PRIVATE)]
    gh.answers["a/issues/comments"] = [item(f"a/issues/8#issuecomment-{n}", None) for n in range(1, 101)]
    gh.answers["a/issues/comments"].append(item("a/issues/8#issuecomment-101"))
    gh.answers["a/pulls/comments"] = [item("a/pull/7#discussion_r2")]
    assert run("a") == 3
    assert read()["rows"] == [row("a/pull/7"), row("a/issues/8#issuecomment-101", "comment"),
                              row("a/pull/7#discussion_r2", "review-comment")]
    assert PRIVATE not in json.dumps(read(key_for(CHECK))) + str(capsys.readouterr())


def test_unresolved_alias_is_tried_once_and_does_not_stop_other_rechecks(gh: GitHub) -> None:
    saved = {"generated_utc": AT, "rows": [row("old/issues/1"), row("Old/issues/2"), row()]}
    put(saved)
    gh.answers["old"] = 503
    gh.answers["a/issues/7"] = item("a/issues/7", title=None)
    assert run("a") == 1 and read() == saved
    assert gh.calls.count("old") == 1 and gh.scanned == [PRIVATE]


def test_unreadable_storage_is_not_a_missing_key(gh: GitHub) -> None:
    boto3.client("s3").put_object(Bucket=BUCKET, Key=ROWS, Body=b"broken")
    assert run("a") == 1 and "a/issues" in gh.calls
    assert boto3.client("s3").get_object(Bucket=BUCKET, Key=ROWS)["Body"].read() == b"broken"


def test_failed_verdict_publish_preserves_previous_rows(gh: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = {"generated_utc": AT, "rows": [row()]}
    put(saved)
    gh.answers["a/issues/7"] = 404
    monkeypatch.setattr("nousergon_lib.run_check.emit", lambda *args, **kwargs: None)
    assert run("a") == 1 and read() == saved
    assert "a/issues/7" in gh.calls


def test_quiet_comment_rebases_by_anchor_and_uses_only_its_check_id(gh: GitHub) -> None:
    saved = {"generated_utc": AT, "rows": [row("A/issues/7#issuecomment-88", "comment")]}
    put(saved)
    gh.answers["a"] = gh.answers["new"] = {"id": 1, "full_name": "acme/New", "private": False}
    gh.answers["New/issues/comments/88"] = item("New/issues/7#issuecomment-88")
    assert run("new", check_id="another-check") == 0
    assert read(rows_key("another-check", "rows"))["rows"] == [] and read() == saved
    assert run("new") == 3
    assert read()["rows"] == [row("New/issues/7#issuecomment-88", "comment")]
    assert gh.calls.count("a") == gh.calls.count("New/issues/comments/88") == 1
