"""Close the open asks that have met their own closing condition, and list the others.

    python -m nousergon_lib.open_asks --repo OWNER/NAME [--repo OWNER/NAME] --label LABEL [--label LABEL]
        [--not-label LABEL]... [--no-line-label LABEL] --bucket BUCKET --cadence-minutes N --grace-minutes N [--publish]

An ask is an open issue with one of the ``--label`` labels and none of the ``--not-label`` labels.
Its ``Closes-when:`` line is parsed and measured by
:mod:`nousergon_lib.gates.closes_when`, and every ask gets one row in ``ops/checks/<check id>/rows.json``::

    {"generated_utc": "...", "rows": [{"repo": "acme/widgets", "number": 7, "title": "...",
     "outcome": "UNMET", "reason": "", "clauses": [...], "due": "2026-01-31",
     "starts": "2026-01-31T16:45:00-08:00"}]}

============== ==================================================================
MET            every condition holds. The run closes the ask, so it has no row; without ``--publish`` it has
UNMET          a condition was read and does not hold yet
UNMEASURABLE   a condition could not be read; its clause says why
NO_LINE        the issue has no ``Closes-when:`` line
BAD_LINE       this line or ``Due:`` can't be parsed; ``reason`` says why
============== ==================================================================

``due`` is the day of the ask's line ``Due: YYYY-MM-DD`` or ``Due: YYYY-MM-DD HH:MM``, and ``starts`` is its moment in
Pacific time, midnight when the line has no time. Without the line both are null. A reader need not show the ask before it.

An ask is closed as completed, with a comment that says what was measured, by the GitHub App of
:func:`nousergon_lib.issue_expiry.app_write`. A person who reopens it changes its line, or the next run closes it again.
The rows are replaced only when every repository was read and written, so a failed run never makes an ask disappear.
:func:`nousergon_lib.run_check.run_check` publishes the verdict:
a repository is ``unknown`` when its asks can't be listed, or when no condition of any ask in it could be read.
An ask that is NO_LINE or BAD_LINE makes its repository's measurement ``attention`` and is named in its detail; an
ask with a ``--no-line-label`` label may stand without a line: it keeps its row and is no finding. ``unknown`` wins
over ``attention``, and a single ask that is UNMEASURABLE is a fault of its row, not of the run.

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
from typing import Protocol, TypedDict, cast
from urllib.parse import quote
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.gates import closes_when
from nousergon_lib.gates.clause import CLAUSE_MEMBER_RANK, ClauseMisconfiguredError, clause_member_status
from nousergon_lib.github_http import api_json
from nousergon_lib.issue_expiry import app_write
from nousergon_lib.run_check import Measurement, run_check, store_rows

#: A reading is of the run that took it.
MAX_AGE = timedelta(hours=2)
PAGE = 100
#: The zone of a ``Due:`` line.
PACIFIC = ZoneInfo("America/Los_Angeles")
DUE = re.compile(r"^Due:[ \t]*(?P<day>[^\r\n]*)", re.MULTILINE)


class _Label(BaseModel):
    name: str


class _Issue(BaseModel):
    number: int
    title: str
    body: str | None
    pull_request: object = None
    repository_url: str = ""
    labels: list[_Label | str] = []


class _Boto3(Protocol):
    def client(self, name: str) -> object: ...


class Row(TypedDict):
    repo: str
    number: int
    title: str
    outcome: str
    reason: str
    clauses: list[dict[str, object]]
    due: str | None
    starts: str | None


def open_asks(repo: str, labels: Sequence[str], token: str, not_labels: Sequence[str] = ()) -> list[_Issue]:
    """Open issues with any of ``labels`` and none of ``not_labels``. GitHub's own label filter asks for all of them."""
    found: dict[int, _Issue] = {}
    for label in labels:
        page, size = 1, PAGE
        while size == PAGE:
            body, _ = api_json("GET", f"/repos/{repo}/issues?state=open&labels={quote(label, safe='')}"
                                      f"&per_page={PAGE}&page={page}", token)
            if not isinstance(body, list):
                raise ValueError("GitHub did not answer with a list of issues")
            issues = [_Issue.model_validate(item) for item in cast("list[object]", body)]
            for issue in issues:
                if issue.pull_request is not None:
                    continue
                if not_labels:
                    if not issue.labels:
                        raise ValueError("GitHub did not return issue labels")
                    if not _labels(issue).isdisjoint(not_labels):
                        continue
                found[issue.number] = issue
            page, size = page + 1, len(issues)
    return [found[number] for number in sorted(found)]


def _starts(text: str) -> datetime:
    """The moment that the text of a ``Due:`` line names."""
    day, *clock = text.split(maxsplit=1)
    at = clock[0].strip() if clock else "00:00"
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", at):  # strptime also takes 4:45, which may mean the afternoon
        raise ValueError("not a time")
    return datetime.combine(date.fromisoformat(day), datetime.strptime(at, "%H:%M").time(), PACIFIC)


def grade(repo: str, issue: _Issue, token: str, aws: _Boto3, bucket: str, now: datetime) -> Row:
    """One ask's row: the worst of its conditions."""
    row = Row(repo=repo, number=issue.number, title=issue.title, outcome="NO_LINE", reason="",
              clauses=[], due=None, starts=None)
    if line := DUE.search(issue.body or ""):
        try:
            starts = _starts(line["day"])
            row["due"], row["starts"] = starts.date().isoformat(), starts.isoformat()
        except ValueError:
            return {**row, "outcome": "BAD_LINE", "reason": "its Due: line is not a day such as 2026-01-31 or a time such as 2026-01-31 16:45"}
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
    seen = "\n".join(f"- `{clause['name']}`: {clause['detail']}" for clause in row["clauses"])
    path = f"/repos/{row['repo']}/issues/{row['number']}"
    repo = row["repo"].partition("/")[2]
    text = ("Done: the condition in the `Closes-when:` line holds.\n\n"
            f"{seen}\n\nTo keep it open, change that line and reopen it.")
    _ = app_write(repo, "POST", f"{path}/comments", {"body": text})
    _ = app_write(repo, "PATCH", path, {"state": "closed", "state_reason": "completed"})
    print(json.dumps({"component": check_id, "step": "close", "repo": row["repo"], "issue": row["number"]}), flush=True)


def _labels(issue: _Issue) -> set[str]:
    return {label if isinstance(label, str) else label.name for label in issue.labels}


def measure(repos: Sequence[str], labels: Sequence[str], bucket: str, check_id: str, publish: bool,
            now: datetime, no_line_labels: Sequence[str] = (), not_labels: Sequence[str] = ()) -> list[Measurement]:
    """Grade every ask and close those that are met, replace the rows if no repository failed, then state one key per
    repository."""
    token, aws = os.environ["GITHUB_TOKEN"], cast("_Boto3", importlib.import_module("boto3"))
    rows: list[Row] = []
    measured: list[Measurement] = []
    complete = True
    exempt = frozenset(no_line_labels)
    for repo in repos:
        try:
            issues = open_asks(repo, labels, token, not_labels)
            graded = [grade(repo, issue, token, aws, bucket, now) for issue in issues]
            met = [row for row in graded if publish and row["outcome"] == "MET"]
            for row in met:
                close(row, check_id)
            rows += [row for row in graded if row not in met]
            counts = Counter(row["outcome"] for row in graded)
            conditions = [clause for row in graded for clause in row["clauses"]]
            unnamed = [row for issue, row in zip(issues, graded)
                       if row["outcome"] in ("NO_LINE", "BAD_LINE")
                       and not (row["outcome"] == "NO_LINE" and _labels(issue) & exempt)]
            if conditions and all(clause["unmeasurable"] for clause in conditions):
                state = "unknown"
            elif unnamed:
                state = "attention"
            else:
                state = "ok"
            detail = ", ".join(f"{count} {outcome}" for outcome, count in sorted(counts.items())) or "no open ask"
            if unnamed:
                detail += ": " + "; ".join(f"#{row['number']} {row['outcome']} {row['title']}" for row in unnamed)
        except Exception as exc:  # noqa: BLE001 - reported as unknown, and the rows stay as they are
            complete, state, detail = False, "unknown", f"its asks could not be read: {failure_location(exc)}"
        print(json.dumps({"component": check_id, "step": "read", "repo": repo, "state": state, "detail": detail}), flush=True)
        measured.append(Measurement(key=repo, state=state, detail=detail, observed_at=now, max_age=MAX_AGE, final_at=now))
    if complete or not publish:
        store_rows(check_id, rows, bucket=bucket, now=now, publish=publish)
    return measured


def _repository(text: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9-]+/(?!\.{1,2}\Z)[A-Za-z0-9._-]+", text):
        raise argparse.ArgumentTypeError("not OWNER/NAME")
    return text


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.open_asks", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--repo", action="append", required=True, type=_repository, help="where asks are filed; repeat")
    _ = parser.add_argument("--label", action="append", required=True, help="a label that makes an issue an ask; repeat")
    _ = parser.add_argument("--not-label", action="append", default=[], help="a label that excludes an issue; repeat")
    _ = parser.add_argument("--no-line-label", action="append", default=[],
                            help="a label whose issues may stand without a Closes-when: line; repeat")
    _ = parser.add_argument("--bucket", required=True, help="S3 bucket the check and the rows are published to")
    _ = parser.add_argument("--check-id", default="open-asks", help="default %(default)s")
    _ = parser.add_argument("--cadence-minutes", type=int, required=True, help="minutes between scheduled runs")
    _ = parser.add_argument("--grace-minutes", type=int, required=True, help="minutes a run may be late")
    _ = parser.add_argument("--publish", action="store_true", help="close, store and publish; only the scheduled unit does")
    args = parser.parse_args(argv)
    repos = tuple(dict.fromkeys(cast("list[str]", args.repo)))
    bucket, check_id, publish = cast(str, args.bucket), cast(str, args.check_id), cast(bool, args.publish)
    no_line_labels = cast("list[str]", args.no_line_label)
    not_labels = cast("list[str]", args.not_label)
    now = datetime.now(UTC)
    return run_check(
        check_id, lambda: measure(repos, cast("list[str]", args.label), bucket, check_id, publish, now,
                                  no_line_labels, not_labels),
        label="Open asks", expected=repos, bucket=bucket, cadence_minutes=cast(int, args.cadence_minutes),
        grace_minutes=cast(int, args.grace_minutes), publish=publish,
    )


if __name__ == "__main__":
    raise SystemExit(main())
