r"""Ask for an agent's pull request to be opened or merged as the GitHub App, through an AWS Lambda.

:mod:`nousergon_lib.agent_pr` holds the App's key and every rule about what may be opened or merged. This module only
carries a request to it: a call takes the seconds that it works, where a workflow in a private repository is billed a
whole minute. Who may ask is the operator's AWS setup: a role that may invoke the function and nothing else.

:func:`handler` is the function. Its package holds the App file beside the code (``AGENT_PR_CONFIG``) and a ``git`` on
``PATH``. A session asks with::

    nousergon-agent-pr-call --function NAME --region REGION --role ROLE \
        open --repo NAME --head BRANCH --title TITLE --body-file FILE
    nousergon-agent-pr-call --function NAME --region REGION --role ROLE merge --repo NAME --pull N --head SHA

It prints the last step's JSON line as :mod:`~nousergon_lib.agent_pr` wrote it, and exits 0 when its ``outcome`` is ``ok``.
A refusal is an answer, not an error. A key that can't be read and a fault nobody foresaw fail the call, so that
the function's error alarm sees them.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Literal, Protocol, cast

from pydantic import BaseModel, ConfigDict, Field

from nousergon_lib import agent_pr

Json = dict[str, object]
#: Longer than the function may run, so that the caller always hears how it ended.
ANSWER_SECONDS = 330


class Open(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["open"]
    repo: str
    head: str
    title: str
    body: str
    draft: bool = False


class Merge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["merge"]
    repo: str
    head: str
    pull: int


class _Request(BaseModel):
    request: Annotated[Open | Merge, Field(discriminator="action")]


class _Context(Protocol):
    aws_request_id: str


def handler(event: Json, context: _Context) -> Json:
    """Do what the event asks and return the last step's record."""
    asked = _Request.model_validate({"request": event}).request
    os.environ["GITHUB_RUN_ID"] = context.aws_request_id  # the run that every step's log line names
    argv = [asked.action, f"--config={os.environ['AGENT_PR_CONFIG']}", f"--repo={asked.repo}", f"--head={asked.head}"]
    said = io.StringIO()
    with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(said):
        if isinstance(asked, Open):
            body = Path(folder, "body.md")
            _ = body.write_text(asked.body, encoding="utf-8")
            argv += [f"--title={asked.title}", f"--body-file={body}", *(["--draft"] if asked.draft else [])]
        else:
            argv += [f"--pull={asked.pull}"]
        _ = agent_pr.main(argv)
    print(said.getvalue(), end="", flush=True)
    last = cast(Json, json.loads(said.getvalue().splitlines()[-1]))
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
    def invoke(self, *, FunctionName: str, Payload: bytes) -> dict[str, object]: ...


def ask(function: str, region: str, role: str | None, request: Json) -> Json:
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
    answer = client.invoke(FunctionName=function, Payload=json.dumps(request).encode())
    said = cast(Json, json.loads(cast(_Body, answer["Payload"]).read()))
    if "FunctionError" in answer:
        return {"outcome": "failed", "reason": said.get("errorMessage")}
    return said


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nousergon-agent-pr-call", description=(__doc__ or "").splitlines()[0])
    _ = parser.add_argument("--function", required=True)
    _ = parser.add_argument("--region", required=True)
    _ = parser.add_argument("--role", help="the role in this account that may invoke the function; without it, the caller's own")
    actions = parser.add_subparsers(dest="action", required=True)
    opening = actions.add_parser("open", help="open a pull request from a pushed branch into main")
    _ = opening.add_argument("--title", required=True)
    _ = opening.add_argument("--body-file", required=True, type=Path)
    _ = opening.add_argument("--draft", action="store_true")
    merging = actions.add_parser("merge", help="merge a pull request at one exact commit")
    _ = merging.add_argument("--pull", required=True, type=int)
    for command in (opening, merging):
        _ = command.add_argument("--repo", required=True, help="repository name, without its owner")
        _ = command.add_argument("--head", required=True, help="open: the branch; merge: the full commit SHA")
    given = cast(Json, vars(parser.parse_args(argv)))
    function, region = (str(given.pop(name)) for name in ("function", "region"))
    role = cast("str | None", given.pop("role"))
    if file := cast("Path | None", given.pop("body_file", None)):
        given["body"] = file.read_text(encoding="utf-8")
    last = ask(function, region, role, given)
    print(json.dumps(last))
    return 0 if last.get("outcome") == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
