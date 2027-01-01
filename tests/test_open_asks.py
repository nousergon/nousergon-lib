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
WRITES: list[tuple[str, str, dict[str, object]]] = []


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

    def write(repo: str, method: str, path: str, body: dict[str, object]) -> None:
        if repo == "locked":
            raise urllib.error.HTTPError(path, 403, "secret text", Message(), None)
        WRITES.append((method, path, body))

    WRITES.clear()
    monkeypatch.setattr(open_asks, "api_json", api)
    monkeypatch.setattr(open_asks, "app_write", write)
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


def run(*repos: str, extra: tuple[str, ...] = ()) -> tuple[int, dict[int, str]]:
    code = open_asks.main([*(part for repo in repos for part in ("--repo", repo)), *ARGS, *extra])
    return code, {row["number"]: row["outcome"] for row in published(ROWS)["rows"]}


def test_an_ask_without_a_readable_line_is_hidden_or_closed(asks: dict[tuple[str, str], list[dict[str, object]]]) -> None:
    asks["acme/a", "ask:run"] = [issue(1, None), issue(2, "Closes-when: somebody says so"), issue(3, f"{FRESH}\n{FRESH}")]
    assert run("acme/a") == (3, {1: "NO_LINE", 2: "BAD_LINE", 3: "BAD_LINE"})
    assert [bool(row["reason"]) for row in published(ROWS)["rows"]] == [False, True, True]


def test_an_ask_without_a_line_makes_the_record_attention_and_is_named(
        asks: dict[tuple[str, str], list[dict[str, object]]]) -> None:
    asks["acme/a", "ask:run"] = [issue(1, None)]
    assert run("acme/a") == (3, {1: "NO_LINE"})
    record = published("ops/checks/open-asks/latest.json")
    assert record["status"] == "attention"
    assert "#1" in record["findings"][0]["detail"] and "NO_LINE" in record["findings"][0]["detail"]


def test_an_ask_with_a_broken_line_makes_the_record_attention_and_is_named(
        asks: dict[tuple[str, str], list[dict[str, object]]]) -> None:
    asks["acme/a", "ask:run"] = [issue(2, "Closes-when: somebody says so")]
    assert run("acme/a") == (3, {2: "BAD_LINE"})
    record = published("ops/checks/open-asks/latest.json")
    assert record["status"] == "attention"
    assert "#2" in record["findings"][0]["detail"] and "BAD_LINE" in record["findings"][0]["detail"]


def test_an_ask_with_a_no_line_label_keeps_its_row_and_is_no_finding(
        asks: dict[tuple[str, str], list[dict[str, object]]]) -> None:
    asks["acme/a", "ask:run"] = [issue(1, None, labels=[{"name": "ask:person"}])]
    assert run("acme/a", extra=("--no-line-label", "ask:person")) == (0, {1: "NO_LINE"})
    record = published("ops/checks/open-asks/latest.json")
    assert (record["status"], record["findings"]) == ("ok", [])


def test_excluded_work_is_counted_as_an_ask_or_closed(
        asks: dict[tuple[str, str], list[dict[str, object]]]) -> None:
    extra = ("--not-label", "work:ready", "--not-label", "work:queued")
    asks["acme/a", "ask:run"] = [
        issue(1, None, labels=[{"name": "ask:run"}, {"name": "work:ready"}]),
        issue(2, FRESH, labels=["ask:run", "work:queued"])]
    assert run("acme/a", extra=extra) == (0, {})
    assert published("ops/checks/open-asks/latest.json")["status"] == "ok"
    asks["acme/a", "ask:run"].append(issue(3, None, labels=["ask:run"]))
    assert run("acme/a", extra=extra) == (3, {3: "NO_LINE"})
    record = published("ops/checks/open-asks/latest.json")
    assert record["status"] == "attention"
    assert record["findings"][0]["detail"] == "1 NO_LINE: #3 NO_LINE Ask 3"
    assert WRITES == []


def test_missing_labels_let_excluded_work_be_closed(
        asks: dict[tuple[str, str], list[dict[str, object]]]) -> None:
    asks["acme/a", "ask:run"] = [issue(1, GONE)]
    before = run("acme/a")
    asks["acme/a", "ask:run"] = [issue(2, FRESH)]
    assert run("acme/a", extra=("--not-label", "work:ready")) == (1, before[1])
    assert WRITES == []


def test_one_met_condition_closes_an_ask_whose_other_condition_is_not(asks: dict[tuple[str, str], list[dict[str, object]]]) -> None:
    asks["acme/a", "ask:run"] = [
        issue(1, FRESH), issue(2, GONE), issue(3, f"{FRESH} & {GONE.removeprefix('Closes-when: ')}"),
        issue(4, f"{FRESH} & {UNREAD.removeprefix('Closes-when: ')}")]
    assert run("acme/a") == (0, {2: "UNMET", 3: "UNMET", 4: "UNMEASURABLE"})
    assert {path for _, path, _ in WRITES} == {"/repos/acme/a/issues/1", "/repos/acme/a/issues/1/comments"}


def test_asks_past_the_first_page_or_under_the_second_label_are_missed_and_pull_requests_counted(
        asks: dict[tuple[str, str], list[dict[str, object]]]) -> None:
    asks["acme/a", "ask:run"] = [issue(number, GONE) for number in range(1, 151)]
    asks["acme/a", "ask:decide"] = [issue(150, GONE), issue(151, None), issue(152, FRESH, pull_request={})]
    _, rows = run("acme/a")
    assert sorted(rows) == list(range(1, 152))


def test_a_repository_that_cannot_be_read_empties_the_page(
        asks: dict[tuple[str, str], list[dict[str, object]]], capsys: pytest.CaptureFixture[str]) -> None:
    asks["acme/a", "ask:run"] = [issue(1, GONE)]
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


def test_an_ask_stays_after_it_is_done_or_closes_without_saying_what_was_measured(
        asks: dict[tuple[str, str], list[dict[str, object]]]) -> None:
    asks["acme/a", "ask:run"] = [issue(1, FRESH)]
    assert run("acme/a") == (0, {})
    (_, comments, comment), (method, path, state) = WRITES
    assert comments == "/repos/acme/a/issues/1/comments"
    assert f"`s3-fresh:s3://{BUCKET}/there.json@24h`: last modified" in str(comment["body"])
    assert (method, path, state) == ("PATCH", "/repos/acme/a/issues/1", {"state": "closed", "state_reason": "completed"})


def test_a_hand_run_closes_asks(asks: dict[tuple[str, str], list[dict[str, object]]], capsys: pytest.CaptureFixture[str]) -> None:
    asks["acme/a", "ask:run"] = [issue(1, FRESH)]
    open_asks.main(["--repo", "acme/a", *ARGS[:-1]])
    assert (WRITES, '"outcome": "MET"' in capsys.readouterr().out) == ([], True)


def test_an_ask_that_could_not_be_closed_leaves_the_list(asks: dict[tuple[str, str], list[dict[str, object]]]) -> None:
    asks["acme/locked", "ask:run"] = [issue(1, GONE)]
    before = run("acme/locked")
    asks["acme/locked", "ask:run"] = [issue(1, FRESH)]
    assert run("acme/locked") == (1, before[1])


def test_an_ask_for_a_later_day_is_shown_as_due_now(asks: dict[tuple[str, str], list[dict[str, object]]]) -> None:
    asks["acme/a", "ask:run"] = [issue(1, f"Due: 2027-01-05\n{GONE}"), issue(2, "Due: 2027-02-30"), issue(3, GONE)]
    assert run("acme/a") == (3, {1: "UNMET", 2: "BAD_LINE", 3: "UNMET"})
    assert [row["due"] for row in published(ROWS)["rows"]] == ["2027-01-05", None, None]


def test_a_due_time_loses_its_offset_or_a_bad_one_hides_the_ask(asks: dict[tuple[str, str], list[dict[str, object]]]) -> None:
    lines = ["2028-03-01 16:45", "2028-07-01", "2028-03-01 25:00", "2028-03-01 4:45"]
    asks["acme/a", "ask:run"] = [issue(number, f"Due: {line}\r\n{GONE}") for number, line in enumerate(lines)]
    assert run("acme/a") == (3, {0: "UNMET", 1: "UNMET", 2: "BAD_LINE", 3: "BAD_LINE"})
    assert [(row["due"], row["starts"]) for row in published(ROWS)["rows"]] == [
        ("2028-03-01", "2028-03-01T16:45:00-08:00"), ("2028-07-01", "2028-07-01T00:00:00-07:00"), (None, None), (None, None)]
