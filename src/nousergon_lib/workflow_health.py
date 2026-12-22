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

Each scheduled workflow gets one state, and its repository the worst of them:

=========== =====================================================================
ok          runs on time, and recent runs succeed
failing     its newest runs failed, or most recent runs did (see :func:`_failing`)
stopped     no completed run for two cron intervals, or GitHub switched it off
never_ran   declared for two cron intervals without a completed scheduled run
unknown     it could not be measured; never counted healthy
known       failing as declared in ``known_failing``: reported, not a fault
disabled    a person switched it off: reported, not a fault
new         file changed recently, first run still due: reported, not a fault
=========== =====================================================================

Only ``event=schedule`` runs count, so a manual run does not clear a fault; the next
scheduled one does. ``GH_TOKEN`` needs read access to Actions and contents.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import sys
import urllib.parse
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal

import yaml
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

from nousergon_lib.cron import cron_interval_minutes, read_schedule
from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.github_http import GitHubRateLimitFault, api_json
from nousergon_lib.run_check import CLOCK_SKEW, Measurement, run_check
from nousergon_lib.yaml_strict import safe_load_unique

State = Literal["ok", "failing", "stopped", "never_ran", "unknown", "known", "disabled", "new"]
FAULTS: tuple[State, ...] = ("failing", "stopped", "never_ran")
#: At least one of these must hold in a repository, or nothing was graded there.
GRADED: tuple[State, ...] = ("ok", "known", *FAULTS)

WORKFLOW_DIR = ".github/workflows"
RUNS_READ = 10
#: GitHub starts scheduled runs hours late under load, so a fast cron gets at least this.
START_DELAY = timedelta(hours=6)
#: Furthest a known failure may be accepted ahead, so that no entry becomes permanent.
MAX_ACCEPTED = timedelta(days=60)
DAY, WEEK = timedelta(days=1), timedelta(days=7)
FAILED = frozenset({"failure", "timed_out", "startup_failure", "action_required"})

Get = Callable[[str], object]
Count = Annotated[StrictInt, Field(ge=0)]
_READ_ERRORS = (OSError, ValueError, LookupError, yaml.YAMLError, http.client.HTTPException)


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
    #: Only success and :data:`FAILED` count; the others say nothing either way.
    conclusion: Literal["success", "failure", "timed_out", "startup_failure", "action_required",
                        "cancelled", "skipped", "neutral", "stale"]
    created_at: AwareDatetime


class _RunPage(BaseModel):
    total_count: Count
    workflow_runs: list[_Run]


class _Signature(BaseModel):
    date: AwareDatetime


class _CommitDetail(BaseModel):
    committer: _Signature


class _Commit(BaseModel):
    commit: _CommitDetail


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


def _failing(results: Sequence[bool], interval: timedelta) -> bool:
    """Whether ``results`` (True = success, newest first, not empty) is a failing workflow.

    Two equal results in a row decide; between them, a majority of the last five does, so
    one flake is not a fault and one lucky success does not end one. A workflow that runs
    weekly or slower, or has never succeeded, is failing on its newest run alone.
    """
    if interval >= WEEK or not any(results):
        return not results[0]
    if len(results) == 1 or results[0] == results[1]:
        return not results[0]
    recent = results[:5]
    return recent.count(False) * 2 > len(recent)


def _span(delta: timedelta) -> str:
    return f"{delta / DAY:.1f} days" if delta >= DAY else f"{delta / timedelta(hours=1):.1f} hours"


def _age(moment: datetime, now: datetime) -> timedelta:
    if moment - now > CLOCK_SKEW:
        raise ValueError("a date in the future")  # would read as recent for as long as it lies ahead
    return now - moment


def grade(state: str, crons: Sequence[str], runs: Sequence[_Run], declared_at: datetime,
          now: datetime) -> tuple[State, str]:
    """State and one-line reason, from the schedule and its newest completed runs (newest first)."""
    if state == "disabled_manually":
        return "disabled", "switched off by a person; the file still declares a schedule"
    if state in ("disabled_inactivity", "disabled_fork"):
        return "stopped", "GitHub switched the schedule off; re-enable it or remove the schedule"
    if state != "active":
        return "unknown", "GitHub reports a workflow state this check does not know"
    minutes = cron_interval_minutes(crons)
    if minutes is None:
        return "unknown", "no interval can be read from its cron"
    interval = timedelta(minutes=minutes)
    limit = max(2 * interval, interval + START_DELAY)
    if not runs:
        age = _age(declared_at, now)
        reason = f"no completed scheduled run; the file last changed {_span(age)} ago and a run is due every {_span(interval)}"
        return ("new" if age <= limit else "never_ran"), reason
    age = _age(runs[0].created_at, now)
    if age > limit:
        return "stopped", f"last completed scheduled run started {_span(age)} ago; one is due every {_span(interval)}"
    ended = [run for run in runs if run.conclusion in FAILED | {"success"}]
    if not ended or _age(ended[0].created_at, now) > limit:
        return "unknown", (f"none of its last {len(runs)} scheduled runs is both recent ({_span(limit)}) "
                           "and a success or a failure")
    results = [run.conclusion == "success" for run in ended]
    counted = f"{results.count(False)} of the last {len(results)} scheduled runs failed"
    if _failing(results, interval):
        return "failing", f"{counted}, newest run {'succeeded' if results[0] else 'failed'}"
    return "ok", counted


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


def _completed_runs(repo: str, workflow: _Workflow, get: Get) -> list[_Run]:
    """The newest completed scheduled runs. An empty list is GitHub's own count of zero."""
    query = f"event=schedule&status=completed&per_page={RUNS_READ}&exclude_pull_requests=true"
    page = _RunPage.model_validate(get(f"/repos/{repo}/actions/workflows/{workflow.id}/runs?{query}"))
    if len(page.workflow_runs) != min(RUNS_READ, page.total_count):
        raise ValueError("GitHub's run list does not match its own count")
    return sorted(page.workflow_runs, key=lambda run: run.created_at, reverse=True)


def _list_files(repo: str, get: Get) -> list[str]:
    """Names of the workflow files on the default branch. A cut-short list fails :class:`_Tree`."""
    tree = _Tree.model_validate(get(f"/repos/{repo}/git/trees/HEAD:{WORKFLOW_DIR}")).tree
    return [entry.path for entry in tree if entry.type == "blob" and entry.path.endswith((".yml", ".yaml"))]


def _check_file(repo: str, path: str, workflow: _Workflow | None, get: Get, now: datetime) -> tuple[State, str] | None:
    """One workflow file's state, or None when it declares no schedule."""
    quoted = urllib.parse.quote(path)
    blob = _File.model_validate(get(f"/repos/{repo}/contents/{quoted}"))
    content = base64.b64decode(blob.content)
    if len(content) != blob.size:
        raise ValueError("the file is not the size GitHub says it is")
    crons = read_schedule(content.decode())
    if not crons:
        return None
    if workflow is None:
        return "unknown", "the file declares a schedule, but GitHub has no workflow registered for it"
    runs = _completed_runs(repo, workflow, get) if workflow.state == "active" else []
    declared_at = workflow.created_at
    if workflow.state == "active" and not runs:
        # The schedule may be newer than the workflow, so its clock starts at the file's last change.
        commits = TypeAdapter(list[_Commit]).validate_python(get(f"/repos/{repo}/commits?path={quoted}&per_page=1"))
        declared_at = max(declared_at, commits[0].commit.committer.date)
    return grade(workflow.state, crons, runs, declared_at, now)


def _grade_files(repo: str, get: Get, now: datetime) -> Iterator[tuple[str, State, str]]:
    """``(file name, state, reason)`` for each scheduled workflow."""
    registered = _list_workflows(repo, get)
    for name in _list_files(repo, get):
        path = f"{WORKFLOW_DIR}/{name}"
        try:
            graded = _check_file(repo, path, registered.get(path), get, now)
        except GitHubRateLimitFault:
            raise  # every later read would wait out the same limit
        except _READ_ERRORS as exc:
            graded = ("unknown", f"could not be read: {failure_location(exc)}")
        if graded is not None:
            state, reason = graded
            yield name, state, reason


def measure_repository(repo: str, settings: Repository, get: Get, now: datetime, max_age: timedelta) -> Measurement:
    """One repository's measurement: the worst of its workflows, naming each that is not ok."""
    counts: Counter[State] = Counter()
    faults: list[str] = []
    notes: list[str] = []
    unmatched = set(settings.known_failing)
    try:
        for name, state, reason in _grade_files(repo, get, now):
            unmatched.discard(name)
            until = settings.known_failing.get(name)
            if state == "failing" and until is not None and now.astimezone(timezone.utc).date() <= until:
                state, reason = "known", f"{reason}; accepted until {until}"
            counts[state] += 1
            if state != "ok":
                (faults if state in (*FAULTS, "unknown") else notes).append(f"{name} {state}: {reason}")
        for name in sorted(unmatched):
            counts["unknown"] += 1
            faults.append(f"known_failing names {name}, which is not a scheduled workflow here")
    except _READ_ERRORS as exc:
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


def measure(config: Config) -> Iterator[Measurement]:
    token = os.environ["GH_TOKEN"]
    for repo, settings in config.repositories.items():
        yield measure_repository(repo, settings, lambda path: api_json("GET", path, token)[0],
                                 datetime.now(timezone.utc), timedelta(minutes=config.cadence_minutes))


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
    return run_check(
        config.check_id, lambda: measure(config), label="Scheduled workflow health",
        expected=frozenset(config.repositories), bucket=config.bucket, cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes, publish=args.publish)


if __name__ == "__main__":
    sys.exit(main())
