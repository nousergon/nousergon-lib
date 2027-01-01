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


def test_only_newest_lead_per_track_counts_even_when_it_has_no_item(board):
    board.records["gen"]["rows"] = [
        {"table": "lead_run", "track": track, "at": f"2026-12-30T{hour}:00:00Z", "item": item}
        for track, hour, item in [("a", 12, "app#2"), ("a", 11, "app#1"), ("b", 11, "app#3"), ("b", 12, None)]
    ]
    board.answer = _CLOSED
    assert {row["key"] for row in board.run(ATTENTION_EXIT)} == {"shipru:acme/app#7", "gen:acme/app#2"}


@pytest.mark.parametrize("field", ["started", "ran_at"])
def test_null_at_does_not_hide_the_newest_lead(board, field):
    board.records["gen"]["rows"] = [
        {"table": "lead_run", "track": "a", "at": None, field: "2027-01-01T00:00:00Z", "item": "app#2"},
        {"table": "lead_run", "track": "a", "at": "2026-12-31T23:59:00Z", "item": "app#1"},
    ]
    assert board.run() == []
    assert board.calls == ["/repos/acme/app/issues/7", "/repos/acme/app/issues/2"]


def test_unordered_runs_with_one_possible_card_still_check_github(board):
    board.records["gen"]["rows"] = [
        {"table": "lead_run", "track": "a", "item": "app#2"},
        {"table": "lead_run", "track": "a", "item": "acme/app#2", "at": None, "started": None, "ran_at": None},
        {"table": "lead_run", "track": "b", "item": None},
    ]
    board.answer = _CLOSED
    assert {row["key"] for row in board.run(ATTENTION_EXIT)} == {"shipru:acme/app#7", "gen:acme/app#2"}
    assert board.calls == ["/repos/acme/app/issues/7", "/repos/acme/app/issues/2"]


@pytest.mark.parametrize("at", [" ", 1798761600, "private", "2027-01-01"])
def test_malformed_time_fails_even_for_one_lead(board, at):
    board.records["gen"]["rows"] = [
        {"table": "lead_run", "track": "a", "item": "app#2", "at": at, "started": "2027-01-01T00:00:00Z"},
    ]
    finding, = board.run(1)
    assert "gen record missing or unreadable" in finding["detail"]
    assert not board.calls


@pytest.mark.parametrize("times", [{}, {"at": None, "finished_at": "2027-01-01T12:00:00Z"}, {"at": "2027-01-01T11:00:00Z"}])
def test_ambiguous_latest_lead_fails_before_github(board, times):
    board.records["gen"]["rows"] = [
        {"table": "lead_run", "track": "a", "item": "app#2", **times},
        {"table": "lead_run", "track": "a", "item": None, "at": "2027-01-01T11:00:00Z"},
    ]
    finding, = board.run(1)
    assert "gen record missing or unreadable" in finding["detail"]
    assert not board.calls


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
    {"state": "open", "closed_at": None, "number": 8}, {"state": "open", "closed_at": None, "pull_request": {}},
])
def test_failed_or_incomplete_issue_read_never_means_open(board, answer):
    board.answer = answer
    assert board.run(1)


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


def test_tied_old_leads_do_not_hide_the_unambiguous_newest_card(board):
    board.records["gen"]["rows"] = [
        {"table": "lead_run", "track": "a", "at": f"2026-12-30T{hour}:00:00Z", "item": item}
        for hour, item in [(11, "app#1"), (11, "app#2"), (12, "app#3")]
    ]
    assert board.run() == []
    assert "/repos/acme/app/issues/3" in board.calls


def test_record_expiring_during_github_retries_cannot_pass(board, monkeypatch):
    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(minutes=10 if board.calls else 0)

    monkeypatch.setattr(work_board_check.run_check, "datetime", Later)
    board.records["gen"]["valid_until"] = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    finding, = board.run(1)
    assert finding["key"] == "gen"
