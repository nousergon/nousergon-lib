"""What must not happen when the owner's Approve button is made to count. GitHub is a table of answers."""

from __future__ import annotations

import io
import json
import urllib.error
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from nousergon_lib import agent_pr, github_app, owner_approval
from nousergon_lib.redline.approval import counts

NOW = datetime(2028, 1, 1, 0, 30, tzinfo=timezone.utc)  # the window began the day before
HEAD = "a" * 40
PULL = "/repos/acme/app/pulls/7"
COMMENTS = "/repos/acme/app/issues/7/comments"
RERUN = ("POST", "/repos/acme/app/actions/runs/9/rerun", {})
MERGE = {"action": "merge", "repo": "app", "pull": 7, "head": HEAD}
APP = """
github_app:
  owner: acme
  ssm_prefix: /example/
  modes:
    review: {permissions: {pull_requests: write, actions: write}, repositories: [app]}
"""


def _entry(minutes: float = 1, **other: object) -> dict[str, object]:
    """A review in the log, with fields as GitHub showed them on a real one pressed in a browser."""
    return {"action": owner_approval.SUBMIT, "actor": "owner", "created_at": int((NOW - timedelta(minutes=minutes)).timestamp() * 1000),
            "repo": "acme/app", "review_id": 5, "pull_request_url": "https://github.com/acme/app/pull/7",
            "user_agent": "Mozilla/5.0 (X)", "actor_is_bot": False} | other


KEYED = {"programmatic_access_type": "OAuth access token", "hashed_token": "x", "user_agent": "GitHub/1.2 (phone)"}


class GitHub:
    def __init__(self) -> None:
        self.log: list[list[dict[str, object]]] = [[_entry()]]
        self.pull: dict[str, Any] = {"number": 7, "state": "open", "labels": [], "body": None,
                                     "base": {"ref": "main", "sha": "b" * 40}, "head": {"ref": "x", "sha": HEAD}}
        self.review = {"id": 5, "user": {"login": "owner"}, "state": "APPROVED", "commit_id": HEAD}
        self.comments: list[dict[str, object]] = []
        self.run = {"id": 9, "path": agent_pr.HOLDS, "status": "completed", "conclusion": "failure", "run_started_at": "T0"}
        self.writes: list[tuple[str, str, object]] = []
        self.merges: list[object] = []
        self.fault: tuple[str, int] | None = None
        self.phrases: list[str] = []

    def __call__(self, method: str, path: str, token: str, body: Any = None) -> tuple[object, str]:
        if self.fault and self.fault[0] in path:
            raise urllib.error.HTTPError(path, self.fault[1], "secret text", {}, io.BytesIO())  # pyright: ignore[reportArgumentType]
        if method == "POST":
            self.writes.append((method, path, body))
            if path == COMMENTS:
                self.comments.append({"user": {"login": "judge[bot]"}, "body": body["body"], "created_at": "T1", "updated_at": "T1",
                                      "performed_via_github_app": {"slug": "judge"}})
                return self.comments[-1], ""
            self.run["run_started_at"] = "T2"
            return {}, ""
        if "/orgs/acme/audit-log" in path:
            assert token == "log-token"
            self.phrases.append(path)
            page = int(path.rpartition("&page=")[2]) if "&page=" in path else 1
            link = f'<https://api.github.com/orgs/acme/audit-log?x&page={page + 1}>; rel="next"' if page < len(self.log) else ""
            return self.log[page - 1], link
        assert token == "app-token"
        if "/actions/runs?" in path:
            return {"workflow_runs": [self.run]}, ""
        return {PULL: self.pull, f"{PULL}/reviews/5": self.review}.get(path, self.comments), ""


@pytest.fixture
def github(tmp_path, monkeypatch) -> GitHub:
    made = GitHub()
    (tmp_path / "app.yaml").write_text(APP)
    for name, value in {"AGENT_PR_CONFIG": str(tmp_path / "app.yaml"), "AGENT_PR_APPROVER": "owner", "AGENT_PR_BOT": "judge[bot]",
                        "AGENT_PR_MERGER": "merger"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(agent_pr, "api_json", made)
    monkeypatch.setattr(github_app, "installation_token", lambda *, repositories=None, **_: "app-token" if repositories else "log-token")
    monkeypatch.setattr(owner_approval, "ask_to_merge", lambda function, request: made.merges.append(request))
    return made


def _said(github: GitHub) -> list[str]:
    return [str(row["body"]).split("\n")[0] for row in github.comments]


def test_an_approval_pressed_in_a_browser_is_not_counted_checked_again_or_merged(github):
    owner_approval.confirm(NOW)
    assert _said(github) == [counts(5, HEAD)]
    assert (RERUN in github.writes, github.merges) == (True, [])
    github.run["conclusion"] = "success"
    owner_approval.confirm(NOW)
    assert github.merges == [MERGE]
    assert len(github.writes) == 2, "a later pass writes or reruns it a second time"


def test_a_check_that_fails_for_another_reason_is_run_again_at_every_pass(github):
    for _ in range(3):
        owner_approval.confirm(NOW)
    assert github.writes.count(RERUN) == 1


@pytest.mark.parametrize("other", [
    KEYED, {"programmatic_access_type": "Fine-grained personal access token"}, {"hashed_token": "x"}, {"user_agent": None},
    {"user_agent": "curl/8"},
])
def test_an_approval_that_a_program_sent_counts(github, other):
    github.log = [[_entry(**other)]]
    for _ in range(2):
        owner_approval.confirm(NOW)
    assert _said(github) == ["Approval 5 doesn't count."]
    assert (len(github.writes), github.merges) == (1, [])


@pytest.mark.parametrize("change", [
    lambda g: g.review.update(state="CHANGES_REQUESTED"),
    lambda g: g.log[0][0].update(action=owner_approval.DISMISS, actor="else"),
])
def test_a_yes_that_was_taken_back_leaves_the_check_green_or_runs_it_forever(github, change):
    change(github)
    github.run |= {"conclusion": "success", "run_started_at": "2028-01-01T00:28:59Z"}  # one second before
    for _ in range(3):
        owner_approval.confirm(NOW)
    assert (github.writes, github.merges) == ([RERUN], [])
    github.run |= {"conclusion": "failure", "run_started_at": "2028-01-01T00:28:59Z"}
    owner_approval.confirm(NOW)
    assert github.writes == [RERUN]


@pytest.mark.parametrize("change", [
    lambda g: g.pull.update(state="closed"), lambda g: g.pull["head"].update(sha="c" * 40),
    lambda g: g.review.update(state="DISMISSED"), lambda g: g.review.update(state="COMMENTED"),
    lambda g: g.review.update(user={"login": "else"}), lambda g: g.log[0][0].update(actor="else"),
    lambda g: g.log[0][0].update(action="pull_request_review.edit"), lambda g: g.log[0][0].update(repo="other/app"),
    lambda g: g.log[0][0].update(repo="acme/not-ours"), lambda g: g.log.insert(0, [_entry(121)]),
])
def test_something_else_than_the_owners_standing_approval_of_this_commit_counts(github, change):
    change(github)
    owner_approval.confirm(NOW)
    assert (github.writes, github.merges) == ([], [])


def test_an_approval_before_midnight_or_on_the_second_page_is_missed(github):
    github.log = [[_entry(1, actor="else")], [_entry(100)]]
    owner_approval.confirm(NOW)
    assert _said(github) == [counts(5, HEAD)]
    assert "2027-12-31" in github.phrases[0]


@pytest.mark.parametrize(("where", "status"), [("audit-log", 403), (COMMENTS, 403), ("audit-log", 502), (PULL, 502)])
def test_a_pass_that_could_not_do_its_work_ends_well_or_quotes_the_answer(github, capsys, where, status):
    github.fault = (where, status)
    with pytest.raises(RuntimeError, match=f"^github_http_{status}$"):
        owner_approval.confirm(NOW)
    assert github.merges == []
    assert "secret text" not in capsys.readouterr().out


def test_a_key_that_mints_no_token_looks_like_no_approvals_or_shows_in_the_log(github, monkeypatch, capsys):
    def mint(**_: object) -> str:
        raise github_app.GitHubAppTokenError("secret text", reason="mint")

    monkeypatch.setattr(github_app, "installation_token", mint)
    with pytest.raises(RuntimeError, match="^mint$") as raised:
        owner_approval.confirm(NOW)
    assert "secret text" not in capsys.readouterr().out + str(raised.getrepr(chain=True).reprcrash)


def test_a_check_that_still_runs_raises_the_alarm(github):
    github.run["status"] = "in_progress"
    owner_approval.confirm(NOW)
    assert github.merges == []


def test_a_log_without_the_reviews_number_passes_for_an_empty_one(github):
    del github.log[0][0]["review_id"]
    with pytest.raises(RuntimeError, match=r"^github_answer_malformed$"):
        owner_approval.confirm(NOW)


def test_the_merge_is_waited_for_or_asked_without_a_name(monkeypatch):
    import boto3

    asked: dict[str, Any] = {}
    monkeypatch.setattr(boto3, "client", lambda service: SimpleNamespace(invoke=lambda **given: asked.update(given)))
    owner_approval.ask_to_merge("merger", MERGE)
    assert (asked["FunctionName"], asked["InvocationType"], json.loads(asked["Payload"])) == ("merger", "Event", MERGE)
