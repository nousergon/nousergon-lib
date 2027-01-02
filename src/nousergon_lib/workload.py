"""Measure what waits at GitHub: the longest wait for a review, and what is approved and not merged.

    python -m nousergon_lib.workload --config FILE [--publish]

The config file is YAML (:class:`Config`)::

    check_id: workload
    bucket: example-bucket
    cadence_minutes: 1440
    grace_minutes: 120
    owner: acme
    label: ask:review
    reviewer: reviewer[bot]

``review_wait`` is the age in hours of the oldest request that the reviewer hasn't answered, as
:mod:`nousergon_lib.review_request` reads it. A request ends too when an App says, after it was made, that the version
gets no further review (``NO_REVIEW``). Over ``WAIT_HOURS`` needs attention.

``finished_unmerged`` counts the open pull requests whose newest commit the reviewer approved over ``UNMERGED_AGE`` ago.
Over ``UNMERGED`` needs attention. Drafts and those of Dependabot don't count.

What can't be read completely makes its own figure unknown, never zero, and leaves the other alone. GitHub is only
read, with GITHUB_TOKEN: pull requests, issues and contents.
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, StrictBool, StringConstraints

from nousergon_lib.check_settings import CheckSettings
from nousergon_lib.config_args import read_config
from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.github_http import api_json
from nousergon_lib.pull_asks import (
    _item,  # pyright: ignore[reportPrivateUsage]
    _pulls,  # pyright: ignore[reportPrivateUsage] - the one search that refuses partial lists
)
from nousergon_lib.redline.approval import VOTES, approved, comments_of, reviews_of
from nousergon_lib.review_request import Get, Name, Sha, review_request
from nousergon_lib.run_check import Measurement, run_check

WAIT_HOURS = 6
UNMERGED_AGE = timedelta(hours=48)
UNMERGED = 20
#: How the App begins the comment that ends the reviews of a pull request.
NO_REVIEW = "This version gets no further review."
#: A run that takes longer says nothing about now.
MAX_AGE = timedelta(hours=2)


class Config(CheckSettings):
    bucket: Name
    owner: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]+$")]
    label: Name
    reviewer: Name


class _Head(BaseModel):
    sha: Sha


class _Pull(BaseModel):
    state: Literal["open", "closed"]
    draft: StrictBool
    head: _Head


#: The figure, whether it needs attention, and what it says.
Result = tuple[float, bool, str]


def _past(at: datetime) -> datetime:
    """The time, if it can be true. What happened while this ran is later than the start of the run, but not than now."""
    if at > datetime.now(UTC):
        raise ValueError("a time in the future")
    return at


def _oldest(found: list[tuple[timedelta, str]]) -> str:
    return ", ".join(f"{item} {age / timedelta(hours=1):.0f} h" for age, item in sorted(found, reverse=True)[:3])


def review_wait(get: Get, config: Config, now: datetime) -> Result:
    waiting: list[tuple[timedelta, str]] = []
    for repo, number in _pulls(get, config.owner, f'label:"{config.label}"'):
        request = review_request(get, repo, number, config.label, config.reviewer)
        if request is None:
            continue
        asked, _ = _past(request.asked), _past(request.at)
        if request.verdict is not None:
            continue
        # Only the login of an App has brackets, so nobody else can take a request off the count.
        ended = [_past(datetime.fromisoformat(note.created_at)) for note in comments_of(get, repo, number)
                 if note.user is not None and note.user.login.endswith("[bot]") and note.body.startswith(NO_REVIEW)]
        if not any(at >= asked for at in ended):
            waiting.append((max(now - asked, timedelta(0)), _item(repo, number)))
    hours = max(waiting)[0] / timedelta(hours=1) if waiting else 0.0
    detail = f"{len(waiting)} wait for a review" + (f", longest {_oldest(waiting)}" if waiting else "")
    return round(hours, 1), hours > WAIT_HOURS, detail


def finished_unmerged(get: Get, config: Config, now: datetime) -> Result:
    def read(repo: str, number: int) -> _Pull:
        return _Pull.model_validate(get(f"/repos/{repo}/pulls/{number}")[0])

    finished: list[tuple[timedelta, str]] = []
    for repo, number in _pulls(get, config.owner, "draft:false -author:app/dependabot"):
        head = read(repo, number).head.sha
        reviews = list(reviews_of(get, repo, number))
        if not approved(reviews, head, config.reviewer):
            continue
        at = [one.submitted_at for one in reviews
              if one.user is not None and one.user.login == config.reviewer and one.state in VOTES][-1]
        if at is None:
            raise ValueError("an approval without a time")
        age = now - _past(datetime.fromisoformat(at))
        if age <= UNMERGED_AGE:
            continue
        pull = read(repo, number)
        if pull.head.sha != head:
            raise ValueError("a new commit came while this was read")
        if pull.state == "open" and not pull.draft:
            finished.append((age, _item(repo, number)))
    detail = (f"{len(finished)} approved over {UNMERGED_AGE / timedelta(hours=1):.0f} h ago and not merged"
              + (f", oldest {_oldest(finished)}" if finished else ""))
    return len(finished), len(finished) > UNMERGED, detail


FIGURES: dict[str, Callable[[Get, Config, datetime], Result]] = {
    "review_wait": review_wait, "finished_unmerged": finished_unmerged,
}


def measure(config: Config, now: datetime) -> Iterator[Measurement]:
    def get(path: str) -> tuple[object, str]:
        token = os.environ["GITHUB_TOKEN"]
        if not token.strip():
            raise ValueError("missing token")
        return api_json("GET", path, token)

    for key, figure in FIGURES.items():
        try:
            value, attention, detail = figure(get, config, now)
        except Exception as exc:  # noqa: BLE001 - one figure that can't be read doesn't take the other with it
            print(json.dumps({"component": config.check_id, "step": key, "status": "error",
                              "reason": failure_location(exc)}), flush=True)
            yield Measurement(key=key, state="unknown", detail="GitHub could not be read completely",
                              observed_at=now, max_age=MAX_AGE, final_at=now)
            continue
        yield Measurement(key=key, state="attention" if attention else "ok", value=value, detail=detail,
                          observed_at=now, max_age=MAX_AGE, final_at=now)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.workload", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    read = read_config(parser, argv, Config, component="workload")
    if read is None:
        return 1
    config, publish = read
    now = datetime.now(UTC)
    return run_check(config.check_id, lambda: measure(config, now), label="Workload", expected=tuple(FIGURES),
                     bucket=config.bucket, cadence_minutes=config.cadence_minutes, grace_minutes=config.grace_minutes,
                     publish=publish)


if __name__ == "__main__":
    raise SystemExit(main())
