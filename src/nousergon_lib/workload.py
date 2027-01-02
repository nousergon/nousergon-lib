"""Keep four figures of the workload every day: what waits for a review, for the owner, for its merge, and what stays red.

    python -m nousergon_lib.workload --config FILE [--publish]

The config file is YAML (:class:`Config`)::

    check_id: workload
    bucket: example-bucket
    cadence_minutes: 1440
    grace_minutes: 120
    owner: acme
    label: ask:review
    reviewer: reviewer[bot]
    reader_sources: {asks: pull-asks, red: workflow-health}

================= ============================================== =========================================
figure            what its value counts                          needs attention
================= ============================================== =========================================
review_wait       hours that the longest wait for a review lasts over ``WAIT_HOURS``
owner_asks        what the owner can do now, by ``asks``         over ``ASKS``, or one older than ``ASK_AGE``
finished_unmerged pull requests approved for over ``UNMERGED_AGE`` over ``UNMERGED``
red_second_day    workflow files red since an earlier UTC day    any
================= ============================================== =========================================

A pull request waits from the moment that :mod:`nousergon_lib.review_request` gives until the reviewer answers,
or an App says after that moment that it gets no further review (``NO_REVIEW``).

The ``red`` check, :mod:`nousergon_lib.workflow_health`, grades the present and doesn't say since when a file is red. So
each run keeps its red files in ``ops/checks/<check id>/red.json`` with the time at which a run first saw them, and drops
those that recovered. What was green only between two runs counts as red all the time.

A figure that can't be read is an error and never zero. The record keeps the figures as the row of its UTC day, and each
detail names yesterday's. GitHub is only read, with GITHUB_TOKEN: pull requests, issues and contents.
"""

from __future__ import annotations

import argparse
import importlib
import os
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal, Protocol, cast
from urllib.parse import quote

from krepis.rehearsal import namespaced_key, rehearsal_token
from krepis.strict_config import json_document
from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints

from nousergon_lib import pull_asks
from nousergon_lib.check_settings import CheckSettings
from nousergon_lib.config_args import read_config
from nousergon_lib.fleet_check_result import STATUS_ERROR, failure_location, key_for
from nousergon_lib.github_http import GITHUB_API, api_json
from nousergon_lib.redline.approval import VOTES, approved, comments_of, reviews_of
from nousergon_lib.review_request import Get, Name, Sha, review_request
from nousergon_lib.run_check import DEFAULT_ROWS_NAME, Measurement, rows_key, run_check, store_rows

EXPECTED = ("review_wait", "owner_asks", "finished_unmerged", "red_second_day")
WAIT_HOURS = 6
ASKS = 5
ASK_AGE = timedelta(days=2)
UNMERGED_AGE = timedelta(days=2)
UNMERGED = 20
#: How old the other checks' records may be.
SOURCE_AGE = timedelta(hours=26)
#: How the App begins the comment that ends the reviews of a pull request.
NO_REVIEW = "This version gets no further review."
RED_NAME = "red"

CheckId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]+$")]


class Sources(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    asks: CheckId
    red: CheckId


class Config(CheckSettings):
    bucket: Name
    owner: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]+$")]
    label: Name
    reviewer: Name
    reader_sources: Sources


class _Body(Protocol):
    def read(self) -> bytes: ...
    def close(self) -> None: ...


class _S3(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> dict[str, _Body]: ...  # noqa: N803 - boto3's names


class _Head(BaseModel):
    sha: Sha


class _Pull(BaseModel):
    state: Literal["open", "closed"]
    draft: bool
    head: _Head


class _Ask(BaseModel):
    item: Name
    since: AwareDatetime | None
    starts: AwareDatetime | None
    done: AwareDatetime | None


class _Asks(BaseModel):
    generated_utc: AwareDatetime
    rows: list[_Ask]


class _Graded(BaseModel):
    origin: Name
    state: Literal["ok", "attention", "error"]


class _Grades(BaseModel):
    generated_utc: AwareDatetime
    rows: list[_Graded]


class _Red(BaseModel):
    origin: Name
    since: AwareDatetime


class _Reds(BaseModel):
    rows: list[_Red]


class _Record(BaseModel):
    """What a check published last, with its one day row."""

    status: str
    rows: list[dict[str, str | float]] = []


Result = tuple[bool, str, float, datetime]


def _stored(bucket: str, key: str) -> object | None:
    """The document at ``key``, or None where there never was one."""
    s3 = cast("_S3", importlib.import_module("boto3").client("s3"))
    try:
        with closing(s3.get_object(Bucket=bucket, Key=namespaced_key(key, rehearsal_token()))["Body"]) as body:
            return json_document(body.read().decode("utf-8"))
    except Exception as exc:
        if type(exc).__name__ == "NoSuchKey":
            return None
        raise


def _short(repo: str, number: int) -> str:
    return f"{repo.partition('/')[2]}#{number}"


def _age(since: datetime, now: datetime) -> str:
    hours = (now - since) / timedelta(hours=1)
    return f"{hours:.0f} h" if hours < 48 else f"{hours / 24:.0f} days"


def review_wait(get: Get, config: Config, now: datetime) -> Result:
    waiting: list[tuple[datetime, str]] = []
    for repo, number in pull_asks._pulls(get, config.owner, config.label):  # pyright: ignore[reportPrivateUsage] - the same search
        request = review_request(get, repo, number, config.label, config.reviewer)
        if request is None or request.verdict is not None:
            continue
        # Only an App's login has brackets, so nobody else can take a pull request off the count.
        ended = any(note.user is not None and note.user.login.endswith("[bot]") and note.body.startswith(NO_REVIEW)
                    and datetime.fromisoformat(note.created_at) >= request.asked
                    for note in comments_of(get, repo, number))
        if not ended:
            waiting.append((request.asked, _short(repo, number)))
    waiting.sort()
    hours = max((now - waiting[0][0]) / timedelta(hours=1), 0) if waiting else 0
    oldest = ", ".join(f"{name} {_age(since, now)}" for since, name in waiting[:3])
    return hours > WAIT_HOURS, f"{len(waiting)} wait for a review" + (f", longest {oldest}" if oldest else ""), round(hours, 1), now


def owner_asks(config: Config, now: datetime) -> Result:
    asks = _Asks.model_validate(_stored(config.bucket, rows_key(config.reader_sources.asks, DEFAULT_ROWS_NAME)))
    open_now = [ask for ask in asks.rows if ask.done is None and (ask.starts is None or ask.starts <= now)]
    oldest = min(((ask.since, ask.item) for ask in open_now if ask.since is not None), default=None)
    late = oldest is not None and now - oldest[0] > ASK_AGE
    detail = f"{len(open_now)} wait for the owner" + (f", oldest {oldest[1]} {_age(oldest[0], now)}" if oldest else "")
    return late or len(open_now) > ASKS, detail, len(open_now), asks.generated_utc


def _open_pulls(get: Get, owner: str, before: datetime) -> Iterator[tuple[str, int]]:
    """Open pull requests that are no drafts and not Dependabot's, made by then."""
    made = before.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = quote(f"user:{owner} is:pr is:open draft:false -author:app/dependabot created:<={made}", safe="")
    for item in pull_asks._found(get, query):  # pyright: ignore[reportPrivateUsage] - the one search that refuses partial lists
        hit = pull_asks._Hit.model_validate(item)  # pyright: ignore[reportPrivateUsage]
        yield hit.repository_url.removeprefix(f"{GITHUB_API}/repos/"), hit.number


def finished_unmerged(get: Get, config: Config, now: datetime) -> Result:
    finished: list[tuple[datetime, str]] = []
    for repo, number in _open_pulls(get, config.owner, now - UNMERGED_AGE):
        votes = [one for one in reviews_of(get, repo, number)
                 if one.user is not None and one.user.login == config.reviewer and one.state in VOTES]
        if not votes or votes[-1].submitted_at is None:
            continue
        at = datetime.fromisoformat(votes[-1].submitted_at)
        if now - at <= UNMERGED_AGE:
            continue
        pull = _Pull.model_validate(get(f"/repos/{repo}/pulls/{number}")[0])
        if pull.state == "open" and not pull.draft and approved(votes, pull.head.sha, config.reviewer):
            finished.append((at, _short(repo, number)))
    finished.sort()
    oldest = ", ".join(f"{name} {_age(at, now)}" for at, name in finished[:3])
    detail = f"{len(finished)} approved over {UNMERGED_AGE.days} days ago and not merged" + (f", oldest {oldest}" if oldest else "")
    return len(finished) > UNMERGED, detail, len(finished), now


def red_second_day(config: Config, now: datetime, publish: bool) -> Result:
    source = config.reader_sources.red
    # That check has no row for a repository it couldn't read, and then its status is an error.
    if _Record.model_validate(_stored(config.bucket, key_for(source))).status == STATUS_ERROR:
        raise ValueError("the red check could not read everything")
    grades = _Grades.model_validate(_stored(config.bucket, rows_key(source, DEFAULT_ROWS_NAME)))
    if now - grades.generated_utc > SOURCE_AGE:
        raise ValueError("the red check's rows are old")  # before they replace the list of this check
    last = _stored(config.bucket, rows_key(config.check_id, RED_NAME))
    since = {} if last is None else {red.origin: red.since for red in _Reds.model_validate(last).rows}
    red = {row.origin: since.get(row.origin, now) for row in grades.rows if row.state == "attention"}
    store_rows(config.check_id, [{"origin": origin, "since": at.isoformat()} for origin, at in sorted(red.items())],
               bucket=config.bucket, now=now, publish=publish, name=RED_NAME)
    old = sorted((at, origin) for origin, at in red.items() if at.astimezone(UTC).date() < now.astimezone(UTC).date())
    oldest = ", ".join(f"{origin} {_age(at, now)}" for at, origin in old[:3])
    detail = f"{len(old)} of {len(red)} red files since an earlier day" + (f", longest {oldest}" if oldest else "")
    return bool(old), detail, len(old), grades.generated_utc


def _yesterday(config: Config, now: datetime) -> Mapping[str, str | float]:
    """The figures of yesterday's row. None once a run of today replaced it."""
    last = _stored(config.bucket, key_for(config.check_id))
    day: date = now.astimezone(UTC).date() - timedelta(days=1)
    for row in [] if last is None else _Record.model_validate(last).rows:
        if row.get("day") == day.isoformat():
            return row
    return {}


def measure(config: Config, now: datetime, publish: bool) -> Iterator[Measurement]:
    def get(path: str) -> tuple[object, str]:
        token = os.environ["GITHUB_TOKEN"]
        if not token.strip():
            raise ValueError("missing token")
        return api_json("GET", path, token)

    figures: dict[str, Callable[[], Result]] = {
        "review_wait": lambda: review_wait(get, config, now),
        "owner_asks": lambda: owner_asks(config, now),
        "finished_unmerged": lambda: finished_unmerged(get, config, now),
        "red_second_day": lambda: red_second_day(config, now, publish),
    }
    yesterday = _yesterday(config, now)
    for key, figure in figures.items():
        try:
            over, detail, value, observed = figure()
        except Exception as exc:  # noqa: BLE001 - one figure that can't be read doesn't take the others with it
            yield Measurement(key=key, state="unknown", detail=f"could not be read: {failure_location(exc)}",
                              observed_at=now, max_age=SOURCE_AGE, final_at=now)
            continue
        before = yesterday.get(key)
        yield Measurement(key=key, state="attention" if over else "ok", value=value, observed_at=observed,
                          detail=detail if before is None else f"{detail}; yesterday: {float(before):g}",
                          max_age=SOURCE_AGE, final_at=min(observed, now))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.workload", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    read = read_config(parser, argv, Config, Sources, component="workload")
    if read is None:
        return 1
    config, publish = read
    now = datetime.now(UTC)
    return run_check(config.check_id, lambda: measure(config, now, publish), label="Workload", expected=EXPECTED,
                     bucket=config.bucket, cadence_minutes=config.cadence_minutes, grace_minutes=config.grace_minutes,
                     publish=publish)


if __name__ == "__main__":
    raise SystemExit(main())
