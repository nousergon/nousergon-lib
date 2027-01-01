"""Which GitHub Actions workflows fail on the default branch or have unhealthy schedules?

    python -m nousergon_lib.workflow_health --config FILE [--publish]

GitHub mails a failed scheduled run to one person and turns schedules off after 60 days
without activity in a public repository. It tells nobody about a schedule that is not
running. This reads each configured repository and states one ``Measurement`` for it;
:func:`nousergon_lib.run_check.run_check` derives the verdict, publishes it and sets the
exit status. Without ``--publish`` it prints the record and stores nothing.

The config file is YAML (:class:`Config`)::

    check_id: workflow-health
    bucket: example-bucket
    cadence_minutes: 1440
    grace_minutes: 360
    repositories:
      acme/widgets: {}
      acme/gadgets:
        known_failing: {nightly.yml: 2026-01-31}
    unwatched:
      acme/playground: experiment with no schedules worth grading

Repositories are written ``owner/name``.
``known_failing`` maps a workflow's file name to the last UTC day on which its failure is
accepted, written as a plain YAML date without quotes. After it the workflow is a fault
again, and until then only ``failing``, ``red`` and ``ran_red`` are accepted: a workflow that
stops still needs attention. An entry for a file that is not graded there makes the repository
``unknown``, and one that lies too far ahead stops the run. By default, a repository where
no schedule could be graded, because it has none or all are new or disabled, is ``unknown``.
Set ``scheduled: false`` for a repository without schedules to grade its default branch
alone; without a decisive push run it is still ``unknown``, not ok.

A repository that is created later and left out of the config would go unseen. ``unwatched``
names the repositories that are left out on purpose, each with a reason. With it, even empty,
each owner in ``repositories`` gets a measurement ``<owner>/*``: ``attention`` names every
repository that GitHub lists, isn't archived and stands in neither mapping, and every
``unwatched`` one that is gone or archived. It is ``unknown`` when the list can't be read.
Case doesn't count. A private repository that the token can't see isn't in GitHub's list, nor is
any private one of a personal account, so it isn't reported.

A workflow is ok only while its newest successful scheduled run is young enough: it must have
started at or after the last fire but one, not counting a fire so recent that its run may still
be starting (GitHub starts runs late). So one missed or failed run is not a fault. Nothing else
makes a workflow ok. The other states say why there is no such success:

=========== =====================================================================
failing     a run since then failed
red         the newest decisive default-branch push run failed or was cancelled
green       the newest decisive default-branch push run succeeded
ran         the newest completed run of any event succeeded
ran_red     the newest completed run of any event failed
stopped     no run since then, or GitHub switched the schedule off
never_ran   no scheduled run has ever completed
no_result   runs since then only ended cancelled or skipped
unknown     it could not be read
known       failing, red or ran_red as declared in ``known_failing``: reported, not a fault
disabled    a person switched it off: reported, not a fault
new         the file had no schedule yet at that time: reported, not a fault
=========== =====================================================================

The repository is ``unknown`` if any workflow is or if none could be graded, else
``attention`` if any is at fault, else ok. Only ``event=schedule`` runs count toward schedule
health; ``event=push`` runs on the default branch decide red or green independently. A workflow
that has neither a schedule result nor a push result, and whose file names none of
``pull_request``, ``pull_request_target`` or ``merge_group``, is graded by its newest completed
run of any event, passing over runs that ended skipped, neutral, stale or cancelled: ``ran`` if it
succeeded and ``ran_red`` if it failed. Both are reported, neither is a fault and neither counts as
graded. A manual run clears neither fault. One old push failure
is dropped: that of a file which no longer runs on pushes, once a later run of any kind succeeded,
because no push could ever clear it. A workflow whose scheduled job usually skips itself has too
few successes to be ok. ``GH_TOKEN`` needs read access to Actions and contents.

Each run that could read a repository also replaces ``ops/checks/<check id>/rows.json``, one row for each graded file::

    {"generated_utc": "...", "rows": [{"origin": "widgets/.github/workflows/nightly.yml",
     "state": "attention", "detail": "failing: ...; green: ..."}]}

``state`` is ``error`` for ``unknown``, ``attention`` for a fault or ``ran_red``, else ``ok``: the
worst of the file's results, all of which ``detail`` names. A file that was not graded, or whose
repository could not be read, has no row: its state is not known.
"""

from __future__ import annotations

import argparse
import base64
import heapq
import json
import os
import sys
import urllib.parse
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from itertools import groupby, islice, takewhile
from typing import Annotated, Literal, NamedTuple, TypedDict, cast
from zoneinfo import ZoneInfo

import yaml
from cronsim import CronSim, CronSimError
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StringConstraints,
    TypeAdapter,
    ValidationInfo,
    field_validator,
)

from nousergon_lib.check_settings import CheckSettings
from nousergon_lib.config_args import read_config
from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.github_http import GitHubRateLimitFault, api_json
from nousergon_lib.github_repos import list_owner_repos_archived_flags
from nousergon_lib.run_check import CLOCK_SKEW, Measurement, run_check, store_rows
from nousergon_lib.yaml_strict import UniqueKeyLoader

State = Literal["ok", "failing", "stopped", "never_ran", "no_result", "unknown", "known", "disabled", "new", "red", "green",
                "ran", "ran_red"]
FAULTS: tuple[State, ...] = ("failing", "stopped", "never_ran", "no_result", "red")
#: These states mean a schedule was graded, independently of default-branch pushes.
GRADED: tuple[State, ...] = ("ok", "known", "failing", "stopped", "never_ran", "no_result")

WORKFLOW_DIR = ".github/workflows"
RUNS_READ = 10
#: GitHub starts scheduled runs hours late under load, so a run this young may still be missing.
START_DELAY = timedelta(hours=6)
#: Furthest a known failure may be accepted ahead, so that no entry becomes permanent.
MAX_ACCEPTED = timedelta(days=60)
DAY = timedelta(days=1)
FAILED = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
PULL_REQUEST_TRIGGERS = frozenset({"pull_request", "pull_request_target", "merge_group"})

Get = Callable[[str], object]
Count = Annotated[StrictInt, Field(ge=0)]
RepositoryName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")]


class Repository(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    #: False for repositories without schedules, graded by their default branch alone.
    scheduled: bool = True
    #: Workflow file name to the last UTC day on which its failure is accepted.
    known_failing: dict[str, date] = Field(default_factory=dict)

    @field_validator("known_failing")
    @classmethod
    def _within_reach(cls, value: dict[str, date]) -> dict[str, date]:
        if any(until > datetime.now(timezone.utc).date() + MAX_ACCEPTED for until in value.values()):
            raise ValueError("an end date is too far ahead")
        return value


class Config(CheckSettings):
    """The operator's config file."""

    bucket: Annotated[str, StringConstraints(min_length=1)]
    repositories: dict[RepositoryName, Repository] = Field(min_length=1)
    unwatched: dict[RepositoryName, str] = Field(default_factory=dict)

    @field_validator("unwatched")
    @classmethod
    def _valid_unwatched(cls, value: dict[str, str], info: ValidationInfo) -> dict[str, str]:
        repositories = cast("dict[str, Repository]", info.data.get("repositories", {}))
        watched = {name.casefold() for name in repositories}
        owners = {name.partition("/")[0].casefold() for name in repositories}
        if any(not reason.strip() for reason in value.values()):
            raise ValueError("an unwatched reason is blank")
        if any(name.casefold() in watched for name in value):
            raise ValueError("a repository is both watched and unwatched")
        if any(name.partition("/")[0].casefold() not in owners for name in value):
            raise ValueError("an unwatched owner is not in repositories")
        return value

    @property
    def coverage_owners(self) -> list[str]:
        """Owners to measure once each, preserving the first spelling and declaration order."""
        owners: dict[str, str] = {}
        if "unwatched" in self.model_fields_set:
            for repo in self.repositories:
                owner = repo.partition("/")[0]
                owners.setdefault(owner.casefold(), owner)
        return list(owners.values())


class _Workflow(BaseModel):
    id: StrictInt
    path: str
    state: str
    created_at: AwareDatetime


class _WorkflowPage(BaseModel):
    total_count: Count
    workflows: list[_Workflow]


Conclusion = Literal["success", "failure", "timed_out", "startup_failure", "action_required",
                     "cancelled", "skipped", "neutral", "stale"]


class _Run(BaseModel):
    event: Literal["schedule"]  # what the query asked for; anything else is a wrong answer
    status: Literal["completed"]
    conclusion: Conclusion
    created_at: AwareDatetime


class _RunPage(BaseModel):
    total_count: Count
    workflow_runs: list[_Run]


class _PushRun(BaseModel):
    event: Literal["push"]  # what the query asked for; anything else is a wrong answer
    status: str
    conclusion: Conclusion | None
    created_at: AwareDatetime
    updated_at: AwareDatetime


class _PushPage(BaseModel):
    total_count: Count
    workflow_runs: list[_PushRun]


class _EventRun(BaseModel):
    event: str
    status: str
    conclusion: Conclusion | None
    created_at: AwareDatetime


class _EventPage(BaseModel):
    total_count: Count
    workflow_runs: list[_EventRun]


class _AnyRun(BaseModel):
    """A run of any event, from a query that names none."""

    conclusion: Literal["success"]  # what the query asked for
    created_at: AwareDatetime


class _SuccessPage(BaseModel):
    total_count: Count
    workflow_runs: list[_AnyRun]


class _Repository(BaseModel):
    default_branch: str


class _Commit(BaseModel):
    sha: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40,64}$")]


class _Entry(BaseModel):
    path: str
    type: Literal["blob", "tree", "commit"]


class _Tree(BaseModel):
    truncated: Literal[False]
    tree: list[_Entry]


class _File(BaseModel):
    content: str
    encoding: Literal["base64"]  # GitHub sends "none" and no text for a file over 1 MB
    size: Count


class Row(TypedDict):
    """One workflow file's state, for a reader that looks up a single workflow."""

    origin: str
    state: Literal["ok", "attention", "error"]
    detail: str


class Schedule(NamedTuple):
    """One entry of a workflow's ``schedule`` trigger."""

    cron: str
    timezone: str = "UTC"


def _entry(value: object) -> Schedule:
    if isinstance(value, dict):
        entry = cast("dict[object, object]", value)
        cron, zone = entry.get("cron"), entry.get("timezone", "UTC")
        if isinstance(cron, str) and isinstance(zone, str):
            return Schedule(cron, zone)
    raise ValueError("a schedule entry has no readable cron or timezone")


def _triggers(text: str) -> object:
    """The value of a workflow file's ``on``. Raises ``ValueError``, and nothing else, when it cannot be read."""
    try:
        loaded = cast(object, yaml.load(text, Loader=UniqueKeyLoader))  # noqa: S506 -- UniqueKeyLoader is a SafeLoader
    except Exception:  # noqa: BLE001 - PyYAML lets KeyError, RecursionError and others out for bad input
        raise ValueError("the workflow file is not readable YAML") from None
    if not isinstance(loaded, dict):
        raise ValueError("the workflow file is not a YAML mapping")
    doc = cast("dict[object, object]", loaded)
    return doc.get("on", doc.get(True))  # YAML 1.1 reads a bare `on` key as True


def declares_push(text: str) -> bool:
    """Whether a workflow file runs on pushes. Raises ``ValueError`` when the file cannot be read."""
    trigger = _triggers(text)
    return trigger == "push" or (isinstance(trigger, (list, dict)) and "push" in trigger)


def _declares_any(text: str, triggers: frozenset[str]) -> bool:
    trigger = _triggers(text)
    if isinstance(trigger, str):
        return trigger in triggers
    return isinstance(trigger, (list, dict)) and any(name in trigger for name in triggers)


def read_schedule(text: str) -> list[Schedule]:
    """Every schedule a workflow file declares; ``[]`` when it has none.

    Raises ``ValueError``, and nothing else, when the file or a schedule in it cannot be read.
    """
    trigger = _triggers(text)
    if trigger == "schedule" or (isinstance(trigger, list) and "schedule" in trigger):
        raise ValueError("the file declares a schedule without a cron")
    if not isinstance(trigger, dict) or "schedule" not in trigger:
        return []
    entries = cast("dict[object, object]", trigger)["schedule"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("the file declares a schedule without a cron")
    return [_entry(value) for value in cast("list[object]", entries)]


def _fires(schedule: Schedule, start: datetime, *, back: bool) -> CronSim:
    """The times after ``start``, or before it with ``back``, at which ``schedule`` fires, in its own timezone."""
    try:
        zone = ZoneInfo(schedule.timezone)
    except (KeyError, ValueError, OSError):
        raise ValueError("unknown timezone") from None
    if len(schedule.cron.split()) != 5:  # cronsim also reads a sixth field, seconds; GitHub does not
        raise ValueError("not a five-field cron")
    try:
        return CronSim(schedule.cron, start.astimezone(zone), reverse=back)
    except (CronSimError, AssertionError):  # it asserts on some forms GitHub does not have, such as "5L/2"
        raise ValueError("unreadable cron") from None


def last_fires(schedules: Sequence[Schedule], before: datetime, count: int) -> list[datetime]:
    """The ``count`` latest times before ``before`` at which any of ``schedules`` fires, newest first.

    Raises ``ValueError`` for an unreadable cron or timezone, or when it does not fire that often.
    """
    fires = heapq.merge(*(_fires(schedule, before, back=True) for schedule in schedules), reverse=True)
    latest = list(islice((fire for fire, _ in groupby(fires)), count))
    if len(latest) < count:
        raise ValueError("the schedule does not fire often enough")
    return latest


def fires_between(schedule: Schedule, start: datetime, end: datetime) -> Iterator[datetime]:
    """The times in ``[start, end)`` at which ``schedule`` fires, oldest first and in UTC.

    Raises ``ValueError`` for an unreadable cron or timezone.
    """
    fires = (fire.astimezone(timezone.utc) for fire in _fires(schedule, start - timedelta(minutes=1), back=False))
    return takewhile(lambda fire: fire < end, fires)


def _span(delta: timedelta) -> str:
    return f"{delta / DAY:.1f} days" if delta >= DAY else f"{delta / timedelta(hours=1):.1f} hours"


def _past(moment: datetime, now: datetime) -> datetime:
    if moment - now > CLOCK_SKEW:
        raise ValueError("a date in the future")  # would read as recent for as long as it lies ahead
    return moment


def _deadline(schedules: Sequence[Schedule], now: datetime) -> datetime:
    """The oldest start of a successful run that still counts. One missed run is allowed for."""
    return last_fires(schedules, now - START_DELAY, 2)[1]


def _list_workflows(repo: str, get: Get) -> dict[str, _Workflow]:
    found: dict[int, _Workflow] = {}
    page = 1
    while True:
        before = len(found)
        batch = _WorkflowPage.model_validate(get(f"/repos/{repo}/actions/workflows?per_page=100&page={page}"))
        found.update((item.id, item) for item in batch.workflows)
        if len(found) >= batch.total_count or len(found) == before:
            break
        page += 1
    by_path = {item.path: item for item in found.values() if item.path.startswith(WORKFLOW_DIR)}
    ours = sum(item.path.startswith(WORKFLOW_DIR) for item in found.values())
    if len(found) != batch.total_count or len(by_path) != ours:
        raise ValueError("GitHub's workflow list does not match its own count, or repeats a file")
    return by_path


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _runs(repo: str, workflow: _Workflow, status: Literal["success", "completed"], count: int, get: Get,
          before: datetime | None = None) -> list[_Run]:
    """The ``count`` newest scheduled runs with ``status``. An empty list is GitHub's own count of zero."""
    query = f"event=schedule&status={status}&per_page={count}&exclude_pull_requests=true"
    if before is not None:
        query += "&" + urllib.parse.urlencode({"created": f"<{_utc(before)}"})
    page = _RunPage.model_validate(get(f"/repos/{repo}/actions/workflows/{workflow.id}/runs?{query}"))
    if len(page.workflow_runs) != min(count, page.total_count):
        raise ValueError("GitHub's run list does not match its own count")
    if status == "success" and any(run.conclusion != "success" for run in page.workflow_runs):
        raise ValueError("GitHub sent a run that did not succeed as a success")
    return page.workflow_runs


def _list_files(repo: str, get: Get) -> list[str]:
    """Names of the workflow files on the default branch. A cut-short list fails :class:`_Tree`."""
    tree = _Tree.model_validate(get(f"/repos/{repo}/git/trees/HEAD:{WORKFLOW_DIR}")).tree
    return [entry.path for entry in tree if entry.type == "blob" and entry.path.endswith((".yml", ".yaml"))]


def _text(repo: str, path: str, get: Get, ref: str = "HEAD") -> str:
    blob = _File.model_validate(get(f"/repos/{repo}/contents/{urllib.parse.quote(path)}?ref={ref}"))
    content = base64.b64decode(blob.content)
    if len(content) != blob.size:
        raise ValueError("the file is not the size GitHub says it is")
    return content.decode()


def _schedules_at(repo: str, path: str, workflow: _Workflow, moment: datetime, get: Get) -> list[Schedule]:
    """The schedules the file declared at ``moment``; ``[]`` when it did not exist or had none."""
    query = urllib.parse.urlencode({"path": path, "until": _utc(moment), "per_page": 1})
    commits = TypeAdapter(list[_Commit]).validate_python(get(f"/repos/{repo}/commits?{query}"))
    if commits:
        return read_schedule(_text(repo, path, get, commits[0].sha))
    if _runs(repo, workflow, "completed", 1, get, before=moment):
        raise ValueError("GitHub lists scheduled runs from before the file's first commit")
    return []


def _check_file(repo: str, path: str, workflow: _Workflow | None, get: Get, now: datetime) -> tuple[State, str] | None:
    """One workflow file's state and reason, or None when it declares no schedule."""
    schedules = read_schedule(_text(repo, path, get))
    if not schedules:
        return None
    if workflow is None:
        return "unknown", "the file declares a schedule, but GitHub has no workflow registered for it"
    if workflow.state == "disabled_manually":
        return "disabled", "switched off by a person; the file still declares a schedule"
    if workflow.state in ("disabled_inactivity", "disabled_fork"):
        return "stopped", "GitHub switched the schedule off; re-enable it or remove the schedule"
    if workflow.state != "active":
        return "unknown", "GitHub reports a workflow state this check does not know"
    deadline = _deadline(schedules, now)
    success = next((_past(run.created_at, now) for run in _runs(repo, workflow, "success", 1, get)), None)
    if success is None or success < deadline:
        before = [] if _past(workflow.created_at, now) >= deadline else _schedules_at(
            repo, path, workflow, deadline, get)
        if not before:
            return "new", "it had no schedule yet when the last run it must show was due"
        # A schedule that changed since then is held to the one it replaced.
        deadline = min(deadline, _deadline(before, now))
    if success is not None and success >= deadline:
        return "ok", f"succeeded {_span(now - success)} ago"
    last = f"last success {_span(now - success)} ago" if success else "it has never succeeded"
    due = f"{last}, one was due within {_span(now - deadline)}"
    runs = _runs(repo, workflow, "completed", RUNS_READ, get)
    since = Counter(run.conclusion for run in runs if _past(run.created_at, now) >= deadline)
    if since["success"]:
        raise ValueError("GitHub's run lists disagree about a success")
    if not runs:
        return "never_ran", "no scheduled run has ever completed"
    if not since:
        return "stopped", f"no scheduled run completed since; {due}"
    if failed := sum(since[conclusion] for conclusion in FAILED):
        return "failing", f"{failed} of the newest {since.total()} scheduled runs failed; {due}"
    return "no_result", f"its newest {since.total()} scheduled runs ended without a success or a failure; {due}"


def _succeeded_since(repo: str, workflow: _Workflow, branch: str, start: datetime, get: Get, now: datetime) -> bool:
    """Whether a run on the default branch, of any event, that started after ``start`` succeeded."""
    query = urllib.parse.urlencode({"branch": branch, "status": "success", "per_page": 1, "exclude_pull_requests": "true"})
    page = _SuccessPage.model_validate(get(f"/repos/{repo}/actions/workflows/{workflow.id}/runs?{query}"))
    if len(page.workflow_runs) != min(1, page.total_count):
        raise ValueError("GitHub's run list does not match its own count")
    return any(_past(run.created_at, now) > start for run in page.workflow_runs)


def _check_pushes(repo: str, workflow: _Workflow, branch: str, get: Get, now: datetime) -> tuple[State, str] | None:
    """The state that pushes to the default branch give the workflow, or None when no push decides."""
    found = _newest_push(repo, workflow, branch, get, now)
    if found is None:
        return None
    state, reason, start = found
    # No push can clear the failure of a file that no longer runs on pushes, so a later success of any kind does.
    if (state == "red" and not declares_push(_text(repo, workflow.path, get))
            and _succeeded_since(repo, workflow, branch, start, get, now)):
        return None
    return state, reason


def _newest_push(repo: str, workflow: _Workflow, branch: str, get: Get, now: datetime) -> tuple[State, str, datetime] | None:
    """State, reason and start of the newest decisive push run on the default branch, or None when none decides."""
    query = urllib.parse.urlencode({"event": "push", "branch": branch, "per_page": RUNS_READ,
                                    "exclude_pull_requests": "true"})
    page = _PushPage.model_validate(get(f"/repos/{repo}/actions/workflows/{workflow.id}/runs?{query}"))
    if len(page.workflow_runs) != min(RUNS_READ, page.total_count):
        raise ValueError("GitHub's run list does not match its own count")
    for run in page.workflow_runs:
        _ = _past(run.created_at, now)
        _ = _past(run.updated_at, now)
    for index, run in enumerate(page.workflow_runs):
        if run.status != "completed" or run.conclusion in ("skipped", "neutral", "stale"):
            continue
        if run.conclusion == "cancelled":
            # A run started shortly after a cancelled one replaced it, as a rerun does;
            # a job killed at its time limit has no such successor.
            ended = run.updated_at
            if any(newer.created_at <= ended + timedelta(minutes=2) for newer in page.workflow_runs[:index]):
                continue
            return "red", "the push run was cancelled; a time limit ends a run that way too", run.created_at
        if run.conclusion == "success":
            return "green", f"push succeeded {_span(now - run.created_at)} ago", run.created_at
        if run.conclusion in FAILED:
            return "red", f"push {run.conclusion} {_span(now - run.created_at)} ago", run.created_at
    return None


def _check_any_event(repo: str, workflow: _Workflow, get: Get, now: datetime) -> tuple[State, str] | None:
    """The state the newest completed run of any event gives, or None when no run decides."""
    if _declares_any(_text(repo, workflow.path, get), PULL_REQUEST_TRIGGERS):
        return None
    query = urllib.parse.urlencode({"per_page": RUNS_READ, "exclude_pull_requests": "true"})
    page = _EventPage.model_validate(get(f"/repos/{repo}/actions/workflows/{workflow.id}/runs?{query}"))
    if len(page.workflow_runs) != min(RUNS_READ, page.total_count):
        raise ValueError("GitHub's run list does not match its own count")
    for run in page.workflow_runs:
        _ = _past(run.created_at, now)
    for run in page.workflow_runs:
        if run.status != "completed" or run.conclusion in ("skipped", "neutral", "stale", "cancelled"):
            continue
        if run.conclusion == "success":
            return "ran", f"{run.event} succeeded {_span(now - run.created_at)} ago"
        if run.conclusion in FAILED:
            return "ran_red", f"{run.event} {run.conclusion} {_span(now - run.created_at)} ago"
    return None


def _grade_files(repo: str, get: Get, now: datetime) -> Iterator[tuple[str, State, str]]:
    """``(file name, state, reason)`` for schedules and active default-branch workflows."""
    branch = _Repository.model_validate(get(f"/repos/{repo}")).default_branch
    registered = _list_workflows(repo, get)
    for name in _list_files(repo, get):
        path = f"{WORKFLOW_DIR}/{name}"
        try:
            graded = _check_file(repo, path, registered.get(path), get, now)
        except GitHubRateLimitFault:
            raise  # every later read would wait out the same limit
        except Exception as exc:  # noqa: BLE001 - reported as unknown, so one bad answer stays in its own repository
            graded = ("unknown", f"could not be read: {failure_location(exc)}")
        gave_result = graded is not None
        if graded is not None:
            state, reason = graded
            yield name, state, reason
        workflow = registered.get(path)
        if workflow is not None and workflow.state == "active":
            try:
                pushed = _check_pushes(repo, workflow, branch, get, now)
            except GitHubRateLimitFault:
                raise
            except Exception as exc:  # noqa: BLE001 - a bad answer is unknown for this file
                pushed = ("unknown", f"could not be read: {failure_location(exc)}")
            if pushed is not None:
                state, reason = pushed
                yield name, state, reason
                gave_result = True
            if not gave_result:
                try:
                    other = _check_any_event(repo, workflow, get, now)
                except GitHubRateLimitFault:
                    raise
                except Exception as exc:  # noqa: BLE001 - a bad answer is unknown for this file
                    other = ("unknown", f"could not be read: {failure_location(exc)}")
                if other is not None:
                    state, reason = other
                    yield name, state, reason


def _row(repo: str, name: str, results: Sequence[tuple[State, str]]) -> Row:
    """One file's row from all its results: the worst decides."""
    states = {state for state, _ in results}
    return Row(origin=f"{repo.partition('/')[2]}/{WORKFLOW_DIR}/{name}",
               state="error" if "unknown" in states else "attention" if states.intersection((*FAULTS, "ran_red")) else "ok",
               detail="; ".join(f"{state}: {reason}" for state, reason in results))


def measure_repository(
    repo: str, settings: Repository, get: Get, now: datetime, max_age: timedelta) -> tuple[Measurement, list[Row]]:
    """One repository's measurement, the worst of its workflows, and a row for each graded file.

    A repository that could not be read to the end has no rows.
    """
    results: dict[str, list[tuple[State, str]]] = {}
    counts: Counter[State] = Counter()
    faults: list[str] = []
    notes: list[str] = []
    graded = False
    unmatched = {name: position for position, name in enumerate(settings.known_failing, start=1)}
    try:
        for name, state, reason in _grade_files(repo, get, now):
            # Count evidence before accepting a failure, so a known red is not a graded schedule.
            graded |= state in (GRADED if settings.scheduled else ("red", "green"))
            unmatched.pop(name, None)
            until = settings.known_failing.get(name)
            if state in ("failing", "red", "ran_red") and until is not None and now.astimezone(timezone.utc).date() <= until:
                state, reason = "known", f"{reason}; accepted until {until}"
            counts[state] += 1
            results.setdefault(name, []).append((state, reason))
            if state not in ("ok", "green", "ran"):
                (faults if state in (*FAULTS, "unknown") else notes).append(f"{name} {state}: {reason}")
        for position in unmatched.values():
            counts["unknown"] += 1
            faults.append(f"known_failing entry {position} does not name a graded workflow here")
    except Exception as exc:  # noqa: BLE001 - reported as unknown, so one bad answer stays in its own repository
        counts["unknown"] += 1
        results.clear()
        faults.insert(0, f"the repository could not be read: {failure_location(exc)}")
    if not graded:
        faults.append("no schedule could be graded" if settings.scheduled
                      else "no default-branch push could be graded")
    unknown = counts["unknown"] or not graded
    total = ", ".join(f"{count} {state}" for state, count in counts.most_common()) or "none"
    measurement = Measurement(
        key=repo, state="unknown" if unknown else "attention" if faults else "ok",
        detail="; ".join([*faults, *notes, f"workflow results: {total}"]),
        observed_at=now, max_age=max_age, final_at=now)
    return measurement, [_row(repo, name, found) for name, found in results.items()]


def measure_owner(
    owner: str, watched: Sequence[str], unwatched: Mapping[str, str], read_list: Callable[[str], Mapping[str, bool]],
    now: datetime, max_age: timedelta,
) -> Measurement:
    """Compare one owner's live inventory with declared coverage, using the shared GitHub reader."""
    try:
        listed = read_list(owner)
        if not listed:
            raise ValueError("GitHub lists no repositories for the owner")
        live = {name.casefold(): name for name, archived in listed.items() if not archived}
    except Exception as exc:  # noqa: BLE001 - a failed inventory must not hide repository measurements
        return Measurement(
            key=f"{owner}/*", state="unknown",
            detail=f"the owner's repository list could not be read: {failure_location(exc)}",
            observed_at=now, final_at=now, max_age=max_age)
    excused = {name.casefold() for name in unwatched}
    covered = {name.casefold() for name in watched} | excused
    uncovered = sorted(name for folded, name in live.items() if folded not in covered)
    stale = sorted(name for name in unwatched if name.casefold() not in live)
    faults = [f"not covered by the config: {', '.join(uncovered)}"] if uncovered else []
    if stale:
        faults.append(f"unwatched entries not listed as live: {', '.join(stale)}")
    return Measurement(
        key=f"{owner}/*", state="attention" if faults else "ok",
        detail="; ".join([*faults, f"{len(live)} non-archived repositories listed"]),
        observed_at=now, final_at=now, max_age=max_age)


def measure(config: Config, now: datetime, rows: list[Row]) -> Iterator[Measurement]:
    """Measure repositories and enabled owner coverage; only repositories add workflow rows."""
    token = os.environ["GH_TOKEN"]
    for repo, settings in config.repositories.items():
        measurement, found = measure_repository(
            repo, settings, lambda path: api_json("GET", path, token)[0], now, timedelta(minutes=config.cadence_minutes))
        rows += found
        yield measurement

    def rest_get(path: str, *, token: str) -> object:
        return api_json("GET", path, token)[0]

    for owner in config.coverage_owners:
        unwatched = {name: reason for name, reason in config.unwatched.items()
                     if name.partition("/")[0].casefold() == owner.casefold()}
        yield measure_owner(
            owner, list(config.repositories), unwatched,
            lambda org: list_owner_repos_archived_flags(org, token, rest_fn=rest_get),
            now, timedelta(minutes=config.cadence_minutes))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.workflow_health", description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.epilog = f"A known_failing date may lie at most {MAX_ACCEPTED.days} days ahead."
    loaded = read_config(parser, argv, Config, Repository, component="workflow_health")
    if loaded is None:
        return 1
    config, publish = loaded
    now = datetime.now(timezone.utc)  # before run_check starts, which refuses an ok that became final later
    rows: list[Row] = []
    code = run_check(
        config.check_id, lambda: measure(config, now, rows), label="Scheduled workflow health",
        expected=frozenset(config.repositories) | frozenset(f"{owner}/*" for owner in config.coverage_owners),
        bucket=config.bucket, cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes, publish=publish)
    if rows:  # without any, the old rows stay, and their time shows their age
        try:
            store_rows(config.check_id, sorted(rows, key=lambda row: row["origin"]), bucket=config.bucket, now=now,
                       publish=publish)
        except Exception as exc:  # noqa: BLE001 - the verdicts are published; the exit status says the run failed
            print(json.dumps({"component": config.check_id, "step": "rows", "status": "error",
                              "reason": failure_location(exc)}), flush=True)
            return 1
    return code


if __name__ == "__main__":
    sys.exit(main())
