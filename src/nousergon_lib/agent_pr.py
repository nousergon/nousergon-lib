"""Push an agent's branch, open, review and merge its pull request, as the operator's GitHub App, never as the person it
runs for.

The commands run where the App's credentials are, inside the operator's own workflow or function::

    nousergon-agent-pr push  --config APP.yaml --repo NAME --head BRANCH --bundle FILE
    nousergon-agent-pr open  --config APP.yaml --repo NAME --head BRANCH --title TITLE --body-file FILE [--draft]
    nousergon-agent-pr merge --config APP.yaml --repo NAME --pull N --head SHA
    nousergon-agent-pr review --config APP.yaml --repo NAME --pull N --head SHA --verdict PASS --reviewer openai \
        --writer anthropic --body-file FILE

``--config`` is the ``github_app`` file :class:`~nousergon_lib.github_app.CredentialConfig` reads. Its ``push``,
``open``, ``merge`` and ``review`` modes say which repositories each command may act on and with which permissions; the token is
minted for that one repository. Issue commands use their own mode with issues write access, including the parent or
blocking repository in the token when it differs.
A parent that is full first moves finished sub-issues into a folder below it, with a token for all repositories of the
mode. An issue that starts takes the label ``focus`` of its track, unless a label says already when its turn is.

In public repositories, ``issue-create``, ``issue-edit``, ``issue-comment`` and ``open`` check new text with Gitleaks
and the patterns in ``AGENT_PR_PRIVATE_NAMES``. Findings count the title as line 1 when supplied. An issue starts
with a parent track or the ``ad-hoc`` label, in the repository doing the work. A ``Private:`` reason permits another
repository and is required in each repository listed in ``AGENT_PR_REASON_REPOSITORIES``.

What a red line is comes from :func:`~nousergon_lib.redline.policy_at`: the
shared rules and the repository's own file on ``main``, as the pull request check reads them. Whether it needs
a review is :func:`~nousergon_lib.merge_policy.review_required`; the verdict is GitHub's own review by one of the Apps
in ``AGENT_PR_REVIEWERS``, or a comment on the pull request whose
first line is ``PASS at head SHA``, by a person who can write to the repository or by an App that the operator names in
``AGENT_PR_REVIEWERS`` (its logins, with a space between).

``push`` takes the commits as a Git bundle that holds one branch (``git bundle create FILE origin/main..BRANCH``), so
the agent needs no login. It only adds commits: to a new branch that shares its history with ``main``, or on top of what
the branch has. It takes no branch outside :data:`AGENT_BRANCHES`, so never ``main``, and no change to a workflow.

``merge`` lands exactly the commit it was given, by the branch's merge queue or by squash. It refuses when the
head moved, a check is not green, the pull request is a draft, the change can't be classified, or the review it needs has
not passed this commit. It never approves, and never asks GitHub to bypass a rule.

A change on a red line, or one whose own ``Merge:`` line leaves it to a person, also needs the approval of the login in
``AGENT_PR_APPROVER``, by the rule of :mod:`~nousergon_lib.redline.approval`: the comment ``approve SHA`` for exactly this
commit. It opens no change that the classifier couldn't read. An approving review doesn't count, because GitHub doesn't
say of a review whether an App wrote it with the person's login. Its independent review must come from an App in ``AGENT_PR_REVIEWERS``. Without ``AGENT_PR_APPROVER`` every
red line is refused.

A pull request with :data:`ASK_LABEL` needs the same approval. Only the approver or the App's own login
(``AGENT_PR_BOT``) can lift that hold by removing the label.

``review`` writes GitHub's own review of exactly that commit, so a later commit needs a new one. It refuses when the
reviewer is of the model family that wrote the change (:func:`~nousergon_lib.merge_policy.reviewers`). Give it an App of
its own, whose key no writer can reach: GitHub lets no login approve what it opened. The App needs write access to
Actions too: when the pull request's ``principles`` check doesn't show the new verdict, it is run again.

A session that has no App credentials asks the function that :mod:`~nousergon_lib.agent_pr_lambda` describes.

Each step prints one JSON line. The last one is the result: ``outcome`` is ``ok``, ``refused`` (a rule said no)
or ``failed`` (a rerun may work), with a fixed ``reason`` code. A provider's error text is never printed. Exit 0 is ``ok``.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
from collections.abc import Iterable, Sequence
from datetime import datetime
from functools import cache, partial
from pathlib import Path
from typing import Protocol, cast, get_args

from nousergon_lib import github_app, github_http
from nousergon_lib.github_app import CredentialConfig, CredentialError, mode_token
from nousergon_lib.github_http import api_json
from nousergon_lib.issue_rules import Stopped, check_start, check_text
from nousergon_lib.merge_policy import Family, complexity_of, may_judge, review_required, reviewed_at, reviewers
from nousergon_lib.merge_queue import active_merge_queue, required_contexts
from nousergon_lib.principles_review import git_command
from nousergon_lib.redline import classify_change, declared, lines_of, policy_at
from nousergon_lib.redline.approval import VOTES, comments_of, reviews_of, said_yes

COMPONENT = "agent-pr"
BASE = "main"
#: The branches that ``push`` may write, by the family that wrote the change: a reviewer comes from another one.
AGENT_BRANCHES: dict[str, Family] = {"claude/": "anthropic", "codex/": "openai", "deepseek/": "deepseek"}
#: The required workflow that can hold a change until it has its review.
HOLDS = ".github/workflows/principles.yml"
GITHUB = "https://github.com"
GREEN = frozenset({"success", "neutral", "skipped"})
POLL_SECONDS = 5
MERGE_WAIT_SECONDS = 180
#: Put on a pull request the merge refuses as a red line, so it shows on the operator's list of asks.
ASK_LABEL = "gate:operator"
#: What GitHub allows under one issue, and how many finished ones leave a full one at a time.
SUB_ISSUES = 100
MOVED_AT_ONCE = 20
#: The label of a track that goes first, and those that already say when an issue's turn is.
FOCUS = "focus"
TURNS = frozenset({"P0", FOCUS, "P1", "P2", "P3"})

Json = dict[str, object]


def _obj(value: object) -> Json:
    return cast(Json, value) if isinstance(value, dict) else {}


def _rows(value: object) -> list[Json]:
    if not isinstance(value, list):
        raise Stopped("failed", "github_answer_malformed")
    return [_obj(row) for row in cast(list[object], value)]


class Repository:
    """GitHub calls on one repository. A failure is a :class:`Stopped` with its status or class, never its text."""

    def __init__(self, owner: str, name: str, token: str) -> None:
        self.owner, self.name, self.full_name, self.token = owner, name, f"{owner}/{name}", token

    def call(self, method: str, path: str, body: Json | None = None) -> tuple[object, str]:
        try:
            return api_json(method, path, self.token, body)
        except urllib.error.HTTPError as exc:
            raise Stopped("failed", f"github_http_{exc.code}") from None
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise Stopped("failed", f"github_{type(exc).__name__}") from None

    def get(self, path: str) -> object:
        return self.call("GET", path)[0]

    def check_public_text(self, title: str | None, body: str | None) -> None:
        if not title and not body:
            return
        private = _obj(self.get(f"/repos/{self.full_name}")).get("private")
        if not isinstance(private, bool):
            raise Stopped("failed", "github_answer_malformed")
        if not private:
            check_text("\n".join(part for part in (title, body) if part is not None))

    def repo(self, path: str) -> object:
        return self.get(f"/repos/{self.full_name}/{path}")


# ── open ─────────────────────────────────────────────────────────────────────


def _is_topic_branch(head: str) -> bool:
    return head != BASE and ".." not in head and bool(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}", head))


def open_refusal(head: str, title: str, body: str) -> list[str]:
    """Why this pull request may not be opened; empty when it may. The same check runs before the dispatch."""
    out: list[str] = []
    if not _is_topic_branch(head):
        out.append("head is not a topic branch name")
    if not title.strip() or "\n" in title:
        out.append("title is empty or longer than one line")
    if not body.strip():
        out.append("body is empty")
    return out


class Clone:
    """A repository without files for one request, with the token in no argument and in no file."""

    def __init__(self, root: Path, repo: Repository) -> None:
        self.root = root
        self.url = f"{GITHUB}/{repo.full_name}.git"
        basic = base64.b64encode(f"x-access-token:{repo.token}".encode()).decode()
        self.auth = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"http.{GITHUB}/.extraHeader",
                     "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}", "GIT_TERMINAL_PROMPT": "0"}
        self.git("init", "--quiet")

    def git(self, *args: str, login: bool = False) -> str:
        return subprocess.run([*git_command(self.root), *args], env={**os.environ, **(self.auth if login else {})},
                              check=True, capture_output=True, text=True, timeout=600).stdout.strip()

    def merged(self, base: str, head: str) -> str:
        """The tree that merging ``head`` into ``base`` gives. Unlike a diff from one merge base, it also shows what
        a merge commit inside ``head`` took back. A conflict (exit 1) is refused: Git's tree then holds only one side
        of it, so it can hide what ``head`` changes."""
        try:
            return self.git("merge-tree", "--write-tree", base, head)
        except subprocess.CalledProcessError as exc:
            if exc.returncode == 1:
                raise Stopped("refused", "conflicts_with_main") from None
            raise

    def says(self, *args: str) -> bool:
        """Git's answer to a yes or no question."""
        try:
            self.git(*args)
        except subprocess.CalledProcessError as exc:
            if exc.returncode == 1:
                return False
            raise
        return True


def push_branch(repo: Repository, *, branch: str, bundle: Path) -> Json:
    """Add the bundle's commits to ``branch``."""
    ref = f"refs/heads/{branch}"
    with tempfile.TemporaryDirectory() as directory:
        clone = Clone(Path(directory), repo)
        if not (branch.startswith(tuple(AGENT_BRANCHES)) and _is_topic_branch(branch) and clone.says("check-ref-format", ref)):
            raise Stopped("refused", "not_an_agent_branch", prefixes=list(AGENT_BRANCHES))
        # `ls-remote` also lists a branch whose name only ends in this one.
        there = f"\t{ref}\n" in clone.git("ls-remote", clone.url, ref, login=True) + "\n"
        clone.git("fetch", "--quiet", "--no-tags", clone.url, f"refs/heads/{BASE}:refs/heads/base",
                  *([f"{ref}:refs/heads/there"] if there else []), login=True)
        try:
            # The names in a bundle are the caller's text, so only the commit is used.
            sent = [line.split(" ", 1)[0] for line in clone.git("bundle", "unbundle", str(bundle.absolute())).splitlines()]
            if len(sent) != 1:
                raise Stopped("refused", "bundle_needs_one_branch")
            clone.git("update-ref", "refs/heads/sent", sent[0])
            clone.git("rev-list", "--objects", "--quiet", "sent", "--not", "base", *(["there"] if there else []))
        except (subprocess.CalledProcessError, UnicodeDecodeError):
            # Not a bundle, a broken object, or commits on top of one that GitHub doesn't have.
            raise Stopped("refused", "bundle_unreadable") from None
        if there and not clone.says("merge-base", "--is-ancestor", "there", "sent"):
            raise Stopped("refused", "branch_has_other_commits")
        if not clone.says("merge-base", "base", "sent"):
            raise Stopped("refused", "no_history_with_main")
        if not clone.says("diff", "--quiet", "--no-renames", "base", clone.merged("base", "sent"), "--",
                          ".github/workflows"):
            raise Stopped("refused", "changes_a_workflow")
        try:
            clone.git("push", "--quiet", clone.url, f"refs/heads/sent:{ref}", login=True)
        except subprocess.CalledProcessError as exc:
            if exc.returncode == 1:  # a rule of GitHub's, or another push that came first
                raise Stopped("refused", "push_refused_by_github") from None
            raise Stopped("failed", "push_failed") from None
        return {"sha": sent[0], "new_branch": not there}


def open_pull(repo: Repository, *, head: str, title: str, body: str, draft: bool) -> Json:
    """Open the pull request, or return the one the App already has open for this branch."""
    repo.check_public_text(title, body)
    payload: Json = {"base": BASE, "head": head, "title": title, "body": body, "draft": draft}
    try:
        pull = _obj(repo.call("POST", f"/repos/{repo.full_name}/pulls", payload)[0])
    except Stopped as exc:
        if exc.reason != "github_http_422":
            raise
        found = _rows(repo.repo(f"pulls?state=open&base={BASE}&head={repo.owner}:{head}"))
        if not found:
            raise Stopped("refused", "branch_missing_or_nothing_to_merge") from None
        pull = found[0]
    result: Json = {"pull": pull.get("number"), "url": pull.get("html_url"), "head_sha": _obj(pull.get("head")).get("sha")}
    if _obj(pull.get("user")).get("type") != "Bot":
        raise Stopped("refused", "already_open_by_a_person_close_it_first", **result)
    return result


# ── merge ────────────────────────────────────────────────────────────────────


def _next(link: str) -> str:
    following = re.search(r'<([^>]+)>; rel="next"', link)
    return following[1] if following else ""


def _pages(repo: Repository, path: str, field: str | None = None) -> Iterable[Json]:
    path = f"/repos/{repo.full_name}/{path}"
    while path:
        page, link = repo.call("GET", path)
        yield from _rows(_obj(page).get(field) if field else page)
        path = _next(link)


def _label_name(row: Json) -> str:
    name = row.get("name")
    if not isinstance(name, str) or not name:
        raise Stopped("failed", "github_answer_malformed")
    return name


def _operator_hold(repo: Repository, pull: int, approver: str) -> bool:
    """When the label is absent, only its last issue event says who lifted the hold."""
    bot = os.environ.get("AGENT_PR_BOT")
    held = False
    for row in _pages(repo, f"issues/{pull}/events?per_page=100"):
        event = row.get("event")
        if not isinstance(event, str) or not event:
            raise Stopped("failed", "github_answer_malformed")
        if event in ("labeled", "unlabeled") and _label_name(_obj(row.get("label"))) == ASK_LABEL:
            actor = _obj(row.get("actor")).get("login")
            own = actor == approver and row.get("performed_via_github_app") is None
            held = event == "labeled" or not actor or (not own and actor != bot)
    return held


def _verdicts(repo: Repository, pull: int, reviewers: Sequence[str]) -> list[tuple[str, str]]:
    """Every comment of a person or of one of the ``reviewers`` on the pull request, and every review of the latter in the
    words of a verdict, oldest first: login and text. Another App's is left out, and so are an edited one and one that an
    App wrote with a person's login: somebody else may have written the words."""
    votes = [vote for vote in reviews_of(partial(repo.call, "GET"), repo.full_name, pull)
             if vote.user is not None and vote.user.login in reviewers and vote.state in VOTES] if reviewers else []
    out = [(vote.submitted_at or "", vote.user.login if vote.user else "",
            f"{'PASS' if vote.state == 'APPROVED' else 'FAIL'} at head {vote.commit_id}") for vote in votes]
    path = f"/repos/{repo.full_name}/issues/{pull}/comments?per_page=100"
    while path:
        page, link = repo.call("GET", path)
        for row in _rows(page):
            user = _obj(row.get("user") or {})
            own = user.get("type") == "User" and row.get("performed_via_github_app") is None
            if (own or user.get("login") in reviewers) and row.get("updated_at") == row.get("created_at"):
                out.append((str(row.get("created_at")), str(user.get("login")), str(row.get("body"))))
        path = _next(link)
    return [(login, text) for _, login, text in sorted(out, key=lambda said: said[0])]


def _check_runs(repo: Repository, sha: str) -> Iterable[Json]:
    """Every check run of the commit (GitHub's default leaves out what a rerun replaced, even when that rerun was
    skipped), each with the ``workflow`` it belongs to: two workflows may use one job
    name. A run of no known workflow stands alone, by its suite."""
    workflows = {run.get("check_suite_id"): run.get("workflow_id")
                 for run in _pages(repo, f"actions/runs?head_sha={sha}&per_page=100", "workflow_runs")}
    for run in _pages(repo, f"commits/{sha}/check-runs?filter=all&per_page=100", "check_runs"):
        suite = _obj(run.get("check_suite")).get("id")
        yield {**run, "workflow": workflows.get(suite) or f"suite {suite}"}


def not_green(runs: Iterable[Json], statuses: Iterable[Json], required: Iterable[str]) -> list[str]:
    """The checks that are not green, required ones that never reported included. The newest run of a workflow's
    job counts: a check that failed on the body and passed after its edit is green. A skipped run tested
    nothing, so it never replaces one that did run or still runs."""
    newest: dict[tuple[object, str], Json] = {}
    for run in runs:
        key = (run.get("workflow"), str(run.get("name")))
        rank = (run.get("conclusion") != "skipped", cast(int, run["id"]))
        if key not in newest or rank > (newest[key].get("conclusion") != "skipped", cast(int, newest[key]["id"])):
            newest[key] = run
    results = [(name, run.get("status") == "completed" and run.get("conclusion") in GREEN)
               for (_, name), run in newest.items()]
    results += [(str(status.get("context")), status.get("state") == "success") for status in statuses]
    if not results:
        return ["no check has reported"]
    return sorted({name for name, green in results if not green} | (set(required) - {name for name, _ in results}))


def red_lines(repo: Repository, *, head: str, body: str) -> tuple[list[int], bool]:
    """The red lines of what the merge would change on ``main``, with every one its author declared, and whether
    the classifier could read all of it."""
    with tempfile.TemporaryDirectory() as directory:
        clone = Clone(Path(directory), repo)
        clone.git("fetch", "--quiet", "--no-tags", clone.url,
                  f"{head}:refs/heads/head", f"refs/heads/{BASE}:refs/heads/base", login=True)
        merged = clone.merged("base", head)
        found = classify_change(clone.root, repo.name, "base", head, policy_at(clone.root, "base"), tested=merged)
        policy_at(clone.root, merged)  # what the next change will be judged by
        return sorted({*lines_of(found), *declared(body)}), not any(f.unread for f in found)


def merge_refusal(pull: Json, *, repo: Repository, head: str) -> str | None:
    """Why this pull request may not merge at ``head``, from its own state; ``None`` when it may."""
    source, target = _obj(pull.get("head")), _obj(pull.get("base"))
    for refused, reason in (
        (pull.get("merged") is True, "already_merged"),
        (pull.get("state") != "open", "not_open"),
        (source.get("sha") != head, "head_moved"),
        (pull.get("draft") is not False, "draft"),
        (target.get("ref") != BASE, "base_is_not_main"),
        (_obj(source.get("repo")).get("full_name") != repo.full_name, "from_a_fork"),
        (pull.get("mergeable") is False, "conflicts_with_main"),
    ):
        if refused:
            return reason
    return None


#: The merge queue takes the App's request through this mutation. ``merge-async`` answers ``failed`` for the
#: same green commit, so it is used only where a pull request merges directly.
ENQUEUE = ("mutation($id: ID!, $head: GitObjectID!) { enqueuePullRequest(input: {pullRequestId: $id, "
           "expectedHeadOid: $head}) { mergeQueueEntry { id } } }")


def _enqueue(repo: Repository, pull: Json, head: str) -> Json:
    answer = _obj(repo.call("POST", "/graphql", {
        "query": ENQUEUE, "variables": {"id": pull.get("node_id"), "head": head}})[0])
    entry = _obj(_obj(_obj(answer.get("data")).get("enqueuePullRequest")).get("mergeQueueEntry")).get("id")
    if answer.get("errors") or not entry:
        types = [str(error.get("type")) for error in _rows(answer.get("errors") or [])]
        raise Stopped("failed", "merge_refused_by_github", merge_action="merge_queue",
                      github_types=[kind if re.fullmatch(r"[A-Z_]{1,40}", kind) else "unknown" for kind in types])
    return {"state": "enqueued", "merge_action": "merge_queue"}


def submit_merge(repo: Repository, pull: Json, head: str) -> Json:
    """Hand GitHub the exact commit: to the branch's merge queue, or merged by squash. GitHub refuses if
    the head moved, and applies every branch rule."""
    if active_merge_queue(repo.full_name, api=repo.get) is not None:
        return _enqueue(repo, pull, head)
    how: Json = {"merge_action": "direct_merge", "merge_method": "squash"}
    path = f"/repos/{repo.full_name}/pulls/{pull['number']}/merge-async"
    answer = _obj(repo.call("PUT", path, {"sha": head, **how})[0])
    uuid, deadline = _obj(answer.get("details")).get("uuid"), time.monotonic() + MERGE_WAIT_SECONDS
    while answer.get("status") == "pending" and time.monotonic() < deadline:
        time.sleep(POLL_SECONDS)
        answer = _obj(repo.get(f"{path}/{uuid}"))
    state = answer.get("status")
    if state != "merged":
        raise Stopped("failed", "merge_still_pending" if state == "pending" else "merge_refused_by_github", **how)
    return {"state": state, **how, "merge_sha": _obj(answer.get("details")).get("sha")}


# ── review ───────────────────────────────────────────────────────────────────


def review_refusal(pull: Json, *, repo: Repository, head: str, reviewer: Family, writers: Sequence[Family]) -> str | None:
    """Why this review may not be written; ``None`` when it may."""
    if (reason := merge_refusal({**pull, "draft": False, "mergeable": None}, repo=repo, head=head)) is not None:
        return reason
    branch = str(_obj(pull.get("head")).get("ref"))
    if any(branch.startswith(prefix) and family not in writers for prefix, family in AGENT_BRANCHES.items()):
        return "branch_names_another_writer"
    # An App lets its caller use only its own prefix; a person may choose any.
    if branch.startswith(tuple(AGENT_BRANCHES)) and _obj(pull.get("user")).get("type") != "Bot":
        return "agent_branch_opened_by_no_app"
    return None if all(reviewer in reviewers(writer) for writer in writers) else "reviewer_is_of_the_writers_family"


def run_check_again(repo: Repository, head: str, *, passed: bool) -> str:
    """Start the check of this commit again, once it has ended, unless its result is the verdict's: it may have read the
    reviews too early, or have been green for a review that has failed since."""
    deadline = time.monotonic() + MERGE_WAIT_SECONDS
    while True:
        runs = [run for run in _pages(repo, f"actions/runs?head_sha={head}&event=pull_request&per_page=100", "workflow_runs")
                if run.get("path") == HOLDS]
        if not runs:
            return "no_check"
        newest = max(runs, key=lambda run: cast(int, run["id"]))
        if newest.get("status") == "completed":
            break
        if time.monotonic() > deadline:
            raise Stopped("failed", "check_still_running")
        time.sleep(POLL_SECONDS)
    if (newest.get("conclusion") == "success") == passed:
        return "agrees"
    repo.call("POST", f"/repos/{repo.full_name}/actions/runs/{newest['id']}/rerun", {})
    return "started"


# ── issues ──────────────────────────────────────────────────────────────────

ISSUE_STATES = ("open", "closed")
DEFAULT_ISSUE_CLOSE_REASON = "completed"
ISSUE_CLOSE_REASONS = (DEFAULT_ISSUE_CLOSE_REASON, "not_planned")


def _check_labels(repo: Repository, labels: Sequence[str]) -> None:
    missing = set(labels)
    path = f"/repos/{repo.full_name}/labels?per_page=100"
    while missing and path:
        page, link = repo.call("GET", path)
        missing.difference_update(row.get("name") for row in _rows(page))
        path = _next(link)
    if missing:
        raise Stopped("refused", "unknown_label")


def _issue(repo: Repository, number: int, *, changing_state: bool = False) -> Json:
    # GitHub also accepts a pull request number on the issues endpoints.
    issue = _obj(repo.repo(f"issues/{number}"))
    if "pull_request" in issue:
        raise Stopped("refused", "input" if changing_state else "not_an_issue")
    return issue


def _issue_id(issue: Json, field: str) -> int:
    value = issue.get(field)
    if type(value) is not int or value <= 0:
        raise Stopped("failed", "github_answer_malformed")
    return value


def _is_blocked_by(repo: Repository, number: int, blocking_id: int) -> bool:
    try:
        return any(row.get("id") == blocking_id for row in _pages(repo, f"issues/{number}/dependencies/blocked_by?per_page=100"))
    except Stopped:
        return False  # The caller's own error says more.


def _contents_found(repo: Repository, path: str) -> bool:
    # The shared retry warning includes the URL, which can contain rejected issue text.
    endpoint = f"contents/{urllib.parse.quote(path)}"

    def safe_warning(record: logging.LogRecord) -> bool:
        return endpoint not in record.getMessage()

    github_http.logger.addFilter(safe_warning)
    try:
        answer = repo.repo(endpoint)
    except Stopped as exc:
        if exc.reason == "github_http_404":
            return False
        raise
    finally:
        github_http.logger.removeFilter(safe_warning)
    if isinstance(answer, list):
        if any(_obj(row).get("type") not in ("file", "dir", "symlink", "submodule") for row in cast(list[object], answer)):
            raise Stopped("failed", "github_answer_malformed")
        return True
    if path and _obj(answer).get("type") in ("file", "dir"):
        return True
    raise Stopped("failed", "github_answer_malformed")


def _check_files(repo: Repository, body: str, log: Log, *, local: bool) -> None:
    # A token without contents access sees a 404 even at the root.
    checked = local and _contents_found(repo, "")
    log.run["files_checked"] = checked
    heading = None
    found = False
    for number, raw in enumerate(body.splitlines(), 1):
        line = raw.strip()
        if heading is None:
            if line == "## Files":
                heading = number
            continue
        if line == "---" or re.match(r"#{1,2}(?:\s|$)", line):
            break
        if not line:
            continue
        match = re.fullmatch(r"(`?)([^\s`]+)\1(?:\s+(create|\(create\)))?", line.removeprefix("- ").lstrip())
        if not match or line == "-":
            raise Stopped("refused", "files_not_paths", line=number)
        path = match[2]
        if path.startswith("/") or ".." in path.split("/") or "\\" in path or re.match(r"[A-Za-z]:/", path):
            raise Stopped("refused", "files_not_paths", line=number)
        if checked and not match[3] and not _contents_found(repo, path):
            raise Stopped("refused", "files_not_paths", line=number)
        found = True
    if not found:
        raise Stopped("refused", "files_not_paths", line=heading or 1)


def _check_cases(body: str) -> None:
    missing = ["Missing or bad data:", "Used elsewhere:", "Twice or cut short:", "Not in this change:"]
    marker = r"(?:[-+*]|[0-9]{1,9}[.)])"
    in_cases = False
    fence = ""
    pending = ""
    indent = 0
    for raw in body.splitlines():
        line = raw.strip()
        if fence:
            if line.startswith(fence) and not line.strip(fence[0]):
                fence = ""
            continue
        if opener := re.match(r"`{3,}|~{3,}", line):
            fence = opener[0]
            continue
        if not in_cases:
            in_cases = bool(re.fullmatch(r" {0,3}## Cases", raw.rstrip()))
            continue
        if re.match(r"#{1,2}(?:\s|$)", line):
            break
        if not line:
            continue
        depth = len(raw) - len(raw.lstrip())
        item = re.fullmatch(marker + r"\s+(`|\*\*|__|)(\S[^:]*:)\1(?:\s+(.+))?", line)
        if item and item[2] in missing:
            if item[3]:
                missing.remove(item[2])
                pending = ""
            else:
                pending, indent = item[2], depth
        else:
            if pending and depth > indent and not re.fullmatch(marker, line):
                missing.remove(pending)
            pending = ""
    if missing:
        raise Stopped("refused", "cases_missing", missing=missing)


def _issue_changes(issue: Json, body: str | None, add: list[str], remove: list[str]) -> tuple[Json, list[str]]:
    """PATCH replaces all labels, so keep those outside the requested change."""
    changes: Json = {}
    if body is not None:
        changes["body"] = body
    labels: list[str] = []
    for row in _rows(issue.get("labels")):
        name = row.get("name")
        if not isinstance(name, str):
            raise Stopped("failed", "github_answer_malformed")
        if name not in remove:
            labels.append(name)
    if add or remove:
        labels = list(dict.fromkeys([*labels, *add]))
        if len(labels) > 10:
            raise Stopped("refused", "input")
        changes["labels"] = labels
    return changes, labels


def _issue_repositories(args: argparse.Namespace, config: CredentialConfig) -> tuple[Repository, Repository, int | None]:
    related = getattr(args, "by_repo", args.repo)
    parent = None
    if hasattr(args, "parent"):
        match = re.fullmatch(r"([^/]+)/([A-Za-z0-9._-]+)#([1-9][0-9]{0,18})", args.parent)
        if not match or match[1].lower() != config.owner.lower():
            raise Stopped("refused", "input")
        related, parent = match[2], int(match[3])
        if related.lower() == args.repo.lower() and parent == getattr(args, "number", None):
            raise Stopped("refused", "input")
    if not related or "/" in related:
        raise Stopped("refused", "input")
    if related == args.repo:
        token = mode_token(config, args.command, args.repo)
    else:
        # mode_token accepts only one repository. Check both before asking for a shared token.
        grant = config.modes.get(args.command)
        if grant is None:
            raise Stopped("refused", "unknown_mode")
        if args.repo not in grant.repositories or related not in grant.repositories:
            raise Stopped("refused", "repo_not_allowed")
        permissions = {str(name): str(level) for name, level in grant.permissions.items()}
        token = github_app.installation_token(ssm_prefix=config.ssm_prefix, region=config.region, owner=config.owner,
                                              permissions=permissions, repositories=[args.repo, related])
    return Repository(config.owner, args.repo, token), Repository(config.owner, related, token), parent


def _parent_url(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        rf"{re.escape(github_app.GITHUB_API)}/repos/[A-Za-z0-9-]+/[A-Za-z0-9._-]+/issues/[1-9][0-9]*", value
    ):
        raise Stopped("failed", "github_answer_malformed")
    return value


def _for_all(config: CredentialConfig, args: argparse.Namespace, level: str) -> Repository:
    """The repository with a token for every one that the command may act on: an issue's family can be spread over them."""
    token = github_app.installation_token(ssm_prefix=config.ssm_prefix, region=config.region, owner=config.owner,
                                          permissions={"issues": level}, repositories=config.modes[args.command].repositories)
    return Repository(config.owner, args.repo, token)


def _read_parent(config: CredentialConfig, args: argparse.Namespace, path: str) -> Json | None:
    # The edit token cannot see a parent in another repository.
    try:
        parent = _obj(_for_all(config, args, "read").get(f"{path}/parent"))
    except Stopped as exc:
        if exc.reason == "github_http_404":
            return None
        raise
    _parent_url(parent.get("url"))
    return parent


def _focus(repo: Repository, track: Json | None) -> str | None:
    """Why an issue that starts doesn't get its track's ``focus``, or None if it does. No reason stops the start."""
    if track is None:
        return "no_track"
    try:
        if FOCUS not in [_label_name(row) for row in _rows(track.get("labels"))]:
            return "track_without_focus"
        _check_labels(repo, [FOCUS])
    except Stopped as exc:
        return exc.reason
    return None


def _children(issue: Json) -> int:
    total = _obj(issue.get("sub_issues_summary")).get("total")
    if type(total) is not int or total < 0:
        raise Stopped("failed", "github_answer_malformed")
    return total


def _loose_folder(repo: Repository, title: re.Pattern[str]) -> Json | None:
    """A folder that an earlier run created and didn't link any more."""
    for row in _pages(repo, "issues?state=open&per_page=100"):
        if (title.match(str(row.get("title"))) and "pull_request" not in row and row.get("parent_issue_url") is None
                and _children(row) <= SUB_ISSUES - 2):  # one place for the folder's own, one for the new sub-issue's
            return row
    return None


def _make_room(repo: Repository, parent: int, movable: Iterable[str], log: Log) -> None:
    """Move finished sub-issues of a full parent into a folder below it. Nothing is ever without a parent, so a run that
    stops halfway has lost nothing and the next one goes on."""
    title = re.compile(rf"Folder: finished issues of #{parent}(?![0-9])")
    here = f"{github_app.GITHUB_API}/repos/{repo.full_name}".lower()
    places = {f"{github_app.GITHUB_API}/repos/{repo.owner}/{name}".lower() for name in movable}
    finished: list[tuple[datetime, int]] = []
    folders: list[tuple[int, int]] = []
    seen: set[int] = set()
    for row in _pages(repo, f"issues/{parent}/sub_issues?per_page=100"):
        child, state, closed = _issue_id(row, "id"), row.get("state"), row.get("closed_at")
        if child in seen or state not in ISSUE_STATES or (state == "open") != (closed is None) or "closed_at" not in row:
            raise Stopped("failed", "github_answer_malformed")
        seen.add(child)
        place = str(row.get("repository_url")).lower()
        if title.match(str(row.get("title"))) and place == here:
            if state == "open" and (held := _children(row)) < SUB_ISSUES:
                folders.append((_issue_id(row, "number"), held))
            continue
        if closed is not None:
            try:
                when = datetime.fromisoformat(str(closed))
            except ValueError:
                raise Stopped("failed", "github_answer_malformed") from None
            if when.tzinfo is None:
                raise Stopped("failed", "github_answer_malformed")
            if place in places:
                finished.append((when, child))
    # A new folder takes a place too. GitHub omits sub-issues the token cannot see.
    if len(finished) < (1 if folders else 2):
        raise Stopped("refused", "parent_full")
    finished.sort()

    def move(child: int, to: int) -> None:
        repo.call("POST", f"/repos/{repo.full_name}/issues/{to}/sub_issues", {"sub_issue_id": child, "replace_parent": True})

    log.run.update(failed_step="room", moved=0)
    new = None
    if folders:
        number, held = max(folders)
    else:
        new = _loose_folder(repo, title)
        if new is None:
            new = _obj(repo.call("POST", f"/repos/{repo.full_name}/issues", {
                "title": f"Folder: finished issues of #{parent}",
                "body": f"GitHub allows {SUB_ISSUES} sub-issues under one issue, so finished ones of #{parent} move here."})[0])
        number, held = _issue_id(new, "number"), _children(new)
    log.run["folder"] = f"{repo.full_name}#{number}"
    for count, (_, child) in enumerate(finished[:min(MOVED_AT_ONCE, SUB_ISSUES - held)], 1):
        move(child, number)
        log.run["moved"] = count
        if new and count == 1:
            move(_issue_id(new, "id"), parent)
    del log.run["failed_step"]


def _milestone(repo: Repository, title: str) -> int:
    for row in _pages(repo, "milestones?state=open&per_page=100"):
        if not isinstance(row.get("title"), str):
            raise Stopped("failed", "github_answer_malformed")
        if row["title"] == title and row.get("state", "open") == "open":
            return _issue_id(row, "number")
    repo.check_public_text(title, None)
    created, _ = repo.call("POST", f"/repos/{repo.full_name}/milestones", {"title": title})
    return _issue_id(_obj(created), "number")


# ── in the workflow ──────────────────────────────────────────────────────────


class Log:
    """One JSON line per step, each with the run's id and what it acts on."""

    def __init__(self, **run: object) -> None:
        self.run = {"component": COMPONENT, "run_id": os.environ.get("GITHUB_RUN_ID"),
                    "actor": os.environ.get("GITHUB_ACTOR"), **run}

    def step(self, name: str, **fields: object) -> None:
        print(json.dumps({**self.run, "step": name, "outcome": "ok", **fields}), flush=True)


def _write_issue(args: argparse.Namespace, log: Log) -> None:
    file: Path | None = getattr(args, "body_file", None)
    body = file.read_text(encoding="utf-8") if file else None
    labels: list[str] = getattr(args, "labels", [])
    add: list[str] = getattr(args, "labels_add", [])
    remove: list[str] = getattr(args, "labels_remove", [])
    if len(getattr(args, "title", "")) > 256 or len(body or "") > 60_000 or len(labels + add + remove) > 10:
        raise Stopped("refused", "input")
    if getattr(args, "number", 1) <= 0 or getattr(args, "by", 1) <= 0:
        raise Stopped("refused", "input")
    state: str | None = getattr(args, "state", None)
    reason: str | None = getattr(args, "reason", None)
    if state is not None and state not in ISSUE_STATES:
        raise Stopped("refused", "input")
    if reason is not None and (state != "closed" or reason not in ISSUE_CLOSE_REASONS):
        raise Stopped("refused", "input")
    if hasattr(args, "milestone") and not args.milestone.strip() and (args.milestone or args.command == "issue-create"):
        raise Stopped("refused", "input")
    config = CredentialConfig.load(args.config)
    repo, related, parent = _issue_repositories(args, config)
    repo.check_public_text(getattr(args, "title", None), body)
    _check_labels(repo, labels + add + remove)
    path = f"/repos/{repo.full_name}/issues"
    issue: Json = {}
    number = getattr(args, "number", None)
    if number is not None:
        issue = _issue(repo, number, changing_state=state is not None)
        path = f"{path}/{number}"
    if args.command == "issue-comment":
        repo.call("POST", f"{path}/comments", {"body": body})
    elif args.command == "issue-blocked-by":
        blocking_id = _issue_id(_issue(related, args.by), "id")
        try:
            repo.call("POST", f"{path}/dependencies/blocked_by", {"issue_id": blocking_id})
        except Stopped as exc:
            if exc.reason != "github_http_422" or not _is_blocked_by(repo, args.number, blocking_id):
                raise
            log.run["already"] = True
    else:
        creating = args.command == "issue-create"
        if creating:
            changes: Json = {"title": args.title, "body": body, "labels": labels}
        else:
            changes, labels = _issue_changes(issue, body, add, remove)
            if state is not None:
                changes["state"] = state
                if state == "closed":
                    changes["state_reason"] = reason or DEFAULT_ISSUE_CLOSE_REASON
            if state is not None or parent is not None or hasattr(args, "milestone"):
                _issue_id(issue, "id")
            elif not changes:
                raise Stopped("refused", "input")
        track: Json | None = None
        starts = False
        current = issue.get("parent_issue_url")
        if current is not None:
            current = _parent_url(current)
        if "ready:shipru" in labels:
            final_state = state or ("open" if creating else issue.get("state"))
            if final_state not in ISSUE_STATES:
                raise Stopped("failed", "github_answer_malformed")
            if final_state == "open":
                if body is None and "body" not in issue:
                    raise Stopped("failed", "github_answer_malformed")
                final_body = body if body is not None else issue.get("body")
                if final_body is not None and not isinstance(final_body, str):
                    raise Stopped("failed", "github_answer_malformed")
                final_body = final_body or ""
                if not creating and parent is None and current is None and "ad-hoc" not in labels:
                    track = _read_parent(config, args, path)
                    current = _parent_url(track["url"]) if track else None
                local = check_start(repo.full_name, final_body, labels, has_parent=parent is not None or current is not None)
                _check_files(repo, final_body, log, local=local)
                _check_cases(final_body)
                starts = (creating or "ready:shipru" in add and "ready:shipru" not in
                          [_label_name(row) for row in _rows(issue.get("labels"))]) and not TURNS & set(labels)
        parent_path = None
        if parent is not None:
            track = _issue(related, parent)
            _issue_id(track, "id")
            path_to_parent = f"/repos/{related.full_name}/issues/{parent}"
            if (current or "").lower() != (github_app.GITHUB_API + path_to_parent).lower():
                parent_path = path_to_parent
                if _children(track) >= SUB_ISSUES:
                    whole = Repository(config.owner, related.name, _for_all(config, args, "write").token)
                    _make_room(whole, parent, config.modes[args.command].repositories, log)
        if starts:
            if track is None and current is not None:
                try:
                    track = _read_parent(config, args, path)
                except Stopped as exc:
                    log.run["focus"] = exc.reason
            if "focus" not in log.run:
                log.run["focus"] = _focus(repo, track) or "added"
            if log.run["focus"] == "added":
                changes["labels"] = [*labels, FOCUS]
        if hasattr(args, "milestone"):
            changes["milestone"] = _milestone(repo, args.milestone) if args.milestone else None
        if creating:
            issue = _obj(repo.call("POST", path, changes)[0])
            number = _issue_id(issue, "number")
        elif changes:
            repo.call("PATCH", path, changes)
        if parent_path:
            log.run.update(number=number, failed_step="parent")
            child = _issue_id(issue, "id")
            related.call("POST", f"{parent_path}/sub_issues", {"sub_issue_id": child, "replace_parent": True})
            del log.run["failed_step"]
    log.step(args.command, number=number)


def _open(args: argparse.Namespace, log: Log) -> None:
    body = Path(args.body_file).read_text(encoding="utf-8")
    if problems := open_refusal(args.head, args.title, body):
        raise Stopped("refused", "input", problems=problems)
    config = CredentialConfig.load(args.config)
    repo = Repository(config.owner, args.repo, mode_token(config, "open", args.repo))
    log.step("token")
    log.step("open", **open_pull(repo, head=args.head, title=args.title, body=body, draft=args.draft))


def _push(args: argparse.Namespace, log: Log) -> None:
    config = CredentialConfig.load(args.config)
    repo = Repository(config.owner, args.repo, mode_token(config, "push", args.repo))
    log.step("token")
    log.step("push", **push_branch(repo, branch=args.head, bundle=Path(args.bundle)))


def _ask_operator(repo: Repository, pull: int, log: Log) -> None:
    """Label the pull request as the operator's ask. A failure is logged and never changes the refusal."""
    try:
        repo.call("POST", f"/repos/{repo.full_name}/issues/{pull}/labels", {"labels": [ASK_LABEL]})
    except Stopped as exc:
        log.step("ask-label", outcome="failed", reason=exc.reason)
    else:
        log.step("ask-label", outcome="added")


def _review(args: argparse.Namespace, log: Log) -> None:
    text = cast(Path, args.body_file).read_text(encoding="utf-8")
    config = CredentialConfig.load(args.config)
    repo = Repository(config.owner, args.repo, mode_token(config, "review", args.repo))
    log.step("token")
    if reason := review_refusal(_obj(repo.repo(f"pulls/{args.pull}")), repo=repo, head=args.head,
                                reviewer=args.reviewer, writers=args.writer):
        raise Stopped("refused", reason)
    done = _obj(repo.call("POST", f"/repos/{repo.full_name}/pulls/{args.pull}/reviews", {
        "commit_id": args.head, "event": "APPROVE" if args.verdict == "PASS" else "REQUEST_CHANGES",
        "body": f"{args.verdict} at head {args.head}\n\n{text}"})[0])
    log.step("review", verdict=args.verdict, reviewer=args.reviewer, writer=args.writer, url=done.get("html_url"))
    log.step("check", run=run_check_again(repo, args.head, passed=args.verdict == "PASS"))


def _merge(args: argparse.Namespace, log: Log) -> None:
    head: str = args.head
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise Stopped("refused", "head_is_not_a_full_sha")
    config = CredentialConfig.load(args.config)
    repo = Repository(config.owner, args.repo, mode_token(config, "merge", args.repo))
    log.step("token")
    pull = _obj(repo.repo(f"pulls/{args.pull}"))
    if reason := merge_refusal(pull, repo=repo, head=head):
        raise Stopped("refused", reason)
    approver = os.environ.get("AGENT_PR_APPROVER", "")

    @cache
    def approved() -> bool:
        return bool(approver) and said_yes(comments_of(partial(repo.call, "GET"), repo.full_name, args.pull), head, approver)

    labels = [_label_name(row) for row in _rows(pull.get("labels"))]
    if (ASK_LABEL in labels or _operator_hold(repo, args.pull, approver)) and not approved():
        raise Stopped("refused", "person_merges")
    complexity = complexity_of(labels)
    log.step("pull", complexity=complexity)
    combined = _obj(repo.repo(f"commits/{head}/status?per_page=100"))
    statuses = _rows(combined.get("statuses"))
    if combined.get("total_count") != len(statuses):
        raise Stopped("refused", "checks_unreadable")
    if waiting := not_green(_check_runs(repo, head), statuses, required_contexts(repo.full_name, api=repo.get)):
        raise Stopped("refused", "checks_not_green", checks=waiting)
    log.step("checks")
    try:
        lines, read = red_lines(repo, head=head, body=str(pull.get("body") or ""))
    except Exception as exc:  # noqa: BLE001 -- whatever stops the classifier, an unclassified change is held
        raise Stopped("refused", "red_line_unclassifiable", error=type(exc).__name__) from None
    if lines and not (read and approved()):
        _ask_operator(repo, args.pull, log)
        raise Stopped("refused", "red_line_needs_a_person", red_lines=lines)
    log.step("red-line", red_lines=lines, approver=approver if lines else None)
    if review_required(complexity, red_line=bool(lines)):
        apps = os.environ.get("AGENT_PR_REVIEWERS", "").split()
        # On a red line a person's PASS is not the independent review; their FAIL still holds the change.
        said = [(who, text) for who, text in _verdicts(repo, args.pull, apps)
                if not lines or who in apps or not text.startswith("PASS")]
        if not reviewed_at(head, said, lambda who: who in apps or may_judge(repo.repo, who)):
            raise Stopped("refused", "review_missing", complexity=complexity)
        log.step("review")
    log.step("merge", url=pull.get("html_url"), **submit_merge(repo, pull, head))


# ── command line ─────────────────────────────────────────────────────────────


def review_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--pull", required=True, type=int)
    parser.add_argument("--verdict", required=True, choices=("PASS", "FAIL"))
    parser.add_argument("--reviewer", required=True, choices=get_args(Family), help="the model family that reviewed")
    parser.add_argument("--writer", required=True, action="append", choices=get_args(Family),
                        help="a model family that wrote in the change; give each one")
    parser.add_argument("--body-file", required=True, type=Path)


class _Commands(Protocol):
    def add_parser(self, name: str, *, help: str) -> argparse.ArgumentParser: ...


def issue_arguments(commands: _Commands) -> list[argparse.ArgumentParser]:
    creating = commands.add_parser("issue-create", help="create an issue")
    creating.add_argument("--title", required=True)
    creating.add_argument("--label", dest="labels", action="append", default=[])
    editing = commands.add_parser("issue-edit", help="change an issue")
    editing.add_argument("--label-add", dest="labels_add", action="append", default=[])
    editing.add_argument("--label-remove", dest="labels_remove", action="append", default=[])
    editing.add_argument("--state", metavar="|".join(ISSUE_STATES), default=argparse.SUPPRESS)
    editing.add_argument("--reason", metavar="|".join(ISSUE_CLOSE_REASONS), default=argparse.SUPPRESS,
                         help=f"only with --state closed; defaults to {DEFAULT_ISSUE_CLOSE_REASON}")
    commenting = commands.add_parser("issue-comment", help="comment on an issue")
    blocking = commands.add_parser("issue-blocked-by", help="add a blocking issue")
    blocking.add_argument("--by", required=True, type=int, help="blocking issue number")
    blocking.add_argument("--by-repo", metavar="NAME", default=argparse.SUPPRESS)
    for command in (creating, editing):
        command.add_argument("--milestone", metavar="TITLE", default=argparse.SUPPRESS, help="empty on edit clears the milestone")
        command.add_argument("--parent", metavar="OWNER/NAME#N", default=argparse.SUPPRESS,
                             help="if full, its finished sub-issues move into a folder below it, or parent_full if there are none")
    for command in (editing, commenting, blocking):
        command.add_argument("--number", required=True, type=int)
    for command in (creating, editing, commenting):
        command.add_argument("--body-file", required=command is not editing, type=Path)
    return [creating, editing, commenting, blocking]


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="nousergon-agent-pr", description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    opening = commands.add_parser("open", help="open a pull request from a pushed branch into main")
    opening.add_argument("--title", required=True)
    opening.add_argument("--body-file", required=True)
    opening.add_argument("--draft", action="store_true")
    merging = commands.add_parser("merge", help="merge a pull request at one exact commit")
    merging.add_argument("--pull", required=True, type=int)
    pushing = commands.add_parser("push", help="add an agent's commits to its branch")
    pushing.add_argument("--bundle", required=True, help="a Git bundle that holds one branch")
    reviewing = commands.add_parser("review", help="write the review of one exact commit")
    review_arguments(reviewing)
    pulls = (pushing, opening, merging, reviewing)
    for command in pulls:
        command.add_argument("--head", required=True, help="push and open: the branch; merge and review: the full commit SHA")
    for command in (*pulls, *issue_arguments(commands)):
        command.add_argument("--repo", required=True, help="repository name, without its owner")
        command.add_argument("--config", required=True)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _arguments(argv)
    issue = args.command.startswith("issue-")
    target = {"number": getattr(args, "number", None)} if issue else {"head": args.head, "pull": getattr(args, "pull", None)}
    log = Log(command=args.command, repo=args.repo, **target)
    try:
        run = _write_issue if issue else {"push": _push, "open": _open, "merge": _merge, "review": _review}[args.command]
        run(args, log)
        return 0
    except Stopped as exc:
        log.step("stopped", outcome=exc.outcome, reason=exc.reason, **exc.fields)
    except CredentialError as exc:
        log.step("stopped", outcome="refused" if exc.outcome == "refused" else "failed", reason=exc.reason, status=exc.status)
    except Exception as exc:  # noqa: BLE001 -- a traceback could carry provider text; the class is enough
        log.step("stopped", outcome="failed", reason=f"unexpected_{type(exc).__name__}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
