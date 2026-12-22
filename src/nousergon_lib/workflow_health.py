"""Which scheduled GitHub Actions workflows have stopped, never ran, or keep failing?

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

Repositories are written ``owner/name``.
``known_failing`` maps a workflow's file name to the last UTC day on which its failure is
accepted, written as a plain YAML date without quotes. After it the workflow is a fault
again, and until then only ``failing`` is accepted: a workflow that stops still needs
attention. An entry for a file that is not a scheduled workflow there makes the repository
``unknown``, and one that lies too far ahead stops the run. List only repositories that have a
schedule running: one where no schedule could be graded, because it has none or all are
new or disabled, is ``unknown``, not ok.

A workflow is ok only while its newest successful scheduled run is young enough: it must have
started at or after the last fire but one, not counting a fire so recent that its run may still
be starting (GitHub starts runs late). So one missed or failed run is not a fault. Nothing else
makes a workflow ok. The other states say why there is no such success:

=========== =====================================================================
failing     a run since then failed
stopped     no run since then, or GitHub switched the schedule off
never_ran   no scheduled run has ever completed
no_result   runs since then only ended cancelled or skipped
unknown     it could not be read
known       failing as declared in ``known_failing``: reported, not a fault
disabled    a person switched it off: reported, not a fault
new         the file had no schedule yet at that time: reported, not a fault
=========== =====================================================================

The repository is ``unknown`` if any workflow is or if none could be graded, else
``attention`` if any is at fault, else ok. Only ``event=schedule`` runs count, so a manual run
does not clear a fault; the next scheduled one does. A workflow whose job usually skips itself
has too few successes to be ok. ``GH_TOKEN`` needs read access to Actions and contents.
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
from collections.abc import Callable, Iterator, Sequence
from datetime import date, datetime, timedelta, timezone
from itertools import groupby, islice
from pathlib import Path
from typing import Annotated, Literal, NamedTuple, cast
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
    field_validator,
)

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.github_http import GitHubRateLimitFault, api_json
from nousergon_lib.run_check import CLOCK_SKEW, Measurement, run_check
from nousergon_lib.yaml_strict import safe_load_unique

State = Literal["ok", "failing", "stopped", "never_ran", "no_result", "unknown", "known", "disabled", "new"]
FAULTS: tuple[State, ...] = ("failing", "stopped", "never_ran", "no_result")
#: At least one of these must hold in a repository, or nothing was graded there.
GRADED: tuple[State, ...] = ("ok", "known", *FAULTS)

WORKFLOW_DIR = ".github/workflows"
RUNS_READ = 10
#: GitHub starts scheduled runs hours late under load, so a run this young may still be missing.
START_DELAY = timedelta(hours=6)
#: Furthest a known failure may be accepted ahead, so that no entry becomes permanent.
MAX_ACCEPTED = timedelta(days=60)
DAY = timedelta(days=1)
FAILED = frozenset({"failure", "timed_out", "startup_failure", "action_required"})

Get = Callable[[str], object]
Count = Annotated[StrictInt, Field(ge=0)]


class Repository(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    #: Workflow file name to the last UTC day on which its failure is accepted.
    known_failing: dict[str, date] = Field(default_factory=dict)

    @field_validator("known_failing")
    @classmethod
    def _within_reach(cls, value: dict[str, date]) -> dict[str, date]:
        if any(until > datetime.now(timezone.utc).date() + MAX_ACCEPTED for until in value.values()):
            raise ValueError("an end date is too far ahead")
        return value


class Config(BaseModel):
    """The operator's config file."""

    model_config = ConfigDict(extra="forbid", strict=True)

    check_id: str
    bucket: str
    #: How often the caller really runs this, and how late a run may be before its record is stale.
    cadence_minutes: Annotated[int, Field(gt=0)]
    grace_minutes: Annotated[int, Field(gt=0)]
    repositories: dict[
        Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")], Repository
    ] = Field(min_length=1)


class _Workflow(BaseModel):
    id: StrictInt
    path: str
    state: str
    created_at: AwareDatetime


class _WorkflowPage(BaseModel):
    total_count: Count
    workflows: list[_Workflow]


class _Run(BaseModel):
    event: Literal["schedule"]  # what the query asked for; anything else is a wrong answer
    status: Literal["completed"]
    conclusion: Literal["success", "failure", "timed_out", "startup_failure", "action_required",
                        "cancelled", "skipped", "neutral", "stale"]
    created_at: AwareDatetime


class _RunPage(BaseModel):
    total_count: Count
    workflow_runs: list[_Run]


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


def read_schedule(text: str) -> list[Schedule]:
    """Every schedule a workflow file declares; ``[]`` when it has none.

    Raises ``ValueError``, and nothing else, when the file or a schedule in it cannot be read.
    """
    try:
        loaded = safe_load_unique(text)
    except Exception:  # noqa: BLE001 - PyYAML lets KeyError, RecursionError and others out for bad input
        raise ValueError("the workflow file is not readable YAML") from None
    if not isinstance(loaded, dict):
        raise ValueError("the workflow file is not a YAML mapping")
    doc = cast("dict[object, object]", loaded)
    trigger = doc.get("on", doc.get(True))  # YAML 1.1 reads a bare `on` key as True
    if trigger == "schedule" or (isinstance(trigger, list) and "schedule" in trigger):
        raise ValueError("the file declares a schedule without a cron")
    if not isinstance(trigger, dict) or "schedule" not in trigger:
        return []
    entries = cast("dict[object, object]", trigger)["schedule"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("the file declares a schedule without a cron")
    return [_entry(value) for value in cast("list[object]", entries)]


def _fires_back(cron: str, start: datetime) -> CronSim:
    if len(cron.split()) != 5:  # cronsim also reads a sixth field, seconds; GitHub does not
        raise ValueError("not a five-field cron")
    try:
        return CronSim(cron, start, reverse=True)
    except (CronSimError, AssertionError):  # it asserts on some forms GitHub does not have, such as "5L/2"
        raise ValueError("unreadable cron") from None


def last_fires(schedules: Sequence[Schedule], before: datetime, count: int) -> list[datetime]:
    """The ``count`` latest times before ``before`` at which any of ``schedules`` fires, newest first.

    Raises ``ValueError`` for an unreadable cron or timezone, or when it does not fire that often.
    """
    try:
        zones = [ZoneInfo(schedule.timezone) for schedule in schedules]
    except (KeyError, ValueError, OSError):
        raise ValueError("unknown timezone") from None
    fires = heapq.merge(*(_fires_back(schedule.cron, before.astimezone(zone))
                          for schedule, zone in zip(schedules, zones)), reverse=True)
    latest = list(islice((fire for fire, _ in groupby(fires)), count))
    if len(latest) < count:
        raise ValueError("the schedule does not fire often enough")
    return latest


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


def _schedules(repo: str, path: str, get: Get, ref: str = "HEAD") -> list[Schedule]:
    blob = _File.model_validate(get(f"/repos/{repo}/contents/{urllib.parse.quote(path)}?ref={ref}"))
    content = base64.b64decode(blob.content)
    if len(content) != blob.size:
        raise ValueError("the file is not the size GitHub says it is")
    return read_schedule(content.decode())


def _schedules_at(repo: str, path: str, workflow: _Workflow, moment: datetime, get: Get) -> list[Schedule]:
    """The schedules the file declared at ``moment``; ``[]`` when it did not exist or had none."""
    query = urllib.parse.urlencode({"path": path, "until": _utc(moment), "per_page": 1})
    commits = TypeAdapter(list[_Commit]).validate_python(get(f"/repos/{repo}/commits?{query}"))
    if commits:
        return _schedules(repo, path, get, commits[0].sha)
    if _runs(repo, workflow, "completed", 1, get, before=moment):
        raise ValueError("GitHub lists scheduled runs from before the file's first commit")
    return []


def _check_file(repo: str, path: str, workflow: _Workflow | None, get: Get, now: datetime) -> tuple[State, str] | None:
    """One workflow file's state and reason, or None when it declares no schedule."""
    schedules = _schedules(repo, path, get)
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


def _grade_files(repo: str, get: Get, now: datetime) -> Iterator[tuple[str, State, str]]:
    """``(file name, state, reason)`` for each scheduled workflow."""
    registered = _list_workflows(repo, get)
    for name in _list_files(repo, get):
        path = f"{WORKFLOW_DIR}/{name}"
        try:
            graded = _check_file(repo, path, registered.get(path), get, now)
        except GitHubRateLimitFault:
            raise  # every later read would wait out the same limit
        except Exception as exc:  # noqa: BLE001 - reported as unknown, so one bad answer stays in its own repository
            graded = ("unknown", f"could not be read: {failure_location(exc)}")
        if graded is not None:
            state, reason = graded
            yield name, state, reason


def measure_repository(repo: str, settings: Repository, get: Get, now: datetime, max_age: timedelta) -> Measurement:
    """One repository's measurement: the worst of its workflows, naming each that is not ok."""
    counts: Counter[State] = Counter()
    faults: list[str] = []
    notes: list[str] = []
    unmatched = {name: position for position, name in enumerate(settings.known_failing, start=1)}
    try:
        for name, state, reason in _grade_files(repo, get, now):
            unmatched.pop(name, None)
            until = settings.known_failing.get(name)
            if state == "failing" and until is not None and now.astimezone(timezone.utc).date() <= until:
                state, reason = "known", f"{reason}; accepted until {until}"
            counts[state] += 1
            if state != "ok":
                (faults if state in (*FAULTS, "unknown") else notes).append(f"{name} {state}: {reason}")
        for position in unmatched.values():
            counts["unknown"] += 1
            faults.append(f"known_failing entry {position} does not name a scheduled workflow here")
    except Exception as exc:  # noqa: BLE001 - reported as unknown, so one bad answer stays in its own repository
        counts["unknown"] += 1
        faults.insert(0, f"the repository could not be read: {failure_location(exc)}")
    if not any(counts[state] for state in GRADED):
        faults.append("no schedule could be graded")
    unknown = counts["unknown"] or not any(counts[state] for state in GRADED)
    total = ", ".join(f"{count} {state}" for state, count in counts.most_common()) or "none"
    return Measurement(
        key=repo, state="unknown" if unknown else "attention" if faults else "ok",
        detail="; ".join([*faults, *notes, f"scheduled workflows: {total}"]),
        observed_at=now, max_age=max_age, final_at=now)


def measure(config: Config, now: datetime) -> Iterator[Measurement]:
    token = os.environ["GH_TOKEN"]
    for repo, settings in config.repositories.items():
        yield measure_repository(repo, settings, lambda path: api_json("GET", path, token)[0],
                                 now, timedelta(minutes=config.cadence_minutes))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.workflow_health", description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.epilog = f"A known_failing date may lie at most {MAX_ACCEPTED.days} days ahead."
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--publish", action="store_true", help="store the record; only the unit file passes this")
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        parser.error("unrecognized arguments")  # argparse's own text repeats them
    try:
        config = Config.model_validate(safe_load_unique(args.config.read_text(encoding="utf-8")))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(json.dumps({"component": "workflow_health", "step": "config", "status": "error",
                          "reason": failure_location(exc)}), flush=True)
        return 1
    now = datetime.now(timezone.utc)  # before run_check starts, which refuses an ok that became final later
    return run_check(
        config.check_id, lambda: measure(config, now), label="Scheduled workflow health",
        expected=frozenset(config.repositories), bucket=config.bucket, cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes, publish=args.publish)


if __name__ == "__main__":
    sys.exit(main())
