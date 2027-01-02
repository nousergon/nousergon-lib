"""List ready pull requests with merge commands and use --with-asks to include the owner's issues.

Read GitHub with GITHUB_TOKEN. Without --publish print the rows and the record.
The command in a row is for the owner to run. This check never writes to GitHub.

Each row has the owner's own text, from lines that somebody wrote for him::

    Your step: A wrong price stops the order.
    Your command: bash ~/Downloads/keys.sh
    Your link: https://example.com/keys.sh
    Holds up: Every order waits for it.

A pull request takes the step, what it holds up and its due day from its own body or the first issue it closes with a step.
An ask may have the command and the link too.
``holds`` says what stands still until he did the step, so that he can be called for it. Null means that it can wait. ``say``
and ``holds`` are the sentences as they were written: whoever shows them makes them safe for the place. Without the line ``say`` is null, the record
names the item, and the check asks for attention once one has waited for ``UNSAID_HOURS``. A sentence longer than ``SENTENCE``
characters counts as none, and the record says so.

A merge that he can't do yet has no row. The record names it with the reason and asks for attention after the same time. It also names
each pull request whose text leaves the merge to him (``Merge: Brian`` or ``Merge: owner``) without the label, at once. Somebody then
adds the label, or makes it a draft while it isn't his turn. A draft is only counted.

``starts`` is Pacific midnight on a future ``Due: YYYY-MM-DD`` day for a merge or an ask, and null otherwise. ``done`` is when
an item was merged or closed as completed. Such rows come from this check's own last list, so only what stood on it is shown as
done: for ``DONE_HOURS``, the newest ``DONE_ROWS``. If GitHub doesn't show such an item, the run fails and the last list stays, so the
next run asks again. A list older than ``DONE_HOURS`` isn't looked at, so this ends by itself.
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
from datetime import time as day_time
from typing import Literal, Protocol, cast
from urllib.parse import quote
from zoneinfo import ZoneInfo

from krepis.rehearsal import namespaced_key, rehearsal_token
from krepis.strict_config import json_document
from pydantic import AwareDatetime, BaseModel, Field, StrictBool, StrictInt

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.github_http import GITHUB_API, GitHubApiFault, api_json
from nousergon_lib.issue_ledger import closed_by
from nousergon_lib.open_asks import DUE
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
OWNER_TIME = ZoneInfo("America/Los_Angeles")
#: The longest sentence that is read from a line.
SENTENCE = 300
STEP = re.compile(rf"^Your step:[ \t]*(\S.{{0,{SENTENCE - 1}}})$", re.MULTILINE)
STEP_LINE = re.compile(r"^Your step:[ \t]*\S", re.MULTILINE)
HOLDS = re.compile(rf"^Holds up:[ \t]*(\S.{{0,{SENTENCE - 1}}})$", re.MULTILINE)
COMMAND = re.compile(r"^Your command:[ \t]*`?([^\s`][^`\n]*?)`?[ \t]*$", re.MULTILINE)
LINK = re.compile(r"^Your link:[ \t]*(https://\S+)[ \t]*$", re.MULTILINE)
#: The line that leaves a merge to the owner, as the change-control policy writes it. It is looked for in the text as it is written,
#: also in code and hidden comments: an example of it that is named for nothing is seen at once, and a hidden ask never is.
OWNER_MERGES = re.compile(r"^[ \t]*Merge: (?:Brian|owner)\b", re.MULTILINE)
#: These results of a pull request are counted and not named: nobody waits for the first, and the second is parked on purpose.
GONE, DRAFT = "no longer open or labelled", "draft"
ADDRESS = re.compile(r"https://github\.com/(?P<repo>[^/\s]+/[^/\s]+)/(?:pull|issues)/(?P<number>[1-9][0-9]*)")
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


class _Ended(BaseModel):
    """An issue or a pull request, as the issues endpoint gives both."""

    html_url: str
    state: Literal["open", "closed"]
    state_reason: str | None = None
    closed_at: AwareDatetime | None
    pull_request: _Merge | None = None


class _Listed(BaseModel, extra="allow"):
    """A row of this check's own last list. What isn't named here is carried on as it is."""

    kind: str
    url: str
    command: str | None
    since: str | None
    done: AwareDatetime | None = None


class _Before(BaseModel):
    generated_utc: AwareDatetime
    rows: list[_Listed]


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


def _pulls(get: Get, owner: str, terms: str) -> Iterator[tuple[str, int]]:
    """The owner's open pull requests that a search finds."""
    account = _Account.model_validate(get(f"/users/{owner}")[0])
    qualifier = "org" if account.type == "Organization" else "user"
    query = quote(f"{qualifier}:{owner} is:pr is:open {terms}", safe="")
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


def _unlabelled(get: Get, owner: str, label: str) -> Iterator[str]:
    """The pull requests that leave the merge to the owner without the label. The search is loose and can be late, so each is read."""
    for repo, number in _pulls(get, owner, f'draft:false -label:"{label}" ("Merge: Brian" OR "Merge: owner") in:body'):
        pull = _Pull.model_validate(get(f"/repos/{repo}/pulls/{number}")[0])
        if (pull.state == "open" and not pull.draft and label not in {one.name for one in pull.labels}
                and OWNER_MERGES.search(pull.body or "")):
            yield _item(repo, number)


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


def step_problem(body: str | None) -> Literal["missing", "too_long"] | None:
    """Why this body gives no sentence for the owner. None when it gives one."""
    text = _plain(body)
    if STEP.search(text):
        return None
    return "too_long" if STEP_LINE.search(text) else "missing"


def has_command(body: str | None) -> bool:
    """Whether the body gives the owner a command to run."""
    return COMMAND.search(_plain(body)) is not None


def _issue(get: Get, repo: str, number: int) -> _Issue | None:
    """An issue, or None when this token can't open it, so that it has no text to give."""
    try:
        return _Issue.model_validate(get(f"/repos/{repo}/issues/{number}")[0])
    except urllib.error.HTTPError as exc:
        # A fault of GitHub's says nothing about rights. It fails the check, which keeps the last complete list.
        if isinstance(exc, GitHubApiFault) or exc.code not in (403, 404):
            raise
        return None


def _said(body: str) -> dict[str, object]:
    """The owner's step and what waits for it, which belong together and so come from one text. ``too_long`` is for the record only."""
    say = _line(STEP, body)
    return {"say": say, "holds": _line(HOLDS, body) if say else None, "too_long": step_problem(body) == "too_long"}


def _merge_body(get: Get, body: str, repo: str) -> str:
    """The first body with a step supplies all the owner's lines. Without one, a body whose step is too long does, for the record."""
    if STEP.search(body):
        return body
    issues = (_issue(get, name, number) for name, number in sorted(closed_by(body, repo)))
    bodies = [body]
    for text in (_plain(issue.body) for issue in issues if issue):
        if STEP.search(text):
            return text
        bodies.append(text)
    return next((text for text in bodies if STEP_LINE.search(text)), "")


def _starts(day: str | None, today: date) -> str | None:
    if not day:
        return None
    try:
        due = date.fromisoformat(day)
    except ValueError:
        return None
    if day != due.isoformat() or due <= today:
        return None
    return datetime.combine(due, day_time(), OWNER_TIME).isoformat()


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


def _item(repo: str, number: int) -> str:
    return f"{repo.partition('/')[2]}#{number}"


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


def _grade(get: Get, repo: str, number: int, label: str, reviewer: str, today: date) -> str | dict[str, object]:
    pull = _pull(get, repo, number)
    if pull.html_url.lower() != f"https://github.com/{repo}/pull/{number}".lower():
        raise ValueError("unexpected pull request URL")
    labels = {one.name for one in pull.labels}
    if pull.state != "open" or label not in labels:
        return GONE
    if pull.draft:
        return DRAFT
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
    body = _plain(pull.body)
    text = _merge_body(get, body, repo)
    said = _said(text)
    return {
        "kind": "merge", "item": _item(repo, number), "url": pull.html_url, "title": pull.title,
        **said, "link": None,
        "why": _why(body), "step": "command" if failed else "button",
        "command": _command(repo, number, sha, failed), "since": _since(get, repo, number, label),
        # A text without a usable step gives no day either, or a merge that is ready would wait without a word.
        "starts": _starts(_line(DUE, text) if said["say"] else None, today), "done": None,
    }


def _document(bucket: str, check_id: str) -> object:
    key = namespaced_key(rows_key(check_id, DEFAULT_ROWS_NAME), rehearsal_token())
    s3 = cast("_S3", importlib.import_module("boto3").client("s3"))
    with closing(s3.get_object(Bucket=bucket, Key=key)["Body"]) as body:
        return json_document(body.read().decode("utf-8"))


def _asks(get: Get, bucket: str, check_id: str, today: date) -> Iterator[dict[str, object]]:
    asks = _Asks.model_validate(_document(bucket, check_id))
    now = datetime.now(UTC)
    if not now - timedelta(hours=1) <= asks.generated_utc <= now:
        raise ValueError("open asks outside the last hour")
    for ask in sorted(asks.rows, key=lambda row: row.number):
        if ask.outcome == "MET":
            continue
        issue = _issue(get, ask.repo, ask.number)
        body = _plain(issue.body if issue else None)
        command = _line(COMMAND, body)
        yield {
            "kind": "ask", "item": _item(ask.repo, ask.number),
            "url": f"https://github.com/{ask.repo}/issues/{ask.number}", "title": ask.title,
            **_said(body), "link": _line(LINK, body),
            "why": "", "step": "command" if command else "open", "command": command,
            "since": issue.created_at.isoformat() if issue else None,
            "starts": _starts(ask.due, today), "done": None,
        }


def _before(bucket: str, check_id: str, now: datetime) -> list[_Listed]:
    """The rows of the last run. A file that isn't a list counts as none: it would otherwise stop every later run too."""
    try:
        last = _Before.model_validate(_document(bucket, check_id))
    except ValueError:
        return []
    except Exception as exc:
        if type(exc).__name__ == "NoSuchKey":  # the first run
            return []
        raise
    return last.rows if last.generated_utc > now - timedelta(hours=DONE_HOURS) else []


def _ended(item: _Ended) -> datetime | None:
    """When it was merged or closed as completed. None for any other end, and for one that is open."""
    if item.pull_request:
        return item.pull_request.merged_at
    return item.closed_at if item.state == "closed" and item.state_reason == "completed" else None


def _done(get: Get, before: Sequence[_Listed], waiting: set[object], now: datetime) -> list[dict[str, object]]:
    """What stood on the last list, waits no more and was finished since yesterday."""
    found: list[tuple[datetime, dict[str, object]]] = []
    for row in before:
        address = ADDRESS.fullmatch(row.url)
        # Without ``since`` the token couldn't open the item while it waited, and can't now.
        if row.url in waiting or not address or row.since is None:
            continue
        at = row.done
        if at is None:
            item = _Ended.model_validate(get(f"/repos/{address['repo']}/issues/{address['number']}")[0])
            # GitHub answers with another address for an item that was moved.
            at = _ended(item) if item.html_url.lower() == row.url.lower() else None
        if at and at > now - timedelta(hours=DONE_HOURS):
            found.append((at, {**row.model_dump(), "holds": None, "starts": None, "done": at.isoformat(),
                               "command": row.command if row.kind == "ask" else None}))
    found.sort(key=lambda one: one[0], reverse=True)
    return [row for _, row in found[:DONE_ROWS]]


def measure(owner: str, label: str, reviewer: str, bucket: str, check_id: str, publish: bool,
            now: datetime, with_asks: str | None = None) -> list[Measurement]:
    rows: list[dict[str, object]] = []
    counts: Counter[str] = Counter()
    hidden: list[str] = []

    def overdue(since: object) -> bool:
        return since is None or datetime.fromisoformat(str(since)) < now - timedelta(hours=UNSAID_HOURS)

    try:
        token = os.environ["GITHUB_TOKEN"]
        if not token.strip() or not reviewer.strip():
            raise ValueError("missing token or reviewer")
        if not label.strip() or re.search(r'["\r\n]', label):
            raise ValueError("invalid search")

        def get(path: str) -> tuple[object, str]:
            return api_json("GET", path, token)

        today = now.astimezone(OWNER_TIME).date()
        late = False
        for repo, number in _pulls(get, owner, f'label:"{label}"'):
            result = _grade(get, repo, number, label, reviewer, today)
            if not isinstance(result, str):
                rows.append(result)
                continue
            counts[result] += 1
            if result not in (GONE, DRAFT):
                hidden.append(f"{_item(repo, number)} ({result})")
                late = overdue(_since(get, repo, number, label)) or late
        unlabelled = [f"{item} (no label)" for item in _unlabelled(get, owner, label)]
        hidden += unlabelled
        rows.sort(key=lambda row: str(row["since"]))
        counts["ready"] = sum(row["starts"] is None for row in rows)
        if with_asks is not None:
            if with_asks == check_id or not re.fullmatch(r"[A-Za-z0-9._-]+", with_asks):
                raise ValueError("expected a separate open asks check id")
            rows.extend(_asks(get, bucket, with_asks, today))
            counts["asks"] = sum(row["kind"] == "ask" and row["starts"] is None for row in rows)
        later = sum(row["starts"] is not None for row in rows)
        if later or with_asks is not None:
            counts["later"] = later
        done = _done(get, _before(bucket, check_id, now), {row["url"] for row in rows}, now)
    except Exception as exc:  # noqa: BLE001 - keep the last complete rows
        state, detail = "unknown", f"owner list could not be read: {failure_location(exc)}"
    else:
        too_long = [row.pop("too_long") for row in rows]
        store_rows(check_id, [*rows, *done], bucket=bucket, now=now, publish=publish)
        unsaid = [f"{row['item']}{' (too long)' * bool(long)}" for row, long in zip(rows, too_long, strict=True) if row["say"] is None]
        late = late or bool(unlabelled) or any(overdue(row["since"]) for row in rows if row["say"] is None)
        state, detail = "attention" if late else "ok", ", ".join(f"{count} {reason}" for reason, count in sorted(counts.items()))
        if unsaid:
            detail += f"; {len(unsaid)} without a sentence for the owner: " + ", ".join(unsaid)
        if hidden:
            detail += "; not shown: " + ", ".join(hidden)
    return [Measurement(key=owner, state=state, detail=detail, observed_at=now, max_age=MAX_AGE, final_at=now)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.pull_asks", description=__doc__)
    _ = parser.add_argument("--owner", type=_owner, required=True)
    _ = parser.add_argument("--label", required=True)
    _ = parser.add_argument("--reviewer", required=True)
    _ = parser.add_argument("--with-asks", metavar="CHECK_ID")
    add_arguments(parser, check_id="pull-asks")
    args = parser.parse_args(argv)
    owner, label, reviewer = cast(str, args.owner), cast(str, args.label), cast(str, args.reviewer)
    bucket, check_id, publish = cast(str, args.bucket), cast(str, args.check_id), cast(bool, args.publish)
    with_asks = cast("str | None", args.with_asks)
    now = datetime.now(UTC)
    return run_check(
        check_id, lambda: measure(owner, label, reviewer, bucket, check_id, publish, now, with_asks),
        label="Pull asks", expected=(owner,), bucket=bucket, cadence_minutes=cast(int, args.cadence_minutes),
        grace_minutes=cast(int, args.grace_minutes), publish=publish,
    )


if __name__ == "__main__":
    raise SystemExit(main())
