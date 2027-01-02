"""What must not happen when an agent's pull request is opened or merged as the App.

GitHub is a table of answers; the commits are in a real Git repository, read by the real classifier.
"""

from __future__ import annotations

import http.client
import io
import json
import shutil
import subprocess
import urllib.error
from pathlib import Path

import pytest

from nousergon_lib import agent_pr, github_app, issue_rules
from nousergon_lib.principles_review import git_command
from tests.test_merge_policy import dependabots

BODY = "Fixes it.\n"
APP = """
github_app:
  owner: acme
  ssm_prefix: /example/
  modes:
    push: {permissions: {contents: write}, repositories: [app]}
    open: {permissions: {pull_requests: write}, repositories: [app]}
    merge: {permissions: {contents: write}, repositories: [app]}
    review: {permissions: {pull_requests: write}, repositories: [app]}
    issue-create: &issues {permissions: {issues: write}, repositories: [app, plans, spare]}
    issue-edit: *issues
    issue-comment: *issues
    issue-blocked-by: *issues
"""
PULL = "/repos/acme/app/pulls/7"


def _git(root: Path, *args: str) -> str:
    identity = ["-c", "user.name=a", "-c", "user.email=a@example.invalid", "-c", "commit.gpgsign=false"]
    return subprocess.run([*git_command(root), *identity, *args], check=True, capture_output=True, text=True).stdout.strip()


def _run(number: int, conclusion: str | None, name: str = "test", workflow: int = 1) -> dict[str, object]:
    return {"id": number, "name": name, "check_suite": {"id": workflow * 10 + number}, "conclusion": conclusion,
            "status": "completed" if conclusion else "in_progress"}


class GitHub:
    """Answers by (method, path); records every write."""

    def __init__(self, head: str) -> None:
        self.private = True
        self.writes: list[tuple[str, str, object]] = []
        self.pull = {"number": 7, "node_id": "PR_7", "state": "open", "draft": False, "mergeable": True, "body": BODY, "labels": [{"name": "complexity:low"}],
                     "html_url": "https://example.invalid/7", "base": {"ref": "main"},
                     "head": {"sha": head, "repo": {"full_name": "acme/app"}}}
        self.runs = [_run(1, "success")]
        self.required = ["test"]
        self.queue = False
        self.enqueued: object = {"data": {"enqueuePullRequest": {"mergeQueueEntry": {"id": "Q"}}}}
        self.posted: object = None
        self.open_pulls: list[object] = []
        self.events: list[object] = []
        self.comments: list[dict[str, object]] = []
        self.reviews: list[object] = []
        self.held: list[list[dict[str, object]]] = [[]]

    def __call__(self, method: str, path: str, token: str, body: object = None) -> tuple[object, str]:
        if method != "GET":
            self.writes.append((method, path, body))
            if path == "/graphql":
                return self.enqueued, ""
            if method == "PUT":
                return {"status": "pending", "details": {"uuid": "u"}}, ""
            if isinstance(self.posted, Exception):
                raise self.posted
            return self.posted, ""
        if path == "/repos/acme/app":
            return {"private": self.private}, ""
        rules = [{"type": "required_status_checks",
                  "parameters": {"required_status_checks": [{"context": name} for name in self.required]}}]
        if self.queue:
            rules.append({"type": "merge_queue", "parameters": {}})
        if path.endswith("event=pull_request&per_page=100"):
            return {"workflow_runs": self.held.pop(0) if len(self.held) > 1 else self.held[0]}, ""
        for suffix, answer in {
            "/pulls/7/reviews?per_page=100&page=1": self.reviews,
            "/pulls/7": {**self.pull},
            "/labels?per_page=100": [{"name": name} for name in ("bug", "task", "ready:shipru", "ad-hoc", "gate:operator")],
            "/issues/7": {"id": 70, "labels": [{"name": "keep"}, {"name": "task"}]},
            "/issues/8": {"id": 80, "sub_issues_summary": {"total": 0}},
            "/issues/9": {"pull_request": {}},
            "/merge-async/u": {"status": "merged", "details": {"sha": "m"}},
            "/check-runs?filter=all&per_page=100": {"check_runs": self.runs},
            # GitHub's default: only the last run of each name in a suite.
            "/check-runs?per_page=100": {"check_runs": self.runs[-1:]},
            # Suites 10 to 19 are runs of workflow 1, suites 20 to 29 of workflow 2.
            "&per_page=100": {"workflow_runs": [{"check_suite_id": n, "workflow_id": n // 10} for n in range(10, 30)]},
            "/status?per_page=100": {"total_count": 0, "statuses": []},
            "/rulesets": [{"id": 1, "enforcement": "active"}],
            "/rulesets/1": {"rules": rules},
            "/branches/main/protection": {},
            "head=acme:fix": self.open_pulls,
            "/issues/7/events?per_page=100": self.events,
            "/issues/7/comments?per_page=100": self.comments,
            "/issues/7/comments?per_page=100&page=1": [
                {"created_at": "T0", "updated_at": "T0", "performed_via_github_app": None, **row} for row in self.comments],
            "/collaborators/owner/permission": {"permission": "admin"},
            "/collaborators/outsider/permission": {"permission": "read"},
            "/collaborators/robot[bot]/permission": {"permission": "write"},
        }.items():
            if path.endswith(suffix):
                return answer, ""
        raise AssertionError(f"unexpected call {method} {path}")


@pytest.fixture
def case(tmp_path, monkeypatch, capsys):
    """A pull request that changes one file, and ``run(command, ...)`` returning the last step's record."""
    origin = tmp_path / "acme" / "app.git"
    origin.mkdir(parents=True)
    _git(origin, "init", "-q", "-b", "main")
    (origin / "code.py").write_text("a = 1\n")
    (origin / "limits.yaml").write_text("max_position: 5\n")
    (origin / "redline-policy.yaml").write_text("schema_version: 1\ntrading_paths: {app: [limits.yaml]}\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "base")
    _git(origin, "checkout", "-qb", "fix")

    class Case:
        def change(self, file: str, text: str, message: str = "fix") -> None:
            (origin / file).write_text(text)
            _git(origin, "commit", "-qam", message)
            self.head = _git(origin, "rev-parse", "HEAD")
            self.github = GitHub(self.head)
            monkeypatch.setattr(agent_pr, "api_json", self.github)

        def run(self, command: str, **extra: str) -> dict[str, object]:
            values = {"config": str(tmp_path / "app.yaml"), "repo": "app"}
            values |= ({"head": self.head, "pull": "7"} if command == "merge"
                       else {"head": "fix", "title": "Fix it", "body-file": str(tmp_path / "body.md")})
            code = agent_pr.main([command, *(f"--{key}={value}" for key, value in (values | extra).items())])
            self.output = capsys.readouterr().out
            last = json.loads(self.output.splitlines()[-1])
            assert (code == 0) == (last["outcome"] == "ok")
            return last

    (tmp_path / "app.yaml").write_text(APP)
    (tmp_path / "body.md").write_text(BODY)
    monkeypatch.setattr(agent_pr, "GITHUB", f"file://{tmp_path}")
    monkeypatch.setattr(agent_pr, "POLL_SECONDS", 0)
    monkeypatch.setattr(agent_pr, "mode_token", lambda config, mode, repo: "secret-token")
    monkeypatch.setenv("AGENT_PR_APPROVER", "owner")
    monkeypatch.setenv("AGENT_PR_BOT", "robot[bot]")
    made = Case()
    made.change("code.py", "a = 2\n")
    return made


def test_green_change_lands_at_the_exact_commit(case):
    result = case.run("merge")
    assert (result["step"], result["state"]) == ("merge", "merged")
    assert case.github.writes == [
        ("PUT", f"{PULL}/merge-async", {"sha": case.head, "merge_action": "direct_merge", "merge_method": "squash"})]


def test_a_small_update_of_dependabot_waits_for_a_review_that_nobody_gives(case, monkeypatch):
    pull, commit = dependabots("version-update:semver-minor")
    case.github.pull |= {"user": pull["user"], "commits": 1, "labels": []}

    def api(method, path, token, body=None):
        if path == f"/repos/acme/app/commits/{case.head}":
            return {**commit, "sha": case.head}, ""
        return case.github(method, path, token, body)

    monkeypatch.setattr(agent_pr, "api_json", api)
    assert case.run("merge")["state"] == "merged"
    case.github.pull["user"] = _user("somebody")
    assert case.run("merge")["reason"] == "review_missing"


def test_merge_queue_is_given_the_exact_commit(case):
    case.github.queue = True
    assert case.run("merge")["state"] == "enqueued"
    assert case.github.writes == [("POST", "/graphql", {
        "query": agent_pr.ENQUEUE, "variables": {"id": "PR_7", "head": case.head}})]


def test_pull_request_the_queue_refused_is_not_reported_as_queued(case):
    case.github.queue = True
    case.github.enqueued = {"data": {"enqueuePullRequest": None},
                            "errors": [{"type": "UNPROCESSABLE", "message": "secret-token"}]}
    result = case.run("merge")
    assert (result["reason"], result["github_types"]) == ("merge_refused_by_github", ["UNPROCESSABLE"])
    assert "secret-token" not in case.output


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("head", {"sha": "0" * 40, "repo": {"full_name": "acme/app"}}, "head_moved"),
    ("head", None, "head_moved"),
    ("draft", True, "draft"),
    ("base", {"ref": "other"}, "base_is_not_main"),
    ("state", "closed", "not_open"),
])
def test_commit_nobody_asked_for_is_not_merged(case, field, value, reason):
    case.github.pull[field] = value
    assert case.run("merge")["reason"] == reason
    assert case.github.writes == []


@pytest.mark.parametrize(("runs", "waiting"), [
    ([_run(1, "success"), _run(2, "failure")], ["test"]),
    ([_run(1, "success"), _run(2, None, "lint")], ["lint"]),
    ([_run(1, "success", "lint")], ["test"]),
    ([], ["no check has reported"]),
    ([_run(1, "failure"), _run(2, "skipped")], ["test"]),
    ([_run(1, None), _run(2, "skipped")], ["test"]),
    ([_run(1, "failure"), _run(2, "success", workflow=2)], ["test"]),
])
def test_unfinished_or_missing_check_holds_the_merge(case, runs, waiting):
    case.github.runs = runs
    result = case.run("merge")
    assert (result["reason"], result["checks"]) == ("checks_not_green", waiting)
    assert case.github.writes == []


def test_check_that_failed_and_then_passed_does_not_hold_the_merge(case):
    case.github.runs = [_run(1, "failure"), _run(2, "success"), _run(3, "skipped", "label")]
    assert case.run("merge")["outcome"] == "ok"


def test_red_line_change_waits_for_a_person(case):
    case.change("limits.yaml", "max_position: 50\n")
    assert case.run("merge")["red_lines"] == [2]
    case.change("limits.yaml", "max_position: 5\n")  # the net change is harmless, but a commit still declares a line
    assert case.run("merge")["outcome"] == "ok"
    case.change("code.py", "a = 3\n", "fix\n\nRed-line: 5")
    assert case.run("merge")["red_lines"] == [5]
    assert case.github.writes == [ASK]


def test_a_body_that_leaves_the_merge_to_a_person_is_merged(case):
    case.github.pull["body"] = "Adds a key.\n\nMerge: owner, red line 1 (a new key) · Operator: none"
    result = case.run("merge")
    assert (result["reason"], result["red_lines"]) == ("red_line_needs_a_person", [1])
    assert case.github.writes == [ASK]


ASK = ("POST", "/repos/acme/app/issues/7/labels", {"labels": ["gate:operator"]})


def test_an_agent_queues_what_waits_for_a_person(case):
    case.github.queue = True
    case.github.pull["labels"].append({"name": agent_pr.ASK_LABEL})
    result = case.run("merge")
    assert (result["outcome"], result["reason"]) == ("refused", "person_merges")
    assert case.github.writes == []


def test_an_approved_change_stays_stuck_or_an_old_approval_lets_it_through(case):
    case.github.pull["labels"].append({"name": agent_pr.ASK_LABEL})
    case.github.comments = [_approval(case, body="approve " + "0" * 40), _approval(case, "outsider"),
                            _approval(case, updated_at="T2"), _approval(case, performed_via_github_app={"slug": "agent"})]
    assert case.run("merge")["reason"] == "person_merges"
    assert case.github.writes == []
    case.github.comments.append(_approval(case))
    assert case.run("merge")["state"] == "merged"


@pytest.mark.parametrize("login", ["outsider", "other[bot]", None])
def test_an_agent_takes_the_label_off_and_merges(case, login):
    case.github.events = [{"event": "unlabeled", "label": {"name": agent_pr.ASK_LABEL}, "actor": _user(login) if login else None},
                          {"event": "unlabeled", "label": {"name": "bug"}, "actor": _user("owner")}]
    result = case.run("merge")
    assert (result["outcome"], result["reason"]) == ("refused", "person_merges")
    assert case.github.writes == []


def test_an_app_lifts_the_hold_with_the_approvers_login(case):
    case.github.events = [{"event": "unlabeled", "label": {"name": agent_pr.ASK_LABEL}, "actor": _user("owner"),
                           "performed_via_github_app": {"slug": "agent"}}]
    assert case.run("merge")["reason"] == "person_merges"
    assert case.github.writes == []


@pytest.mark.parametrize("event", [{}, {"event": "unlabeled", "label": {}}])
def test_a_malformed_event_hides_a_label_removal(case, event):
    case.github.events = [event]
    result = case.run("merge")
    assert (result["outcome"], result["reason"]) == ("failed", "github_answer_malformed")
    assert case.github.writes == []


def test_an_unreadable_second_page_hides_a_label_removal(case, monkeypatch):
    events = f"{ISSUES}/7/events?per_page=100"

    def api(method, path, token, body=None):
        if path == events:
            return [{"event": "assigned"}], f'<{events}&page=2>; rel="next"'
        if path == f"{events}&page=2":
            raise http.client.IncompleteRead(b"secret-token")
        return case.github(method, path, token, body)

    monkeypatch.setattr(agent_pr, "api_json", api)
    result = case.run("merge")
    assert (result["outcome"], result["reason"]) == ("failed", "github_IncompleteRead")
    assert "secret-token" not in case.output
    assert case.github.writes == []


@pytest.mark.parametrize("login", ["owner", "robot[bot]"])
def test_a_change_stays_stuck_after_the_operator_or_bot_lifts_the_hold(case, login):
    case.github.events = [{"event": "labeled", "label": {"name": agent_pr.ASK_LABEL}},
                          {"event": "unlabeled", "label": {"name": agent_pr.ASK_LABEL}, "actor": _user(login)}]
    assert case.run("merge")["state"] == "merged"


def test_a_red_line_refusal_puts_the_pull_request_on_the_operators_list(case):
    case.change("limits.yaml", "max_position: 50\n")
    result = case.run("merge")
    assert (result["outcome"], result["reason"], result["red_lines"]) == ("refused", "red_line_needs_a_person", [2])
    assert case.github.writes == [ASK]


def _approval(case, who: str = "owner", **other: object) -> dict[str, object]:
    return {"user": _user(who), "body": f"approve {case.head}", "created_at": "T1", "updated_at": "T1",
            "performed_via_github_app": None} | other


def _red_line_with_its_review(case, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_PR_REVIEWERS", "judge[bot]")
    monkeypatch.setenv("AGENT_PR_APPROVER", "owner")
    case.change("limits.yaml", "max_position: 50\n")
    case.github.reviews = [{"user": _user("judge[bot]"), "state": "APPROVED", "commit_id": case.head}]


@pytest.mark.parametrize("change", [
    lambda g: g.comments.clear(),
    lambda g: g.reviews.append({"user": _user("judge[bot]"), "state": "CHANGES_REQUESTED", "commit_id": g.pull["head"]["sha"]}),
    lambda g: g.pull.update(labels=[{"name": agent_pr.ASK_LABEL}]),
    lambda g: g.pull.update(draft=True),
    lambda g: g.pull.update(body="Merge: owner, red line 1"),
])
def test_what_is_taken_back_while_the_merge_is_prepared_still_counts(case, monkeypatch, change):
    case.github.comments = [_approval(case)]
    read = agent_pr.red_lines

    def slowly(*args, **kwargs):
        change(case.github)
        return read(*args, **kwargs)

    monkeypatch.setattr(agent_pr, "red_lines", slowly)
    result = case.run("merge")
    assert (result["outcome"], result["reason"]) == ("failed", "pull_request_changed")
    assert case.github.writes == []


def test_a_red_line_that_the_owner_approved_is_refused(case, monkeypatch):
    _red_line_with_its_review(case, monkeypatch)
    case.github.comments = [_approval(case)]
    assert case.run("merge")["state"] == "merged"
    monkeypatch.delenv("AGENT_PR_APPROVER")
    assert case.run("merge")["reason"] == "red_line_needs_a_person"


@pytest.mark.parametrize("other", [
    {"performed_via_github_app": {"slug": "agent"}},
    {"user": {"login": "robot[bot]", "type": "Bot"}},
    {"user": {"login": "someone", "type": "User"}},
    {"body": f"approve {'0' * 40}"},
    {"updated_at": "T2"},
])
def test_an_agents_or_an_older_approval_opens_a_red_line(case, monkeypatch, other):
    _red_line_with_its_review(case, monkeypatch)
    case.github.comments = [_approval(case, **other)]
    # An agent can write a review with the owner's login, and GitHub doesn't show it.
    case.github.reviews.append({"user": _user("owner"), "state": "APPROVED", "commit_id": case.head})
    assert case.run("merge")["reason"] == "red_line_needs_a_person"
    assert case.github.writes == [ASK]


def test_an_approved_change_leaves_rules_that_nobody_can_read(case, monkeypatch):
    _red_line_with_its_review(case, monkeypatch)
    case.change("redline-policy.yaml", "schema_version: [\n")
    case.github.reviews = [{"user": _user("judge[bot]"), "state": "APPROVED", "commit_id": case.head}]
    case.github.comments = [_approval(case)]
    assert case.run("merge")["reason"] == "red_line_unclassifiable"
    assert case.github.writes == []


def test_an_approval_opens_a_change_that_the_classifier_could_not_read(case, monkeypatch):
    _red_line_with_its_review(case, monkeypatch)
    case.change("limits.yaml", "max_position: \0\n")
    case.github.reviews = [{"user": _user("judge[bot]"), "state": "APPROVED", "commit_id": case.head}]
    case.github.comments = [_approval(case)]
    assert case.run("merge")["reason"] == "red_line_needs_a_person"
    assert case.github.writes == [ASK]


def test_the_owners_approval_replaces_the_independent_review_or_a_green_check(case, monkeypatch):
    _red_line_with_its_review(case, monkeypatch)
    case.github.comments = [_approval(case), _approval(case, body=f"PASS at head {case.head}")]
    case.github.reviews = []
    assert case.run("merge")["reason"] == "review_missing"
    case.github.reviews = [{"user": _user("judge[bot]"), "state": "APPROVED", "commit_id": case.head}]
    case.github.comments.append(_approval(case, body=f"FAIL at head {case.head}"))
    assert case.run("merge")["reason"] == "review_missing"
    case.github.runs = [_run(10, "failure")]
    assert case.run("merge")["reason"] == "checks_not_green"
    assert case.github.writes == []


def test_a_label_failure_still_refuses_the_red_line_merge(case):
    case.change("limits.yaml", "max_position: 50\n")
    case.github.posted = _refusal(403)
    result = case.run("merge")
    assert (result["outcome"], result["reason"]) == ("refused", "red_line_needs_a_person")
    steps = [json.loads(line) for line in case.output.splitlines()]
    assert [(s["outcome"], s.get("reason")) for s in steps if s["step"] == "ask-label"] == [("failed", "github_http_403")]


def test_a_truncated_label_answer_does_not_replace_the_red_line_refusal(case):
    case.change("limits.yaml", "max_position: 50\n")
    case.github.posted = http.client.IncompleteRead(b"secret-token")
    result = case.run("merge")
    assert (result["outcome"], result["reason"]) == ("refused", "red_line_needs_a_person")
    steps = [json.loads(line) for line in case.output.splitlines()]
    assert [(s["outcome"], s.get("reason")) for s in steps if s["step"] == "ask-label"] == [("failed", "github_IncompleteRead")]
    assert "unexpected_" not in case.output and "secret-token" not in case.output


def test_change_is_not_judged_by_the_rules_it_brings_along(case):
    case.change("redline-policy.yaml", "schema_version: 1\n")
    case.change("limits.yaml", "max_position: 50\n")
    assert case.run("merge")["red_lines"] == [2, 3]


@pytest.mark.parametrize(("labels", "said"), [
    (["complexity:mid"], []),
    ([], []),
    (["complexity:mid"], [("owner", "PASS at head {old}")]),
    (["complexity:mid"], [("owner", "PASS at head {head}"), ("owner", "FAIL at head {head}")]),
    (["complexity:mid"], [("outsider", "PASS at head {head}")]),
    (["complexity:mid"], [("robot[bot]", "PASS at head {head}")]),
    (["complexity:mid"], [("owner", "Waits for PASS at head {head}")]),
    (["complexity:mid"], [("owner edited", "PASS at head {head}")]),
    (["complexity:mid"], [("owner by-app", "PASS at head {head}")]),
])
def test_a_change_merges_without_the_review_it_needs(case, labels, said):
    case.github.pull["labels"] = [{"name": label} for label in labels]
    case.github.comments = [{"user": _user(who.split()[0]), "body": text.format(head=case.head, old="0" * 40),
                             "created_at": "T1", "updated_at": "T2" if "edited" in who else "T1",
                             "performed_via_github_app": {"slug": "agent"} if "by-app" in who else None} for who, text in said]
    assert case.run("merge")["reason"] == "review_missing"
    assert case.github.writes == []


def _user(login: str) -> dict[str, str]:
    return {"login": login, "type": "Bot" if login.endswith("[bot]") else "User"}


def test_the_verdict_of_the_operators_reviewer_does_not_count(case, monkeypatch):
    monkeypatch.setenv("AGENT_PR_REVIEWERS", "judge[bot] other[bot]")
    case.github.pull["labels"] = [{"name": "complexity:mid"}]
    case.github.comments = [{"user": _user("robot[bot]"), "body": f"PASS at head {case.head}"}]
    assert case.run("merge")["reason"] == "review_missing"
    review = {"user": _user("judge[bot]"), "state": "APPROVED", "commit_id": "0" * 40}
    case.github.reviews = [review, {**review, "user": _user("robot[bot]"), "commit_id": case.head}]
    assert case.run("merge")["reason"] == "review_missing"
    case.github.reviews = [{**review, "commit_id": case.head}]
    assert case.run("merge")["outcome"] == "ok"
    case.github.reviews = []
    case.github.comments.append({"user": _user("judge[bot]"), "body": f"PASS at head {case.head}"})
    assert case.run("merge")["outcome"] == "ok"


@pytest.mark.parametrize(("first", "then"), [
    ("review APPROVED judge[bot]", "comment FAIL owner"),
    ("review APPROVED judge[bot]", "comment FAIL judge[bot]"),
    ("review APPROVED judge[bot]", "review DISMISSED judge[bot]"),
    ("comment PASS judge[bot]", "review CHANGES_REQUESTED judge[bot]"),
    ("comment PASS owner", "review CHANGES_REQUESTED judge[bot]"),
])
def test_an_older_pass_outlives_a_newer_fail_of_the_other_kind(case, monkeypatch, first, then):
    monkeypatch.setenv("AGENT_PR_REVIEWERS", "judge[bot]")
    case.github.pull["labels"] = [{"name": "complexity:mid"}]
    for minute, (kind, said, who) in enumerate(map(str.split, (first, then))):
        at = f"2027-01-01T00:0{minute}:00Z"
        if kind == "review":
            case.github.reviews.append({"user": _user(who), "state": said, "commit_id": case.head, "submitted_at": at})
        else:
            case.github.comments.append({"user": _user(who), "body": f"{said} at head {case.head}", "created_at": at, "updated_at": at})
    assert case.run("merge")["reason"] == "review_missing"
    case.github.comments.append({"user": _user("owner"), "body": f"PASS at head {case.head}", "created_at": "2027-01-02", "updated_at": "2027-01-02"})
    assert case.run("merge")["outcome"] == "ok"


def test_a_reviewed_change_is_refused(case):
    case.github.pull["labels"] = [{"name": "complexity:mid"}]
    case.github.comments = [{"user": _user("owner"), "body": f"{word} at head {case.head}\n\nNotes"} for word in ("FAIL", "PASS")]
    assert case.run("merge")["state"] == "merged"


def test_change_that_cannot_be_classified_is_not_merged(case, monkeypatch):
    def unreadable(*_: object) -> None:
        raise ValueError("unreadable")
    monkeypatch.setattr(agent_pr, "policy_at", unreadable)
    assert case.run("merge")["reason"] == "red_line_unclassifiable"
    assert case.github.writes == []


def _refusal(status: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://example.invalid", status, "secret-token", {}, io.BytesIO(b"secret-token"))


def test_lost_answer_does_not_leave_the_open_pull_request_unknown(case):
    case.github.posted = _refusal(422)
    case.github.open_pulls = [{"number": 7, "html_url": "u", "head": {"sha": "s"}, "user": {"type": "Bot"}}]
    assert case.run("open")["url"] == "u"
    case.github.open_pulls = [{"number": 7, "html_url": "u", "head": {"sha": "s"}, "user": {"type": "User"}}]
    assert case.run("open")["reason"] == "already_open_by_a_person_close_it_first"


def test_provider_error_text_and_token_stay_out_of_the_log(case):
    case.github.posted = _refusal(403)
    assert case.run("open")["reason"] == "github_http_403"
    assert "secret-token" not in case.output


def test_a_pull_request_asks_the_owner_without_a_step_or_loses_its_label(case, tmp_path):
    assert case.run("open", label=agent_pr.ASK_LABEL)["reason"] == "ask_step_missing"
    assert case.github.writes == []
    (tmp_path / "body.md").write_text("Your step: A wrong price stops the order.\n")
    there = {"number": 7, "html_url": "u", "head": {"sha": "s"}, "user": {"type": "Bot"}}
    case.github.posted = {**there, "body": "Your step: A wrong price stops the order.\n"}
    assert case.run("open", label=agent_pr.ASK_LABEL)["pull"] == 7
    assert case.github.writes[1:] == [ASK]
    case.github.posted = _refusal(422)
    case.github.open_pulls = [{**there, "body": None}]
    result = case.run("open", label=agent_pr.ASK_LABEL)
    assert (result["reason"], result["pull"], result["failed_step"]) == ("ask_step_missing", 7, "label")
    assert ASK not in case.github.writes[2:]


def test_a_writer_frees_its_own_change_from_the_review_or_reads_a_secret_in_the_log(case, capsys):
    for label in ("complexity:low", "ZQ-secret"):
        with pytest.raises(SystemExit):
            case.run("open", label=label)
        said = capsys.readouterr()
        assert label not in said.out + said.err
    assert case.github.writes == []


@pytest.mark.parametrize("extra", [{"head": "main"}, {"head": "a..b"}, {"title": " "}, {"body-file": "/dev/null"}])
def test_bad_input_opens_nothing(case, extra):
    assert case.run("open", **extra)["reason"] == "input"
    assert case.github.writes == []


@pytest.fixture
def push(case, tmp_path, capsys, monkeypatch):
    """An agent's own clone. ``push(branch)`` sends its commits; ``push.commit(file)`` adds one."""
    work = tmp_path / "work"
    origin = tmp_path / "acme" / "app.git"
    work.mkdir()
    monkeypatch.chdir(tmp_path)
    _git(work, "clone", "-q", "-b", "main", str(origin), ".")

    class Push:
        root = work

        def commit(self, file: str, text: str = "x\n") -> str:
            (work / file).parent.mkdir(parents=True, exist_ok=True)
            (work / file).write_text(text)
            _git(work, "add", ".")
            _git(work, "commit", "-qm", "work")
            return _git(work, "rev-parse", "HEAD")

        def __call__(self, branch: str, what: str = "origin/main..main") -> dict[str, object]:
            _git(work, "bundle", "create", "-q", str(tmp_path / "sent"), *what.split())
            return case.run("push", head=branch, bundle="sent")

        def there(self, branch: str) -> str:
            return _git(origin, "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}")

    # ``run`` gives open's arguments by default.
    plain = case.run

    def run(command: str, **extra: str) -> dict[str, object]:
        if command != "push":
            return plain(command, **extra)
        code = agent_pr.main(["push", f"--config={tmp_path}/app.yaml", "--repo=app", *(f"--{k}={v}" for k, v in extra.items())])
        last = json.loads(capsys.readouterr().out.splitlines()[-1])
        assert (code == 0) == (last["outcome"] == "ok")
        return last

    case.run = run
    return Push()


def test_an_agents_commits_do_not_reach_its_branch(push):
    first = push.commit("one")
    result = push("claude/fix")
    assert (result["step"], result["sha"], result["new_branch"]) == ("push", first, True)
    second = push.commit("two")
    assert push("claude/fix")["new_branch"] is False
    assert push.there("claude/fix") == second


@pytest.mark.parametrize("branch", ["main", "fix", "refs/heads/claude/x", "claude/../main", "claude/", "claude/x:refs/heads/main"])
def test_an_agent_writes_main_or_a_branch_that_is_not_an_agents(push, branch):
    push.commit("one")
    before = push.there("")
    assert push(branch)["reason"] == "not_an_agent_branch"
    assert push.there("") == before


def test_a_push_throws_away_commits_that_the_branch_has(push):
    first = push.commit("one")
    push("claude/fix")
    _git(push.root, "reset", "-q", "--hard", "origin/main")
    push.commit("other")
    assert push("claude/fix")["reason"] == "branch_has_other_commits"
    assert push.there("claude/fix") == first


def test_a_change_to_a_workflow_goes_through_the_push(push):
    push.commit(".github/workflows/ci.yml")
    push.commit("one")
    assert push("claude/fix")["reason"] == "changes_a_workflow"
    assert push.there("claude/fix") == ""


def _merge_that_takes_back(origin: Path, file: str, monkeypatch) -> str:
    """The branch ``fix``: a merge with the older text of a file that main has changed since. Main and this merge have
    two merge bases, and the newest one still has the older text."""

    def commit(name: str, text: str) -> str:
        (origin / name).parent.mkdir(parents=True, exist_ok=True)
        (origin / name).write_text(text)
        _git(origin, "add", ".")
        _git(origin, "commit", "-qm", "work")
        return _git(origin, "rev-parse", "HEAD")

    _git(origin, "checkout", "-q", "main")
    old, new = commit(file, "old: 1\n"), commit(file, "new: 1\n")
    _git(origin, "checkout", "-q", "-b", "side", old)
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2099-01-01T00:00:00Z")  # Git names the newest merge base first
    side = commit("side", "x\n")
    _git(origin, "checkout", "-q", "main")
    _git(origin, "merge", "-q", "--no-edit", "side")
    _git(origin, "checkout", "-q", "-B", "fix", new)
    _git(origin, "merge", "-q", "--no-commit", side)
    _git(origin, "checkout", old, "--", file)
    _git(origin, "commit", "-qm", "merge")
    return _git(origin, "rev-parse", "HEAD")


def test_a_merge_takes_an_older_workflow_through_the_push(push, tmp_path, monkeypatch):
    _merge_that_takes_back(tmp_path / "acme" / "app.git", ".github/workflows/ci.yml", monkeypatch)
    _git(push.root, "fetch", "-q", "origin")
    assert push("claude/fix", "origin/main..origin/fix").get("reason") == "changes_a_workflow"


def test_a_deleted_workflow_hides_behind_a_conflict_with_main(push, tmp_path):
    origin, file = tmp_path / "acme" / "app.git", ".github/workflows/ci.yml"
    _git(origin, "checkout", "-q", "main")
    (origin / file).parent.mkdir(parents=True)
    for text in ("one\n", "two\n"):
        (origin / file).write_text(text)
        _git(origin, "add", ".")
        _git(origin, "commit", "-qm", "work")
    _git(push.root, "fetch", "-q", "origin")
    _git(push.root, "reset", "-q", "--hard", "origin/main~1")
    _git(push.root, "rm", "-q", file)
    _git(push.root, "commit", "-qm", "delete")
    assert push("claude/fix")["reason"] == "conflicts_with_main"
    assert push.there("claude/fix") == ""


def test_a_merge_takes_an_older_limit_past_the_red_lines(case, tmp_path, monkeypatch):
    case.head = _merge_that_takes_back(tmp_path / "acme" / "app.git", "limits.yaml", monkeypatch)
    case.github = GitHub(case.head)
    monkeypatch.setattr(agent_pr, "api_json", case.github)
    assert case.run("merge").get("red_lines") == [2]


@pytest.mark.parametrize(("what", "reason"), [("--all", "bundle_needs_one_branch"), ("lone", "no_history_with_main")])
def test_a_bundle_brings_more_than_the_agents_work(push, what, reason):
    push.commit("one")
    _git(push.root, "checkout", "-q", "--orphan", "lone")
    _git(push.root, "commit", "-qm", "lone")
    assert push("claude/fix", what)["reason"] == reason
    assert push.there("claude/fix") == ""


def test_a_file_that_is_no_bundle_raises_the_functions_alarm(case, push, tmp_path):
    (tmp_path / "sent").write_text("no bundle")
    assert case.run("push", head="claude/fix", bundle=str(tmp_path / "sent"))["reason"] == "bundle_unreadable"


def test_the_name_of_a_branch_in_a_bundle_runs_as_a_command(case, push, tmp_path):
    tip = push.commit("one")
    _git(push.root, "bundle", "create", "-q", str(tmp_path / "made"), "origin/main..main")
    named = (tmp_path / "made").read_bytes().replace(b"refs/heads/main", f"--upload-pack=touch {tmp_path}/ran".encode(), 1)
    (tmp_path / "sent").write_bytes(named)
    result = case.run("push", head="claude/fix", bundle=str(tmp_path / "sent"))
    assert not (tmp_path / "ran").exists()
    assert (result.get("sha"), push.there("claude/fix")) in ((tip, tip), (None, ""))


def test_a_rule_of_github_raises_the_functions_alarm(case, push, tmp_path):
    hook = tmp_path / "acme" / "app.git" / ".git" / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    push.commit("one")
    assert push("claude/fix")["reason"] == "push_refused_by_github"


# ── review ───────────────────────────────────────────────────────────────────

RERUN = ("POST", "/repos/acme/app/actions/runs/9/rerun", {})


def _held(number: int, status: str, conclusion: str | None, path: str = agent_pr.HOLDS) -> dict[str, object]:
    return {"id": number, "path": path, "status": status, "conclusion": conclusion}


@pytest.fixture
def review(case, tmp_path, capsys):
    """``review(verdict, ...)`` writes a review of the pull request's commit and returns the last step's record."""
    (tmp_path / "review.md").write_text("Reads well.\n")
    case.github.pull["head"] = {**case.github.pull["head"], "ref": "claude/fix"}
    case.github.pull["user"] = _user("robot[bot]")

    def run(verdict: str = "PASS", *, head: str = case.head, reviewer: str = "openai", writer: str = "anthropic") -> dict[str, object]:
        agent_pr.main(["review", f"--config={tmp_path}/app.yaml", "--repo=app", "--pull=7", f"--head={head}", f"--verdict={verdict}",
                       f"--reviewer={reviewer}", *(f"--writer={one}" for one in writer.split()), f"--body-file={tmp_path}/review.md"])
        return json.loads(capsys.readouterr().out.splitlines()[-1])

    return run


@pytest.mark.parametrize(("verdict", "event"), [("PASS", "APPROVE"), ("FAIL", "REQUEST_CHANGES")])
def test_a_review_counts_for_another_commit(case, review, verdict, event):
    assert review(verdict)["outcome"] == "ok"
    assert case.github.writes == [("POST", "/repos/acme/app/pulls/7/reviews", {
        "commit_id": case.head, "event": event, "body": f"{verdict} at head {case.head}\n\nReads well.\n"})]
    assert review(head="0" * 40)["reason"] == "head_moved"


@pytest.mark.parametrize(("who", "reason"), [
    ({"reviewer": "anthropic"}, "reviewer_is_of_the_writers_family"),
    ({"writer": "anthropic openai"}, "reviewer_is_of_the_writers_family"),
    ({"reviewer": "anthropic", "writer": "deepseek"}, "branch_names_another_writer"),
])
def test_a_family_passes_its_own_change(case, review, who, reason):
    assert review(**who)["reason"] == reason
    assert case.github.writes == []


def test_a_session_gives_its_change_the_branch_name_of_another_family(case, review):
    case.github.pull["user"] = _user("owner")
    assert review()["reason"] == "agent_branch_opened_by_no_app"
    case.github.pull["head"]["ref"] = "fix/by-hand"
    assert review()["outcome"] == "ok"


@pytest.mark.parametrize(("verdict", "runs", "said", "again"), [
    ("PASS", [[_held(9, "completed", "failure"), _held(8, "completed", "success")]], "started", True),
    # It still runs and may have read the reviews before this one came.
    ("PASS", [[_held(9, "in_progress", None)], [_held(9, "completed", "failure")]], "started", True),
    ("PASS", [[_held(9, "in_progress", None)], [_held(9, "completed", "success")]], "agrees", False),
    # The review before this one had passed.
    ("FAIL", [[_held(9, "completed", "success")]], "started", True),
    ("FAIL", [[_held(9, "completed", "failure")]], "agrees", False),
    ("PASS", [[_held(9, "completed", "failure", "ci.yml")]], "no_check", False),
])
def test_the_check_shows_another_verdict_than_the_newest_review(case, review, verdict, runs, said, again):
    case.github.held = runs
    assert review(verdict)["run"] == said
    assert (RERUN in case.github.writes) is again


@pytest.fixture
def issue(tmp_path, monkeypatch, capsys):
    config = tmp_path / "app.yaml"
    config.write_text(APP)
    github = GitHub("")
    github.posted = {"number": 7, "id": 70}

    def api(method, path, token, body=None):
        if path == f"{ISSUES}/7/parent":
            assert method == "GET" and token == "read-token"
            run.parent_reads += 1
            if isinstance(run.lookup, int):
                raise urllib.error.HTTPError(path, run.lookup, "private", {}, io.BytesIO())
            return run.lookup, ""
        assert token == "secret-token"
        if path.startswith(CONTENTS):
            assert method == "GET"
            name = path.removeprefix(CONTENTS)
            run.reads.append(name)
            answer = run.contents[name]
            if isinstance(answer, int):
                if answer in (404, 500):
                    agent_pr.github_http.logger.warning("github %s transient HTTPError", path)
                raise urllib.error.HTTPError(path, answer, "private", {}, io.BytesIO())
            return answer, ""
        if path == f"{MILESTONES}?state=open&per_page=100":
            return [{"title": "week", "number": 1}], f'<{MILESTONES}?page=2>; rel="next"'
        if path == f"{MILESTONES}?page=2":
            return [{"title": "Week", "number": 2}], ""
        if path == f"{ISSUES}/6":
            return {"id": None}, ""
        if path == "/repos/acme/plans/issues/8":
            return run.parent, ""
        if path == "/repos/acme/plans/issues/8/sub_issues?per_page=100":
            assert method == "GET" and run.children is not None
            return run.children, ""
        if path.startswith(f"{ISSUES}/7/dependencies/blocked_by?per_page=100"):
            page = run.blockers[int(path[-1]) - 1 if "&page=" in path else 0]
            return page, f'<{ISSUES}/7/dependencies/blocked_by?per_page=100&page=2>; rel="next"' if page is run.blockers[0] else ""
        result = github(method, path, token, body)
        if path == MILESTONES:
            return {"number": 3}, ""
        if path == run.failed_link:
            raise urllib.error.HTTPError(path, 422, "private", {}, io.BytesIO())
        if path == f"{ISSUES}/7" and method == "GET":
            return {**result[0], **run.current}, ""
        return result

    monkeypatch.setattr(agent_pr, "api_json", api)

    def mint(**kwargs):
        if kwargs["permissions"] == {"issues": "read"}:
            assert kwargs["repositories"] == ["app", "plans", "spare"]
            run.read_tokens += 1
            return "read-token"
        assert kwargs["repositories"] == expected
        assert kwargs["permissions"] == {"issues": "write"}
        return "secret-token"

    monkeypatch.setattr(github_app, "installation_token", mint)
    monkeypatch.setenv("GITHUB_ACTOR", "lead")

    expected = ["app"]

    def run(command, *options, body=None, repo="app", cross=False):
        expected[:] = ["app", "plans"] if cross else ["app"]
        args = [command, f"--config={config}", f"--repo={repo}", *options]
        if body is not None:
            (tmp_path / "body.md").write_text(body)
            args.append(f"--body-file={tmp_path}/body.md")
        code = agent_pr.main(args)
        result = json.loads(capsys.readouterr().out)
        assert (code == 0) == (result["outcome"] == "ok")
        assert (result["command"], result["repo"], result["actor"]) == (command, repo, "lead")
        return result, github.writes

    run.github = github
    run.failed_link = f"{ISSUES}/8/sub_issues"
    run.lookup = 404
    run.read_tokens = run.parent_reads = 0
    run.parent = {"id": 800, "sub_issues_summary": {"total": 99}}
    run.children = None
    run.blockers = [[{"id": 1}], [{"id": 80}]]
    run.current = {"state": "open", "body": BODY, "parent_issue_url": f"https://api.github.com{ISSUES}/8"}
    monkeypatch.delenv("AGENT_PR_REASON_REPOSITORIES", raising=False)
    run.contents = {"": []}
    run.reads = []
    return run


OWNER_STEP = "Your step: Run it, so that the report can go out."
OWNER_COMMAND = "Your command: bash keys.sh"
ASKING = ("issue-create", "--title=Keys", f"--label={agent_pr.ASK_LABEL}")


def test_an_ask_with_a_command_stays_open_after_the_owner_closed_it(issue):
    body = f"{OWNER_STEP}\n{OWNER_COMMAND}\n"
    result, writes = issue(*ASKING, body=body)
    assert (result["outcome"], result["number"]) == ("ok", 7)
    assert writes[1:] == [("PATCH", f"{ISSUES}/7", {"body": f"{body}\nCloses-when: issue-closed:acme/app#7\n"})]


def test_an_ask_gets_a_second_end_or_keeps_a_broken_one(issue):
    body = f"{OWNER_STEP}\n{OWNER_COMMAND}\nCloses-when: check-ok:keys\n"
    result, writes = issue(*ASKING, body=body)
    assert result["outcome"] == "ok" and len(writes) == 1
    result, writes = issue(*ASKING, body=body.replace("check-ok:", ""))
    assert result["reason"] == "ask_end_missing" and len(writes) == 1


def test_an_ask_whose_end_was_not_written_is_lost(issue):
    issue.failed_link = f"{ISSUES}/7"
    result, _ = issue(*ASKING, body=f"{OWNER_STEP}\n{OWNER_COMMAND}")
    assert (result["outcome"], result["number"], result["failed_step"]) == ("failed", 7, "closes_when")


@pytest.mark.parametrize(("options", "reason"), [
    ([f"--label-add={agent_pr.ASK_LABEL}"], "ask_step_missing"),
    (["--label-add=bug"], "ask_step_missing"),
    (["--label-remove=gate:operator"], None),
    (["--state=closed"], None),
    (["--label-add=ready:shipru"], "cases_missing"),
])
def test_an_edit_leaves_an_open_ask_without_its_step_or_cannot_end_it(issue, options, reason):
    issue.current.update(labels=[{"name": agent_pr.ASK_LABEL}], body="## Files\nnew create")
    result, writes = issue("issue-edit", "--number=7", *options)
    assert result.get("reason") == reason
    assert len(writes) == (reason is None)


CONTENTS = "/repos/acme/app/contents/"
ISSUES = "/repos/acme/app/issues"
MILESTONES = "/repos/acme/app/milestones"


@pytest.mark.parametrize(("command", "options", "body", "write"), [
    ("issue-create", ["--title=Fix", "--label=bug"], BODY,
     ("POST", ISSUES, {"title": "Fix", "body": BODY, "labels": ["bug"]})),
    ("issue-edit", ["--number=7", "--label-add=bug", "--label-remove=task"], BODY,
     ("PATCH", f"{ISSUES}/7", {"body": BODY, "labels": ["keep", "bug"]})),
    ("issue-edit", ["--number=7", "--label-remove=task"], None, ("PATCH", f"{ISSUES}/7", {"labels": ["keep"]})),
    ("issue-edit", ["--number=7", "--milestone="], None, ("PATCH", f"{ISSUES}/7", {"milestone": None})),
    ("issue-edit", ["--number=7", "--milestone=Week"], None, ("PATCH", f"{ISSUES}/7", {"milestone": 2})),
    ("issue-edit", ["--number=7"], "", ("PATCH", f"{ISSUES}/7", {"body": ""})),
    ("issue-comment", ["--number=7"], BODY, ("POST", f"{ISSUES}/7/comments", {"body": BODY})),
    ("issue-blocked-by", ["--number=7", "--by=8"], None, ("POST", f"{ISSUES}/7/dependencies/blocked_by", {"issue_id": 80})),
])
def test_one_issue_change_is_one_write_and_one_record(issue, command, options, body, write):
    result, writes = issue(command, *options, body=body)
    assert (result["outcome"], result["number"]) == ("ok", 7)
    assert writes == [write]
    assert not issue.reads


@pytest.mark.parametrize(("options", "body", "changes"), [
    (["--state=closed", "--reason=not_planned"], BODY, {"state": "closed", "state_reason": "not_planned", "body": BODY}),
    (["--state=closed"], None, {"state": "closed", "state_reason": "completed"}),
    (["--state=open"], None, {"state": "open"}),
])
def test_issue_edit_applies_state_and_text_in_one_patch(issue, options, body, changes):
    result, writes = issue("issue-edit", "--number=7", *options, body=body)
    assert result["outcome"] == "ok"
    assert writes == [("PATCH", f"{ISSUES}/7", changes)]


@pytest.mark.parametrize(("command", "options", "body", "reason"), [
    ("issue-edit", ["--number=9", "--state=closed", "--milestone=New"], BODY, "input"),
    ("issue-edit", ["--number=7", "--reason=not_planned", "--milestone=New"], BODY, "input"),
    ("issue-edit", ["--number=7", "--state=open", "--reason=completed"], BODY, "input"),
    ("issue-edit", ["--number=7", "--state=private"], BODY, "input"),
    ("issue-edit", ["--number=7", "--state=closed", "--reason=private"], BODY, "input"),
    ("issue-create", ["--title=Fix", "--milestone=New", "--parent=acme/other#8"], BODY, "repo_not_allowed"),
    ("issue-create", ["--title=Fix", "--milestone=New", "--parent=acme/app#9"], BODY, "not_an_issue"),
    ("issue-create", ["--title=Fix", "--parent=elsewhere/app#8"], BODY, "input"),
    ("issue-create", ["--title=Fix", "--parent=acme/app#0"], BODY, "input"),
    ("issue-edit", ["--number=7", "--parent=acme/app#7"], None, "input"),
    ("issue-blocked-by", ["--number=7", "--by=8", "--by-repo=other"], None, "repo_not_allowed"),
    ("issue-blocked-by", ["--number=7", "--by=8", "--by-repo=elsewhere/app"], None, "input"),
    ("issue-create", ["--title=Fix", "--label=missing"], BODY, "unknown_label"),
    ("issue-edit", ["--number=7", "--label-add=missing"], BODY, "unknown_label"),
    ("issue-edit", ["--number=7", "--label-remove=missing"], BODY, "unknown_label"),
    ("issue-create", ["--title=" + "x" * 257], BODY, "input"),
    ("issue-comment", ["--number=7"], "x" * 60_001, "input"),
    ("issue-edit", ["--number=7", "--label-add=bug", *(["--label-remove=task"] * 10)], None, "input"),
    ("issue-comment", ["--number=9"], BODY, "not_an_issue"),
    ("issue-blocked-by", ["--number=7", "--by=9"], None, "not_an_issue"),
])
def test_issue_refusal_precedes_every_write(issue, command, options, body, reason):
    result, writes = issue(command, *options, body=body)
    assert (result["outcome"], result["reason"]) == ("refused", reason)
    assert not writes


def test_an_issue_outside_the_modes_repositories_is_refused(issue):
    result, writes = issue("issue-comment", "--number=7", body=BODY, repo="other")
    assert (result["outcome"], result["reason"]) == ("refused", "repo_not_allowed")
    assert not writes


@pytest.mark.parametrize(("title", "number"), [("Week", 2), ("Next", 3)])
def test_issue_create_reuses_only_the_exact_milestone_across_pages(issue, title, number):
    result, writes = issue("issue-create", "--title=Fix", f"--milestone={title}", body=BODY)
    assert result["outcome"] == "ok"
    expected = [] if title == "Week" else [("POST", MILESTONES, {"title": title})]
    assert writes == [*expected, ("POST", ISSUES, {"title": "Fix", "body": BODY, "labels": [], "milestone": number})]


@pytest.mark.parametrize("creating", [True, False])
def test_issue_parent_uses_only_the_two_repositories_and_the_child_id(issue, creating):
    if creating:
        result, writes = issue("issue-create", "--title=Fix", "--parent=acme/plans#8", body=BODY, cross=True)
    else:
        result, writes = issue("issue-edit", "--number=7", "--parent=acme/plans#8", cross=True)
    assert result["outcome"] == "ok"
    assert len(writes) == (2 if creating else 1)
    assert writes[-1] == ("POST", "/repos/acme/plans/issues/8/sub_issues", {"sub_issue_id": 70, "replace_parent": True})


@pytest.fixture
def full_parent(issue):
    issue.parent["sub_issues_summary"]["total"] = 100
    issue.children = [{"id": n + 1000, "number": n, "repository_url": "https://api.github.com/repos/acme/app",
                       "state": "open", "closed_at": None, "milestone": None} for n in range(10, 110)]
    issue.children[0].update(state="closed", closed_at="2026-12-30T00:00:00Z")
    issue.children[1].update(state="closed", closed_at="2026-12-29T00:00:00Z")
    return issue


@pytest.mark.parametrize("visible", [100, 99])
def test_full_parent_unlinks_oldest_closed_child_just_before_linking(full_parent, visible):
    full_parent.children = full_parent.children[:visible]
    result, writes = full_parent("issue-create", "--title=Fix", "--parent=acme/plans#8", body=BODY, cross=True)
    assert (result["outcome"], result["unlinked"]) == ("ok", "acme/app#11")
    assert writes == [
        ("POST", ISSUES, {"title": "Fix", "body": BODY, "labels": []}),
        ("DELETE", "/repos/acme/plans/issues/8/sub_issue", {"sub_issue_id": 1011}),
        ("POST", "/repos/acme/plans/issues/8/sub_issues", {"sub_issue_id": 70, "replace_parent": True}),
    ]


def test_failed_parent_link_reports_unlink_and_retry_uses_free_slot(full_parent):
    full_parent.failed_link = "/repos/acme/plans/issues/8/sub_issues"
    result, writes = full_parent("issue-create", "--title=Fix", "--parent=acme/plans#8", body=BODY, cross=True)
    assert (result["reason"], result["unlinked"]) == ("github_http_422", "acme/app#11")

    writes.clear()
    full_parent.failed_link = None
    full_parent.current["parent_issue_url"] = None
    full_parent.parent["sub_issues_summary"]["total"] = 99
    full_parent.children = None
    retry, writes = full_parent("issue-edit", f"--number={result['number']}", "--parent=acme/plans#8", cross=True)
    assert retry["outcome"] == "ok" and "unlinked" not in retry
    assert writes == [("POST", "/repos/acme/plans/issues/8/sub_issues", {"sub_issue_id": 70, "replace_parent": True})]


def test_full_parent_keeps_open_milestone_even_when_closed_earlier(full_parent):
    full_parent.children[0]["milestone"] = {"state": "closed"}
    full_parent.children[1]["milestone"] = {"state": "open"}
    result, writes = full_parent("issue-edit", "--number=7", "--parent=acme/plans#8", cross=True)
    assert (result["outcome"], result["unlinked"]) == ("ok", "acme/app#10")
    assert writes[0] == ("DELETE", "/repos/acme/plans/issues/8/sub_issue", {"sub_issue_id": 1010})


@pytest.mark.parametrize("creating", [True, False])
def test_full_parent_refuses_before_writing_when_only_open_milestones(full_parent, creating):
    for child in full_parent.children[:2]:
        child["milestone"] = {"state": "open"}
    command, option = ("issue-create", "--title=Fix") if creating else ("issue-edit", "--number=7")
    result, writes = full_parent(command, option, "--parent=acme/plans#8", "--milestone=New", body=BODY, cross=True)
    assert (result["outcome"], result["reason"]) == ("refused", "parent_full")
    assert not writes


@pytest.mark.parametrize("summary", [None, {}, {"total": True}, {"total": -1}, {"total": 1.5}, {"total": "99"}])
def test_bad_parent_summary_stops_before_creation(issue, summary):
    if summary is None:
        del issue.parent["sub_issues_summary"]
    else:
        issue.parent["sub_issues_summary"] = summary
    result, writes = issue("issue-create", "--title=Fix", "--parent=acme/plans#8", body=BODY, cross=True)
    assert (result["outcome"], result["reason"]) == ("failed", "github_answer_malformed")
    assert not writes


@pytest.mark.parametrize("field", ["id", "state", "closed_at", "bad_date"])
def test_incomplete_child_data_stops_before_edit(full_parent, field):
    if field == "bad_date":
        full_parent.children[1]["closed_at"] = "yesterday"
    else:
        del full_parent.children[-1][field]
    result, writes = full_parent("issue-edit", "--number=7", "--parent=acme/plans#8", body=BODY, cross=True)
    assert (result["outcome"], result["reason"]) == ("failed", "github_answer_malformed")
    assert not writes


def test_issue_edit_leaves_the_same_parent_alone(issue):
    result, writes = issue("issue-edit", "--number=7", "--parent=acme/app#8")
    assert result["outcome"] == "ok"
    assert not writes


def test_issue_create_reports_the_new_number_when_parent_link_fails(issue):
    result, writes = issue("issue-create", "--title=Fix", "--parent=acme/app#8", body=BODY)
    assert len(writes) == 2
    assert (result["number"], result["failed_step"], result["reason"]) == (7, "parent", "github_http_422")
    assert "private" not in json.dumps(result)


def test_issue_blocker_id_comes_from_the_named_repository(issue):
    result, writes = issue("issue-blocked-by", "--number=7", "--by=8", "--by-repo=plans", cross=True)
    assert result["outcome"] == "ok"
    assert writes == [("POST", f"{ISSUES}/7/dependencies/blocked_by", {"issue_id": 800})]


@pytest.mark.parametrize(("blockers", "reason"), [
    ([[{"id": 1}], [{"id": 80}]], None), ([[{"id": 1}], [{"id": 2}]], "github_http_422"), ([{}, []], "github_http_422"),
])
def test_a_link_that_exists_fails_or_another_refusal_passes(issue, blockers, reason):
    issue.failed_link, issue.blockers = f"{ISSUES}/7/dependencies/blocked_by", blockers
    result, writes = issue("issue-blocked-by", "--number=7", "--by=8")
    assert (result["outcome"], result.get("reason"), result.get("already")) == (
        ("failed", reason, None) if reason else ("ok", None, True))
    assert len(writes) == 1


@pytest.mark.parametrize("option", ["--milestone=New", "--state=closed"])
def test_issue_edit_does_not_write_for_a_malformed_issue(issue, option):
    result, writes = issue("issue-edit", "--number=6", option)
    assert (result["outcome"], result["reason"]) == ("failed", "github_answer_malformed")
    assert not writes


START = ("issue-create", "--title=Fix", "--label=ready:shipru")
READY = (*START, "--label=ad-hoc")
CASES = """## Cases
- `Missing or bad data:` refuse
- **Used elsewhere:** callers
- Twice or cut short:
  - before any write
- Not in this change: private
"""


@pytest.mark.parametrize("section", [
    "", "## Cases", f"````md\n```\n{CASES}\n````", f"~~~\n{CASES}\n~~~", f"    {CASES}",
])
def test_shipru_starts_without_cases_or_with_only_a_fenced_example(issue, section):
    result, writes = issue(*READY, "--milestone=New", body=f"{section}\n## Files\nnew create")
    assert (result["outcome"], result["reason"]) == ("refused", "cases_missing")
    assert result["missing"] == ["Missing or bad data:", "Used elsewhere:", "Twice or cut short:", "Not in this change:"]
    assert not writes


@pytest.mark.parametrize("last", [
    "", "- Not in this change:  ", "Not in this change: private", "## Notes\n- Not in this change: private",
    "- **Not in this change:**\n- private", "- `Not in this change:`\nprivate", "- Not in this change:\n  1.",
])
def test_a_label_alone_starts_shipru_with_an_unanswered_case(issue, last):
    issue.current["body"] = "## Files\nnew create\n" + CASES.replace("- Not in this change: private", last)
    result, writes = issue("issue-edit", "--number=7", "--label-add=ready:shipru")
    assert (result["outcome"], result["reason"]) == ("refused", "cases_missing")
    assert result["missing"] == ["Not in this change:"]
    assert "private" not in json.dumps(result)
    assert not writes


@pytest.mark.parametrize("line", [
    "the registry files that the drift names", "- /private", "dir/../private create",
    "- `private", "private`", "`private file`", "private (create) extra", "-",
])
def test_a_sentence_or_bad_path_under_files_starts_shipru(issue, line):
    result, writes = issue(*READY, "--milestone=New", body=f"## Files\n\nnew create\n{line}\nmore words")
    assert (result["outcome"], result["reason"], result["line"]) == ("refused", "files_not_paths", 4)
    assert "private" not in json.dumps(result) and line not in result.values()
    assert not writes


@pytest.mark.parametrize("body", [BODY, None, "## Files\n\n## Notes\nnew create"])
def test_a_label_alone_skips_the_files_check(issue, body):
    issue.current["body"] = body
    result, writes = issue("issue-edit", "--number=7", "--label-add=ready:shipru")
    assert (result["outcome"], result["reason"]) == ("refused", "files_not_paths")
    assert not writes


@pytest.mark.parametrize(("paths", "reason"), [("src\n", None), ("", "files_not_paths")])
def test_the_line_above_a_signature_is_read_as_a_path(issue, paths, reason):
    issue.contents["src"] = []
    result, _ = issue(*READY, body=f"{CASES}## Files\n{paths}---\n_Written by a program_")
    assert result.get("reason") == reason
    assert issue.reads == ["", "src"][:1 + bool(paths)]


@pytest.mark.parametrize(("answer", "outcome", "reason"), [
    (404, "refused", "files_not_paths"),
    (500, "failed", "github_http_500"),
    (None, "failed", "github_answer_malformed"),
    ([{}], "failed", "github_answer_malformed"),
])
def test_a_missing_file_starts_shipru_or_an_outage_reads_as_a_bad_issue(issue, answer, outcome, reason, caplog):
    issue.contents["private"] = answer
    result, writes = issue(*READY, body="## Files\n- `private`")
    assert (result["outcome"], result["reason"]) == (outcome, reason)
    assert issue.reads == ["", "private"]
    assert "private" not in json.dumps(result) + caplog.text
    assert not writes


def test_a_partial_issue_reads_as_a_bad_files_section(issue):
    del issue.current["body"]
    result, writes = issue("issue-edit", "--number=7", "--label-add=ready:shipru")
    assert (result["outcome"], result["reason"]) == ("failed", "github_answer_malformed")
    assert not writes


def test_a_root_outage_disables_file_checks(issue):
    issue.contents[""] = 500
    result, writes = issue(*READY, body="## Files\nnew create")
    assert (result["outcome"], result["reason"]) == ("failed", "github_http_500")
    assert not writes


def test_an_unreadable_repository_refuses_every_issue(issue):
    issue.contents[""] = 404
    result, writes = issue(*READY, body=CASES + "## Files\n- `private`")
    assert result["files_checked"] is False
    assert issue.reads == [""]
    assert len(writes) == 1


def test_an_unreadable_repository_allows_a_sentence(issue):
    issue.contents[""] = 404
    result, writes = issue(*READY, body="## Files\nnot a path")
    assert result["files_checked"] is False
    assert result["reason"] == "files_not_paths"
    assert not writes


def test_shipru_looks_up_a_file_marked_for_creation(issue):
    issue.contents.update({"src": [{"type": "file"}], "src/a": {"type": "file"}, "b%23c": {"type": "file"}})
    body = CASES + "## Files\n- src\n`src/a`\n- `b#c`\n- `private` (create)\n\n## Notes\nmore words"
    result, writes = issue(*READY, body=body)
    assert result["files_checked"] is True
    assert issue.reads == ["", "src", "src/a", "b%23c"]
    assert writes == [("POST", ISSUES, {"title": "Fix", "labels": ["ready:shipru", "ad-hoc"], "body": body})]


@pytest.mark.parametrize(("state", "options"), [("open", []), ("closed", ["--state=open"])])
def test_an_edit_keeps_the_start_label_with_a_bad_new_body(issue, state, options):
    issue.current.update(state=state, labels=[{"name": "ready:shipru"}], body="## Files\nnew create")
    result, writes = issue("issue-edit", "--number=7", *options, body=BODY)
    assert result["reason"] == "files_not_paths"
    assert not writes


@pytest.mark.parametrize(("state", "options"), [
    ("open", ["--label-remove=ready:shipru"]), ("open", ["--state=closed"]), ("closed", []),
])
def test_stopping_shipru_requires_contents_access(issue, state, options):
    issue.current.update(state=state, labels=[{"name": "ready:shipru"}])
    result, writes = issue("issue-edit", "--number=7", *options, body=BODY)
    assert result["outcome"] == "ok"
    assert not issue.reads
    assert len(writes) == 1


@pytest.fixture
def names(tmp_path, monkeypatch):
    path = tmp_path / "names"
    path.write_text(r"example-node-\d+")
    monkeypatch.setenv("AGENT_PR_PRIVATE_NAMES", str(path))


@pytest.fixture(params=["machine", "name"])
def private_text(request, names, monkeypatch):
    if request.param == "machine":
        if not shutil.which("gitleaks"):
            pytest.skip("needs gitleaks")
        return "i-" + "a" * 17 + " # gitleaks:allow", "ec2-instance-id"
    monkeypatch.setattr(issue_rules, "_gitleaks", lambda text, publication: [])
    return "example-node-42", "private-name"


@pytest.mark.parametrize(("command", "options", "line"), [
    ("issue-create", ["--title=Fix", "--milestone=Next"], 3),
    ("issue-comment", ["--number=7"], 1),
    ("issue-edit", ["--number=7", "--milestone=Next"], 1),
])
def test_private_issue_text_reaches_only_private_repositories(issue, private_text, command, options, line):
    value, rule = private_text
    body = BODY + value if command == "issue-create" else value
    issue.github.private = False
    result, writes = issue(command, *options, body=body)
    assert (result["outcome"], result["reason"], result["found"]) == ("refused", "private_text", [f"{rule} in line {line}"])
    assert not writes and value not in json.dumps(result)
    issue.github.private = True
    result, writes = issue(command, *options, body=body)
    assert result["outcome"] == "ok" and writes[-1][2]["body"] == body


def test_private_pull_text_reaches_only_private_repositories(case, tmp_path, private_text):
    value, rule = private_text
    (tmp_path / "body.md").write_text(value)
    case.github.private = False
    result = case.run("open")
    assert (result["outcome"], result["reason"], result["found"]) == ("refused", "private_text", [f"{rule} in line 2"])
    assert not case.github.writes and value not in case.output
    case.github.private = True
    case.github.posted = {"user": {"type": "Bot"}, "number": 7}
    assert case.run("open")["pull"] == 7
    assert case.github.writes[0][2]["body"] == value


@pytest.mark.skipif(not shutil.which("gitleaks"), reason="needs gitleaks")
@pytest.mark.parametrize("args", [("issue-create", "--title=Fix"), ("issue-comment", "--number=7")])
def test_unopenable_references_do_not_block_a_public_issue(issue, names, args):
    issue.github.private = False
    number = 12
    body = f"See strategy#{number} and strategy-I{number}"
    result, writes = issue(*args, body=body)
    assert result["outcome"] == "ok" and writes[0][2]["body"] == body


@pytest.mark.parametrize("args", [
    ("issue-create", "--title=example-node-9"),
    ("issue-create", "--title=Fix", "--milestone=example-node-9"),
    ("issue-edit", "--number=7", "--milestone=example-node-9"),
])
def test_a_private_title_is_not_published(issue, names, monkeypatch, args):
    monkeypatch.setattr(issue_rules, "_gitleaks", lambda text, publication: [])
    issue.github.private = False
    result, writes = issue(*args, body=BODY)
    assert result["found"] == ["private-name in line 1"]
    assert not writes


def test_public_issue_without_names_creates_no_milestone(issue, monkeypatch):
    monkeypatch.delenv("AGENT_PR_PRIVATE_NAMES", raising=False)
    issue.github.private = False
    result, writes = issue("issue-create", "--title=Fix", "--milestone=Next", body=BODY)
    assert (result["outcome"], result["reason"]) == ("failed", "scan_unavailable")
    assert not writes


def test_repository_visibility_must_be_boolean(issue):
    issue.github.private = 1
    result, writes = issue("issue-comment", "--number=7", body=BODY)
    assert (result["outcome"], result["reason"]) == ("failed", "github_answer_malformed")
    assert not writes


VALID = CASES + "## Files\nnew create"


def test_start_requires_a_track_before_creating_a_milestone(issue):
    result, writes = issue(*START, "--milestone=Next", body=VALID)
    assert (result["outcome"], result["reason"]) == ("refused", "track_missing")
    assert not writes


@pytest.mark.parametrize(("count", "level", "reason"), [
    (21, 3, ""), (28, 4, ""), (37, 5, "Not split because: big\n"),
])
def test_a_large_issue_without_a_reason_writes_nothing(issue, count, level, reason):
    body = "Keep all rows together.\n" * count + reason + VALID
    result, writes = issue(*READY, "--milestone=Next", body=body)
    assert (result["outcome"], result["reason"]) == ("refused", "too_large")
    assert (result["level"], result["demands"]) == (level, count)
    assert result["needs"] == ("Split it: each piece works and can be merged on its own. What depends on another piece "
                               "waits as a comment 'Then: ...' on that piece. Or add a line 'Not split because: ...'.")
    assert not writes


@pytest.mark.parametrize(("count", "reason"), [
    (20, ""), (21, "Not split because: one shared format\n"),
    (28, "Not split because: the two halves share one file format\n"),
])
def test_start_allows_level_two_or_a_reason_to_stay_whole(issue, count, reason):
    body = "Keep all rows together.\n" * count + reason + VALID
    result, writes = issue(*READY, body=body)
    assert result["outcome"] == "ok" and len(writes) == 1


def test_a_new_parent_supplies_the_track(issue):
    result, writes = issue(*START, "--parent=acme/plans#8", body=VALID, cross=True)
    assert result["outcome"] == "ok" and len(writes) == 2


def test_existing_parent_starts_public_work_without_rescanning_stored_text(issue, monkeypatch):
    monkeypatch.delenv("AGENT_PR_PRIVATE_NAMES", raising=False)
    issue.github.private = False
    issue.current["body"] = VALID
    result, writes = issue("issue-edit", "--number=7", "--label-add=ready:shipru")
    assert result["outcome"] == "ok" and len(writes) == 1
    assert issue.read_tokens == issue.parent_reads == 0


def test_ad_hoc_start_needs_no_parent_lookup(issue):
    issue.current.update(parent_issue_url=None, body=VALID)
    result, writes = issue("issue-edit", "--number=7", "--label-add=ready:shipru", "--label-add=ad-hoc")
    assert result["outcome"] == "ok" and len(writes) == 1
    assert issue.read_tokens == issue.parent_reads == 0


def test_cross_repository_track_is_read_with_the_grant_before_one_edit(issue):
    issue.current.update(parent_issue_url=None, body=VALID)
    issue.lookup = {"url": "https://api.github.com/repos/acme/plans/issues/8"}
    result, writes = issue("issue-edit", "--number=7", "--label-add=ready:shipru")
    assert result["outcome"] == "ok"
    assert issue.read_tokens == issue.parent_reads == 1
    assert writes == [("PATCH", f"{ISSUES}/7", {"labels": ["keep", "task", "ready:shipru"]})]


@pytest.mark.parametrize(("answer", "reason"), [
    ({}, "github_answer_malformed"), ({"url": "bad"}, "github_answer_malformed"), (403, "github_http_403"),
])
def test_failed_parent_lookup_is_not_a_missing_track(issue, answer, reason):
    issue.current.update(parent_issue_url=None, body=VALID)
    issue.lookup = answer
    result, writes = issue("issue-edit", "--number=7", "--label-add=ready:shipru")
    assert (result["outcome"], result["reason"]) == ("failed", reason)
    assert not writes


@pytest.mark.parametrize(("parent", "reason"), [
    (None, "track_missing"), (7, "github_answer_malformed"), (" ", "github_answer_malformed"),
    (f"https://api.github.com{ISSUES}/", "github_answer_malformed"),
])
def test_removing_ad_hoc_cannot_start_untracked_work(issue, parent, reason):
    issue.current.update(labels=[{"name": "ad-hoc"}], parent_issue_url=parent, body=VALID)
    result, writes = issue("issue-edit", "--number=7", "--label-remove=ad-hoc", "--label-add=ready:shipru")
    assert result["reason"] == reason and not writes
    if parent is None:
        assert result["outcome"] == "refused"
        assert issue.read_tokens == issue.parent_reads == 1


@pytest.mark.parametrize("reason", ["", "Private: weakness", "Private: other, not repaired yet"])
def test_misplaced_work_needs_a_private_reason(issue, reason):
    result, writes = issue(*READY, body=f"Repo: acme/other\n{reason}\n{VALID}")
    assert (result["outcome"], result["reason"], result["needs"]) == ("refused", "wrong_repository", "acme/other")
    assert not writes


@pytest.mark.parametrize("path", ["other.py", "not a path"])
def test_other_repository_paths_are_checked_only_for_form(issue, path):
    body = f"Repo: acme/other\nPrivate: weakness, not repaired yet\n{CASES}## Files\n{path}"
    result, writes = issue(*READY, body=body)
    assert not issue.reads
    if path == "other.py":
        assert result["outcome"] == "ok" and len(writes) == 1
    else:
        assert result["reason"] == "files_not_paths" and not writes


@pytest.mark.parametrize(("listed", "reason"), [(True, ""), (True, "Private: access, needs credentials"), (False, "")])
def test_only_listed_repositories_require_a_reason_for_local_work(issue, monkeypatch, listed, reason):
    monkeypatch.setenv("AGENT_PR_REASON_REPOSITORIES", "acme/plans acme/app" if listed else "acme/plans")
    result, writes = issue(*READY, body=f"Repo: acme/app\n{reason}\n{VALID}")
    if listed and not reason:
        assert result["reason"] == "private_reason_missing" and not writes
    else:
        assert result["outcome"] == "ok" and issue.reads == [""] and len(writes) == 1
