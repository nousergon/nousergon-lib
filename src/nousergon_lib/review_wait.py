"""The open pull requests that wait for a review, and for how long.

    python -m nousergon_lib.review_wait --org ORG --reviewer LOGIN --hours N --bucket BUCKET --cadence-minutes N
        --grace-minutes N [--leave-out OWNER/NAME ...] [--publish]

A pull request waits when :func:`nousergon_lib.merge_policy.review_required` holds for it and its newest commit has
neither ``--reviewer``'s approval, as the merge gate counts it, nor its request for changes. A request for changes is an
answer: that change waits for its author. A dismissed vote is none. Drafts, changes from a fork and
those of an App named by ``--without-review`` (a dependency updater, say) are left out.

The wait starts when GitHub got the commit or when the draft was marked ready, whichever came last. The measurement
``oldest_hours`` is ``attention`` once one has waited longer than ``--hours``: the program that reviews has stopped, or
can't keep up. Each run writes ``rows.json`` next to the verdict, one row for each waiting change, longest wait first.

It reads with ``GITHUB_TOKEN``, keeps no record of its own and calls no model. A run that can't read everything fails.

Standard considered: GitHub's scheduled reminders. They post a list to a chat for each team or person, not to a monitor,
and they do not know which change needs a review.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import NamedTuple, cast
from urllib.parse import quote

from nousergon_lib.github_http import api_json
from nousergon_lib.github_repos import list_org_repos_archived_flags
from nousergon_lib.merge_policy import complexity_of, review_required
from nousergon_lib.redline import declared
from nousergon_lib.redline.approval import approved, reviews_of
from nousergon_lib.required_env import required_env
from nousergon_lib.run_check import Measurement, add_arguments, run_check, store_rows

EXPECTED = ("oldest_hours", "waiting")
MAX_AGE = timedelta(hours=1)
#: GitHub asks for few requests at a time.
READERS = 4

Json = Mapping[str, object]
Get = Callable[[str], tuple[object, str]]


class Wait(NamedTuple):
    since: datetime
    repo: str
    number: int
    title: str
    url: str


def _obj(value: object) -> Json:
    return cast("Json", value) if isinstance(value, dict) else {}


def _pages(get: Get, path: str) -> Iterator[Json]:
    page = 0
    more = True
    while more:
        page += 1
        body, link = get(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
        yield from cast("list[Json]", body)
        more = 'rel="next"' in link


def needs_review(pull: Json, without_review: Sequence[str]) -> bool:
    """By what the pull request says of itself. A red line that it does not declare is the merge gate's to find."""
    head, base = _obj(pull["head"]), _obj(pull["base"])
    if pull["draft"] or _obj(head.get("repo")).get("full_name") != _obj(base["repo"])["full_name"]:
        return False
    if _obj(pull.get("user")).get("login") in without_review:
        return False
    labels = [cast("str", label["name"]) for label in cast("list[Json]", pull["labels"])]
    return review_required(complexity_of(labels), red_line=bool(declared(cast("str | None", pull["body"]) or "")))


def waits_since(get: Get, repo: str, pull: Json, reviewer: str) -> datetime | None:
    """When its wait for a review began, or None: ``reviewer`` has answered for this commit."""
    number, branch = cast("int", pull["number"]), _obj(pull["head"])
    head = cast("str", branch["sha"])
    reviews = list(reviews_of(get, repo, number))
    if approved(reviews, head, reviewer) or any(
            review.user is not None and review.user.login == reviewer and review.commit_id == head and review.state == "CHANGES_REQUESTED"
            for review in reviews):
        return None
    # A commit's own date is its author's clock, so the time is that of the push. GitHub lists a branch's newest push first.
    pushes, _ = get(f"/repos/{repo}/activity?per_page=100&ref={quote('refs/heads/' + cast('str', branch['ref']), safe='')}")
    pushed = [cast("str", push["timestamp"]) for push in cast("list[Json]", pushes) if push["after"] == head]
    if not pushed:
        raise LookupError(f"{repo}#{number}: GitHub names no push of its newest commit")
    ready = [cast("str", event["created_at"]) for event in _pages(get, f"/repos/{repo}/issues/{number}/events")
             if event.get("event") == "ready_for_review"]
    return max(map(datetime.fromisoformat, [cast("str", pull["created_at"]), pushed[0], *ready]))


def waiting(get: Get, repos: Sequence[str], reviewer: str, without_review: Sequence[str]) -> list[Wait]:
    def pulls(repo: str) -> list[tuple[str, Json]]:
        return [(repo, pull) for pull in _pages(get, f"/repos/{repo}/pulls?state=open") if needs_review(pull, without_review)]

    def one(found: tuple[str, Json]) -> Wait | None:
        repo, pull = found
        since = waits_since(get, repo, pull, reviewer)
        return Wait(since, repo, cast("int", pull["number"]), cast("str", pull["title"]), cast("str", pull["html_url"])) if since else None

    with ThreadPoolExecutor(READERS) as pool:
        found = [pull for some in pool.map(pulls, repos) for pull in some]
        return sorted(wait for wait in pool.map(one, found) if wait)


def measure(get: Get, repos: Sequence[str], reviewer: str, without_review: Sequence[str], hours: int, check_id: str, bucket: str,
            publish: bool, now: datetime) -> list[Measurement]:
    waits = waiting(get, repos, reviewer, without_review)
    aged = [(wait, (now - wait.since).total_seconds() / 3600) for wait in waits]
    store_rows(check_id, [{"repo": wait.repo, "number": wait.number, "title": wait.title, "url": wait.url,
                           "since": wait.since.isoformat(), "hours": round(age, 1)} for wait, age in aged],
               bucket=bucket, now=now, publish=publish)
    late = [f"{wait.repo.partition('/')[2]}#{wait.number}" for wait, age in aged if age > hours]
    oldest = max(round(aged[0][1], 1), 0.0) if aged else 0.0
    detail = f"{len(late)} waited more than {hours} hours for a review: {', '.join(late[:10])}" if late else f"longest wait {oldest} hours"
    ended = datetime.now(timezone.utc)
    return [Measurement(key="oldest_hours", state="attention" if late else "ok", detail=detail, value=oldest,
                        observed_at=ended, max_age=MAX_AGE, final_at=now),
            Measurement(key="waiting", state="ok", detail=str(len(waits)), value=len(waits),
                        observed_at=ended, max_age=MAX_AGE, final_at=now)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.review_wait", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    add_arguments(parser, check_id="review-wait")
    _ = parser.add_argument("--org", required=True)
    _ = parser.add_argument("--reviewer", required=True, help="login of the App whose vote is the review")
    _ = parser.add_argument("--hours", type=int, required=True, help="the longest wait that is fine")
    _ = parser.add_argument("--leave-out", nargs="*", default=[], metavar="OWNER/NAME", help="repositories that are not read")
    _ = parser.add_argument("--without-review", nargs="*", default=[], metavar="LOGIN", help="authors whose changes need none")
    args = parser.parse_args(argv)
    now, check_id, bucket, publish = datetime.now(timezone.utc), cast("str", args.check_id), cast("str", args.bucket), cast("bool", args.publish)

    def work() -> list[Measurement]:
        token = required_env("GITHUB_TOKEN")
        repos = [name for name, archived in list_org_repos_archived_flags(cast("str", args.org), token).items()
                 if not archived and name not in cast("list[str]", args.leave_out)]
        return measure(lambda path: api_json("GET", path, token), repos, cast("str", args.reviewer),
                       cast("list[str]", args.without_review), cast("int", args.hours), check_id, bucket, publish, now)

    return run_check(check_id, work, label="Changes waiting for a review", expected=EXPECTED, bucket=bucket,
                     cadence_minutes=cast("int", args.cadence_minutes), grace_minutes=cast("int", args.grace_minutes), publish=publish)


if __name__ == "__main__":
    raise SystemExit(main())
