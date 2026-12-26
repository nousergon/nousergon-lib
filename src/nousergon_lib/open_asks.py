"""Close the open asks that have met their own closing condition, and list the others.

    python -m nousergon_lib.open_asks --repo OWNER/NAME [--repo OWNER/NAME] --label LABEL [--label LABEL]
        [--pulls-in OWNER] --bucket BUCKET --cadence-minutes N --grace-minutes N [--publish]

An ask is an open issue with one of the labels. With ``--pulls-in``, so is every open pull request in that owner's
repositories with one of the labels: :mod:`nousergon_lib.agent_pr` labels a pull request whose merge it refused as a
red line, so the owner's approval is what it waits for. Its row's outcome is ``APPROVAL`` and its ``reason`` is the
body's ``Merge:`` line, which names the red line; it leaves the list when it is merged or closed. Its ``Closes-when:`` line is parsed and measured by
:mod:`nousergon_lib.gates.closes_when`, and every ask gets one row in ``ops/checks/<check id>/rows.json``::

    {"generated_utc": "...", "rows": [{"repo": "acme/widgets", "number": 7, "kind": "issue", "title": "...",
     "outcome": "UNMET", "reason": "", "clauses": [...], "due": "2026-01-31"}]}

============== ==================================================================
MET            every condition holds. The run closes the ask, so it has no row; without ``--publish`` it has
UNMET          a condition was read and does not hold yet
UNMEASURABLE   a condition could not be read; its clause says why
NO_LINE        the issue has no ``Closes-when:`` line
BAD_LINE       this line or ``Due:`` can't be parsed; ``reason`` says why
APPROVAL       a pull request that waits for the owner's approval; it is never closed
============== ==================================================================

``due`` is the day of the ask's line ``Due: YYYY-MM-DD``, or null: a reader need not show the ask before it.

An ask is closed as completed, with a comment that says what was measured, by the GitHub App of
:func:`nousergon_lib.issue_expiry.app_write`. A person who reopens it changes its line, or the next run closes it again.
The rows are replaced only when every repository was read and written, so a failed run never makes an ask disappear.
:func:`nousergon_lib.run_check.run_check` publishes the verdict:
a repository is ``unknown`` when its asks can't be listed, or when no condition of any ask in it could be read.
A single ask that is NO_LINE, BAD_LINE or UNMEASURABLE is a fault of that ask: its row says so, the run does not fail.

It reads with ``GITHUB_TOKEN``. Without ``--publish`` it closes nothing, and the rows and the record are printed.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Literal, Protocol, TypedDict, cast
from urllib.parse import quote

from pydantic import BaseModel

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.gates import closes_when
from nousergon_lib.gates.clause import CLAUSE_MEMBER_RANK, ClauseMisconfiguredError, clause_member_status
from nousergon_lib.github_http import api_json
from nousergon_lib.issue_expiry import app_write
from nousergon_lib.redline import left_to_a_person
from nousergon_lib.run_check import Measurement, run_check, store_rows

#: A reading is of the run that took it.
MAX_AGE = timedelta(hours=2)
PAGE = 100
DUE = re.compile(r"^Due:[ \t]*(?P<day>[^\r\n]*)", re.MULTILINE)


class _Issue(BaseModel):
    number: int
    title: str
    body: str | None
    pull_request: object = None
    repository_url: str = ""


class _Boto3(Protocol):
    def client(self, name: str) -> object: ...


class Row(TypedDict):
    repo: str
    number: int
    kind: Literal["issue", "pull"]
    title: str
    outcome: str
    reason: str
    clauses: list[dict[str, object]]
    due: str | None


def open_asks(repo: str, labels: Sequence[str], token: str) -> list[_Issue]:
    """The open issues with any of ``labels``, by number. GitHub's own label filter asks for all of them."""
    found: dict[int, _Issue] = {}
    for label in labels:
        page, size = 1, PAGE
        while size == PAGE:
            body, _ = api_json("GET", f"/repos/{repo}/issues?state=open&labels={quote(label, safe='')}"
                                      f"&per_page={PAGE}&page={page}", token)
            if not isinstance(body, list):
                raise ValueError("GitHub did not answer with a list of issues")
            issues = [_Issue.model_validate(item) for item in cast("list[object]", body)]
            found |= {issue.number: issue for issue in issues if issue.pull_request is None}
            page, size = page + 1, len(issues)
    return [found[number] for number in sorted(found)]


def open_pulls(owner: str, labels: Sequence[str], token: str) -> list[tuple[str, _Issue]]:
    """The open pull requests in ``owner``'s repositories with any of ``labels``, by repository and number."""
    found: dict[tuple[str, int], _Issue] = {}
    for label in labels:
        query = quote(f'org:{owner} is:pr is:open label:"{label}"', safe="")
        page, size = 1, PAGE
        while size == PAGE:
            body, _ = api_json("GET", f"/search/issues?q={query}&per_page={PAGE}&page={page}", token)
            answer = cast("dict[str, object]", body) if isinstance(body, dict) else {}
            items = answer.get("items")
            if not isinstance(items, list) or answer.get("incomplete_results") is not False:
                raise ValueError("GitHub did not answer with a complete list of pull requests")
            pulls = [_Issue.model_validate(item) for item in cast("list[object]", items)]
            found |= {(pull.repository_url.rsplit("/repos/", 1)[-1], pull.number): pull for pull in pulls}
            page, size = page + 1, len(pulls)
    return [(repo, found[repo, number]) for repo, number in sorted(found)]


def pull_row(repo: str, pull: _Issue) -> Row:
    """A pull request's row: it waits for the owner's approval, for the red line its ``Merge:`` line names."""
    said = left_to_a_person(pull.body or "")
    return Row(repo=repo, number=pull.number, kind="pull", title=pull.title, outcome="APPROVAL",
               reason=said[0][:200] if said else "", clauses=[], due=None)


def grade(repo: str, issue: _Issue, token: str, aws: _Boto3, bucket: str, now: datetime) -> Row:
    """One ask's row: the worst of its conditions."""
    row = Row(repo=repo, number=issue.number, kind="issue", title=issue.title, outcome="NO_LINE", reason="",
              clauses=[], due=None)
    if line := DUE.search(issue.body or ""):
        try:
            row["due"] = date.fromisoformat(line["day"].strip()).isoformat()
        except ValueError:
            return {**row, "outcome": "BAD_LINE", "reason": "its Due: line is not a day such as 2026-01-31"}
    try:
        clauses = closes_when.parse(issue.body or "")
    except ClauseMisconfiguredError as exc:  # its text is about the line in the issue
        return {**row, "outcome": "BAD_LINE", "reason": str(exc)}
    if clauses is None:
        return row
    read = closes_when.measure(clauses, s3=aws.client("s3"), cloudwatch=aws.client("cloudwatch"),
                               sfn=aws.client("stepfunctions"), token=token, checks_bucket=bucket, now=now)
    if not read:
        raise ValueError("no condition came back for a line that has one")
    outcome = max(map(clause_member_status, read), key=CLAUSE_MEMBER_RANK.__getitem__)
    return {**row, "outcome": outcome, "clauses": [clause.to_dict() for clause in read]}


def close(row: Row, check_id: str) -> None:
    if row["kind"] != "issue":  # the same call would close an open pull request
        raise ValueError(f"only an issue is closed, not {row['repo']}#{row['number']}")
    seen = "\n".join(f"- `{clause['name']}`: {clause['detail']}" for clause in row["clauses"])
    path = f"/repos/{row['repo']}/issues/{row['number']}"
    repo = row["repo"].partition("/")[2]
    text = ("Done: the condition in the `Closes-when:` line holds.\n\n"
            f"{seen}\n\nTo keep it open, change that line and reopen it.")
    _ = app_write(repo, "POST", f"{path}/comments", {"body": text})
    _ = app_write(repo, "PATCH", path, {"state": "closed", "state_reason": "completed"})
    print(json.dumps({"component": check_id, "step": "close", "repo": row["repo"], "issue": row["number"]}), flush=True)


def measure(repos: Sequence[str], labels: Sequence[str], bucket: str, check_id: str, publish: bool,
            now: datetime, pulls_in: str | None = None) -> list[Measurement]:
    """Grade every ask and close those that are met, replace the rows if no repository failed, then state one key per
    repository. Pull requests are listed, never closed."""
    token, aws = os.environ["GITHUB_TOKEN"], cast("_Boto3", importlib.import_module("boto3"))
    rows: list[Row] = []
    measured: list[Measurement] = []
    complete = True
    for repo in repos:
        try:
            graded = [grade(repo, issue, token, aws, bucket, now) for issue in open_asks(repo, labels, token)]
            met = [row for row in graded if publish and row["outcome"] == "MET"]
            for row in met:
                close(row, check_id)
            rows += [row for row in graded if row not in met]
            counts = Counter(row["outcome"] for row in graded)
            conditions = [clause for row in graded for clause in row["clauses"]]
            state = "unknown" if conditions and all(clause["unmeasurable"] for clause in conditions) else "ok"
            detail = ", ".join(f"{count} {outcome}" for outcome, count in sorted(counts.items())) or "no open ask"
        except Exception as exc:  # noqa: BLE001 - reported as unknown, and the rows stay as they are
            complete, state, detail = False, "unknown", f"its asks could not be read: {failure_location(exc)}"
        print(json.dumps({"component": check_id, "step": "read", "repo": repo, "state": state, "detail": detail}), flush=True)
        measured.append(Measurement(key=repo, state=state, detail=detail, observed_at=now, max_age=MAX_AGE, final_at=now))
    if pulls_in is not None:
        key = f"pulls:{pulls_in}"
        try:
            pulls = [pull_row(repo, pull) for repo, pull in open_pulls(pulls_in, labels, token)]
            rows += pulls
            state, detail = "ok", f"{len(pulls)} pull request(s) wait for approval"
        except Exception as exc:  # noqa: BLE001 - reported as unknown, and the rows stay as they are
            complete, state, detail = False, "unknown", f"its pull requests could not be read: {failure_location(exc)}"
        print(json.dumps({"component": check_id, "step": "read", "repo": key, "state": state, "detail": detail}), flush=True)
        measured.append(Measurement(key=key, state=state, detail=detail, observed_at=now, max_age=MAX_AGE, final_at=now))
    if complete or not publish:
        store_rows(check_id, rows, bucket=bucket, now=now, publish=publish)
    return measured


def _repository(text: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9-]+/(?!\.{1,2}\Z)[A-Za-z0-9._-]+", text):
        raise argparse.ArgumentTypeError("not OWNER/NAME")
    return text


def _owner(text: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9-]+", text):
        raise argparse.ArgumentTypeError("not OWNER")
    return text


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.open_asks", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--repo", action="append", required=True, type=_repository, help="where asks are filed; repeat")
    _ = parser.add_argument("--label", action="append", required=True, help="a label that makes an issue an ask; repeat")
    _ = parser.add_argument("--pulls-in", type=_owner, help="also list the open pull requests with a label in this owner's repositories")
    _ = parser.add_argument("--bucket", required=True, help="S3 bucket the check and the rows are published to")
    _ = parser.add_argument("--check-id", default="open-asks", help="default %(default)s")
    _ = parser.add_argument("--cadence-minutes", type=int, required=True, help="minutes between scheduled runs")
    _ = parser.add_argument("--grace-minutes", type=int, required=True, help="minutes a run may be late")
    _ = parser.add_argument("--publish", action="store_true", help="close, store and publish; only the scheduled unit does")
    args = parser.parse_args(argv)
    repos = tuple(dict.fromkeys(cast("list[str]", args.repo)))
    bucket, check_id, publish = cast(str, args.bucket), cast(str, args.check_id), cast(bool, args.publish)
    pulls_in = cast("str | None", args.pulls_in)
    now = datetime.now(UTC)
    return run_check(
        check_id, lambda: measure(repos, cast("list[str]", args.label), bucket, check_id, publish, now, pulls_in),
        label="Open asks", expected=(*repos, *([f"pulls:{pulls_in}"] if pulls_in else [])), bucket=bucket, cadence_minutes=cast(int, args.cadence_minutes),
        grace_minutes=cast(int, args.grace_minutes), publish=publish,
    )


if __name__ == "__main__":
    raise SystemExit(main())
