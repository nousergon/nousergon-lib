"""How long changes wait for a review, for the owner and for their merge, and what stays red, with yesterday's figures.

    python -m nousergon_lib.workload --config FILE [--publish]

Read GitHub with GITHUB_TOKEN. This check never writes to GitHub. Without ``--publish`` print the record and the day rows
and store nothing.
The config file is YAML (:class:`Config`)::

    check_id: workload
    bucket: example-bucket
    cadence_minutes: 1440
    grace_minutes: 360
    owner: acme
    label: review:example
    reviewer: example-reviewer[bot]
    reader_sources: {asks: pull-asks, red: workflow-health}

Each measurement's value is the day's figure:

- ``review_wait``: hours since the head commit's date, for the pull request that waits longest for the reviewer.
- ``owner_asks``: how many rows of :mod:`nousergon_lib.pull_asks` the owner can do now.
- ``finished_unmerged``: pull requests whose head the reviewer approved over two days ago and that are still open.
- ``red_second_day``: findings of :mod:`nousergon_lib.workflow_health` that are red for a day or longer. A finding says since
  when in ``red_since``. That check doesn't write it yet, so a red finding makes this ``unknown``.

Each run with ``--publish`` that measured something also replaces ``ops/checks/<check id>/rows.json`` with the day rows of
yesterday and today: the record has only the newest run's row, and a second run in a day would lose yesterday's. A figure
that the later run couldn't measure keeps its value of earlier that day.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from urllib.parse import quote

from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints

from nousergon_lib.check_settings import CheckSettings
from nousergon_lib.config_args import read_config
from nousergon_lib.fleet_check_result import STATUS_ERROR, failure_location
from nousergon_lib.gates.closes_when import read_latest
from nousergon_lib.github_http import GITHUB_API, api_json
from nousergon_lib.pull_asks import (
    MAX_AGE,
    REPOSITORY,
    _Account,  # pyright: ignore[reportPrivateUsage] - the same search as that check's
    _document,  # pyright: ignore[reportPrivateUsage] - the same file as that check's
    _found,  # pyright: ignore[reportPrivateUsage] - the same search as that check's
    _Head,  # pyright: ignore[reportPrivateUsage] - the same answer as that check's
    _Hit,  # pyright: ignore[reportPrivateUsage] - the same search as that check's
)
from nousergon_lib.redline.approval import VOTES, approved, comments_of, reviews_of
from nousergon_lib.run_check import CLOCK_SKEW, Measurement, day_row, run_check, store_rows

REVIEW_HOURS = 6
ASKS = 5
ASK_AGE = timedelta(days=2)
FINISHED = 20
FINISHED_AGE = timedelta(days=2)
RED_AGE = timedelta(hours=24)
#: In the comment with which the reviewer says that it won't review a pull request again.
NO_REVIEW = "no further review"

CheckId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]+$")]
#: State, value and detail of one measurement.
Graded = tuple[Literal["ok", "attention", "unknown"], float | None, str]
Days = list[dict[str, str | float]]


class Sources(BaseModel):
    """The checks whose records this one reads."""

    model_config = ConfigDict(extra="forbid", strict=True)

    asks: CheckId
    red: CheckId


class Config(CheckSettings):
    """The operator's config file."""

    bucket: Annotated[str, StringConstraints(min_length=1)]
    owner: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]+$")]
    label: Annotated[str, StringConstraints(pattern=r'^[^"\s][^"\r\n]*$')]
    reviewer: Annotated[str, StringConstraints(pattern=r"^\S+$")]
    reader_sources: Sources


class _Pull(BaseModel):
    state: Literal["open", "closed"]
    draft: bool
    head: _Head


class _Signed(BaseModel):
    date: AwareDatetime


class _Written(BaseModel):
    committer: _Signed


class _Commit(BaseModel):
    commit: _Written


class _Ask(BaseModel):
    since: AwareDatetime | None
    starts: AwareDatetime | None
    done: AwareDatetime | None


class _Asks(BaseModel):
    generated_utc: AwareDatetime
    rows: list[_Ask]


class _Finding(BaseModel):
    detail: str
    red_since: AwareDatetime | None = None


class _Red(BaseModel):
    status: str
    ran_at: AwareDatetime
    valid_until: AwareDatetime
    findings: list[_Finding]


class _History(BaseModel):
    rows: Days


def _get(path: str) -> tuple[object, str]:
    token = os.environ["GITHUB_TOKEN"]
    if not token.strip():
        raise ValueError("missing token")
    return api_json("GET", path, token)


def _age(at: datetime, now: datetime) -> timedelta:
    if at - now > CLOCK_SKEW:
        raise ValueError("a date in the future")  # would read as recent for as long as it lies ahead
    return now - at


def _open_pulls(owner: str, terms: str) -> Iterator[tuple[str, int, str]]:
    """Repository, number and head of each open pull request that is no draft."""
    account = _Account.model_validate(_get(f"/users/{owner}")[0])
    qualifier = "org" if account.type == "Organization" else "user"
    query = quote(f"{qualifier}:{owner} is:pr is:open draft:false {terms}", safe="")
    hits = [_Hit.model_validate(item) for item in _found(_get, query)]
    if len({(hit.repository_url, hit.number) for hit in hits}) != len(hits):
        raise ValueError("repeated search hit")
    for hit in hits:
        repo = hit.repository_url.removeprefix(f"{GITHUB_API}/repos/")
        if not REPOSITORY.fullmatch(repo):
            raise ValueError("unexpected search hit")
        pull = _Pull.model_validate(_get(f"/repos/{repo}/pulls/{hit.number}")[0])
        if pull.state == "open" and not pull.draft:  # the search can lag behind
            yield repo, hit.number, pull.head.sha


def _oldest(waits: list[tuple[timedelta, str]]) -> str:
    return "".join(f"; {item} {wait / timedelta(hours=1):.1f} hours" for wait, item in sorted(waits, reverse=True)[:3])


def _review_wait(config: Config, now: datetime) -> Graded:
    waits: list[tuple[timedelta, str]] = []
    for repo, number, head in _open_pulls(config.owner, f'label:"{config.label}"'):
        if any(one.user and one.user.login == config.reviewer and one.commit_id == head and one.state != "DISMISSED"
               for one in reviews_of(_get, repo, number)):
            continue
        if any(one.user and one.user.login == config.reviewer and NO_REVIEW in one.body.lower()
               for one in comments_of(_get, repo, number)):
            continue
        commit = _Commit.model_validate(_get(f"/repos/{repo}/commits/{head}")[0]).commit
        waits.append((_age(commit.committer.date, now), f"{repo.partition('/')[2]}#{number}"))
    hours = max((wait for wait, _ in waits), default=timedelta()) / timedelta(hours=1)
    return "attention" if hours > REVIEW_HOURS else "ok", round(hours, 1), f"{len(waits)} wait for a review{_oldest(waits)}"


def _owner_asks(config: Config, now: datetime) -> Graded:
    asks = _Asks.model_validate(_document(config.bucket, config.reader_sources.asks))
    if _age(asks.generated_utc, now) > MAX_AGE:
        raise ValueError("old asks")
    # The list also shows what was finished since yesterday and what can only be done later.
    rows = [row for row in asks.rows if row.done is None and (row.starts is None or row.starts <= now)]
    since = [row.since for row in rows if row.since is not None]
    detail = f"{len(rows)} wait for the owner"
    if since:
        detail += f", the oldest since {min(since).isoformat()}"
    undated = len(rows) - len(since)
    if undated:
        detail += f", {undated} without a date"  # as in pull_asks, such a row counts as late
    late = undated or any(_age(at, now) > ASK_AGE for at in since)
    return "attention" if late or len(rows) > ASKS else "ok", float(len(rows)), detail


def _finished_unmerged(config: Config, now: datetime) -> Graded:
    waits: list[tuple[timedelta, str]] = []
    for repo, number, head in _open_pulls(config.owner, "-author:app/dependabot"):
        reviews = list(reviews_of(_get, repo, number))
        if not approved(reviews, head, config.reviewer):
            continue
        at = [one.submitted_at for one in reviews if one.user and one.user.login == config.reviewer and one.state in VOTES][-1]
        if at is None:
            raise ValueError("an approval without a time")
        age = _age(datetime.fromisoformat(at), now)
        if age > FINISHED_AGE:
            waits.append((age, f"{repo.partition('/')[2]}#{number}"))
    return ("attention" if len(waits) > FINISHED else "ok", float(len(waits)),
            f"{len(waits)} approved over {FINISHED_AGE.days} days ago and not merged{_oldest(waits)}")


def _red_second_day(config: Config, now: datetime) -> Graded:
    s3: object = importlib.import_module("boto3").client("s3")
    record = _Red.model_validate(read_latest(config.reader_sources.red, s3=s3, bucket=config.bucket))
    _ = _age(record.ran_at, now)
    if record.valid_until < now:
        raise ValueError("old record")
    if record.status == STATUS_ERROR:
        return "unknown", None, "the red check could not measure everything"
    # workflow_health writes "<file> red: <reason>" into its repository's finding.
    red = [one for one in record.findings if one.red_since or " red: " in one.detail]
    since = [one.red_since for one in red if one.red_since]
    if len(since) != len(red):
        return "unknown", None, f"the red check does not report since when {len(red) - len(since)} of {len(red)} are red"
    count = sum(_age(at, now) >= RED_AGE for at in since)
    return "attention" if count else "ok", float(count), f"{count} red for {RED_AGE / timedelta(hours=1):.0f} hours or longer"


MEASURES: dict[str, Callable[[Config, datetime], Graded]] = {
    "review_wait": _review_wait, "owner_asks": _owner_asks, "finished_unmerged": _finished_unmerged,
    "red_second_day": _red_second_day,
}


def _history(config: Config) -> Days:
    """The stored day rows. A file that can't be parsed counts as none: it would otherwise stop every later run too."""
    try:
        return _History.model_validate(_document(config.bucket, config.check_id)).rows
    except ValueError:
        return []
    except Exception as exc:
        if type(exc).__name__ == "NoSuchKey":  # the first run
            return []
        raise


def _row(history: Days, at: datetime) -> dict[str, str | float]:
    """The stored row of that UTC day, empty when there is none."""
    for row in history:
        if row.get("day") == at.date().isoformat():
            return row
    return {}


def measure(config: Config, now: datetime, history: Days) -> Iterator[Measurement]:
    """The four measurements. Fills ``history`` with the stored day rows."""
    history += _history(config)
    yesterday = _row(history, now - timedelta(days=1))
    for key, grade in MEASURES.items():
        try:
            state, value, detail = grade(config, now)
        except Exception as exc:  # noqa: BLE001 - one bad answer stays in its own measurement
            state, value, detail = "unknown", None, f"could not be read: {failure_location(exc)}"
        before = yesterday.get(key)
        if isinstance(before, float):
            detail += f"; yesterday: {before:g}"
        yield Measurement(key=key, state=state, value=value, detail=detail, observed_at=now, final_at=now,
                          max_age=timedelta(minutes=config.cadence_minutes))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.workload", description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    loaded = read_config(parser, argv, Config, Sources, component="workload")
    if loaded is None:
        return 1
    config, publish = loaded
    now = datetime.now(UTC)  # before run_check starts, which refuses an ok that became final later
    history: Days = []
    measured: list[Measurement] = []

    def run() -> list[Measurement]:
        measured.extend(measure(config, now, history))
        return measured

    code = run_check(config.check_id, run, label="Workload", expected=tuple(MEASURES), bucket=config.bucket,
                     cadence_minutes=config.cadence_minutes, grace_minutes=config.grace_minutes, publish=publish)
    row = day_row(measured, tuple(MEASURES), now, now)
    if row is not None:
        yesterday = _row(history, now - timedelta(days=1))
        rows = [*([yesterday] if yesterday else []), {**_row(history, now), **row}]
        try:
            store_rows(config.check_id, rows, bucket=config.bucket, now=now, publish=publish)
        except Exception as exc:  # noqa: BLE001 - the verdicts are published; the exit status says the run failed
            print(json.dumps({"component": config.check_id, "step": "rows", "status": "error",
                              "reason": failure_location(exc)}), flush=True)
            return 1
    return code


if __name__ == "__main__":
    sys.exit(main())
