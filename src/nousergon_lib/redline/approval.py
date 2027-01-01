"""Whether each pull request of a GitHub event has the review it needs and, on a red line, the owner's approval.

    python -m nousergon_lib.redline.approval --approver LOGIN [--reviewer LOGIN] [--report]

Runs in GitHub Actions on ``pull_request`` and ``merge_group``, on the commit GitHub tests, in a checkout
with full history. It needs ``GITHUB_TOKEN`` with read access to pull requests. It prints one JSON line
per pull request: its number and head, the ``result`` and the findings.

- ``ordinary``: not a red line, and either small enough to land without a review or no ``--reviewer`` was given.
- ``reviewed``: not a red line, and ``--reviewer`` approved it at this exact head.
- ``needs_review``: ``--reviewer`` hasn't. :func:`~nousergon_lib.merge_policy.review_required` says which change
  needs it; a red line does too, and the owner is asked after it.
- ``approved``: ``--approver`` approved it at this exact head, with a comment ``approve SHA``. Without a red line that
  takes the place of the review. A red line needs both, unless the approval came after the reviewer refused this same
  head: then the approver knew of the refusal and overrules it. :func:`lets_in` holds this rule, for the merge bot too.
- ``needs_approval``: a red line without that. A new commit needs a new approval.
- ``unreadable``: the event or GitHub's answer could not be read, so nobody knows whether it was approved.

A change is a red line also when its rules or its content can't be read, so the owner can still let it in, and when
the pull request's own text says so (:func:`~nousergon_lib.redline.declared`).

Exit 0 when every result is ``ordinary``, ``reviewed`` or ``approved``, else 1. ``--report`` prints the same and always
exits 0: use it to see what the check would stop.

The approval is a comment and no review, because GitHub says of a comment whether an App wrote it for the
approver, and because nobody may review a pull request that was opened with their own login. A comment that an
App wrote or that was edited is no approval: somebody else may have written its words. A program that holds the
approver's own login still looks like them. A comment starts no check: run this one again after it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Annotated, Literal, NamedTuple, cast

from pydantic import BaseModel, StringConstraints, TypeAdapter

from nousergon_lib.github_http import api_json
from nousergon_lib.merge_policy import complexity_of, review_required
from nousergon_lib.principles_review import git_command
from nousergon_lib.redline.diff import declared
from nousergon_lib.redline.git import classify_change
from nousergon_lib.redline.policy import policy_at

Sha = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
#: GitHub's answer to an API path, with its ``Link`` header.
Get = Callable[[str], tuple[object, str]]
Result = Literal["ordinary", "reviewed", "approved", "needs_review", "needs_approval", "unreadable"]


class _User(BaseModel):
    login: str


class Review(BaseModel):
    #: None: the account no longer exists.
    user: _User | None
    state: str
    commit_id: str | None
    submitted_at: str | None = None


class Comment(BaseModel):
    user: _User | None
    body: str
    created_at: str
    updated_at: str
    #: The App that wrote it with the user's login; None: the user did.
    performed_via_github_app: object | None


class _Label(BaseModel):
    name: str


class _Ref(BaseModel):
    ref: str
    sha: Sha


class Pull(BaseModel):
    number: int
    state: str
    labels: list[_Label]
    body: str | None
    base: _Ref
    head: _Ref


class _Group(BaseModel):
    head_sha: Sha
    head_ref: str
    base_sha: Sha
    base_ref: str


class _Event(BaseModel):
    pull_request: Pull | None = None
    merge_group: _Group | None = None


class Tested(NamedTuple):
    """One pull request as GitHub tests it: ``tree`` is ``head`` merged onto ``base``."""

    number: int
    base: str
    head: str
    tree: str


_REVIEWS = TypeAdapter(list[Review])
_COMMENTS = TypeAdapter(list[Comment])
_PULLS = TypeAdapter(list[Pull])
#: Votes. A comment leaves the reviewer's last vote as it was.
VOTES = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})


def said_yes(comments: Iterable[Comment], head: str, approver: str) -> bool:
    """Whether ``approver``'s login wrote ``approve`` and exactly this commit, not through an App, and unedited since."""
    return any(c.user is not None and c.user.login == approver and c.performed_via_github_app is None
               and c.created_at == c.updated_at and c.body.strip().lower() == f"approve {head}" for c in comments)


def lets_in(reviews: Iterable[Review], comments: Iterable[Comment], head: str, approver: str, reviewers: Collection[str], *,
            red_line: bool) -> bool:
    """Whether ``approver``'s yes lands a change that none of the ``reviewers`` passed. On a red line it does so only after
    a refusal of exactly this head: a yes from before it was given without knowing it, and with no review nothing was read."""
    yes = [c for c in comments if said_yes([c], head, approver)]
    if not red_line:
        return bool(yes)
    last = [r for r in reviews if r.user is not None and r.user.login in reviewers and r.state in VOTES][-1:]
    return any(r.state == "CHANGES_REQUESTED" and r.commit_id == head and r.submitted_at is not None and c.created_at > r.submitted_at
               for r in last for c in yes)


def approved(reviews: Iterable[Review], head: str, reviewer: str) -> bool:
    """Whether ``reviewer``'s last vote approves exactly ``head``. GitHub lists reviews oldest first."""
    votes = [r for r in reviews if r.user is not None and r.user.login == reviewer and r.state in VOTES]
    return bool(votes) and votes[-1].state == "APPROVED" and votes[-1].commit_id == head


def _rows(get: Get, path: str) -> Iterator[object]:
    more, page = True, 0
    while more:
        page += 1
        rows, link = get(f"{path}?per_page=100&page={page}")
        yield rows
        more = 'rel="next"' in link


def reviews_of(get: Get, repo: str, number: int) -> Iterator[Review]:
    for rows in _rows(get, f"/repos/{repo}/pulls/{number}/reviews"):
        yield from _REVIEWS.validate_python(rows)


def comments_of(get: Get, repo: str, number: int) -> Iterator[Comment]:
    for rows in _rows(get, f"/repos/{repo}/issues/{number}/comments"):
        yield from _COMMENTS.validate_python(rows)


def _parents(root: Path, commit: str) -> tuple[str, str]:
    shown = subprocess.run([*git_command(root), "show", "-s", "--format=%P", commit],
                           capture_output=True, text=True, check=True, timeout=60).stdout.split()
    if len(shown) != 2:
        raise ValueError("the tested commit is not a merge of one head onto one base")
    return shown[0], shown[1]


def pulls_of(event: _Event, get: Get, root: Path, repo: str, tested: str) -> list[Tested]:
    """Every pull request that ``tested`` would land. A merge group holds one merge commit for each, with
    the state before it as first parent and the pull request's head as second (the MERGE method)."""
    if event.merge_group is None:
        if event.pull_request is None:
            raise ValueError("the event is neither a pull request nor a merge group")
        base, head = _parents(root, tested)
        return [Tested(event.pull_request.number, base, head, tested)]
    group = event.merge_group
    branch = group.base_ref.removeprefix("refs/heads/")
    named = re.fullmatch(rf"refs/heads/gh-readonly-queue/{re.escape(branch)}/pr-([1-9][0-9]*)-[0-9a-f]{{40}}",
                         group.head_ref)
    if named is None or group.head_sha != tested:
        raise ValueError("the merge group is not the tested commit")
    out: list[Tested] = []
    tree = tested
    while tree != group.base_sha:
        base, head = _parents(root, tree)
        if tree == tested:
            number = int(named[1])
        else:
            queued = [p.number for p in _PULLS.validate_python(get(f"/repos/{repo}/commits/{head}/pulls")[0])
                      if p.state == "open" and p.head.sha == head and p.base.ref == branch]
            if len(queued) != 1:
                raise ValueError("a commit of the merge group belongs to no single open pull request")
            number = queued[0]
        out.append(Tested(number, base, head, tree))
        tree = base
    return out


def _findings(root: Path, name: str, pull: Tested) -> list[str]:
    try:
        found = classify_change(root, name, pull.base, pull.head, policy_at(root, pull.base), tested=pull.tree)
        policy_at(root, pull.tree)  # what the next change will be judged by
    except Exception as exc:  # any fault here means that nobody knows what the change does
        return [f"could not classify the change ({type(exc).__name__})"]
    return [f.text() for f in found]


def judge(pull: Tested, get: Get, root: Path, repo: str, approver: str, reviewer: str | None) -> tuple[Result, list[str]]:
    """The result for one pull request, with the text of each finding."""
    now = Pull.model_validate(get(f"/repos/{repo}/pulls/{pull.number}")[0])
    if now.head.sha != pull.head:
        raise ValueError("the pull request has moved on from the tested head")
    found = _findings(root, repo.rsplit("/", 1)[-1], pull)
    found += [f"red line {line}: the pull request's own text says so" for line in sorted(declared(now.body or ""))]
    needs = reviewer is not None and review_required(complexity_of(label.name for label in now.labels), red_line=bool(found))
    if reviewer is not None and needs and not approved(votes := list(reviews_of(get, repo, pull.number)), pull.head, reviewer):
        owner = lets_in(votes, comments_of(get, repo, pull.number), pull.head, approver, [reviewer], red_line=bool(found))
        return "approved" if owner else "needs_review", found
    if not found:
        return "reviewed" if needs else "ordinary", found
    return "approved" if said_yes(comments_of(get, repo, pull.number), pull.head, approver) else "needs_approval", found


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.redline.approval",
                                     description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--approver", required=True, help="the login whose approval a red line needs")
    parser.add_argument("--reviewer", help="the login whose review a medium or high change needs; without it none is asked for")
    parser.add_argument("--report", action="store_true", help="print the results and exit 0 whatever they are")
    args = parser.parse_args(argv)
    approver, reviewer, report = str(args.approver), cast("str | None", args.reviewer), bool(args.report)
    results: list[Result] = []

    def show(number: int | None, head: str, result: Result, findings: list[str]) -> None:
        results.append(result)
        print(json.dumps({"pull": number, "head": head, "result": result, "findings": findings}))

    # Any fault holds the change. Its type alone is shown: the message can quote the event or GitHub's answer.
    try:
        token, repo, tested = (os.environ[name] for name in ("GITHUB_TOKEN", "GITHUB_REPOSITORY", "GITHUB_SHA"))
        root = Path(os.environ["GITHUB_WORKSPACE"])
        event = _Event.model_validate_json(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))

        def get(path: str) -> tuple[object, str]:
            return api_json("GET", path, token)

        for pull in pulls_of(event, get, root, repo, tested):
            try:
                show(pull.number, pull.head, *judge(pull, get, root, repo, approver, reviewer))
            except Exception as exc:
                show(pull.number, pull.head, "unreadable", [type(exc).__name__])
    except Exception as exc:
        show(None, "", "unreadable", [type(exc).__name__])
    held = not results or not {"ordinary", "reviewed", "approved"}.issuperset(results)
    return 1 if held and not report else 0


if __name__ == "__main__":
    sys.exit(main())
