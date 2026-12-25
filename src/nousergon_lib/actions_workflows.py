"""Measure the GitHub Actions minutes of an organization's private repositories, by repository and workflow.

:mod:`nousergon_lib.actions_billing` reads GitHub's billing report, which has no workflow in it and
needs days of repository snapshots before it can grade anything. This check counts the minutes from
the workflow runs themselves, so it can say on the day which repository and which workflow used them,
and whether a target such as "repository X at or under N minutes a day" held.

Each run lists the organization's repositories and measures every one that is not public (private
and internal ones are billed; public ones run free and are skipped) over two windows:

* the **settled day**: the newest UTC day that ended at least ``--settle-hours`` ago (default 6), so
  yesterday from 06:00 UTC and the day before until then, and
* **today** so far, up to the moment the run noted before it started reading.

For each window it lists the workflow runs created in it (``created=START..END``), then every job of
every run with ``filter=all``, which takes in the jobs of every attempt. A job's minutes are
``ceil((completed_at - started_at) / 60 s)``, as GitHub rounds each job up to a whole minute, when it
ran on a GitHub-hosted runner. A job is self-hosted, and skipped, when one of its ``labels`` is
``self-hosted`` or its ``runner_name`` or ``runner_group_name`` says ``self-hosted``. A self-hosted
runner chosen only by a custom label, in a group not named so, is counted as hosted: that errs high,
never low. Minutes are counted at face value: GitHub's included monthly allowance is not taken off,
and larger, Windows and macOS runners are not weighted. A completed job whose end is before its start
counts 0 minutes, and the detail says how many there were.

Today counts every job only up to the cutoff, the time the run noted: a job still running counts its
minutes so far, so the pace is current, and one that finished after the cutoff stops there. In the
settled day a job not finished, running or still queued, is not counted, and the day is ``unknown``,
with no total in its detail, while any is left. A finished job that never started counts nothing.
Only a run whose every job completed by the cutoff is cached. Minutes belong to the day the run was created: a run started just before
midnight counts entirely on that day. A re-run keeps its run's creation time, so a re-run of a run of
the settled day made before the settle time is counted there; a re-run made later, or of an older run,
is not seen.

GitHub answers at most 1,000 runs for one query, so a window whose query reports ``total_count`` at
or over 1,000 is split in half, again and again, down to one second. A sequence of pages is trusted
only when every page reports the same ``total_count`` and the items received are exactly that many;
the items are then counted once each by id, as a re-run can list a job again. Anything else, an HTTP
or network failure, or an answer of the wrong shape makes that repository's figures **unknown**,
never zero, and with it the window's total. Unknown never grades ``ok``. What was counted is still a
lower bound: a day, a repository or today's pace whose counted minutes are already over the cap grades
``attention``, as no unread minute can bring it back under. Such a day is not stored as final.

**Completeness.** The count of private and internal repositories listed is compared with the
organization's own count of private repositories (``total_private_repos``, else
``owned_private_repos``, from ``GET /orgs/{org}``). Fewer listed means some are hidden from the token:
the totals are ``unknown`` and the finding names the gap. When GitHub gives neither count, the details
say that completeness was not checked.

**Requests.** The token is shared with other checks, so each run spends as little as it can:

* the minutes of each completed run are kept in the state directory, by repository, run id,
  attempt and ``updated_at``, and such a run's jobs are not read again; a re-run changes the key;
* once the settled day is graded, its figures are stored, and later runs reuse them without reading;
* before each request the ``x-ratelimit-remaining`` of the last answer is checked. Below
  :data:`RATE_MARGIN`, reading stops, and every repository not read is ``unknown``, never zero.

Cached runs and stored days older than :data:`CACHE_DAYS` days are dropped.

This module declares what must be measured and measures it; the verdict, the record and the exit
status come from :func:`nousergon_lib.run_check.run_check`. The keys:

* ``day:DATE``, the settled day: its total minutes against ``--daily-cap``. ``attention`` over it,
  else ``ok``. If any repository is unknown, repositories are hidden, or a job is unfinished, it is
  ``attention`` when the minutes counted are already over the cap, else ``unknown``.
* ``today``: today's minutes so far times ``1440 / minutes elapsed in the UTC day``, against the cap,
  ``attention`` when that projection is over it. In the first hour nothing is projected: ``ok`` with
  the minutes so far, saying so, unless they are already over the cap.
* ``repo:NAME`` for each ``--repo-cap NAME=N``: that repository's settled-day minutes against ``N``.
  ``unknown`` when it is not a non-public repository of the organization that the token can see, was
  not measured that day, or has a job unfinished while its minutes counted are not over ``N``.

The record's day row holds ``today``: the minutes so far today. It is left out when the run started
on a later UTC day than the one measured. The full figures are in two detail documents,
``ops/checks/<check id>/days/DATE.json`` for the settled day and ``ops/checks/<check id>/today.json``,
with the minutes and run counts per repository and per workflow (keyed by its file path, named by its
run name), largest first. With ``--usd-per-minute`` (GitHub's Linux per-minute rate, which the
configuration supplies; nothing is assumed) the documents and the findings carry dollars beside
minutes, at that one rate.

With ``--alerts``, a ``today`` in ``attention`` pages once per UTC day through :mod:`krepis.alerts`
(``dedup_key`` and ``identity_key`` ``actions-workflows:over:DATE``, a day's window). The days paged
are kept in the state directory, so a day is paged once across runs. A day is recorded only when the
result says a channel delivered the page; a publish that raised or reached no channel is tried again
by the next run.

``--publish`` needs a state directory: ``--state-dir``, or ``$STATE_DIRECTORY``, which systemd sets.
Without ``--publish`` it is a dry run: it may read the state directory, but the documents and the
record are printed, nothing is written, no state is changed and nothing is paged.

``python -m nousergon_lib.actions_workflows --help`` lists the arguments. It reads
``GITHUB_BILLING_TOKEN``: a token that can list all the organization's repositories and read their
Actions, which for a fine-grained token is *Actions: read* and *Metadata: read* on all repositories.
"""

from __future__ import annotations

import argparse
import http.client
import importlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal, NoReturn, Protocol, TypeVar, cast

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

from nousergon_lib import rehearsal
from nousergon_lib.fleet_check_result import CHECKS_PREFIX
from nousergon_lib.github_http import GitHubRateLimitFault, api_request, safe_urlopen
from nousergon_lib.github_repos import org_repos
from nousergon_lib.required_env import required_env
from nousergon_lib.run_check import Measurement, add_arguments, run_check

TOKEN_ENV = "GITHUB_BILLING_TOKEN"  # noqa: S105 - an env var NAME, not a secret

#: GitHub answers at most this many runs for one query.
RUNS_CEILING = 1000

PER_PAGE = 100

#: A run that takes longer than this grades old figures.
MAX_AGE = timedelta(hours=1)

#: Before this much of the UTC day has passed, today is not projected.
FIRST_HOUR = timedelta(hours=1)

DAY_MINUTES = 1440

#: How long the transport holds a repeated page for the same day.
ALERT_WINDOW_MIN = DAY_MINUTES

#: Days kept in the state file's list of days paged.
PAGED_KEPT = 14

#: Requests left to the token for the checks that share it: below this, reading stops.
RATE_MARGIN = 500

#: Cached runs and stored days older than this many days are dropped.
CACHE_DAYS = 3

State = Literal["ok", "attention", "unknown"]

#: A GET of an API path, returning decoded JSON.
Get = Callable[[str], object]


class AlertsModule(Protocol):
    def publish(self, message: str, **kwargs: object) -> object: ...


class _S3(Protocol):
    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...  # noqa: N803


class _Boto3(Protocol):
    def client(self, name: str) -> object: ...


class ShortRead(ValueError):
    """GitHub's pages do not add up to the count it reported."""


class RateLimitStop(Exception):
    """The token is down to the margin kept for other checks: nothing more is read."""


def _fetch(path: str, token: str) -> tuple[object, Mapping[str, str]]:
    """One GET through :func:`nousergon_lib.github_http.safe_urlopen`: the decoded body and the headers,
    their names in lower case. The one door to GitHub, so tests can replace it."""
    with safe_urlopen(api_request("GET", path, token)) as response:
        raw = response.read()
        headers = {name.lower(): value for name, value in response.headers.items()}
    return (json.loads(raw.decode()) if raw else None), headers


class GitHub:
    """GET with the rate limit watched: once an answer leaves fewer than ``margin`` requests, it stops."""

    def __init__(self, token: str, margin: int = RATE_MARGIN) -> None:
        self.token = token
        self.margin = margin
        self.remaining: int | None = None
        self.calls = 0

    def __call__(self, path: str) -> object:
        if self.remaining is not None and self.remaining < self.margin:
            raise RateLimitStop
        body, headers = _fetch(path, self.token)
        self.calls += 1
        left = headers.get("x-ratelimit-remaining", "")
        self.remaining = int(left) if left.isdigit() else self.remaining
        return body


def _moment(value: object) -> datetime | None:
    """``YYYY-MM-DDTHH:MM:SSZ``, as GitHub writes a time, or nothing."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("not a UTC time")
    return datetime.fromisoformat(f"{value[:-1]}+00:00")


Moment = Annotated[datetime | None, BeforeValidator(_moment)]


class _Strict(BaseModel):
    """GitHub's answer as sent: a JSON string is not taken for a number, nor a number for a string."""

    model_config = ConfigDict(strict=True, allow_inf_nan=False)


class Repository(_Strict):
    """The fields used from GitHub's list of repositories."""

    name: str
    private: bool
    visibility: Literal["public", "private", "internal"] | None = None

    @property
    def billed(self) -> bool:
        return self.visibility != "public" if self.visibility is not None else self.private


class Organization(_Strict):
    """The organization's own counts of private repositories, which GitHub gives only to some tokens."""

    total_private_repos: int | None = None
    owned_private_repos: int | None = None


class Run(_Strict):
    """The fields used from one workflow run."""

    id: int
    name: str | None = None
    path: str
    status: str | None = None
    run_attempt: int
    created_at: Moment
    updated_at: Moment = None


class RunsPage(_Strict):
    total_count: int
    workflow_runs: list[Run]


class Job(_Strict):
    """The fields used from one job. ``labels`` are the ``runs-on`` labels it asked for."""

    id: int
    status: str
    started_at: Moment = None
    completed_at: Moment = None
    labels: list[str]
    runner_name: str | None = None
    runner_group_name: str | None = None

    @property
    def finished(self) -> bool:
        """Has an end. GitHub can leave ``status`` at ``in_progress`` for good on a job that ended (seen 2026-12-23)."""
        return self.status == "completed" or self.completed_at is not None


class JobsPage(_Strict):
    total_count: int
    jobs: list[Job]


_Item = TypeVar("_Item", Run, Job)


@dataclass(frozen=True)
class Window:
    """``start`` to ``end``, both inclusive and whole seconds. ``now`` dates the jobs still running."""

    name: str
    start: datetime
    end: datetime
    now: datetime
    settled: bool


class Workflow(BaseModel):
    name: str
    minutes: int = 0
    runs: int = 0


class RepoFigures(BaseModel):
    """One repository's minutes and runs in one window, by workflow path."""

    minutes: int = 0
    runs: int = 0
    unfinished_jobs: int = 0
    negative_jobs: int = 0
    workflows: dict[str, Workflow] = Field(default_factory=lambda: dict[str, Workflow]())


class WindowFigures(BaseModel):
    """Every non-public repository's figures, the reason for each one that could not be measured, the
    repositories hidden from the token if any, and what the completeness check found."""

    repos: dict[str, RepoFigures] = Field(default_factory=lambda: dict[str, RepoFigures]())
    unknown: dict[str, str] = Field(default_factory=lambda: dict[str, str]())
    gap: str | None = None
    completeness: str = ""

    @property
    def minutes(self) -> int:
        """The minutes of the repositories measured: a lower bound while any is unknown."""
        return sum(one.minutes for one in self.repos.values())

    @property
    def runs(self) -> int:
        return sum(one.runs for one in self.repos.values())

    @property
    def unfinished(self) -> int:
        return sum(one.unfinished_jobs for one in self.repos.values())

    @property
    def negative(self) -> int:
        return sum(one.negative_jobs for one in self.repos.values())

    @property
    def complete(self) -> bool:
        return not self.unknown and self.gap is None


class CachedRun(BaseModel):
    """The minutes of one completed run, and the day it was created, which decides when it is dropped."""

    minutes: int
    negative_jobs: int = 0
    created: date


class RunCache(BaseModel):
    runs: dict[str, CachedRun] = Field(default_factory=lambda: dict[str, CachedRun]())


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_self_hosted(job: Job) -> bool:
    """Whether the job ran on a self-hosted runner, by its labels or its runner's name or group. Pure."""
    names = [*job.labels, job.runner_name or "", job.runner_group_name or ""]
    return any("self-hosted" in text.casefold() for text in names)


def ends_before_start(job: Job) -> bool:
    """A completed GitHub-hosted job whose end is before its start. Pure."""
    return (
        not is_self_hosted(job)
        and job.started_at is not None
        and job.completed_at is not None
        and job.completed_at < job.started_at
    )


def job_minutes(job: Job, window: Window) -> int | None:
    """The job's billed minutes in ``window``, or ``None`` for a job left out as not finished. Pure.

    Self-hosted jobs count nothing. In a settled window a job not finished, started or still queued, is
    ``None``; a finished job that never started, or whose end is before its start, counts nothing. Today
    counts every job only up to ``window.now``, the cutoff: one still running, and one that finished
    after the cutoff but before its page was read, stop there, so a run's later reads cannot add to it.
    """
    if is_self_hosted(job):
        return 0
    if not job.finished and window.settled:
        return None
    if job.started_at is None:
        return 0
    if not job.finished:
        ended = window.now
    elif job.completed_at is None:
        raise ValueError("a completed job that started has no end")
    else:
        ended = job.completed_at if window.settled else min(job.completed_at, window.now)
    seconds = (ended - job.started_at).total_seconds()
    return -int(-seconds // 60) if seconds > 0 else 0


def _runs_page(body: object) -> tuple[int, list[Run]]:
    page = RunsPage.model_validate(body)
    return page.total_count, page.workflow_runs


def _jobs_page(body: object) -> tuple[int, list[Job]]:
    page = JobsPage.model_validate(body)
    return page.total_count, page.jobs


def _all_pages(
    get: Get, base: str, read: Callable[[object], tuple[int, list[_Item]]], first: object | None = None
) -> list[_Item]:
    """Every item of ``base`` (a path with its own query, no ``page``), trusted only if the pages add up.

    Paging stops at a short page or once the reported count is reached. Every page must report the same
    ``total_count``, and the items received must be exactly that many. They are then counted once by id.
    """
    counts: list[int] = []
    items: list[_Item] = []
    body = get(f"{base}&per_page={PER_PAGE}&page=1") if first is None else first
    while True:
        count, found = read(body)
        counts.append(count)
        items.extend(found)
        if len(found) < PER_PAGE or len(items) >= count:
            break
        body = get(f"{base}&per_page={PER_PAGE}&page={len(counts) + 1}")
    if len(set(counts)) != 1 or len(items) != counts[0]:
        raise ShortRead("the pages do not add up to the count GitHub reported")
    return list({item.id: item for item in items}.values())


def list_runs(get: Get, owner: str, repo: str, start: datetime, end: datetime) -> list[Run]:
    """Every run created from ``start`` to ``end``, both inclusive, splitting the window at 1,000."""
    base = f"/repos/{owner}/{repo}/actions/runs?created={_stamp(start)}..{_stamp(end)}"
    first = get(f"{base}&per_page={PER_PAGE}&page=1")
    if _runs_page(first)[0] >= RUNS_CEILING:
        if end - start < timedelta(seconds=1):
            raise ShortRead("1,000 runs or more in one second")
        middle = start + timedelta(seconds=int((end - start).total_seconds()) // 2)
        found = {run.id: run for run in list_runs(get, owner, repo, start, middle)}
        found |= {run.id: run for run in list_runs(get, owner, repo, middle + timedelta(seconds=1), end)}
        return list(found.values())
    runs = _all_pages(get, base, _runs_page, first)
    if any(run.created_at is None or not start <= run.created_at <= end for run in runs):
        raise ShortRead("a run outside the window asked for")
    return runs


def list_jobs(get: Get, owner: str, repo: str, run_id: int) -> list[Job]:
    """Every job of every attempt of one run."""
    return _all_pages(get, f"/repos/{owner}/{repo}/actions/runs/{run_id}/jobs?filter=all", _jobs_page)


def done_by(job: Job, cutoff: datetime) -> bool:
    """Whether the job is self-hosted, or completed at or before ``cutoff``. Pure."""
    return is_self_hosted(job) or (
        job.finished and (job.completed_at is None or job.completed_at <= cutoff)
    )


def cache_key(repo: str, run: Run) -> str | None:
    """The key of a completed run's minutes: a re-run changes its attempt and ``updated_at``. Pure."""
    if run.status != "completed" or run.updated_at is None:
        return None
    return f"{repo}/{run.id}/{run.run_attempt}/{_stamp(run.updated_at)}"


def measure_repo(get: Get, org: str, repo: str, window: Window, cache: RunCache) -> RepoFigures:
    """One repository's figures in one window. Raises on anything that cannot be counted.

    A completed run found in ``cache`` is not read again; one read now whose jobs all completed by the
    window's cutoff is added.
    """
    owner, name = urllib.parse.quote(org, safe=""), urllib.parse.quote(repo, safe="")
    figures = RepoFigures()
    for run in list_runs(get, owner, name, window.start, window.end):
        flow = figures.workflows.setdefault(run.path, Workflow(name=run.name or run.path))
        flow.runs += 1
        figures.runs += 1
        key = cache_key(repo, run)
        hit = cache.runs.get(key) if key else None
        if hit is None:
            minutes = negative = unfinished = 0
            final = True
            for job in list_jobs(get, owner, name, run.id):
                final = final and done_by(job, window.now)
                used = job_minutes(job, window)
                negative += ends_before_start(job)
                if used is None:
                    unfinished += 1
                else:
                    minutes += used
            figures.unfinished_jobs += unfinished
            # Only a run whose every job completed by the cutoff: its minutes can no longer change.
            if key and final and run.created_at is not None:
                cache.runs[key] = CachedRun(minutes=minutes, negative_jobs=negative, created=run.created_at.date())
        else:
            minutes, negative = hit.minutes, hit.negative_jobs
        flow.minutes += minutes
        figures.minutes += minutes
        figures.negative_jobs += negative
    return figures


def _reason(exc: BaseException) -> str:
    """What failed, never the exception's text: it can hold a URL or a value."""
    if isinstance(exc, RateLimitStop):
        return "not read: the token is down to the requests kept for other checks"
    if isinstance(exc, GitHubRateLimitFault):
        return "GitHub's rate limit was reached"
    if isinstance(exc, urllib.error.HTTPError):
        return f"GitHub answered HTTP {exc.code}"
    if isinstance(exc, ShortRead):
        return "GitHub's pages did not add up"
    if isinstance(exc, ValueError):
        return f"GitHub's answer could not be read ({type(exc).__name__})"
    return f"GitHub could not be reached ({type(exc).__name__})"


#: What a read of GitHub can raise: none of it is ever taken for zero.
READ_FAILURES = (OSError, ValueError, http.client.HTTPException, RateLimitStop)


def measure_window(get: Get, org: str, repos: Sequence[str], window: Window, cache: RunCache) -> WindowFigures:
    """Every repository's figures; one that fails is unknown and the others are still measured."""
    figures = WindowFigures()
    for repo in repos:
        try:
            figures.repos[repo] = measure_repo(get, org, repo, window, cache)
        except READ_FAILURES as exc:
            figures.unknown[repo] = _reason(exc)
    return figures


def billed_repositories(get: Get, org: str) -> dict[str, bool]:
    """``{name: billed}`` for every repository of the organization the token can see."""

    def rest(path: str, *, token: str) -> object:
        del token
        return get(path)

    return {
        found.name: found.billed
        for found in map(Repository.model_validate, org_repos(urllib.parse.quote(org, safe=""), "", rest_fn=rest))
    }


def completeness(get: Get, org: str, listed: int) -> tuple[str | None, str]:
    """``(gap, note)``: whether fewer non-public repositories were listed than GitHub counts as private.

    Internal repositories are listed too, so a count that leaves them out can hide no gap, only show none.
    """
    found = Organization.model_validate(get(f"/orgs/{urllib.parse.quote(org, safe='')}"))
    count = found.total_private_repos if found.total_private_repos is not None else found.owned_private_repos
    if count is None:
        return None, "completeness not checked: GitHub gave the token no count of private repositories"
    if listed < count:
        return f"{count - listed} of {count} private repositories are hidden from the token", ""
    return None, f"{listed} non-public repositories listed, GitHub counts {count} private"


def _money(minutes: float, usd_per_minute: float | None) -> str:
    return f"{minutes:,.0f} minutes" + (f" (${minutes * usd_per_minute:,.2f})" if usd_per_minute is not None else "")


def _unknown_text(figures: WindowFigures) -> str:
    if figures.gap is not None:
        return f"{figures.gap}; at least {figures.minutes:,} minutes counted"
    repo, why = sorted(figures.unknown.items())[0]
    more = f" and {len(figures.unknown) - 1} more" if len(figures.unknown) > 1 else ""
    return f"{repo}{more} unknown: {why}; at least {figures.minutes:,} minutes counted"


def _notes(figures: WindowFigures) -> str:
    notes = [f"{figures.negative} jobs ended before they started, counted 0"] if figures.negative else []
    if figures.completeness.startswith("completeness not checked"):
        notes.append(figures.completeness)
    return "".join(f"; {note}" for note in notes)


def _bound(at_least: float, cap: float) -> State:
    """The state of a figure known only from below: over the cap is over, anything else unknown. Pure."""
    return "attention" if at_least > cap else "unknown"


def grade_day(figures: WindowFigures, cap: int, usd_per_minute: float | None) -> tuple[State, str]:
    """The settled day against the cap. Pure. A day not fully read is unknown, unless what was counted is
    already over the cap: a lower bound past the cap is over, whatever the rest holds."""
    if not figures.complete:
        return _bound(figures.minutes, cap), f"{_unknown_text(figures)}, cap {cap:,}"
    if figures.unfinished:
        return _bound(figures.minutes, cap), (
            f"{figures.unfinished} jobs not finished after the settle time; "
            f"at least {figures.minutes:,} minutes counted, cap {cap:,}"
        )
    state: State = "attention" if figures.minutes > cap else "ok"
    return state, f"{_money(figures.minutes, usd_per_minute)}, cap {cap:,}{_notes(figures)}"


def projection(minutes: int, window: Window) -> float | None:
    """Today's minutes so far scaled to the whole UTC day, or ``None`` in its first hour. Pure."""
    elapsed = window.now - window.start
    if elapsed < FIRST_HOUR:
        return None
    return minutes * DAY_MINUTES / (elapsed.total_seconds() / 60)


def grade_today(figures: WindowFigures, window: Window, cap: int, usd_per_minute: float | None) -> tuple[State, str]:
    """Today's pace against the cap. Pure. Not fully read, it is unknown unless the minutes counted so far,
    or their pace, are already over the cap."""
    if not figures.complete:
        pace = projection(figures.minutes, window)
        text = f"{_unknown_text(figures)} so far" + ("" if pace is None else f", on pace for at least {pace:,.0f}")
        return _bound(max(pace or 0.0, figures.minutes), cap), f"{text}, cap {cap:,}"
    so_far = figures.minutes
    projected = projection(so_far, window)
    if projected is None:
        state: State = "attention" if so_far > cap else "ok"
        text = f"{_money(so_far, usd_per_minute)} so far in the first hour, not projected; cap {cap:,}"
    else:
        state = "attention" if projected > cap else "ok"
        text = f"projected {_money(projected, usd_per_minute)} from {so_far:,} so far, cap {cap:,}"
    return state, f"{text}{_notes(figures)}"


def grade_repo(
    repo: str, figures: WindowFigures, billed: Mapping[str, bool], cap: int, usd_per_minute: float | None
) -> tuple[State, str]:
    """One repository's settled day against its own cap. Pure."""
    found = {name.casefold(): name for name in billed}.get(repo.casefold())
    if found is None:
        return "unknown", "not in the organization's list: deleted, renamed, or hidden from the token"
    if not billed[found]:
        return "unknown", "public: its minutes are free and not measured"
    if found in figures.unknown:
        return "unknown", f"{figures.unknown[found]}, cap {cap:,}"
    if found not in figures.repos:
        return "unknown", "not measured that day: it was not then a private repository the token could see"
    one = figures.repos[found]
    if one.unfinished_jobs:
        return _bound(one.minutes, cap), (
            f"{one.unfinished_jobs} jobs not finished after the settle time; "
            f"at least {_money(one.minutes, usd_per_minute)}, cap {cap:,}"
        )
    return ("attention" if one.minutes > cap else "ok"), f"{_money(one.minutes, usd_per_minute)}, cap {cap:,}"


def detail(
    window: Window, figures: WindowFigures, usd_per_minute: float | None, now: datetime, **more: object
) -> dict[str, object]:
    """A detail document: the window's totals, and every repository and workflow, largest first."""

    def usd(minutes: float | None) -> float | None:
        return None if minutes is None or usd_per_minute is None else round(minutes * usd_per_minute, 2)

    # A settled day with a job still unfinished is not final (unknown, or over on a lower bound), so it has no total.
    complete = figures.complete and not (window.settled and figures.unfinished)
    total = figures.minutes if complete else None
    workflows = [
        {
            "repo": repo,
            "workflow": flow.name,
            "path": path,
            "minutes": flow.minutes,
            "runs": flow.runs,
            "usd": usd(flow.minutes),
        }
        for repo, one in figures.repos.items()
        for path, flow in one.workflows.items()
    ]
    return {
        "generated_utc": now.isoformat(),
        "window": {
            "name": window.name,
            "start": _stamp(window.start),
            "end": _stamp(window.end),
            "settled": window.settled,
        },
        "complete": complete,
        "total_minutes": total,
        "total_runs": figures.runs if complete else None,
        "counted_minutes": figures.minutes,
        "usd_per_minute": usd_per_minute,
        "total_usd": usd(total),
        "unfinished_jobs": figures.unfinished,
        "jobs_ending_before_start": figures.negative,
        "hidden_repositories": figures.gap,
        "completeness": figures.completeness,
        **more,
        "unknown": [{"repo": repo, "reason": why} for repo, why in sorted(figures.unknown.items())],
        "repositories": sorted(
            (
                {
                    "repo": repo,
                    "minutes": one.minutes,
                    "runs": one.runs,
                    "usd": usd(one.minutes),
                    "unfinished_jobs": one.unfinished_jobs,
                }
                for repo, one in figures.repos.items()
            ),
            key=lambda row: (-cast(int, row["minutes"]), cast(str, row["repo"])),
        ),
        "workflows": sorted(
            workflows, key=lambda row: (-cast(int, row["minutes"]), cast(str, row["repo"]), cast(str, row["path"]))
        ),
    }


def write_detail(bucket: str, check_id: str, name: str, document: Mapping[str, object], *, publish: bool) -> None:
    """Put ``ops/checks/<check id>/<name>``, or print it in a dry run. A failed put raises."""
    body = json.dumps(document, indent=2)
    if not publish:
        print(json.dumps({"component": check_id, "step": "detail", "name": name, "document": document}), flush=True)
        return
    s3 = cast("_S3", cast("_Boto3", importlib.import_module("boto3")).client("s3"))
    key = rehearsal.namespaced_key(f"{CHECKS_PREFIX}{check_id}/{name}", rehearsal.rehearsal_token())
    _ = s3.put_object(Bucket=bucket, Key=key, Body=body.encode(), ContentType="application/json")


def _write(path: Path, text: str) -> None:
    """Replace ``path`` whole: a reader sees the old file or the new one."""
    temporary = path.with_suffix(".tmp")
    _ = temporary.write_text(text)
    _ = temporary.replace(path)


def load_cache(state_dir: Path | None, check_id: str) -> RunCache:
    """The cached runs; a missing or unreadable file is an empty cache, which costs only requests."""
    if state_dir is None:
        return RunCache()
    try:
        return RunCache.model_validate_json((state_dir / f"{check_id}-runs.json").read_bytes())
    except (OSError, ValidationError):
        return RunCache()


def _stored_day_path(state_dir: Path, check_id: str, day: date) -> Path:
    return state_dir / f"{check_id}-day-{day.isoformat()}.json"


def load_day(state_dir: Path | None, check_id: str, day: date) -> WindowFigures | None:
    """A settled day's stored figures, or ``None``: then the day is read from GitHub."""
    if state_dir is None:
        return None
    try:
        return WindowFigures.model_validate_json(_stored_day_path(state_dir, check_id, day).read_bytes())
    except (OSError, ValidationError):
        return None


def save_state(
    state_dir: Path, check_id: str, cache: RunCache, day: date, settled: WindowFigures | None, today: date
) -> None:
    """Write the cache and, when given, the settled day's figures; drop what is older than CACHE_DAYS."""
    oldest = today - timedelta(days=CACHE_DAYS)
    cache.runs = {key: run for key, run in cache.runs.items() if run.created >= oldest}
    _write(state_dir / f"{check_id}-runs.json", cache.model_dump_json())
    if settled is not None:
        _write(_stored_day_path(state_dir, check_id, day), settled.model_dump_json())
    for stored in state_dir.glob(f"{check_id}-day-*.json"):
        found = re.fullmatch(rf"{re.escape(check_id)}-day-([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})\.json", stored.name)
        if found and date.fromisoformat(found[1]) < oldest:
            stored.unlink()


def _paged(path: Path) -> list[str]:
    """The days already paged. A missing or unreadable file is none: the transport's window still holds a repeat."""
    try:
        found = cast(object, json.loads(path.read_text()))
    except (OSError, ValueError):
        return []
    days = cast(Mapping[str, object], found).get("paged") if isinstance(found, Mapping) else None
    if not isinstance(days, list):
        return []
    return [day for day in cast(list[object], days) if isinstance(day, str)]


def delivered(result: object) -> bool:
    """Whether :func:`krepis.alerts.publish` says a channel delivered the page. Pure.

    ``publish`` raises only when nothing at all took the alert; it returns normally when the intake event
    was recorded but neither SNS nor Telegram delivered it. Its ``any_ok`` is true when a channel did,
    when the environment's digest record was written, or when an earlier publish of the same key within
    the window did (``dedup_skipped``). Anything else, a result without ``any_ok`` included, is not a
    delivery.
    """
    return getattr(result, "any_ok", False) is True


def page_once(alerts: AlertsModule, state_file: Path, day: date, text: str, check_id: str) -> str:
    """Page that today is heading over the cap, once for the UTC day. Returns what happened.

    The day is written to ``state_file`` only after a channel delivered the page (:func:`delivered`), so
    a publish that raised or reached no channel is tried again by the next run.
    """
    days = _paged(state_file)
    if day.isoformat() in days:
        return "already paged today"
    key = f"actions-workflows:over:{day.isoformat()}"
    try:
        result = alerts.publish(
            f"GitHub Actions minutes on private repositories are heading over the daily cap: {text}.",
            severity="error",
            source=check_id,
            dedup_key=key,
            identity_key=key,
            dedup_window_min=ALERT_WINDOW_MIN,
            impact="Paid Actions minutes run past the day's target; at the budget, every private repository's CI stops.",
            auto_fix="none; the cap is a target, and GitHub's budget stops private CI when it is reached.",
            action="open today's detail and slow or cancel the workflows using the most minutes.",
        )
    except Exception as exc:  # noqa: BLE001 - not recorded, so the next run pages again
        return f"page failed ({type(exc).__name__}), tried again next run"
    if not delivered(result):
        return "page reached no channel, tried again next run"
    try:
        _write(state_file, json.dumps({"paged": sorted({*days, day.isoformat()})[-PAGED_KEPT:]}))
    except OSError as exc:
        return f"paged, but the state file was not written ({type(exc).__name__})"
    return "paged"


def _log(step: str, check_id: str, **fields: object) -> None:
    print(json.dumps({"component": check_id, "step": step, **fields}), flush=True)


def windows(now: datetime, settle_hours: int) -> tuple[Window, Window]:
    """The newest day that ended ``settle_hours`` ago or more, and today up to ``now``, in whole seconds."""
    now = now.astimezone(timezone.utc).replace(microsecond=0)
    midnight = datetime.combine(now.date(), time(), timezone.utc)
    settled = (now - timedelta(hours=settle_hours)).date() - timedelta(days=1)
    start = datetime.combine(settled, time(), timezone.utc)
    return (
        Window("day", start, start + timedelta(days=1, seconds=-1), now, settled=True),
        Window("today", midnight, now, now, settled=False),
    )


def expected_keys(args: argparse.Namespace, now: datetime) -> tuple[str, ...]:
    """What must be measured, from the command line and the date alone."""
    caps = cast(dict[str, int], args.repo_cap)
    day = windows(now, cast(int, args.settle_hours))[0].start.date()
    return (f"day:{day}", "today", *(f"repo:{repo}" for repo in caps))


def measure(args: argparse.Namespace, now: datetime, alerts: AlertsModule | None) -> list[Measurement]:
    """Read every non-public repository over both windows, write the details and the state, page, and state
    each key."""
    # run_check dates the row by its own start, which is after ``now`` and before this line.
    same_day = datetime.now(timezone.utc).date() == now.astimezone(timezone.utc).date()
    settle_hours = cast(int, args.settle_hours)
    day, today = windows(now, settle_hours)
    check_id = cast(str, args.check_id)
    cap = cast(int, args.daily_cap)
    caps = cast(dict[str, int], args.repo_cap)
    rate = cast("float | None", args.usd_per_minute)
    state_dir = cast("Path | None", args.state_dir)
    get = GitHub(required_env(TOKEN_ENV))
    keys = expected_keys(args, now)
    asked = "the list of repositories"
    try:
        billed = billed_repositories(get, args.org)
        paid = sorted(name for name, is_billed in billed.items() if is_billed)
        asked = "the organization's count of private repositories"
        gap, note = completeness(get, args.org, len(paid))
    except READ_FAILURES as exc:
        why = f"{_reason(exc)} for {asked}"
        return [
            Measurement(key=key, state="unknown", detail=why, observed_at=now, max_age=MAX_AGE, final_at=now)
            for key in keys
        ]
    cache = load_cache(state_dir, check_id)
    stored = load_day(state_dir, check_id, day.start.date())
    settled = stored if stored is not None else measure_window(get, args.org, paid, day, cache)
    current = measure_window(get, args.org, paid, today, cache)
    if stored is None:
        settled.gap, settled.completeness = gap, note
    current.gap, current.completeness = gap, note
    _log(
        "read",
        check_id,
        repositories=len(paid),
        unknown=len(settled.unknown | current.unknown),
        requests=get.calls,
        rate_remaining=get.remaining,
        stored_day=stored is not None,
    )
    day_state, day_text = grade_day(settled, cap, rate)
    today_state, today_text = grade_today(current, today, cap, rate)
    projected = projection(current.minutes, today) if current.complete else None
    write_detail(
        args.bucket,
        check_id,
        f"days/{day.start.date()}.json",
        detail(day, settled, rate, now, daily_cap=cap, state=day_state, stored=stored is not None),
        publish=args.publish,
    )
    write_detail(
        args.bucket,
        check_id,
        "today.json",
        detail(
            today,
            current,
            rate,
            now,
            daily_cap=cap,
            state=today_state,
            projected_minutes=None if projected is None else round(projected),
        ),
        publish=args.publish,
    )
    if args.publish and state_dir is not None:
        # Only a day read in full is final: one graded over on a lower bound is read again next run.
        keep = settled if stored is None and settled.complete and not settled.unfinished else None
        save_state(state_dir, check_id, cache, day.start.date(), keep, today.start.date())
    if today_state == "attention" and alerts is not None and args.publish and state_dir is not None:
        outcome = page_once(alerts, state_dir / f"{check_id}-pages.json", today.start.date(), today_text, check_id)
        _log("page", check_id, outcome=outcome)
        today_text = f"{today_text}; {outcome}"
    day_final = day.start + timedelta(days=1, hours=settle_hours)
    facts = [
        Measurement(
            key=keys[0], state=day_state, detail=day_text, observed_at=now, max_age=MAX_AGE, final_at=day_final
        ),
        Measurement(
            key="today",
            state=today_state,
            detail=today_text,
            observed_at=now,
            max_age=MAX_AGE,
            final_at=now,
            value=float(current.minutes) if current.complete and same_day else None,
        ),
    ]
    for repo, repo_cap in caps.items():
        state, text = grade_repo(repo, settled, billed, repo_cap, rate)
        facts.append(
            Measurement(
                key=f"repo:{repo}", state=state, detail=text, observed_at=now, max_age=MAX_AGE, final_at=day_final
            )
        )
    return facts


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, "invalid arguments; see --help\n")  # argparse's own text repeats the rejected value


_REPO_CAP = re.compile(r"([A-Za-z0-9._-]+)=([0-9]+)")


def _repo_cap(text: str) -> tuple[str, int]:
    found = _REPO_CAP.fullmatch(text)
    if found is None:
        raise argparse.ArgumentTypeError("must be REPO=MINUTES")
    return found[1], int(found[2])


def _rate(text: str) -> float:
    try:
        rate = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number") from None
    if not 0 < rate < float("inf"):
        raise argparse.ArgumentTypeError("must be positive")
    return rate


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = _Parser(
        prog="python -m nousergon_lib.actions_workflows",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _ = parser.add_argument("--org", required=True)
    _ = parser.add_argument(
        "--daily-cap", type=int, required=True, help="minutes per UTC day, all private repositories"
    )
    _ = parser.add_argument(
        "--repo-cap",
        type=_repo_cap,
        action="append",
        default=[],
        metavar="REPO=N",
        help="minutes per UTC day for one repository; repeat for more",
    )
    _ = parser.add_argument(
        "--usd-per-minute",
        type=_rate,
        default=None,
        help="GitHub's Linux per-minute rate, from the configuration; adds dollars",
    )
    _ = parser.add_argument(
        "--settle-hours",
        type=int,
        default=6,
        help="hours after its end when a UTC day is graded, 1 to 23 (default %(default)s)",
    )
    _ = parser.add_argument(
        "--alerts", action="store_true", help="page once a UTC day when today is heading over the cap (with --publish)"
    )
    _ = parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="the run cache, the stored days and the days paged; default $STATE_DIRECTORY, which systemd sets",
    )
    add_arguments(parser, check_id="actions-workflows")
    args = parser.parse_args(argv)
    pairs = cast(list[tuple[str, int]], args.repo_cap)
    if len({repo.casefold() for repo, _ in pairs}) != len(pairs):
        parser.exit(2, "--repo-cap names a repository twice\n")
    args.repo_cap = dict(pairs)
    if cast(int, args.daily_cap) <= 0:
        parser.exit(2, "--daily-cap must be positive\n")
    if not 1 <= cast(int, args.settle_hours) <= 23:
        parser.exit(2, "--settle-hours must be between 1 and 23\n")
    named = cast("Path | None", args.state_dir) or os.environ.get("STATE_DIRECTORY")
    args.state_dir = Path(named) if named and Path(named).is_dir() else None
    if args.publish and args.state_dir is None:
        parser.exit(2, "--publish needs a state directory: give --state-dir or run under StateDirectory=\n")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    now = datetime.now(timezone.utc)
    alerts = cast(AlertsModule, importlib.import_module("krepis.alerts")) if args.alerts and args.publish else None
    return run_check(
        args.check_id,
        lambda: measure(args, now, alerts),
        label="Actions minutes by repository and workflow",
        expected=expected_keys(args, now),
        bucket=args.bucket,
        cadence_minutes=args.cadence_minutes,
        grace_minutes=args.grace_minutes,
        publish=args.publish,
    )


if __name__ == "__main__":
    sys.exit(main())
