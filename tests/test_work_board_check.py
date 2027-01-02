"""Exercise the Work check through its published fleet record."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from email.message import Message
from urllib.error import HTTPError

import boto3
import pytest
from moto import mock_aws

from nousergon_lib import work_board_check
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV, key_for
from nousergon_lib.run_check import ATTENTION_EXIT

_CLOSED = {"state": "closed", "state_reason": "not_planned", "closed_at": "2026-12-30T16:07:00Z"}
_SHIPRU = {"table": "issue", "issue": "acme/app#7", "stage": "ready", "ended": None}
_LEDGER = {"table": "item", "item": "app#7", "url": "https://github.com/acme/app/issues/7", "state": "in progress"}


@pytest.fixture
def board(monkeypatch):
    class Board:
        bucket = "example-bucket"

        def __init__(self, s3):
            self.s3 = s3
            self.calls = []
            self.answer = {"state": "open", "closed_at": None}
            now = datetime.now(timezone.utc).isoformat()
            self.records = {"ledger": {"generated_utc": now, "rows": []},
                            "shipru": {"ran_at": now, "rows": [_SHIPRU]},
                            "gen": {"ran_at": now, "rows": []}}

        def github(self, method, path, token):
            assert method == "GET" and token == "test-token"
            self.calls.append(path)
            if isinstance(self.answer, int):
                raise HTTPError(path, self.answer, "private-error", Message(), None)
            return {"number": int(path.split("/")[-1]), **self.answer}, ""

        def run(self, expected=0, *, gen_key="gen"):
            for key, record in self.records.items():
                self.s3.put_object(Bucket=self.bucket, Key=key, Body=json.dumps(record).encode())
            assert work_board_check.main([
                "--bucket", self.bucket, "--publish", "--cadence-minutes", "1440", "--grace-minutes", "30",
                "--ledger-key", "ledger", "--shipru-key", "shipru", "--gen-key", gen_key, "--owner", "acme",
            ]) == expected
            result = json.loads(self.s3.get_object(Bucket=self.bucket, Key=key_for("work-board"))["Body"].read())
            assert result["status"] == {0: "ok", ATTENTION_EXIT: "attention", 1: "error"}[expected]
            assert result["cadence_minutes"] == 1440
            assert "private" not in json.dumps(result)
            return result["findings"]

    with mock_aws():
        monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
        monkeypatch.setenv("GITHUB_TOKEN", "test-token")
        monkeypatch.delenv("RUN_TOKEN", raising=False)
        monkeypatch.delenv("AE_PIPELINE_ROLE", raising=False)
        fake = Board(boto3.client("s3", region_name="us-east-1"))
        fake.s3.create_bucket(Bucket=fake.bucket)
        monkeypatch.setattr(work_board_check, "api_json", fake.github)
        yield fake


@pytest.mark.parametrize("shipru", [_SHIPRU, {"table": "issue", "item": "acme/app#7:acme/target", "stage": "ready"}])
def test_ready_issue_closed_as_not_planned_names_each_stale_source_once(board, shipru):
    board.records["shipru"]["rows"] = [shipru]
    board.records["ledger"]["rows"] = [_LEDGER, _LEDGER]
    board.answer = _CLOSED
    findings = board.run(ATTENTION_EXIT)
    assert board.calls == ["/repos/acme/app/issues/7"]
    assert [row["key"] for row in findings] == ["ledger:acme/app#7", "shipru:acme/app#7"]
    assert all(text in findings[1]["detail"] for text in ("ready", "closed but shown open", "not_planned", "16:07"))


def test_proof_waits_and_ended_work_are_not_checked(board):
    board.records["ledger"]["rows"] = [{**_LEDGER, "state": "waiting", "waits_for": "proof: closed"}]
    board.records["shipru"]["rows"] = [
        *({**_SHIPRU, "stage": stage} for stage in ("landed", "already_done", "stopped", "withdrawn")),
        {**_SHIPRU, "ended": "2026-12-30T16:07:00Z"},
        {**_SHIPRU, "issue": "app#8", "pull": "https://github.com/acme/app/pull/11"},
    ]
    assert board.run() == []
    assert board.calls == ["/repos/acme/app/issues/8"]


def test_newest_lead_per_track_wins_even_when_still_running_or_without_an_item(board):
    older = {
        "table": "lead_run", "track": "a", "item": "app#1", "taken": "2026-12-30T11:00:00Z",
        "since": "2026-12-30T10:00:00Z", "ended": "2026-12-30T11:30:00Z", "fire": 1, "run": 1,
        "runs": 1, "model": "example", "needs_person": False, "planned": True, "pull": None,
        "reason": None, "refused": False, "said": "", "step": "done", "who": "lead",
    }
    newer = {**older, "item": "app#2", "taken": "2026-12-30T12:00:00Z", "ended": None, "fire": 2, "run": 2, "step": "running"}
    board.records["gen"]["rows"] = [newer, older, {**older, "track": "b"}, {**newer, "track": "b", "item": None}]
    assert board.run() == []
    assert board.calls == ["/repos/acme/app/issues/7", "/repos/acme/app/issues/2"]


@pytest.mark.parametrize("times", [
    {}, dict.fromkeys(("at", "started", "ran_at"), "2026-12-30T12:00:00Z"),
    {"taken": "private"}, {"taken": "2026-12-30T12:00:00"},
])
def test_missing_or_invalid_taken_cannot_fall_back_to_other_times(board, times):
    board.records["gen"]["rows"] = [
        {"table": "lead_run", "track": "a", "item": "app#1", "since": "2026-12-30T11:00:00Z", **times},
    ]
    finding, = board.run(1)
    assert "gen record missing or unreadable: ValueError" in finding["detail"]
    assert not board.calls


def test_conflicting_leads_fail_only_when_tied_for_latest(board):
    lead = {"table": "lead_run", "track": "a", "taken": "2026-12-30T11:00:00Z", "item": "app#1"}
    rows = [lead, {**lead, "item": "app#2"}]
    with pytest.raises(ValueError, match="conflicting latest lead runs"):
        list(work_board_check._cards("gen", rows, "acme"))
    board.records["gen"]["rows"] = [*rows, {**lead, "taken": "2026-12-30T12:00:00Z", "item": "app#3"}]
    assert board.run() == []
    assert board.calls == ["/repos/acme/app/issues/7", "/repos/acme/app/issues/3"]


@pytest.mark.parametrize("closed,expected", [(timedelta(seconds=1), 0), (timedelta(seconds=-1), ATTENTION_EXIT)])
def test_an_issue_that_closes_after_the_record_was_written_is_called_stale(board, closed, expected):
    written = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=45)
    board.records["shipru"]["ran_at"] = written.isoformat()
    board.answer = {**_CLOSED, "closed_at": (written + closed).strftime("%Y-%m-%dT%H:%M:%SZ")}
    board.run(expected)


@pytest.mark.parametrize("pull", ["https://github.com/acme/app/pulls?q=head:x", "https://github.com/acme/app/pull/1?private",
                                  "https://github.com/acme/app/pull/0", "https://github.com.private/acme/app/pull/5"])
def test_a_search_or_malformed_link_is_reported_without_echoing_it(board, pull):
    board.records["shipru"]["rows"] = [{**_SHIPRU, "pull": pull}]
    finding, = board.run(ATTENTION_EXIT)
    assert "pull link not a pull request" in finding["detail"]


@pytest.mark.parametrize("status", [403, 404])
def test_inaccessible_issues_are_named(board, status):
    board.answer = status
    finding, = board.run(ATTENTION_EXIT)
    assert finding["key"] == "shipru:acme/app#7"
    assert f"cannot be read (HTTP {status})" in finding["detail"]


def test_old_shipru_record_fails_before_github(board):
    board.records["shipru"]["ran_at"] = (datetime.now(timezone.utc) - timedelta(hours=2, seconds=1)).isoformat()
    finding, = board.run(1)
    assert "shipru record stale" in finding["detail"]
    assert not board.calls


def test_missing_record_cannot_pass(board):
    del board.records["gen"]
    finding, = board.run(1)
    assert "gen record missing" in finding["detail"]


@pytest.mark.parametrize("answer", [
    500, {}, {"state": "closed"}, {"state": "private"}, {"state": "open"},
    {"state": "open", "closed_at": None, "number": 8},
])
def test_failed_or_incomplete_issue_read_never_means_open(board, answer):
    board.answer = answer
    assert board.run(1)


def test_an_answer_that_cannot_be_judged_does_not_hide_the_other_cards(board, monkeypatch):
    board.records["ledger"]["rows"] = [{**_LEDGER, "item": "app#8", "url": None}]
    monkeypatch.setattr(work_board_check, "api_json", lambda _method, path, _token: (
        ({} if path.endswith("/8") else {"number": 7, **_CLOSED}), ""))
    assert {row["key"] for row in board.run(1)} == {"ledger:acme/app#8", "shipru:acme/app#7"}


@pytest.mark.parametrize("answer,expected", [({"state": "open", "closed_at": None}, 0), ({**_CLOSED, "state_reason": None}, ATTENTION_EXIT)])
def test_a_pull_request_that_shipru_reviews_is_judged_as_open_or_closed(board, answer, expected):
    board.answer = {**answer, "pull_request": {}}
    findings = board.run(expected)
    assert all("closed but shown open" in row["detail"] for row in findings)


@pytest.mark.parametrize("ended,expected", [("2026-12-30T16:00:00Z", 0), ("2026-12-30T16:08:00Z", ATTENTION_EXIT), (None, ATTENTION_EXIT)])
def test_a_lead_run_that_ended_before_its_issue_closed_is_not_stale_for_ever(board, ended, expected):
    board.records["shipru"]["rows"] = []
    board.records["gen"]["rows"] = [{"table": "lead_run", "track": "acme/plan#1", "taken": "2026-12-30T15:00:00Z",
                                     "item": "app#7", "ended": ended}]
    board.answer = _CLOSED
    board.run(expected)


def test_a_pull_request_on_another_list_is_named(board):
    board.records["shipru"]["rows"] = []
    board.records["ledger"]["rows"] = [_LEDGER]
    board.answer = {"state": "open", "closed_at": None, "pull_request": {}}
    finding, = board.run(ATTENTION_EXIT)
    assert (finding["key"], finding["detail"]) == ("ledger:acme/app#7", "in progress: names a pull request, not an issue")


@pytest.mark.parametrize("rows", [[], None, [{"table": "issue", "stage": "ready", "issue": "private"}]])
def test_nothing_measured_or_an_unresolvable_card_fails(board, rows):
    board.records["shipru"]["rows"] = rows
    assert board.run(1)


def test_limit_reports_skipped_issues_and_still_checks_shared_cards(board):
    board.records["ledger"]["rows"] = [{"table": "item", "item": f"app#{n}", "state": "not started"} for n in range(1, 402)]
    board.answer = _CLOSED
    findings = board.run(ATTENTION_EXIT)
    assert len(board.calls) == len(set(board.calls)) == 400
    assert len(findings) == 402
    assert {"limit", "shipru:acme/app#7"} <= {row["key"] for row in findings}


def test_a_bad_link_and_a_closed_issue_do_not_mask_each_other(board):
    board.records["shipru"]["rows"] = [{**_SHIPRU, "pull": "private"}]
    board.answer = _CLOSED
    findings = board.run(ATTENTION_EXIT)
    assert {row["key"] for row in findings} == {"shipru-pull:acme/app#7", "shipru:acme/app#7"}
    assert len(board.calls) == 1


def test_expired_gen_verdict_overrides_recent_run_time(board):
    board.records["gen"]["valid_until"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    finding, = board.run(1)
    assert "gen record stale" in finding["detail"]


def test_reusing_shipru_key_cannot_silently_skip_gen(board):
    assert board.run(1, gen_key="shipru")
    assert not board.calls


def test_record_expiring_during_github_retries_cannot_pass(board, monkeypatch):
    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(minutes=10 if board.calls else 0)

    monkeypatch.setattr(work_board_check.run_check, "datetime", Later)
    board.records["gen"]["valid_until"] = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    finding, = board.run(1)
    assert finding["key"] == "gen"
