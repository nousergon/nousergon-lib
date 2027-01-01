"""List ready pull requests with merge commands and use --with-asks to include the owner's issues due by today.

Read GitHub with GITHUB_TOKEN. Without --publish print the rows and the record.
The command in a row is for the owner to run. This check never writes to GitHub.

Each row has the owner's own text, from lines that somebody wrote for him::

    Your step: A wrong price stops the order.
    Your command: bash ~/Downloads/keys.sh
    Your link: https://example.com/keys.sh
    Holds up: Every order waits for it.

A pull request has the first line in its own body or in an issue that it closes. An ask may have the command and the link too.
``holds`` says what stands still until he did the step, so that he can be called for it. Null means that it can wait. ``say``
and ``holds`` are the sentences as they were written: whoever shows them makes them safe for the place. Without the line ``say`` is null, the record
names the item, and the check asks for attention once one has waited for ``UNSAID_HOURS``.

With ``--with-later-and-done`` every row also has ``starts`` and ``done``, null where they don't apply. The asks of
``--with-asks`` for a later day get rows too, and ``starts`` is the moment of an ask that is still to come. The newest
``DONE_ROWS`` pull requests merged and issues closed as completed in the last ``DONE_HOURS`` hours get a row with
``done``, the moment of that. They need the ``--label`` label and a sentence. Their ``holds`` is null, and so is the
``command`` of a merged one.
"""

from __future__ import annotations

import argparse
import importlib
import os
import re
import time
import urllib.error
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from typing import Literal, Protocol, cast
from urllib.parse import quote

from krepis.rehearsal import namespaced_key, rehearsal_token
from krepis.strict_config import json_document
from pydantic import AwareDatetime, BaseModel, Field, StrictBool, StrictInt

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.github_http import GITHUB_API, GitHubApiFault, api_json
from nousergon_lib.issue_ledger import closed_by
from nousergon_lib.open_asks import PACIFIC
from nousergon_lib.redline.approval import approved, reviews_of
from nousergon_lib.review_request import Get, Name, Sha, pages
from nousergon_lib.run_check import (
    DEFAULT_ROWS_NAME,
    Measurement,
    add_arguments,
    rows_key,
    run_check,
    store_rows,
)

MAX_AGE = timedelta(hours=2)
PAGE = 100
#: So long may an item stay without the owner's sentence before somebody has to look.
UNSAID_HOURS = 6
DONE_HOURS = 24
DONE_ROWS = 5
STEP = re.compile(r"^Your step:[ \t]*(\S.{0,299})$", re.MULTILINE)
HOLDS = re.compile(r"^Holds up:[ \t]*(\S.{0,299})$", re.MULTILINE)
COMMAND = re.compile(r"^Your command:[ \t]*`?([^\s`][^`\n]*?)`?[ \t]*$", re.MULTILINE)
LINK = re.compile(r"^Your link:[ \t]*(https://\S+)[ \t]*$", re.MULTILINE)
REPOSITORY = re.compile(r"^[A-Za-z0-9-]+/(?!\.{1,2}\Z)[A-Za-z0-9._-]+\Z")


class _Body(Protocol):
    def read(self) -> bytes: ...
    def close(self) -> None: ...


class _S3(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> dict[str, _Body]: ...  # noqa: N803 - boto3's names


class _Ask(BaseModel):
    repo: str = Field(pattern=REPOSITORY)
    number: StrictInt = Field(gt=0)
    title: Name
    outcome: Literal["MET", "UNMET", "UNMEASURABLE", "NO_LINE", "BAD_LINE"]
    due: str | None
    #: Absent in a file of a release before this key.
    starts: str | None = None


class _Asks(BaseModel):
    generated_utc: AwareDatetime
    rows: list[_Ask]


class _Account(BaseModel):
    type: Literal["Organization", "User"]


class _Search(BaseModel):
    total_count: StrictInt
    incomplete_results: StrictBool
    items: list[dict[str, object]]


class _Hit(BaseModel):
    repository_url: str
    number: StrictInt


class _Label(BaseModel):
    name: Name


class _Head(BaseModel):
    sha: Sha


class _Pull(BaseModel):
    state: Literal["open", "closed"]
    draft: StrictBool
    mergeable: StrictBool | None
    mergeable_state: Name
    labels: list[_Label]
    head: _Head
    html_url: Name
    title: Name
    body: str | None


class _Issue(BaseModel):
    body: str | None
    created_at: AwareDatetime


class _Merge(BaseModel):
    merged_at: AwareDatetime | None


class _Closed(_Issue):
    """An issue or a pull request, as GitHub's issues API gives both."""

    state: Literal["open", "closed"]
    state_reason: str | None
    closed_at: AwareDatetime | None
    html_url: Name
    title: Name
    labels: list[_Label]
    pull_request: _Merge | None = None


class _Run(BaseModel):
    id: StrictInt = Field(gt=0)
    workflow_id: StrictInt
    name: Name
    status: Name
    conclusion: str | None


class _Runs(BaseModel):
    total_count: StrictInt
    workflow_runs: list[_Run]


class _Event(BaseModel):
    event: Name
    created_at: AwareDatetime
    label: _Label | None = None


def _found(get: Get, query: str) -> Iterator[dict[str, object]]:
    """Refuse partial results, including GitHub's search limit."""
    total, seen, page = None, 0, 1
    while total is None or seen < total:
        found = _Search.model_validate(get(f"/search/issues?q={query}&per_page={PAGE}&page={page}")[0])
        if found.incomplete_results or found.total_count > 1000:
            raise ValueError("incomplete search")
        if total is None:
            total = found.total_count
        if found.total_count != total or len(found.items) != min(PAGE, total - seen):
            raise ValueError("incomplete page")
        yield from found.items
        seen += len(found.items)
        page += 1


def _owner(text: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9-]+", text):
        raise argparse.ArgumentTypeError("invalid GitHub owner")
    return text


def _labelled(get: Get, owner: str, label: str, which: str) -> Iterator[tuple[str, int]]:
    if not label.strip() or re.search(r'["\r\n]', label):
        raise ValueError("invalid search")
    account = _Account.model_validate(get(f"/users/{owner}")[0])
    qualifier = "org" if account.type == "Organization" else "user"
    query = quote(f'{qualifier}:{owner} {which} label:"{label}"', safe="")
    seen: set[tuple[str, int]] = set()
    for item in _found(get, query):
        hit = _Hit.model_validate(item)
        prefix = f"{GITHUB_API}/repos/"
        repo = hit.repository_url.removeprefix(prefix)
        login = repo.partition("/")[0]
        if (not hit.repository_url.startswith(prefix) or login.lower() != owner.lower()
                or not REPOSITORY.fullmatch(repo)
                or hit.number <= 0 or (repo, hit.number) in seen):
            raise ValueError("unexpected search hit")
        seen.add((repo, hit.number))
        yield repo, hit.number


def _checks(get: Get, repo: str, pull: _Pull) -> tuple[bool, _Run | None]:
    """Whether checks allow an ask, and the failed workflow the owner must rerun.

    GitHub's own ``mergeable_state`` counts every check and rule. The check runs behind it can't be read with a
    fine-grained token (it has no such permission), so what blocks a pull request is told from its workflow runs.
    """
    if pull.mergeable_state in ("clean", "has_hooks"):
        return True, None
    if pull.mergeable_state not in ("blocked", "unstable"):
        return False, None
    runs = _Runs.model_validate(get(f"/repos/{repo}/actions/runs?head_sha={pull.head.sha}&per_page={PAGE}")[0])
    if runs.total_count != len(runs.workflow_runs):
        raise ValueError("incomplete page")
    newest: dict[int, _Run] = {}
    # A skipped run tested nothing, so it never replaces another one.
    for run in sorted(runs.workflow_runs, key=lambda run: (run.conclusion != "skipped", run.id)):
        newest[run.workflow_id] = run
    red = [run for run in newest.values()
           if run.status != "completed" or run.conclusion not in ("success", "neutral", "skipped")]
    if len(red) == 1 and red[0].name == "principles" and red[0].conclusion == "failure":
        return True, red[0]
    # Blocked although every workflow passed: a rule asks for a person's approval.
    return pull.mergeable_state == "blocked" and bool(newest) and not red, None


def _command(repo: str, number: int, sha: str, failed: _Run | None) -> str:
    merge = f"gh pr merge {number} --repo {repo} --match-head-commit {sha}"
    if failed is None:
        return merge
    target = f"{failed.id} --repo {repo}"
    return (f"gh pr comment {number} --repo {repo} --body 'approve {sha}' && gh run rerun {target} --failed"
            f" && gh run watch {target} --exit-status && {merge}")


def _why(body: str) -> str:
    section = re.search(r"^##[ \t]+Why[ \t]*$(.*?)(?=^#{1,2}[ \t]|\Z)", body,
                        re.MULTILINE | re.IGNORECASE | re.DOTALL)
    why = section[1].strip() if section else ""
    if not why:
        text = re.sub(r"^[ \t]*_Requested by.*$", "", body, flags=re.MULTILINE)
        why = re.split(r"\n[ \t]*\n", text.strip(), maxsplit=1)[0]
    return why[:600]


def _plain(body: str | None) -> str:
    return re.sub(r"<!--.*?(?:-->|\Z)", "", (body or "").replace("\r\n", "\n"), flags=re.DOTALL)


def _line(pattern: re.Pattern[str], body: str) -> str | None:
    found = pattern.search(body)
    return found[1].rstrip() if found else None


def _issue(get: Get, repo: str, number: int) -> _Issue | None:
    """An issue, or None when this token can't open it, so that it has no text to give."""
    try:
        return _Issue.model_validate(get(f"/repos/{repo}/issues/{number}")[0])
    except urllib.error.HTTPError as exc:
        # A fault of GitHub's says nothing about rights. It fails the check, which keeps the last complete list.
        if isinstance(exc, GitHubApiFault) or exc.code not in (403, 404):
            raise
        return None


def _said(body: str) -> dict[str, str | None]:
    """The owner's step and what waits for it, which belong together and so come from one text."""
    say = _line(STEP, body)
    return {"say": say, "holds": _line(HOLDS, body) if say else None}


def _closed_said(get: Get, body: str, repo: str) -> dict[str, str | None]:
    """What an issue that this body closes says to the owner."""
    issues = (_issue(get, name, number) for name, number in sorted(closed_by(body, repo)))
    told = (_said(_plain(issue.body)) for issue in issues if issue)
    return next((one for one in told if one["say"]), _said(""))


def _since(get: Get, repo: str, number: int, label: str) -> str:
    events = map(_Event.model_validate, pages(get, f"/repos/{repo}/issues/{number}/events"))
    latest: _Event | None = None
    for event in events:
        if event.event in ("labeled", "unlabeled"):
            if not event.label:
                raise ValueError("missing label")
            if event.label.name == label and (latest is None or event.created_at >= latest.created_at):
                latest = event
    if latest is None or latest.event != "labeled":
        raise ValueError("no current label event")
    return latest.created_at.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _pull(get: Get, repo: str, number: int) -> _Pull:
    """GitHub works out whether it can merge after the first request and doesn't know until then."""
    path = f"/repos/{repo}/pulls/{number}"
    pull = _Pull.model_validate(get(path)[0])
    for _ in range(5):
        if pull.state != "open" or (pull.mergeable is not None and pull.mergeable_state != "unknown"):
            break
        time.sleep(3)
        pull = _Pull.model_validate(get(path)[0])
    return pull


def _grade(get: Get, repo: str, number: int, label: str, reviewer: str) -> str | dict[str, object]:
    pull = _pull(get, repo, number)
    if pull.html_url.lower() != f"https://github.com/{repo}/pull/{number}".lower():
        raise ValueError("unexpected pull request URL")
    labels = {one.name for one in pull.labels}
    if pull.state != "open" or label not in labels:
        return "no longer open or labelled"
    if pull.draft:
        return "draft"
    if pull.mergeable is None or pull.mergeable_state == "unknown":
        raise ValueError("mergeability unknown")
    if not pull.mergeable:
        return "conflict"
    sha = pull.head.sha
    ready, failed = _checks(get, repo, pull)
    if not ready:
        return "checks"
    if "complexity:low" not in labels and not approved(reviews_of(get, repo, number), sha, reviewer):
        return "missing review"
    return _merge_row(get, repo, number, label, pull, "command" if failed else "button",
                      _command(repo, number, sha, failed))


def _merge_row(get: Get, repo: str, number: int, label: str, pull: _Pull | _Closed, step: str,
               command: str | None) -> dict[str, object]:
    body = _plain(pull.body)
    said = _said(body)
    line = re.search(r"^[ \t]*Merge: Brian red line ([0-9]+)\b", body, re.MULTILINE)
    return {
        "kind": "merge", "item": f"{repo.partition('/')[2]}#{number}", "url": pull.html_url, "title": pull.title,
        **(said if said["say"] else _closed_said(get, body, repo)), "link": None,
        "why": _why(body), "red_line": int(line[1]) if line else None, "step": step,
        "command": command, "since": _since(get, repo, number, label),
    }


def _ask_row(repo: str, number: int, title: str, issue: _Issue | None) -> dict[str, object]:
    body = _plain(issue.body if issue else None)
    command = _line(COMMAND, body)
    return {
        "kind": "ask", "item": f"{repo.partition('/')[2]}#{number}",
        "url": f"https://github.com/{repo}/issues/{number}", "title": title,
        **_said(body), "link": _line(LINK, body),
        "why": "", "red_line": None, "step": "command" if command else "open", "command": command,
        "since": issue.created_at.isoformat() if issue else None,
    }


def _done(get: Get, owner: str, label: str, now: datetime) -> list[dict[str, object]]:
    """The newest finished items with a sentence. A merged pull request stands for the issues that it closes."""
    start = now - timedelta(hours=DONE_HOURS)
    found: list[tuple[datetime, dict[str, object]]] = []
    merged: set[tuple[str, int]] = set()
    for which in ("is:pr is:merged merged", "is:issue is:closed reason:completed closed"):
        for repo, number in _labelled(get, owner, label, f"{which}:>={start:%Y-%m-%dT%H:%M:%SZ}"):
            # The search may lag behind, so the item itself says whether it was opened again.
            one = _Closed.model_validate(get(f"/repos/{repo}/issues/{number}")[0])
            if (one.state != "closed" or label not in {name.name for name in one.labels}
                    or (repo.lower(), number) in merged):
                continue
            if one.pull_request:
                when = one.pull_request.merged_at
            else:
                when = one.closed_at if one.state_reason == "completed" else None
            if when is None or when < start:
                continue
            row = (_merge_row(get, repo, number, label, one, "open", None) if one.pull_request
                   else _ask_row(repo, number, one.title, one))
            if row["say"] is None:
                continue
            if one.pull_request:
                merged.update((key.repo, key.number) for key in closed_by(_plain(one.body), repo))
            # Nothing waits for it any more.
            found.append((when, {**row, "holds": None, "done": when.isoformat()}))
    found.sort(key=lambda pair: pair[0], reverse=True)
    return [row for _, row in found[:DONE_ROWS]]


def _asks(get: Get, bucket: str, check_id: str, with_later: bool) -> Iterator[tuple[str, dict[str, object]]]:
    """Each ask's row, with the name that it is counted under."""
    key = namespaced_key(rows_key(check_id, DEFAULT_ROWS_NAME), rehearsal_token())
    s3 = cast("_S3", importlib.import_module("boto3").client("s3"))
    with closing(s3.get_object(Bucket=bucket, Key=key)["Body"]) as body:
        asks = _Asks.model_validate(json_document(body.read().decode("utf-8")))
    now = datetime.now(UTC)
    if not now - timedelta(hours=1) <= asks.generated_utc <= now:
        raise ValueError("open asks outside the last hour")
    today = now.astimezone(PACIFIC).date()
    for ask in sorted(asks.rows, key=lambda row: row.number):
        if ask.outcome == "MET":
            continue
        try:
            due = date.fromisoformat(ask.due) if ask.due else today
        except ValueError:
            due = today
        if due > today and not with_later:
            continue
        row = _ask_row(ask.repo, ask.number, ask.title, _issue(get, ask.repo, ask.number))
        if with_later and due >= today:
            starts = (datetime.fromisoformat(ask.starts) if ask.starts
                      else datetime(due.year, due.month, due.day, tzinfo=PACIFIC))
            row["starts"] = starts.isoformat() if starts > now else None
        yield "later" if due > today else "asks", row


def measure(owner: str, label: str, reviewer: str, bucket: str, check_id: str, publish: bool,
            now: datetime, with_asks: str | None = None, with_later_and_done: bool = False) -> list[Measurement]:
    rows: list[dict[str, object]] = []
    counts: Counter[str] = Counter()
    try:
        token = os.environ["GITHUB_TOKEN"]
        if not token.strip() or not reviewer.strip():
            raise ValueError("missing token or reviewer")

        def get(path: str) -> tuple[object, str]:
            return api_json("GET", path, token)

        for repo, number in _labelled(get, owner, label, "is:pr is:open"):
            result = _grade(get, repo, number, label, reviewer)
            if isinstance(result, str):
                counts[result] += 1
            else:
                rows.append(result)
        rows.sort(key=lambda row: str(row["since"]))
        done = _done(get, owner, label, now) if with_later_and_done else []
        # Finished while this run read, or since the open asks were written: it has its row in done.
        finished = {str(row["url"]).lower() for row in done}
        rows = [row for row in rows if str(row["url"]).lower() not in finished]
        counts["ready"] = len(rows)
        if with_asks is not None:
            if with_asks == check_id or not re.fullmatch(r"[A-Za-z0-9._-]+", with_asks):
                raise ValueError("expected a separate open asks check id")
            counts["asks"] = 0
            if with_later_and_done:
                counts["later"] = 0
            for name, row in _asks(get, bucket, with_asks, with_later_and_done):
                if str(row["url"]).lower() not in finished:
                    counts[name] += 1
                    rows.append(row)
        if with_later_and_done:
            counts["done"] = len(done)
            rows = [{"starts": None, "done": None, **row} for row in [*rows, *done]]
    except Exception as exc:  # noqa: BLE001 - keep the last complete rows
        state, detail = "unknown", f"owner list could not be read: {failure_location(exc)}"
    else:
        store_rows(check_id, rows, bucket=bucket, now=now, publish=publish)
        unsaid = [row for row in rows if row["say"] is None]
        late = any(row["since"] is None or datetime.fromisoformat(str(row["since"])) < now - timedelta(hours=UNSAID_HOURS)
                   for row in unsaid)
        state, detail = "attention" if late else "ok", ", ".join(f"{count} {reason}" for reason, count in sorted(counts.items()))
        if unsaid:
            detail += f"; {len(unsaid)} without a sentence for the owner: " + ", ".join(str(row["item"]) for row in unsaid)
    return [Measurement(key=owner, state=state, detail=detail, observed_at=now, max_age=MAX_AGE, final_at=now)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.pull_asks", description=__doc__)
    _ = parser.add_argument("--owner", type=_owner, required=True)
    _ = parser.add_argument("--label", required=True)
    _ = parser.add_argument("--reviewer", required=True)
    _ = parser.add_argument("--with-asks", metavar="CHECK_ID")
    _ = parser.add_argument("--with-later-and-done", action="store_true",
                            help="also list the asks of a later day and what was finished in the last day")
    add_arguments(parser, check_id="pull-asks")
    args = parser.parse_args(argv)
    owner, label, reviewer = cast(str, args.owner), cast(str, args.label), cast(str, args.reviewer)
    bucket, check_id, publish = cast(str, args.bucket), cast(str, args.check_id), cast(bool, args.publish)
    with_asks = cast("str | None", args.with_asks)
    with_later_and_done = cast(bool, args.with_later_and_done)
    now = datetime.now(UTC)
    return run_check(
        check_id, lambda: measure(owner, label, reviewer, bucket, check_id, publish, now, with_asks,
                                  with_later_and_done),
        label="Pull asks", expected=(owner,), bucket=bucket, cadence_minutes=cast(int, args.cadence_minutes),
        grace_minutes=cast(int, args.grace_minutes), publish=publish,
    )


if __name__ == "__main__":
    raise SystemExit(main())
