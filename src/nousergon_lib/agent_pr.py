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
minted for that one repository. What a red line is comes from :func:`~nousergon_lib.redline.policy_at`: the
shared rules and the repository's own file on ``main``, as the pull request check reads them. Whether it needs
a review is :func:`~nousergon_lib.merge_policy.review_required`; the verdict is GitHub's own review by one of the Apps
in ``AGENT_PR_REVIEWERS``, or a comment on the pull request whose
first line is ``PASS at head SHA``, by a person who can write to the repository or by an App that the operator names in
``AGENT_PR_REVIEWERS`` (its logins, with a space between).

``push`` takes the commits as a Git bundle that holds one branch (``git bundle create FILE origin/main..BRANCH``), so
the agent needs no login. It only adds commits: to a new branch that shares its history with ``main``, or on top of what
the branch has. It takes no branch outside :data:`AGENT_BRANCHES`, so never ``main``, and no change to a workflow.

``merge`` lands exactly the commit it was given, by the branch's merge queue or by squash. It refuses when the
head moved, a check is not green, the pull request is a draft, the change is on a red line or cannot be
classified, or the review it needs has not passed this commit. It never approves, and never asks GitHub to bypass a rule.

``review`` writes GitHub's own review of exactly that commit, so a later commit needs a new one. It refuses when the
reviewer is of the model family that wrote the change (:func:`~nousergon_lib.merge_policy.reviewers`). Give it an App of
its own, whose key no writer can reach: GitHub lets no login approve what it opened. The App needs write access to
Actions too: when the pull request's ``principles`` check doesn't show the new verdict, it is run again.

A session that has no App credentials asks the workflow, through ``gh api``, and waits for its result::

    nousergon-agent-pr request --workflow OWNER/REPO/FILE.yml open  --repo NAME --head BRANCH ...
    nousergon-agent-pr request --workflow OWNER/REPO/FILE.yml merge --repo NAME --pull N --head SHA

Each step prints one JSON line. The last one is the result: ``outcome`` is ``ok``, ``refused`` (a rule said no)
or ``failed`` (a rerun may work), with a fixed ``reason`` code. A provider's error text is never printed. Exit 0 is ``ok``.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import zipfile
from collections.abc import Iterable, Sequence
from functools import partial
from pathlib import Path
from typing import Literal, cast, get_args

from nousergon_lib.github_app import CredentialConfig, CredentialError, mode_token
from nousergon_lib.github_http import api_json
from nousergon_lib.merge_policy import Family, complexity_of, review_required, reviewed_at, reviewers
from nousergon_lib.merge_queue import active_merge_queue, required_contexts
from nousergon_lib.principles_review import git_command
from nousergon_lib.redline import classify_change, declared, lines_of, policy_at
from nousergon_lib.redline.approval import VOTES, reviews_of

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
REQUEST_WAIT_SECONDS = 900
#: Put on a pull request the merge refuses as a red line, so it shows on the operator's list of asks.
ASK_LABEL = "gate:operator"

Json = dict[str, object]


class Stopped(Exception):
    """The command ends here. ``reason`` is a fixed code, safe to log."""

    def __init__(self, outcome: Literal["refused", "failed"], reason: str, **fields: object) -> None:
        super().__init__(reason)
        self.outcome, self.reason, self.fields = outcome, reason, fields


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


def _pages(repo: Repository, path: str, field: str) -> Iterable[Json]:
    path = f"/repos/{repo.full_name}/{path}"
    while path:
        page, link = repo.call("GET", path)
        yield from _rows(_obj(page).get(field))
        path = _next(link)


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


def _may_judge(repo: Repository, login: str) -> bool:
    """Whether this person can write to the repository. A comment's ``author_association`` can't say it: GitHub
    shows a member whose membership is private as an outsider to a token that may not list members."""
    return _obj(repo.repo(f"collaborators/{login}/permission")).get("permission") in ("admin", "write")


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


def red_lines(repo: Repository, *, head: str, body: str) -> list[int]:
    """The red lines of what the merge would change on ``main``, with every one its author declared."""
    with tempfile.TemporaryDirectory() as directory:
        clone = Clone(Path(directory), repo)
        clone.git("fetch", "--quiet", "--no-tags", clone.url,
                  f"{head}:refs/heads/head", f"refs/heads/{BASE}:refs/heads/base", login=True)
        found = classify_change(clone.root, repo.name, "base", head, policy_at(clone.root, "base"),
                                tested=clone.merged("base", head))
        return sorted({*lines_of(found), *declared(body)})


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


def review_refusal(pull: Json, *, repo: Repository, head: str, reviewer: Family, writer: Family) -> str | None:
    """Why this review may not be written; ``None`` when it may."""
    if (reason := merge_refusal({**pull, "draft": False, "mergeable": None}, repo=repo, head=head)) is not None:
        return reason
    branch = str(_obj(pull.get("head")).get("ref"))
    if any(branch.startswith(prefix) and family != writer for prefix, family in AGENT_BRANCHES.items()):
        return "branch_names_another_writer"
    # With a person's login a session could have chosen another family's name; an App takes it from its caller's rights.
    if branch.startswith(tuple(AGENT_BRANCHES)) and _obj(pull.get("user")).get("type") != "Bot":
        return "agent_branch_opened_by_no_app"
    return None if reviewer in reviewers(writer) else "reviewer_is_of_the_writers_family"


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


# ── in the workflow ──────────────────────────────────────────────────────────


class Log:
    """One JSON line per step, each with the run's id and what it acts on."""

    def __init__(self, **run: object) -> None:
        self.run = {"component": COMPONENT, "run_id": os.environ.get("GITHUB_RUN_ID"),
                    "actor": os.environ.get("GITHUB_ACTOR"), **run}

    def step(self, name: str, **fields: object) -> None:
        print(json.dumps({**self.run, "step": name, "outcome": "ok", **fields}), flush=True)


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
                                reviewer=args.reviewer, writer=args.writer):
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
    complexity = complexity_of(str(row.get("name")) for row in _rows(pull.get("labels")))
    log.step("pull", complexity=complexity)
    combined = _obj(repo.repo(f"commits/{head}/status?per_page=100"))
    statuses = _rows(combined.get("statuses"))
    if combined.get("total_count") != len(statuses):
        raise Stopped("refused", "checks_unreadable")
    if waiting := not_green(_check_runs(repo, head), statuses, required_contexts(repo.full_name, api=repo.get)):
        raise Stopped("refused", "checks_not_green", checks=waiting)
    log.step("checks")
    try:
        lines = red_lines(repo, head=head, body=str(pull.get("body") or ""))
    except Exception as exc:  # noqa: BLE001 -- whatever stops the classifier, an unclassified change is held
        raise Stopped("refused", "red_line_unclassifiable", error=type(exc).__name__) from None
    if lines:
        _ask_operator(repo, args.pull, log)
        raise Stopped("refused", "red_line_needs_a_person", red_lines=lines)
    log.step("red-line")
    if review_required(complexity, red_line=False):
        apps = os.environ.get("AGENT_PR_REVIEWERS", "").split()
        if not reviewed_at(head, _verdicts(repo, args.pull, apps), lambda who: who in apps or _may_judge(repo, who)):
            raise Stopped("refused", "review_missing", complexity=complexity)
        log.step("review")
    log.step("merge", url=pull.get("html_url"), **submit_merge(repo, pull, head))


# ── from a session ───────────────────────────────────────────────────────────


def _gh(path: str, body: Json | None = None) -> bytes:
    gh = shutil.which("gh")
    if gh is None:
        raise Stopped("failed", "gh_not_installed")
    sent = [] if body is None else ["--method", "POST", "--input", "-"]
    done = subprocess.run([gh, "api", path, *sent], input=None if body is None else json.dumps(body).encode(),
                          stdout=subprocess.PIPE, check=False)  # gh's own error stays on this terminal
    if done.returncode:
        raise Stopped("failed", "gh_api_failed")
    return done.stdout


def _request(args: argparse.Namespace) -> Json:
    """Dispatch the workflow, wait for its run and return the run's last step record."""
    inputs: Json = {"action": args.action, "repo": args.repo, "head": args.head}
    if args.action == "open":
        body = Path(args.body_file).read_text(encoding="utf-8")
        if problems := open_refusal(args.head, args.title, body):
            raise Stopped("refused", "input", problems=problems)
        inputs |= {"title": args.title, "body": body, "draft": args.draft}
    else:
        inputs["pull"] = str(args.pull)
    repository, _, file = str(args.workflow).rpartition("/")
    api = f"repos/{repository}/actions"
    run = _obj(json.loads(_gh(f"{api}/workflows/{file}/dispatches",
                              {"ref": BASE, "inputs": inputs, "return_run_details": True})))
    where, deadline = {"run": run.get("html_url")}, time.monotonic() + REQUEST_WAIT_SECONDS
    state: Json = {}
    while state.get("status") != "completed":
        if time.monotonic() > deadline:
            raise Stopped("failed", "run_not_finished", **where)
        time.sleep(POLL_SECONDS)
        state = _obj(json.loads(_gh(f"{api}/runs/{run['workflow_run_id']}")))
    # The archive of all logs, not one job's text: gh 2.100 refuses to print text with color codes.
    with zipfile.ZipFile(io.BytesIO(_gh(f"{api}/runs/{run['workflow_run_id']}/logs"))) as logs:
        texts = [logs.read(name).decode(errors="replace") for name in logs.namelist() if name.endswith(".txt")]
    for line in (line for text in texts for line in reversed(text.splitlines())):
        _, brace, rest = line.partition("{")
        if brace and rest.startswith(f'"component": "{COMPONENT}"'):
            last = _obj(json.loads(brace + rest))
            if last.get("outcome") == "ok" and state.get("conclusion") != "success":
                raise Stopped("failed", "run_stopped_early", after=last.get("step"), **where)
            return {**last, **where}
    raise Stopped("failed", "run_left_no_result", **where)


# ── command line ─────────────────────────────────────────────────────────────


def review_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--pull", required=True, type=int)
    parser.add_argument("--verdict", required=True, choices=("PASS", "FAIL"))
    parser.add_argument("--reviewer", required=True, choices=get_args(Family), help="the model family that reviewed")
    parser.add_argument("--writer", required=True, choices=get_args(Family), help="the model family that wrote the change")
    parser.add_argument("--body-file", required=True, type=Path)


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="nousergon-agent-pr", description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    request = commands.add_parser("request", help="ask the operator's workflow to do it, and wait")
    request.add_argument("--workflow", default=os.environ.get("AGENT_PR_WORKFLOW"),
                         required="AGENT_PR_WORKFLOW" not in os.environ, metavar="OWNER/REPO/FILE.yml")
    asked = request.add_subparsers(dest="action", required=True)
    pushing = commands.add_parser("push", help="add an agent's commits to its branch")
    pushing.add_argument("--bundle", required=True, help="a Git bundle that holds one branch")
    pushing.add_argument("--repo", required=True, help="repository name, without its owner")
    pushing.add_argument("--head", required=True, help="the branch")
    pushing.add_argument("--config", required=True)
    reviewing = commands.add_parser("review", help="write the review of one exact commit")
    review_arguments(reviewing)
    reviewing.add_argument("--repo", required=True, help="repository name, without its owner")
    reviewing.add_argument("--head", required=True, help="the full commit SHA")
    reviewing.add_argument("--config", required=True)
    for group in (commands, asked):
        opening = group.add_parser("open", help="open a pull request from a pushed branch into main")
        opening.add_argument("--title", required=True)
        opening.add_argument("--body-file", required=True)
        opening.add_argument("--draft", action="store_true")
        merging = group.add_parser("merge", help="merge a pull request at one exact commit")
        merging.add_argument("--pull", required=True, type=int)
        for command in (opening, merging):
            command.add_argument("--repo", required=True, help="repository name, without its owner")
            command.add_argument("--head", required=True, help="open: the branch; merge: the full commit SHA")
            if group is commands:
                command.add_argument("--config", required=True)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _arguments(argv)
    log = Log(command=args.command, repo=args.repo, head=args.head, pull=getattr(args, "pull", None))
    try:
        if args.command == "request":
            result = _request(args)
            print(json.dumps(result))
            return 0 if result.get("outcome") == "ok" else 1
        {"push": _push, "open": _open, "merge": _merge, "review": _review}[args.command](args, log)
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
