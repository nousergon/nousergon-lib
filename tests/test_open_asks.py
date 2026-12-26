"""Each test names the production failure it prevents. All names are invented."""

from __future__ import annotations

import json
import urllib.error
from collections.abc import Iterator
from email.message import Message
from typing import Any
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
from moto import mock_aws

from nousergon_lib import open_asks
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV

BUCKET = "example-bucket"
ROWS = "ops/checks/open-asks/rows.json"
ARGS = ["--label", "ask:run", "--label", "ask:decide", "--bucket", BUCKET, "--cadence-minutes", "60",
        "--grace-minutes", "30", "--publish"]
FRESH = f"Closes-when: s3-fresh:s3://{BUCKET}/there.json@24h"
GONE = f"Closes-when: s3-fresh:s3://{BUCKET}/not-there.json@24h"
UNREAD = "Closes-when: alarm-ok:no-such-alarm"


def issue(number: int, body: str | None, **more: object) -> dict[str, object]:
    return {"number": number, "title": f"Ask {number}", "body": body, **more}


@pytest.fixture
def asks(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[tuple[str, str], list[dict[str, object]]]]:
    """Open issues per repository and label. A repository without any entry answers 403."""
    issues: dict[tuple[str, str], list[dict[str, object]]] = {}

    def api(_method: str, path: str, _token: str) -> tuple[object, str]:
        url = urlsplit(path)
        repo, query = url.path.removeprefix("/repos/").removesuffix("/issues"), parse_qs(url.query)
        if not any(known == repo for known, _ in issues):
            raise urllib.error.HTTPError(path, 403, "secret text", Message(), None)
        first = (int(query["page"][0]) - 1) * int(query["per_page"][0])
        return issues.get((repo, query["labels"][0]), [])[first:first + int(query["per_page"][0])], ""

    monkeypatch.setattr(open_asks, "api_json", api)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket=BUCKET)
        s3.put_object(Bucket=BUCKET, Key="there.json", Body=b"{}")
        yield issues


def published(key: str) -> dict[str, Any]:
    return json.loads(boto3.client("s3").get_object(Bucket=BUCKET, Key=key)["Body"].read())


def run(*repos: str) -> tuple[int, dict[int, str]]:
    code = open_asks.main([*(part for repo in repos for part in ("--repo", repo)), *ARGS])
    return code, {row["number"]: row["outcome"] for row in published(ROWS)["rows"]}


def test_an_ask_without_a_readable_line_is_hidden_or_shown_as_met(asks: dict[tuple[str, str], list[dict[str, object]]]) -> None:
    asks["acme/a", "ask:run"] = [issue(1, None), issue(2, "Closes-when: somebody says so"), issue(3, f"{FRESH}\n{FRESH}")]
    assert run("acme/a") == (0, {1: "NO_LINE", 2: "BAD_LINE", 3: "BAD_LINE"})
    assert [bool(row["reason"]) for row in published(ROWS)["rows"]] == [False, True, True]


def test_one_met_condition_hides_another_that_is_not(asks: dict[tuple[str, str], list[dict[str, object]]]) -> None:
    asks["acme/a", "ask:run"] = [
        issue(1, FRESH), issue(2, GONE), issue(3, f"{FRESH} & {GONE.removeprefix('Closes-when: ')}"),
        issue(4, f"{FRESH} & {UNREAD.removeprefix('Closes-when: ')}")]
    assert run("acme/a") == (0, {1: "MET", 2: "UNMET", 3: "UNMET", 4: "UNMEASURABLE"})


def test_asks_past_the_first_page_or_under_the_second_label_are_missed_and_pull_requests_counted(
        asks: dict[tuple[str, str], list[dict[str, object]]]) -> None:
    asks["acme/a", "ask:run"] = [issue(number, FRESH) for number in range(1, 151)]
    asks["acme/a", "ask:decide"] = [issue(150, FRESH), issue(151, None), issue(152, FRESH, pull_request={})]
    _, rows = run("acme/a")
    assert sorted(rows) == list(range(1, 152))


def test_a_repository_that_cannot_be_read_empties_the_page(
        asks: dict[tuple[str, str], list[dict[str, object]]], capsys: pytest.CaptureFixture[str]) -> None:
    asks["acme/a", "ask:run"] = [issue(1, FRESH)]
    asks["acme/b", "ask:run"] = [issue(2, GONE)]
    before = run("acme/a", "acme/b")
    del asks["acme/b", "ask:run"]
    assert run("acme/a", "acme/b") == (1, before[1])
    record = published("ops/checks/open-asks/latest.json")
    assert (record["status"], [finding["key"] for finding in record["findings"]]) == ("error", ["acme/b"])
    assert "secret" not in json.dumps(record) + capsys.readouterr().out


def test_a_lost_grant_reads_as_a_healthy_check(asks: dict[tuple[str, str], list[dict[str, object]]]) -> None:
    asks["acme/a", "ask:run"] = [issue(1, UNREAD), issue(2, None)]
    assert run("acme/a") == (1, {1: "UNMEASURABLE", 2: "NO_LINE"})


def test_a_red_line_pull_request_waiting_for_approval_is_missing_from_the_asks(
        asks: dict[tuple[str, str], list[dict[str, object]]], monkeypatch: pytest.MonkeyPatch) -> None:
    """agent_pr labels a pull request it refused as a red line; the owner must see it beside the issues."""
    asks["acme/a", "ask:run"] = [issue(1, FRESH)]
    issues_api = open_asks.api_json
    pulls = {"ask:run": [issue(7, "Text\nMerge: owner red line 3 · Operator: none", pull_request={},
                               repository_url="https://api.github.com/repos/acme/b")],
             "ask:decide": [issue(8, None, pull_request={}, repository_url="https://api.github.com/repos/acme/c")]}

    def api(method: str, path: str, token: str) -> tuple[object, str]:
        url = urlsplit(path)
        if url.path != "/search/issues":
            return issues_api(method, path, token)
        query = parse_qs(url.query)["q"][0]
        assert "org:acme" in query and "is:pr is:open" in query
        label = query.split('label:"', 1)[1].rstrip('"')
        return {"incomplete_results": False, "items": pulls[label]}, ""

    monkeypatch.setattr(open_asks, "api_json", api)
    assert open_asks.main(["--repo", "acme/a", "--pulls-in", "acme", *ARGS]) == 0
    rows = {(row["repo"], row["number"]): row for row in published(ROWS)["rows"]}
    assert {key: (row["kind"], row["outcome"]) for key, row in rows.items()} == {
        ("acme/a", 1): ("issue", "MET"), ("acme/b", 7): ("pull", "APPROVAL"), ("acme/c", 8): ("pull", "APPROVAL")}
    assert rows["acme/b", 7]["reason"] == "owner red line 3 · Operator: none"

    def broken(method: str, path: str, token: str) -> tuple[object, str]:
        if urlsplit(path).path == "/search/issues":
            return {"incomplete_results": True, "items": []}, ""
        return issues_api(method, path, token)

    monkeypatch.setattr(open_asks, "api_json", broken)
    assert open_asks.main(["--repo", "acme/a", "--pulls-in", "acme", *ARGS]) == 1
    assert len(published(ROWS)["rows"]) == 3
