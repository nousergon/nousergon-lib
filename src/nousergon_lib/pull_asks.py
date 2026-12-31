"""List ready pull requests with merge commands and use --with-asks to include the owner's issues due by today.

Read GitHub with GITHUB_TOKEN. Without --publish print the rows and the record.
The command in a row is for the owner to run. This check never writes to GitHub.
"""

from __future__ import annotations

import argparse
import importlib
import os
import re
import time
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

from nousergon_lib.agent_pr import not_green
from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.github_http import GITHUB_API, api_json
from nousergon_lib.merge_queue import required_contexts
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


class _Page(BaseModel):
    total_count: StrictInt


class _Search(_Page):
    incomplete_results: StrictBool
    items: list[dict[str, object]]


class _Checks(_Page):
    check_runs: list[dict[str, object]]


class _Statuses(_Page):
    statuses: list[dict[str, object]]


class _StatusContext(BaseModel):
    context: Name


class _Status(_StatusContext):
    state: Literal["error", "failure", "pending", "success"]


class _Ruleset(BaseModel):
    id: StrictInt
    enforcement: Literal["active", "disabled", "evaluate"]


class _Rule(BaseModel):
    type: Name
    parameters: dict[str, object] | None = None


class _RulesetDetail(BaseModel):
    rules: list[_Rule]


class _RequiredChecks(BaseModel):
    required_status_checks: list[_StatusContext]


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
    labels: list[_Label]
    head: _Head
    html_url: Name
    title: Name
    body: str | None


class _Check(BaseModel):
    id: StrictInt = Field(gt=0)
    name: Name
    status: Literal["queued", "in_progress", "completed", "waiting", "requested", "pending"]
    conclusion: Literal["action_required", "cancelled", "failure", "neutral", "success", "skipped",
                        "stale", "timed_out", "startup_failure"] | None
    details_url: str | None = None


class _Event(BaseModel):
    event: Name
    created_at: AwareDatetime
    label: _Label | None = None


def _counted(get: Get, path: str, key: Literal["items", "statuses", "check_runs"]) -> Iterator[dict[str, object]]:
    """Refuse partial results, including GitHub's search limit."""
    total, seen, page = None, 0, 1
    while total is None or seen < total:
        body, _ = get(f"{path}{'&' if '?' in path else '?'}per_page={PAGE}&page={page}")
        if key == "items":
            found = _Search.model_validate(body)
            if found.incomplete_results or found.total_count > 1000:
                raise ValueError("incomplete search")
            count, items = found.total_count, found.items
        elif key == "statuses":
            combined = _Statuses.model_validate(body)
            count, items = combined.total_count, combined.statuses
        else:
            checks = _Checks.model_validate(body)
            count, items = checks.total_count, checks.check_runs
        if total is None:
            total = count
        if count != total or len(items) != min(PAGE, total - seen):
            raise ValueError("incomplete page")
        yield from items
        seen += len(items)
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
    for item in _counted(get, f"/search/issues?q={query}", "items"):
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


def _checks(get: Get, repo: str, sha: str) -> tuple[bool, _Check | None]:
    """Whether checks allow an ask, and the failed workflow the owner must rerun."""
    commit = f"/repos/{repo}/commits/{sha}"
    runs: dict[int, _Check] = {}
    for item in _counted(get, f"{commit}/check-runs?filter=all", "check_runs"):
        check = _Check.model_validate(item)
        if (check.status == "completed") != (check.conclusion is not None):
            raise ValueError("inconsistent check status")
        if check.id in runs:
            raise ValueError("repeated check run")
        runs[check.id] = check
    statuses = [_Status.model_validate(item) for item in _counted(get, f"{commit}/status", "statuses")]
    if len({status.context for status in statuses}) != len(statuses):
        raise ValueError("repeated combined status")
    if not runs and not statuses:
        raise ValueError("no check has reported")

    def api(path: str) -> object:
        if path.endswith("/rulesets"):
            return [_Ruleset.model_validate(item).model_dump() for item in pages(get, path)]
        body = get(path)[0]
        if "/rulesets/" in path:
            for rule in _RulesetDetail.model_validate(body).rules:
                if rule.type == "required_status_checks":
                    _ = _RequiredChecks.model_validate(rule.parameters)
        return body

    waiting = not_green((run.model_dump() for run in runs.values()), (s.model_dump() for s in statuses),
                        required_contexts(repo, api=api))
    if not waiting:
        return True, None
    if waiting != ["principles"] or any(s.state != "success" for s in statuses):
        return False, None
    # Only a real failed run can be rerun. A missing context has no run.
    latest = max((r for r in runs.values() if r.name == waiting[0] and r.conclusion != "skipped"),
                 key=lambda r: r.id, default=None)
    return (True, latest) if latest and latest.conclusion == "failure" else (False, None)


def _command(repo: str, number: int, sha: str, check: _Check | None) -> str:
    merge = f"gh pr merge {number} --repo {repo} --match-head-commit {sha}"
    if check is None:
        return merge
    run = re.match(rf"https://github\.com/{re.escape(repo)}/actions/runs/([1-9][0-9]*)(?:[/?#]|$)",
                   check.details_url or "", re.IGNORECASE)
    if not run:
        raise ValueError("failed check names no workflow run")
    target = f"{run[1]} --repo {repo}"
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
    """GitHub works out ``mergeable`` after the first request and answers null until then."""
    path = f"/repos/{repo}/pulls/{number}"
    pull = _Pull.model_validate(get(path)[0])
    for _ in range(5):
        if pull.mergeable is not None or pull.state != "open":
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
    if pull.mergeable is None:
        raise ValueError("mergeability unknown")
    if not pull.mergeable:
        return "conflict"
    sha = pull.head.sha
    ready, failed = _checks(get, repo, sha)
    if not ready:
        return "checks"
    if "complexity:low" not in labels and not approved(reviews_of(get, repo, number), sha, reviewer):
        return "missing review"
    body = re.sub(r"<!--.*?(?:-->|\Z)", "", (pull.body or "").replace("\r\n", "\n"), flags=re.DOTALL)
    line = re.search(r"^[ \t]*Merge: Brian red line ([0-9]+)\b", body, re.MULTILINE)
    return {
        "kind": "merge", "item": f"{repo.partition('/')[2]}#{number}", "url": pull.html_url, "title": pull.title,
        "why": _why(body), "red_line": int(line[1]) if line else None, "step": "command" if failed else "button",
        "command": _command(repo, number, sha, failed), "since": _since(get, repo, number, label),
    }


def _asks(bucket: str, check_id: str) -> Iterator[dict[str, object]]:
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
            yield {
                "kind": "ask", "item": f"{ask.repo.partition('/')[2]}#{ask.number}",
                "url": f"https://github.com/{ask.repo}/issues/{ask.number}", "title": ask.title,
                "why": "", "red_line": None, "step": "open", "command": None, "since": None,
            }


def measure(owner: str, label: str, reviewer: str, bucket: str, check_id: str, publish: bool,
            now: datetime, with_asks: str | None = None) -> list[Measurement]:
    rows: list[dict[str, object]] = []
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
                rows.append(result)
        rows.sort(key=lambda row: str(row["since"]))
        counts["ready"] = len(rows)
        if with_asks is not None:
            if with_asks == check_id or not re.fullmatch(r"[A-Za-z0-9._-]+", with_asks):
                raise ValueError("expected a separate open asks check id")
            rows.extend(_asks(bucket, with_asks))
            counts["asks"] = len(rows) - counts["ready"]
    except Exception as exc:  # noqa: BLE001 - keep the last complete rows
        state, detail = "unknown", f"owner list could not be read: {failure_location(exc)}"
    else:
        store_rows(check_id, rows, bucket=bucket, now=now, publish=publish)
        state, detail = "ok", ", ".join(f"{count} {reason}" for reason, count in sorted(counts.items()))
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
