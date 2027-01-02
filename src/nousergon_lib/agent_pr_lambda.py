r"""Ask for an agent's branch to be pushed, or its pull request opened, reviewed or merged, as a GitHub App, through an AWS Lambda.

:mod:`nousergon_lib.agent_pr` holds the App's key and every rule about what may be pushed, opened, reviewed or merged. This module only
carries a request to it: a call takes the seconds that it works, where a workflow in a private repository is billed a
whole minute. Who may ask is the operator's AWS setup: a role that may invoke the function and nothing else.

:func:`handler` is the function. Its package holds the App file beside the code (``AGENT_PR_CONFIG``) and a ``git`` on
``PATH``. A session asks with::

    nousergon-agent-pr-call --function NAME --region REGION --role ROLE push --repo NAME --head BRANCH --bundle FILE
    nousergon-agent-pr-call --function NAME --region REGION --role ROLE \
        open --repo NAME --head BRANCH --title TITLE --body-file FILE [--label NAME]
    nousergon-agent-pr-call --function NAME --region REGION --role ROLE merge --repo NAME --pull N --head SHA

``review`` belongs in a second function with an App, a key and a role of its own: the modes in its App file say what
each function may do, so the one that writes reviews can't merge and the one that merges can't review.

``AGENT_PR_ALIASES`` limits callers: a JSON object that gives each alias of the function the commands it answers and how
the branches it may push or open begin, for example ``{"leads": {"commands": ["push", "open"], "branches":
["codex/lead-"]}}``. AWS decides who may call which alias, so a caller that may invoke only ``NAME:leads`` can't merge
or write another agent's branch. Callers of one alias share its branches: whoever starts several agents behind it gives
each its own. An alias that it doesn't name answers nothing. The function's own name answers push, open, merge and review,
or what the entry ``$LATEST`` says: so everybody else can be kept off the branch names of an agent that has its alias.

Issue commands always need an explicit entry, even for ``$LATEST``. For example::

    nousergon-agent-pr-call --function NAME:ALIAS --region REGION issue-create --repo NAME --title TITLE --body-file FILE --label bug
    nousergon-agent-pr-call --function NAME:ALIAS --region REGION issue-edit --repo NAME --number N --label-add bug --label-remove task
    nousergon-agent-pr-call --function NAME:ALIAS --region REGION issue-comment --repo NAME --number N --body-file FILE
    nousergon-agent-pr-call --function NAME:ALIAS --region REGION issue-blocked-by --repo NAME --number N --by M

It prints the last step's JSON line as :mod:`~nousergon_lib.agent_pr` wrote it, and exits 0 when its ``outcome`` is ``ok``.
The call names the session that asks (``--asked-by``), and every step's log line repeats it as ``actor``: what the caller
says of itself, for tracing, never a permission. A refusal is an answer, not an error. A key that can't be read and a fault nobody foresaw fail the call, so that
the function's error alarm sees them.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import io
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Literal, Protocol, cast

from pydantic import Base64Bytes, BaseModel, ConfigDict, Field, TypeAdapter

from nousergon_lib import agent_pr
from nousergon_lib.merge_policy import Family

Json = dict[str, object]
#: Longer than the function may run, so that the caller always hears how it ended.
ANSWER_SECONDS = 330
#: The variables that name the caller: its own choice, then what a Claude Code session or a GitHub workflow is given.
ASKERS = ("AGENT_PR_ASKED_BY", "CLAUDE_CODE_REMOTE_SESSION_ID", "GITHUB_WORKFLOW")


class Push(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["push"]
    repo: str
    head: str
    bundle: Base64Bytes


class Open(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["open"]
    repo: str
    head: str
    title: str
    body: str
    draft: bool = False
    labels: list[str] = Field(default_factory=list)


class Merge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["merge"]
    repo: str
    head: str
    pull: int


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["review"]
    repo: str
    head: str
    pull: int
    verdict: Literal["PASS", "FAIL"]
    reviewer: Family
    writer: Family | Annotated[list[Family], Field(min_length=1)]
    body: str


class _IssueFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str
    milestone: str | None = None
    parent: str | None = None


class IssueCreate(_IssueFields):
    action: Literal["issue-create"]
    title: str
    body: str
    labels: list[str] = Field(default_factory=list)


class IssueEdit(_IssueFields):
    action: Literal["issue-edit"]
    number: int
    body: str | None = None
    labels_add: list[str] = Field(default_factory=list)
    labels_remove: list[str] = Field(default_factory=list)
    state: str | None = None
    reason: str | None = None


class IssueComment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["issue-comment"]
    repo: str
    number: int
    body: str


class IssueBlockedBy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["issue-blocked-by"]
    repo: str
    number: int
    by: int
    by_repo: str | None = None


Issue = IssueCreate | IssueEdit | IssueComment | IssueBlockedBy
Command = Push | Open | Merge | Review | Issue


class _Request(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    request: Annotated[Command, Field(discriminator="action")]


class _ClientContext(Protocol):
    custom: dict[str, str] | None


class _Context(Protocol):
    aws_request_id: str
    client_context: _ClientContext | None
    invoked_function_arn: str


class _Limit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    commands: list[str]
    branches: list[str] = Field(default_factory=list)


def _answers(function_arn: str, asked: Command) -> bool:
    alias = (function_arn.split(":")[7:] or ["$LATEST"])[0]
    limits = TypeAdapter(dict[str, _Limit]).validate_json(os.environ.get("AGENT_PR_ALIASES", "{}"))
    if alias == "$LATEST" and alias not in limits:
        return not isinstance(asked, Issue)
    limit = limits.get(alias)
    return limit is not None and asked.action in limit.commands and (
        not isinstance(asked, Push | Open) or asked.head.startswith(tuple(limit.branches)))


def handler(event: Json, context: _Context) -> Json:
    """Do what the event asks and return the last step's record."""
    asked = _Request.model_validate({"request": event}).request
    said = context.client_context.custom if context.client_context else None
    actor = (said or {}).get("asked_by", "unnamed")
    if not _answers(context.invoked_function_arn, asked):
        target = {"number": getattr(asked, "number", None)} if isinstance(asked, Issue) else {"head": asked.head}
        last: Json = {"component": agent_pr.COMPONENT, "run_id": context.aws_request_id, "actor": actor, "step": "stopped",
                      "command": asked.action, "repo": asked.repo, **target, "outcome": "refused", "reason": "not_for_this_caller"}
        print(json.dumps(last), flush=True)
        return last
    # The run and the asker that every step's log line names.
    os.environ["GITHUB_RUN_ID"] = context.aws_request_id
    os.environ["GITHUB_ACTOR"] = actor
    argv = [asked.action, f"--config={os.environ['AGENT_PR_CONFIG']}", f"--repo={asked.repo}"]
    if not isinstance(asked, Issue):
        argv += [f"--head={asked.head}"]
    out = io.StringIO()
    with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(out):
        if isinstance(asked, Open | Review | IssueCreate | IssueEdit | IssueComment) and asked.body is not None:
            body = Path(folder, "body.md")
            _ = body.write_text(asked.body, encoding="utf-8")
            argv += [f"--body-file={body}"]
        if isinstance(asked, Issue):
            if not isinstance(asked, IssueCreate):
                argv += [f"--number={asked.number}"]
            if isinstance(asked, IssueCreate | IssueEdit):
                if asked.milestone is not None:
                    argv += [f"--milestone={asked.milestone}"]
                if asked.parent is not None:
                    argv += [f"--parent={asked.parent}"]
            if isinstance(asked, IssueCreate):
                argv += [f"--title={asked.title}", *(f"--label={label}" for label in asked.labels)]
            elif isinstance(asked, IssueEdit):
                argv.extend(f"--label-add={label}" for label in asked.labels_add)
                argv.extend(f"--label-remove={label}" for label in asked.labels_remove)
                if asked.state is not None:
                    argv += [f"--state={asked.state}"]
                if asked.reason is not None:
                    argv += [f"--reason={asked.reason}"]
            elif isinstance(asked, IssueBlockedBy):
                argv += [f"--by={asked.by}"]
                if asked.by_repo is not None:
                    argv += [f"--by-repo={asked.by_repo}"]
        elif isinstance(asked, Push):
            bundle = Path(folder, "commits.bundle")
            _ = bundle.write_bytes(asked.bundle)
            argv += [f"--bundle={bundle}"]
        elif isinstance(asked, Open | Review):
            argv += ([f"--title={asked.title}", *(["--draft"] if asked.draft else []),
                      *(f"--label={label}" for label in asked.labels)] if isinstance(asked, Open) else
                     [f"--pull={asked.pull}", f"--verdict={asked.verdict}", f"--reviewer={asked.reviewer}",
                      *(f"--writer={family}" for family in ([asked.writer] if isinstance(asked.writer, str) else asked.writer))])
        else:
            argv += [f"--pull={asked.pull}"]
        _ = agent_pr.main(argv)
    print(out.getvalue(), end="", flush=True)
    last = cast(Json, json.loads(out.getvalue().splitlines()[-1]))
    reason = str(last.get("reason"))
    if last["outcome"] == "failed" and ("status" in last or reason.startswith("unexpected_")):
        raise RuntimeError(reason)
    return last


class _Body(Protocol):
    def read(self) -> bytes: ...


class _Sts(Protocol):
    def get_caller_identity(self) -> dict[str, str]: ...

    def assume_role(self, *, RoleArn: str, RoleSessionName: str) -> dict[str, dict[str, str]]: ...


class _Lambda(Protocol):
    def invoke(self, *, FunctionName: str, Payload: bytes, ClientContext: str) -> dict[str, object]: ...


def ask(function: str, region: str, role: str | None, asked_by: str, request: Json) -> Json:
    """Call the function once and return its answer: as ``role`` of the caller's own account, or without one as the
    caller. A lost answer is never asked for again by itself."""
    import boto3  # pyright: ignore[reportMissingTypeStubs]
    from botocore.config import Config  # pyright: ignore[reportMissingTypeStubs]

    lent: dict[str, str] = {}
    if role is not None:
        sts = cast(_Sts, boto3.client("sts", region_name=region))  # pyright: ignore[reportUnknownMemberType]
        arn = f"arn:aws:iam::{sts.get_caller_identity()['Account']}:role/{role}"
        lent = sts.assume_role(RoleArn=arn, RoleSessionName="agent-pr")["Credentials"]
    client = cast(_Lambda, boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "lambda", region_name=region, config=Config(read_timeout=ANSWER_SECONDS, retries={"total_max_attempts": 1}),
        aws_access_key_id=lent.get("AccessKeyId"), aws_secret_access_key=lent.get("SecretAccessKey"),
        aws_session_token=lent.get("SessionToken")))
    said_by = base64.b64encode(json.dumps({"custom": {"asked_by": asked_by}}).encode()).decode()
    answer = client.invoke(FunctionName=function, Payload=json.dumps(request).encode(), ClientContext=said_by)
    said = cast(Json, json.loads(cast(_Body, answer["Payload"]).read()))
    if "FunctionError" in answer:
        return {"outcome": "failed", "reason": said.get("errorMessage")}
    return said


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nousergon-agent-pr-call", description=(__doc__ or "").splitlines()[0])
    _ = parser.add_argument("--function", required=True)
    _ = parser.add_argument("--region", required=True)
    _ = parser.add_argument("--role", help="the role in this account that may invoke the function; without it, the caller's own")
    _ = parser.add_argument("--asked-by", default=next(filter(None, map(os.environ.get, ASKERS)), "unnamed"),
                            help=f"who asks, for the function's log (default: the first set of {', '.join(ASKERS)})")
    actions = parser.add_subparsers(dest="action", required=True)
    pushing = actions.add_parser("push", help="add commits to an agent's branch")
    _ = pushing.add_argument("--bundle", required=True, type=Path,
                             help="`git bundle create FILE origin/main..BRANCH`; AWS takes a request of 6 MB, about 4 MB of bundle")
    opening = actions.add_parser("open", help="open a pull request from a pushed branch into main")
    _ = opening.add_argument("--title", required=True)
    _ = opening.add_argument("--body-file", required=True, type=Path)
    _ = opening.add_argument("--draft", action="store_true")
    _ = opening.add_argument("--label", dest="labels", action="append", default=[])
    merging = actions.add_parser("merge", help="merge a pull request at one exact commit")
    _ = merging.add_argument("--pull", required=True, type=int)
    reviewing = actions.add_parser("review", help="write the review of one exact commit")
    agent_pr.review_arguments(reviewing)
    pulls = (pushing, opening, merging, reviewing)
    for command in (*pulls, *agent_pr.issue_arguments(actions)):
        _ = command.add_argument("--repo", required=True, help="repository name, without its owner")
    for command in pulls:
        _ = command.add_argument("--head", required=True, help="push, open: the branch; merge, review: the full commit SHA")
    given = cast(Json, vars(parser.parse_args(argv)))
    function, region, asked_by = (str(given.pop(name)) for name in ("function", "region", "asked_by"))
    role = cast("str | None", given.pop("role"))
    if file := cast("Path | None", given.pop("body_file", None)):
        given["body"] = file.read_text(encoding="utf-8")
    if bundle := cast("Path | None", given.get("bundle")):
        given["bundle"] = base64.b64encode(bundle.read_bytes()).decode()
    # A function of an earlier release knows one family, as text.
    if len(families := cast("list[Family]", given.get("writer", []))) == 1:
        given["writer"] = families[0]
    if given["action"] == "open" and not given["labels"]:
        del given["labels"]  # A function of an earlier release doesn't know it.
    last = ask(function, region, role, asked_by, given)
    print(json.dumps(last))
    return 0 if last.get("outcome") == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
