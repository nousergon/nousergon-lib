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
red_second_day    workflow files red today and yesterday (UTC)    any
================= ============================================== =========================================

A pull request waits from the moment that :mod:`nousergon_lib.review_request` gives until the reviewer answers,
or an App says after that moment that it gets no further review (``NO_REVIEW``).

The ``red`` check, :mod:`nousergon_lib.workflow_health`, grades the present and doesn't say since when a file is red. So
each run keeps the day's figures and red files in ``ops/checks/<check id>/<weekday>.json``, and compares with the file of
the day before, which no run of today writes. Without
yesterday's list, as on the first day, ``red_second_day`` is an error.

A figure that can't be read is an error and never zero. Each detail names yesterday's. GitHub is only
read, with GITHUB_TOKEN: pull requests, issues and contents.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, Protocol, TypeVar, cast

from krepis.rehearsal import namespaced_key, rehearsal_token
from krepis.strict_config import json_document
from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints

from nousergon_lib.check_settings import CheckSettings
from nousergon_lib.config_args import read_config
from nousergon_lib.fleet_check_result import STATUS_ERROR, failure_location, key_for
from nousergon_lib.github_http import api_json
from nousergon_lib.pull_asks import (
    _item,  # pyright: ignore[reportPrivateUsage]
    _pulls,  # pyright: ignore[reportPrivateUsage] - the one search that refuses partial lists
)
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
#: The rows of a check and its record are of one run only if their times are this close.
ONE_RUN = timedelta(minutes=5)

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


class _Day(BaseModel):
    """One day as its runs found it: a later run adds to what an earlier one read."""

    figures: dict[str, float] = {}
    #: None while no run could read them.
    red: list[str] | None = None


class _Days(BaseModel):
    generated_utc: AwareDatetime
    rows: tuple[_Day]


class _Record(BaseModel):
    status: str
    ran_at: AwareDatetime


Rows = TypeVar("Rows", _Asks, _Grades)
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


def _rows(bucket: str, source: str, model: type[Rows]) -> Rows:
    """The rows of a check's last run. One that failed leaves those of the run before, or only a part of its own."""
    record = _Record.model_validate(_stored(bucket, key_for(source)))
    rows = model.model_validate(_stored(bucket, rows_key(source, DEFAULT_ROWS_NAME)))
    if record.status == STATUS_ERROR or abs(record.ran_at - rows.generated_utc) > ONE_RUN:
        raise ValueError("the last run of the other check was not complete")
    return rows


def _day(config: Config, day: datetime) -> _Day | None:
    """What the runs of that day found, or None without any. A week later its file holds another day."""
    last = _stored(config.bucket, rows_key(config.check_id, _name(day)))
    kept = None if last is None else _Days.model_validate(last)
    return kept.rows[0] if kept and kept.generated_utc.astimezone(UTC).date() == day.date() else None


def _name(day: datetime) -> str:
    return ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")[day.weekday()]


def _age(since: datetime, now: datetime) -> str:
    hours = (now - since) / timedelta(hours=1)
    return f"{hours:.0f} h" if hours < 48 else f"{hours / 24:.0f} days"


def review_wait(get: Get, config: Config, now: datetime) -> Result:
    waiting: list[tuple[datetime, str]] = []
    for repo, number in _pulls(get, config.owner, f'label:"{config.label}"'):
        request = review_request(get, repo, number, config.label, config.reviewer)
        if request is None or request.verdict is not None:
            continue
        # Only an App's login has brackets, so nobody else can take a pull request off the count.
        ended = any(note.user is not None and note.user.login.endswith("[bot]") and note.body.startswith(NO_REVIEW)
                    and datetime.fromisoformat(note.created_at) >= request.asked
                    for note in comments_of(get, repo, number))
        if not ended:
            waiting.append((request.asked, _item(repo, number)))
    waiting.sort()
    hours = max((now - waiting[0][0]) / timedelta(hours=1), 0) if waiting else 0
    oldest = ", ".join(f"{name} {_age(since, now)}" for since, name in waiting[:3])
    return hours > WAIT_HOURS, f"{len(waiting)} wait for a review" + (f", longest {oldest}" if oldest else ""), round(hours, 1), now


def owner_asks(config: Config, now: datetime) -> Result:
    asks = _rows(config.bucket, config.reader_sources.asks, _Asks)
    open_now = [ask for ask in asks.rows if ask.done is None and (ask.starts is None or ask.starts <= now)]
    oldest = min(((ask.since, ask.item) for ask in open_now if ask.since is not None), default=None)
    late = oldest is not None and now - oldest[0] > ASK_AGE
    detail = f"{len(open_now)} wait for the owner" + (f", oldest {oldest[1]} {_age(oldest[0], now)}" if oldest else "")
    return late or len(open_now) > ASKS, detail, len(open_now), asks.generated_utc


def finished_unmerged(get: Get, config: Config, now: datetime) -> Result:
    finished: list[tuple[datetime, str]] = []
    made = (now - UNMERGED_AGE).strftime("%Y-%m-%dT%H:%M:%SZ")
    for repo, number in _pulls(get, config.owner, f"draft:false -author:app/dependabot created:<={made}"):
        votes = [one for one in reviews_of(get, repo, number)
                 if one.user is not None and one.user.login == config.reviewer and one.state in VOTES]
        if not votes or votes[-1].submitted_at is None:
            continue
        at = datetime.fromisoformat(votes[-1].submitted_at)
        if now - at <= UNMERGED_AGE:
            continue
        pull = _Pull.model_validate(get(f"/repos/{repo}/pulls/{number}")[0])
        if pull.state == "open" and not pull.draft and approved(votes, pull.head.sha, config.reviewer):
            finished.append((at, _item(repo, number)))
    finished.sort()
    oldest = ", ".join(f"{name} {_age(at, now)}" for at, name in finished[:3])
    detail = f"{len(finished)} approved over {UNMERGED_AGE.days} days ago and not merged" + (f", oldest {oldest}" if oldest else "")
    return len(finished) > UNMERGED, detail, len(finished), now


def red_second_day(config: Config, yesterday: _Day | None, today: _Day) -> Result:
    grades = _rows(config.bucket, config.reader_sources.red, _Grades)
    red = {row.origin for row in grades.rows if row.state == "attention"}
    today.red = sorted(red)
    if yesterday is None or yesterday.red is None:
        raise ValueError("no list of yesterday")
    again = sorted(red.intersection(yesterday.red))
    detail = f"{len(again)} of {len(red)} red files were red yesterday" + (f": {', '.join(again[:3])}" if again else "")
    return bool(again), detail, len(again), grades.generated_utc


def measure(config: Config, now: datetime, today: _Day) -> Iterator[Measurement]:
    """The four figures, which it also writes into ``today``."""
    def get(path: str) -> tuple[object, str]:
        token = os.environ["GITHUB_TOKEN"]
        if not token.strip():
            raise ValueError("missing token")
        return api_json("GET", path, token)

    yesterday = missed = None
    try:
        yesterday = _day(config, now - timedelta(days=1))
    except Exception as exc:  # noqa: BLE001 - today's figures stand without it
        missed = f"yesterday could not be read: {failure_location(exc)}"
    figures: dict[str, Callable[[], Result]] = {
        "review_wait": lambda: review_wait(get, config, now),
        "owner_asks": lambda: owner_asks(config, now),
        "finished_unmerged": lambda: finished_unmerged(get, config, now),
        "red_second_day": lambda: red_second_day(config, yesterday, today),
    }
    for key, figure in figures.items():
        try:
            over, detail, value, observed = figure()
        except Exception as exc:  # noqa: BLE001 - one figure that can't be read doesn't take the others with it
            yield Measurement(key=key, state="unknown", detail=f"could not be read: {failure_location(exc)}",
                              observed_at=now, max_age=SOURCE_AGE, final_at=now)
            continue
        today.figures[key] = value
        last = yesterday.figures.get(key) if yesterday else None
        said = missed if last is None else f"yesterday: {last:g}"
        yield Measurement(key=key, state="attention" if over else "ok", value=value, observed_at=observed,
                          detail=f"{detail}; {said}" if said else detail,
                          max_age=SOURCE_AGE, final_at=min(observed, now))


def _keep(config: Config, now: datetime, today: _Day, publish: bool) -> None:
    """Add what this run read to what the day's earlier runs did."""
    try:
        earlier = _day(config, now) or _Day()
    except ValueError:  # not a list of ours, and it would stop every later run
        earlier = _Day()
    red = None if today.red is None and earlier.red is None else sorted({*(today.red or ()), *(earlier.red or ())})
    day = _Day(figures=earlier.figures | today.figures, red=red)
    store_rows(config.check_id, [day.model_dump()], bucket=config.bucket, now=now, publish=publish, name=_name(now))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.workload", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    read = read_config(parser, argv, Config, Sources, component="workload")
    if read is None:
        return 1
    config, publish = read
    now = datetime.now(UTC)
    today = _Day()
    code = run_check(config.check_id, lambda: measure(config, now, today), label="Workload", expected=EXPECTED,
                     bucket=config.bucket, cadence_minutes=config.cadence_minutes, grace_minutes=config.grace_minutes,
                     publish=publish)
    try:
        _keep(config, now, today, publish)
    except Exception as exc:  # noqa: BLE001 - the figures are published; the exit status says the run failed
        print(json.dumps({"component": config.check_id, "step": "day", "status": "error",
                          "reason": failure_location(exc)}), flush=True)
        return 1
    return code


if __name__ == "__main__":
    raise SystemExit(main())
