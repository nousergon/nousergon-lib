"""Let the owner's approval count when they pressed GitHub's Approve button themselves.

GitHub shows a review that a program sent with the owner's login like one of the owner. Its audit log tells them apart:
what is done outside GitHub's site names the kind of key it was done with. So a function that holds the reviewer's own
App looks up each new review of the owner there, and says on the pull request whether it counts
(:func:`~nousergon_lib.redline.approval.counts`). The check and the merge believe that App alone.

:func:`confirm` is one pass, run on a schedule by :mod:`nousergon_lib.agent_pr_lambda`. For each approval of the last
:data:`WINDOW` on the present commit of an open pull request it

1. writes once whether the approval counts. It counts only when the log names no key and a browser sent it. GitHub's
   phone app signs in with a key like the command line, so it doesn't count;
2. runs the ``principles`` check again if that has started before, and
3. asks the function that merges to merge exactly this commit, unless the owner asked for changes since. That one applies every rule of its own, so it may refuse
   until the checks are green, and is asked again at the next pass.

It takes nothing from who calls it, so a caller can't make an approval count. A program that works in the owner's own
signed-in browser still looks like them.

Settings: ``AGENT_PR_CONFIG`` (the App, with its ``review`` mode), ``AGENT_PR_APPROVER``, ``AGENT_PR_BOT`` (the App's own
login) and ``AGENT_PR_MERGER`` (the function that merges). The App needs the organization permission Administration
(read) for the log, which only GitHub Enterprise Cloud has.

A pass that couldn't do all of this fails the call, with fixed reason codes, and the next one tries again. So let the
error alarm wait for several failures in a row: one is a hiccup of GitHub's.
"""

from __future__ import annotations

import base64
import json
import os
import urllib.parse
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Protocol, cast

from pydantic import BaseModel, TypeAdapter, ValidationError

from nousergon_lib.agent_pr import Json, Log, Repository, next_page, run_check_again
from nousergon_lib.github_app import CredentialConfig, CredentialError, mode_token, organization_token
from nousergon_lib.issue_rules import Stopped
from nousergon_lib.redline.approval import Pull, Review, comments_of, counts, owner_approved, said_by

#: How long a pass looks back: a function that stood still this long has raised its alarm.
WINDOW = timedelta(hours=2)
SUBMIT = "pull_request_review.submit"


class Entry(BaseModel):
    """A review in the audit log."""

    action: str
    actor: str
    created_at: int  # milliseconds
    repo: str
    review_id: int
    pull_request_url: str
    user_agent: str | None = None
    programmatic_access_type: str | None = None
    hashed_token: str | None = None

    def by_hand(self) -> bool:
        return not self.programmatic_access_type and not self.hashed_token and (self.user_agent or "").startswith("Mozilla/")


_ENTRIES = TypeAdapter(list[Entry])


def entries(org: Repository, approver: str, since: datetime) -> Iterator[Entry]:
    """The approver's reviews since then, newest first as GitHub lists them."""
    phrase = urllib.parse.quote(f"action:{SUBMIT} actor:{approver} created:>={since:%Y-%m-%d}")
    path = f"/orgs/{org.owner}/audit-log?include=web&order=desc&per_page=100&phrase={phrase}"
    while path:
        rows, link = org.call("GET", path)
        for entry in _ENTRIES.validate_python(rows):
            if entry.created_at < since.timestamp() * 1000:
                return
            if entry.action == SUBMIT and entry.actor == approver:
                yield entry
        path = next_page(link)


class _Lambda(Protocol):
    def invoke(self, *, FunctionName: str, InvocationType: str, Payload: bytes, ClientContext: str) -> object: ...


def ask_to_merge(function: str, request: Json) -> None:
    """Without waiting for the answer, which is in that function's log."""
    import boto3  # pyright: ignore[reportMissingTypeStubs]
    from botocore.exceptions import BotoCoreError, ClientError  # pyright: ignore[reportMissingTypeStubs]

    said_by_whom = base64.b64encode(json.dumps({"custom": {"asked_by": "owner-approval"}}).encode()).decode()
    try:
        client = cast(_Lambda, boto3.client("lambda"))  # pyright: ignore[reportUnknownMemberType]
        client.invoke(FunctionName=function, InvocationType="Event", Payload=json.dumps(request).encode(), ClientContext=said_by_whom)
    except (BotoCoreError, ClientError) as exc:
        raise Stopped("failed", f"merger_{type(exc).__name__}") from None


def _one(entry: Entry, config: CredentialConfig, approver: str, app: str, merger: str, log: Log) -> None:
    owner, _, name = entry.repo.partition("/")
    if owner.lower() != config.owner.lower():
        raise Stopped("refused", "other_owner")
    number = int(entry.pull_request_url.rsplit("/", 1)[1])
    repo = Repository(config.owner, name, mode_token(config, "review", name))
    pull = Pull.model_validate(repo.repo(f"pulls/{number}"))
    review = Review.model_validate(repo.repo(f"pulls/{number}/reviews/{entry.review_id}"))
    head = pull.head.sha
    if (pull.state != "open" or review.state != "APPROVED" or review.commit_id != head
            or review.user is None or review.user.login != approver):
        return
    path = f"/repos/{repo.full_name}/issues/{number}/comments"
    line, why = (counts(review.id, head), "It was given in a browser, without a key.") if entry.by_hand() else (
        f"Approval {review.id} doesn't count.",
        "GitHub's log says that it was sent with a key: by a program, by the command line or by GitHub's phone app. "
        "To approve, open this page in a browser.")
    get = partial(repo.call, "GET")
    when = said_by(comments_of(get, repo.full_name, number), app).get(line)
    if when is None:
        said = cast(Json, repo.call("POST", path, {"body": f"{line}\n\n{why}"})[0])
        when = str(said.get("created_at"))
        log.step("say", repo=name, pull=number, head=head, review=review.id, counts=entry.by_hand(),
                 key=entry.programmatic_access_type)
    if not entry.by_hand() or not owner_approved(get, repo.full_name, number, head, approver, [app]):
        return
    if (again := run_check_again(repo, head, passed=True, since=when, wait=0)) == "started":
        log.step("check", repo=name, pull=number, head=head, run=again)
    else:
        ask_to_merge(merger, {"action": "merge", "repo": name, "pull": number, "head": head})


def confirm(now: datetime | None = None) -> Json:
    """One pass. Returns its last log line; raises when it couldn't do all of its work."""
    config = CredentialConfig.load(os.environ["AGENT_PR_CONFIG"])
    approver, app, merger = (os.environ[name] for name in ("AGENT_PR_APPROVER", "AGENT_PR_BOT", "AGENT_PR_MERGER"))
    log = Log(command="approvals")
    faults: set[str] = set()
    seen = 0

    def stopped(outcome: str, reason: str, **where: object) -> None:
        log.step("stopped", outcome=outcome, reason=reason, **where)
        if outcome != "refused" and reason != "check_still_running":  # that one is asked again at the next pass
            faults.add(reason)

    try:
        token = organization_token(config, "organization_administration")
        for entry in entries(Repository(config.owner, "", token), approver, (now or datetime.now(timezone.utc)) - WINDOW):
            seen += 1
            where = {"repo": entry.repo, "review": entry.review_id}
            try:
                _one(entry, config, approver, app, merger, log)
            except (CredentialError, Stopped) as exc:  # refused: for one, a repository that the App doesn't review
                stopped(exc.outcome, exc.reason, **where)
            except ValidationError:
                stopped("failed", "github_answer_malformed", **where)
    except (CredentialError, Stopped) as exc:
        stopped(exc.outcome, exc.reason)
    except ValidationError:  # its text would quote the answer
        stopped("failed", "github_answer_malformed")
    if faults:
        raise RuntimeError(", ".join(sorted(faults)))
    last: Json = {**log.run, "step": "approvals", "outcome": "ok", "seen": seen}
    print(json.dumps(last), flush=True)
    return last
