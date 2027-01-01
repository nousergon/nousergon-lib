"""List ready pull requests with merge commands and use --with-asks to include the owner's issues due by today.

Read GitHub with GITHUB_TOKEN. Without --publish print the rows and the record.
The command in a row is for the owner to run. This check never writes to GitHub.

``step`` text for the owner comes from a line in the issue (an ask, or the issue that a pull request closes) or in the
pull request itself, which wins::

    Your step: A wrong price stops the order.
    Your command: bash ~/Downloads/keys.sh
    Your link: https://example.com/keys.sh

It is plain words without a code. For a pull request they say what works once it is in, for an ask what the owner does,
with one of the words in ``ACT`` first.
Only an ask has the other two lines, and needs neither. A row without a good sentence has ``say`` null, so that a list
for the owner leaves it out. The check names it, and asks for attention once it has waited for ``UNSAID_HOURS``.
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
from zoneinfo import ZoneInfo

from krepis.rehearsal import namespaced_key, rehearsal_token
from krepis.strict_config import json_document
from pydantic import AwareDatetime, BaseModel, Field, StrictBool, StrictInt

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.github_http import GITHUB_API, GitHubApiFault, api_json
from nousergon_lib.issue_ledger import closed_by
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
#: ``P0`` comes first. An item without such a label stands between P1 and P3.
PRIORITY = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
STEP = re.compile(r"^Your step:[ \t]*(\S.*?)[ \t]*$", re.MULTILINE)
COMMAND = re.compile(r"^Your command:[ \t]*`?([^\s`][^`\n]*?)`?[ \t]*$", re.MULTILINE)
LINK = re.compile(r"^Your link:[ \t]*(https://[^\s<>()]+)[ \t]*$", re.MULTILINE)
#: The sentence is plain words: letters, digits and the signs of prose. So markup, an address, a path or a file's name
#: (a dot inside a word) and an issue's number can't be in it, in whatever form.
WORDS = re.compile(r"(?:(?!\w\.[^\W\d_]|\d\.\d+\.\d|#\d|-[Ii]\d)(?:[^\W_]|[ .,:;!?'\u2018\u2019\"\u201c\u201d()%#-]))+")
#: An ask says what its owner does. Any other first word is the title of something, and nobody can act on it.
ACT = re.compile(r"(?:Answer|Approve|Choose|Decide|Run|Tell)\b")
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
    labels: list[_Label]
    body: str | None
    created_at: AwareDatetime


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


def _pulls(get: Get, owner: str, label: str) -> Iterator[tuple[str, int]]:
    if not label.strip() or re.search(r'["\r\n]', label):
        raise ValueError("invalid search")
    account = _Account.model_validate(get(f"/users/{owner}")[0])
    qualifier = "org" if account.type == "Organization" else "user"
    query = quote(f'{qualifier}:{owner} is:pr is:open label:"{label}"', safe="")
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
    # A merge queue sets its own method; elsewhere gh would stop and ask for one.
    merge = f"gh pr merge {number} --repo {repo} --squash --match-head-commit {sha}"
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


def _say(body: str) -> str | None:
    """The owner's sentence, or None when there is none that can be shown as it stands."""
    line = STEP.search(body)
    if line is None or not 20 <= len(line[1]) <= 240 or not WORDS.fullmatch(line[1]) or not line[1][0].isupper():
        return None
    return line[1]


def _issue(get: Get, repo: str, number: int) -> _Issue | None:
    """An issue, or None when it can't be opened with this token."""
    try:
        return _Issue.model_validate(get(f"/repos/{repo}/issues/{number}")[0])
    except urllib.error.HTTPError as exc:
        # A fault of GitHub's is no answer about rights, and must not turn a complete list into one without sentences.
        if isinstance(exc, GitHubApiFault) or exc.code not in (403, 404):
            raise
        return None


def _rank(labels: Sequence[_Label]) -> int:
    return min((PRIORITY[one.name] for one in labels if one.name in PRIORITY), default=2)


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


def _grade(get: Get, repo: str, number: int, label: str, reviewer: str) -> str | tuple[int, datetime, dict[str, object]]:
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
    body = _plain(pull.body)
    closes = [issue for key in sorted(closed_by(body, repo)) if (issue := _issue(get, *key))]
    say = next((text for one in [pull.body, *(issue.body for issue in closes)] if (text := _say(_plain(one)))), None)
    since = _since(get, repo, number, label)
    line = re.search(r"^[ \t]*Merge: Brian red line ([0-9]+)\b", body, re.MULTILINE)
    return _rank([*pull.labels, *(name for issue in closes for name in issue.labels)]), datetime.fromisoformat(since), {
        "kind": "merge", "item": f"{repo.partition('/')[2]}#{number}", "url": pull.html_url, "title": pull.title,
        "say": say, "link": None, "why": _why(body), "red_line": int(line[1]) if line else None, "step": "command" if failed else "button",
        "command": _command(repo, number, sha, failed), "since": since,
    }


def _asks(get: Get, bucket: str, check_id: str) -> Iterator[tuple[int, datetime, dict[str, object]]]:
    key = namespaced_key(rows_key(check_id, DEFAULT_ROWS_NAME), rehearsal_token())
    s3 = cast("_S3", importlib.import_module("boto3").client("s3"))
    with closing(s3.get_object(Bucket=bucket, Key=key)["Body"]) as body:
        asks = _Asks.model_validate(json_document(body.read().decode("utf-8")))
    now = datetime.now(UTC)
    if not now - timedelta(hours=1) <= asks.generated_utc <= now:
        raise ValueError("open asks outside the last hour")
    today = now.astimezone(ZoneInfo("America/Los_Angeles")).date()
    for ask in sorted(asks.rows, key=lambda row: row.number):
        if ask.outcome == "MET":
            continue
        try:
            due = date.fromisoformat(ask.due) if ask.due else today
        except ValueError:
            due = today
        if due <= today:
            issue = _Issue.model_validate(get(f"/repos/{ask.repo}/issues/{ask.number}")[0])
            body = _plain(issue.body)
            say = _say(body)
            command, link = COMMAND.search(body), LINK.search(body)
            yield _rank(issue.labels), issue.created_at, {
                "kind": "ask", "item": f"{ask.repo.partition('/')[2]}#{ask.number}",
                "url": f"https://github.com/{ask.repo}/issues/{ask.number}", "title": ask.title,
                "say": say if say and ACT.match(say) else None, "link": link[1] if link else None,
                "why": "", "red_line": None, "step": "command" if command else "open",
                "command": command[1] if command else None, "since": None,
            }


def measure(owner: str, label: str, reviewer: str, bucket: str, check_id: str, publish: bool,
            now: datetime, with_asks: str | None = None) -> list[Measurement]:
    found: list[tuple[int, datetime, dict[str, object]]] = []
    counts: Counter[str] = Counter()
    try:
        token = os.environ["GITHUB_TOKEN"]
        if not token.strip() or not reviewer.strip():
            raise ValueError("missing token or reviewer")

        def get(path: str) -> tuple[object, str]:
            return api_json("GET", path, token)

        for repo, number in _pulls(get, owner, label):
            result = _grade(get, repo, number, label, reviewer)
            if isinstance(result, str):
                counts[result] += 1
            else:
                found.append(result)
        counts["ready"] = len(found)
        if with_asks is not None:
            if with_asks == check_id or not re.fullmatch(r"[A-Za-z0-9._-]+", with_asks):
                raise ValueError("expected a separate open asks check id")
            found.extend(_asks(get, bucket, with_asks))
            counts["asks"] = len(found) - counts["ready"]
    except Exception as exc:  # noqa: BLE001 - keep the last complete rows
        state, detail = "unknown", f"owner list could not be read: {failure_location(exc)}"
    else:
        ordered = sorted(found, key=lambda one: one[:2])
        store_rows(check_id, [row for _, _, row in ordered], bucket=bucket, now=now, publish=publish)
        unsaid = [(since, row["item"]) for _, since, row in ordered if row["say"] is None]
        late = any(since < now - timedelta(hours=UNSAID_HOURS) for since, _ in unsaid)
        state, detail = "attention" if late else "ok", ", ".join(f"{count} {reason}" for reason, count in sorted(counts.items()))
        if unsaid:
            detail += f"; {len(unsaid)} without a sentence for the owner: " + ", ".join(str(item) for _, item in unsaid)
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
