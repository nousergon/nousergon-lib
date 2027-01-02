"""The owner's approval of a red line, on a real clone with GitHub's answers faked."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from nousergon_lib.principles_review import git_command
from nousergon_lib.redline import approval
from tests.test_merge_policy import dependabots

OWNER, BOT = "owner", "bot[bot]"


def _git(root: Path, *args: str) -> str:
    return subprocess.run([*git_command(root), *args], check=True, capture_output=True, text=True).stdout.strip()


def _vote(state: str, commit: str, login: str | None = OWNER, number: int = 1, when: str | None = None) -> dict[str, Any]:
    return {"id": number, "submitted_at": when, "user": login and {"login": login}, "state": state, "commit_id": commit}


def _said(body: str, login: str | None = OWNER, app: object = None, edited: str = "T1") -> dict[str, Any]:
    return {"user": login and {"login": login}, "body": body, "created_at": "T1", "updated_at": edited, "performed_via_github_app": app}


class GitHub:
    """A clone with pull requests 1 (ordinary) and 2 (a red line), and what GitHub says about them."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root, self.monkeypatch = root / "clone", monkeypatch
        self.root.mkdir()
        _git(self.root, "init", "-q", "-b", "main")
        _git(self.root, "config", "user.email", "t@t")
        _git(self.root, "config", "user.name", "t")
        self.base = self.commit("base", "redline-policy.yaml", "schema_version: 1\nguard_code: [gate/]\n")
        self.heads: dict[int, str] = {}
        for number, path in ((1, "a.py"), (2, "gate/b.py")):
            _git(self.root, "checkout", "-q", "--detach", self.base)
            self.heads[number] = self.commit(f"pr {number}", path, "x = 1\n")
        self.labels = ["complexity:low"]
        self.author, self.commit_of = {"login": "a"}, {}
        self.body: str | None = None
        self.reviews: list[dict[str, Any]] = []
        self.comments: list[dict[str, Any]] = []
        self.event = root / "event.json"
        for name, value in (("GITHUB_TOKEN", "t"), ("GITHUB_REPOSITORY", "o/r"),
                            ("GITHUB_WORKSPACE", str(self.root)), ("GITHUB_EVENT_PATH", str(self.event))):
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(approval, "api_json", self.answer)

    def commit(self, message: str, path: str, text: str) -> str:
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        (self.root / path).write_text(text)
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", message)
        return _git(self.root, "rev-parse", "HEAD")

    def merge(self, onto: str, number: int) -> str:
        _git(self.root, "checkout", "-q", "--detach", onto)
        _git(self.root, "merge", "-q", "--no-ff", "-m", "merge", self.heads[number])
        return _git(self.root, "rev-parse", "HEAD")

    def pull(self, number: int) -> dict[str, Any]:
        return {"number": number, "state": "open",
                "labels": [{"name": name} for name in self.labels], "body": self.body, "user": self.author, "commits": 1,
                "base": {"ref": "main", "sha": self.base}, "head": {"ref": "x", "sha": self.heads[number]}}

    def answer(self, method: str, path: str, token: str) -> tuple[object, str]:
        assert (method, token) == ("GET", "t")
        path, _, query = path.removeprefix("/repos/o/r/").partition("?")
        kind, key, *rest = path.split("/")
        if kind == "commits" and not rest:
            return self.commit_of[key], ""
        if kind == "commits":
            return [self.pull(n) for n, head in self.heads.items() if head == key], ""
        if rest:
            rows = {"reviews": self.reviews, "comments": self.comments}[rest[0]]
            page = int(query.rsplit("=", 1)[1])
            more = f'<https://api.github.com/x?page={page + 1}>; rel="next"' if page < len(rows) else ""
            return rows[page - 1:page], more
        return self.pull(int(key)), ""

    def tested(self, event: dict[str, Any], sha: str) -> None:
        self.event.write_text(json.dumps(event))
        self.monkeypatch.setenv("GITHUB_SHA", sha)

    def pull_request(self, number: int) -> None:
        self.tested({"pull_request": self.pull(number)}, self.merge(self.base, number))

    def queue(self, *numbers: int) -> None:
        sha = self.base
        for number in numbers:
            sha = self.merge(sha, number)
        self.tested({"merge_group": {
            "head_sha": sha, "base_sha": self.base, "base_ref": "refs/heads/main",
            "head_ref": f"refs/heads/gh-readonly-queue/main/pr-{numbers[-1]}-{self.base}"}}, sha)


@pytest.fixture
def github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GitHub:
    return GitHub(tmp_path, monkeypatch)


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, list[tuple[int | None, str]]]:
    code = approval.main(["--approver", OWNER, *args])
    return code, [(row["pull"], row["result"]) for row in map(json.loads, capsys.readouterr().out.splitlines())]


def test_a_red_line_waits_for_the_owner_and_an_ordinary_change_does_not(
        github: GitHub, capsys: pytest.CaptureFixture[str]) -> None:
    github.pull_request(1)
    assert _run(capsys) == (0, [(1, "ordinary")])
    github.pull_request(2)
    assert _run(capsys) == (1, [(2, "needs_approval")])
    assert _run(capsys, "--report") == (0, [(2, "needs_approval")])
    github.reviews = [_vote("APPROVED", github.heads[2])]
    assert _run(capsys) == (1, [(2, "needs_approval")])
    github.comments = [_said("Reads well.", None), _said(f"approve {github.heads[2]}\n")]
    assert _run(capsys) == (0, [(2, "approved")])


def test_a_pull_request_whose_text_leaves_it_to_the_owner_lands_without_them(
        github: GitHub, capsys: pytest.CaptureFixture[str]) -> None:
    github.body = "Adds a key.\n\n- Merge: owner, red line 1"
    github.pull_request(1)
    assert _run(capsys) == (1, [(1, "needs_approval")])
    github.queue(1)
    assert _run(capsys) == (1, [(1, "needs_approval")])
    github.comments = [_said(f"approve {github.heads[1]}")]
    assert _run(capsys) == (0, [(1, "approved")])


@pytest.mark.parametrize("comment", [
    _said("approve old"), _said("approve head", BOT), _said("approve head", app={"slug": "agent"}), _said("approve head", edited="T2"),
    _said("Do not approve head"), _said("approve head once the tests pass"),
])
def test_words_that_the_owner_did_not_write_for_this_head_approve_it(comment: dict[str, Any]) -> None:
    assert not approval.said_yes(approval.Comment.model_validate(comment), "head", OWNER)


@pytest.mark.parametrize(("votes", "expected"), [
    ([("APPROVED", "head", OWNER), ("COMMENTED", "head", OWNER)], True),
    ([("CHANGES_REQUESTED", "old", OWNER), ("APPROVED", "head", OWNER)], True),
    ([("APPROVED", "old", OWNER)], False),
    ([("APPROVED", "head", BOT)], False),
    ([("APPROVED", "head", OWNER), ("CHANGES_REQUESTED", "head", OWNER)], False),
    ([("APPROVED", "head", OWNER), ("DISMISSED", "head", OWNER)], False),
])
def test_only_the_reviewers_last_vote_on_this_head_approves(votes: list[tuple[str, str, str]], expected: bool) -> None:
    reviews = [approval.Review.model_validate(_vote(*vote)) for vote in votes]
    assert approval.approved(reviews, "head", OWNER) is expected


def test_a_change_lands_without_the_review_it_needs(github: GitHub, capsys: pytest.CaptureFixture[str]) -> None:
    ask = ("--reviewer", "judge[bot]")
    github.pull_request(1)
    assert _run(capsys, *ask) == (0, [(1, "ordinary")])
    for labels in (["complexity:mid"], [], ["complexity:low", "complexity:mid"]):
        github.labels = labels
        assert _run(capsys, *ask) == (1, [(1, "needs_review")])
        assert _run(capsys) == (0, [(1, "ordinary")])
    github.reviews = [_vote("APPROVED", github.heads[1]), _vote("APPROVED", github.base, "judge[bot]")]
    assert _run(capsys, *ask) == (1, [(1, "needs_review")])
    github.reviews.append(_vote("APPROVED", github.heads[1], "judge[bot]"))
    assert _run(capsys, *ask) == (0, [(1, "reviewed")])


def test_a_change_that_the_reviewer_refused_is_stuck_although_the_owner_approves_it(
        github: GitHub, capsys: pytest.CaptureFixture[str]) -> None:
    ask = ("--reviewer", "judge[bot]")
    github.pull_request(1)
    github.labels = ["complexity:mid"]
    github.reviews = [_vote("CHANGES_REQUESTED", github.heads[1], "judge[bot]"), _vote("APPROVED", github.heads[1])]
    assert _run(capsys, *ask) == (1, [(1, "needs_review")])
    github.comments = [_said(f"approve {github.base}")]
    assert _run(capsys, *ask) == (1, [(1, "needs_review")])
    github.comments = [_said(f"approve {github.heads[1]}")]
    assert _run(capsys, *ask) == (0, [(1, "approved")])


def test_a_red_line_lands_with_only_one_of_its_two_votes(github: GitHub, capsys: pytest.CaptureFixture[str]) -> None:
    owner, judge = _said(f"approve {github.heads[2]}"), _vote("APPROVED", github.heads[2], "judge[bot]")
    github.pull_request(2)
    button, seen = _vote("APPROVED", github.heads[2], number=5), _said(approval.counts(5, github.heads[2]), "judge[bot]")
    for said, votes, expected in (([], [], "needs_review"), ([owner], [], "needs_review"), ([], [judge], "needs_approval"),
                                  ([], [judge, button], "needs_approval"), ([seen], [button], "needs_review"),
                                  ([seen], [judge, button], "approved"), ([owner], [judge], "approved")):
        github.comments, github.reviews = said, votes
        assert _run(capsys, "--reviewer", "judge[bot]") == (int(expected != "approved"), [(2, expected)])


YES = _said("approve head")  # at T1
SEEN = _said("Approval 5 of head counts.\n\nWhy.", BOT, app={"slug": "bot"})


@pytest.mark.parametrize(("votes", "comments", "expected"), [
    ([], [], None),
    ([], [YES], "yes"),
    ([("APPROVED", "head", OWNER, 5, "T1")], [SEEN], "yes"),
    # Not confirmed, or not for this.
    ([("APPROVED", "head", OWNER, 5, "T1")], [], None),
    ([("APPROVED", "head", OWNER, 6, "T1")], [SEEN], None),
    ([("APPROVED", "old", OWNER, 5, "T1")], [SEEN], None),
    ([("APPROVED", "head", "else", 5, "T1")], [SEEN], None),
    ([("APPROVED", "old", OWNER, 5, "T1")], [_said("Approval 5 of old counts.", BOT)], None),
    ([("APPROVED", "head", OWNER, 5, "T1")], [_said("Approval 5 of head counts.", OWNER)], None),
    ([("APPROVED", "head", OWNER, 5, "T1")], [_said("Approval 5 of head counts.", BOT, edited="T2")], None),
    ([("APPROVED", "head", OWNER, 5, "T1")], [_said("Quote:\nApproval 5 of head counts.", BOT)], None),
    # Taken back: a yes in either form ends with the no after it.
    ([("DISMISSED", "head", OWNER, 5, "T1")], [SEEN], None),
    ([("APPROVED", "head", OWNER, 5, "T1"), ("CHANGES_REQUESTED", "head", OWNER, 6, "T2")], [SEEN, YES], "no"),
    ([("CHANGES_REQUESTED", "head", OWNER, 6, "T1")], [YES], "no"),
    ([("CHANGES_REQUESTED", "head", OWNER, 6, None)], [YES], "no"),
    # And the other way round.
    ([("CHANGES_REQUESTED", "head", OWNER, 4, "T0")], [YES], "yes"),
    ([("CHANGES_REQUESTED", "head", OWNER, 4, "T0"), ("APPROVED", "head", OWNER, 5, "T1")], [SEEN], "yes"),
    ([("CHANGES_REQUESTED", "old", OWNER, 4, "T2")], [YES], "yes"),
])
def test_the_owners_last_word_is_not_what_counts(
        votes: list[tuple[str, str, str, int, str | None]], comments: list[dict[str, Any]], expected: str | None) -> None:
    def get(path: str) -> tuple[object, str]:
        return ([_vote(*vote) for vote in votes] if "/reviews" in path else comments), ""

    assert approval.owner_says(get, "o/r", 1, "head", OWNER, [BOT]) == expected


def test_a_change_that_the_owner_sent_back_lands(github: GitHub, capsys: pytest.CaptureFixture[str]) -> None:
    github.pull_request(1)
    github.reviews = [_vote("CHANGES_REQUESTED", github.heads[1], when="T2")]
    github.comments = [_said(f"approve {github.heads[1]}")]
    assert _run(capsys) == (1, [(1, "needs_approval")])


def test_a_merge_group_checks_every_pull_request_it_would_land(
        github: GitHub, capsys: pytest.CaptureFixture[str]) -> None:
    github.queue(2, 1)
    assert _run(capsys) == (1, [(1, "ordinary"), (2, "needs_approval")])


def test_what_cannot_be_read_is_held(github: GitHub, capsys: pytest.CaptureFixture[str]) -> None:
    github.queue(1)
    github.monkeypatch.setenv("GITHUB_SHA", github.base)
    assert _run(capsys) == (1, [(None, "unreadable")])
    github.pull_request(1)
    github.heads[1] = github.heads[2]
    assert _run(capsys) == (1, [(1, "unreadable")])
    github.monkeypatch.delenv("GITHUB_TOKEN")
    assert _run(capsys, "--report") == (0, [(None, "unreadable")])


@pytest.mark.parametrize(("path", "text"), [
    ("redline-policy.yaml", "schema_version: 2\n"),
    (".github/workflows/a.yml", "on: push\njobs: {a: {steps: [{run: \x1b}]}}\n"),
])
def test_an_unclassifiable_change_is_a_red_line_that_the_owner_can_still_approve(
        github: GitHub, capsys: pytest.CaptureFixture[str], path: str, text: str) -> None:
    if path != "redline-policy.yaml":
        github.base = github.commit("a workflow", path, "on: push\njobs: {a: {steps: [{run: x}]}}\n")
    _git(github.root, "checkout", "-q", "--detach", github.base)
    github.heads[3] = github.commit("pr 3", path, text)
    github.pull_request(3)
    assert _run(capsys) == (1, [(3, "needs_approval")])
    github.comments = [_said(f"approve {github.heads[3]}")]
    assert _run(capsys) == (0, [(3, "approved")])


def test_one_unreadable_pull_request_does_not_hide_the_others_in_its_group(
        github: GitHub, capsys: pytest.CaptureFixture[str]) -> None:
    github.queue(2, 1)
    asked = github.answer
    moved = {**github.pull(1), "head": {"ref": "x", "sha": github.base}}
    github.monkeypatch.setattr(approval, "api_json", lambda method, path, token: (
        (moved, "") if path.endswith("/pulls/1") else asked(method, path, token)))
    assert _run(capsys) == (1, [(1, "unreadable"), (2, "needs_approval")])


def test_a_small_update_of_dependabot_needs_no_review_unless_it_crosses_a_red_line(
        github: GitHub, capsys: pytest.CaptureFixture[str]) -> None:
    github.labels, (pull, commit) = [], dependabots("version-update:semver-patch")
    github.author = pull["user"]
    github.commit_of = {head: {**commit, "sha": head} for head in github.heads.values()}
    github.pull_request(1)
    assert _run(capsys, "--reviewer", "robot") == (0, [(1, "ordinary")])
    github.pull_request(2)
    assert _run(capsys, "--reviewer", "robot") == (1, [(2, "needs_review")])
