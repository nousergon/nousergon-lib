"""Which scheduled GitHub Actions workflows have stopped, never ran, or keep failing?

    python -m nousergon_lib.workflow_health owner/repo... --cadence-minutes 1440 --bucket NAME

GitHub mails a failed scheduled run to one person (whoever last edited the cron) and
turns schedules off after 60 days without activity in a public repository. It tells
nobody about a schedule that is not running. This reads each named repository and
publishes one ``fleet_check_result`` envelope, green or not, so a dead checker goes
stale on the console. Every workflow gets one state:

=========== =====================================================================
ok          runs on time, and recent runs succeed
failing     its newest runs failed, or most recent runs did (see :func:`_failing`)
stopped     no completed run for two cron intervals, or GitHub switched it off
never_ran   declared for two cron intervals without a completed scheduled run
unknown     it could not be measured; never counted healthy
disabled    a person switched it off: reported, not a fault
new         file changed recently, first run still due: reported, not a fault
=========== =====================================================================

Only ``event=schedule`` runs count, so a manual run does not clear a finding; the next
scheduled one does. The token (``GH_TOKEN``) needs read access to Actions and
contents. Exit code: 0 no faults, 1 faults or unknowns, 2 nothing could be
measured or the result was not published.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import logging
import os
import sys
import urllib.error
import urllib.parse
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, cast

import yaml
from pydantic import BaseModel, TypeAdapter

from nousergon_lib import fleet_check_result
from nousergon_lib.cron import cron_interval_minutes, schedule_crons
from nousergon_lib.github_http import GitHubRateLimitFault, api_json

logger = logging.getLogger(__name__)

State = Literal["ok", "failing", "stopped", "never_ran", "unknown", "disabled", "new"]
FAULTS: tuple[State, ...] = ("failing", "stopped", "never_ran", "unknown")

CHECK_ID = "scheduled_workflow_health"
WORKFLOW_DIR = ".github/workflows"
RUNS_READ = 10
#: GitHub starts scheduled runs hours late under load, so a fast cron gets at least this.
START_DELAY = timedelta(hours=6)
DAY, WEEK = timedelta(days=1), timedelta(days=7)
#: Every other completed conclusion (cancelled, skipped, neutral) says nothing either way.
FAILED = frozenset({"failure", "timed_out", "startup_failure", "action_required"})

Get = Callable[[str], object]
_READ_ERRORS = (OSError, ValueError, LookupError, yaml.YAMLError, http.client.HTTPException)


class _Workflow(BaseModel):
    id: int
    path: str
    state: str
    created_at: datetime


class _WorkflowPage(BaseModel):
    total_count: int
    workflows: list[_Workflow]


class _Run(BaseModel):
    status: str
    conclusion: str | None
    created_at: datetime


class _RunPage(BaseModel):
    workflow_runs: list[_Run]


class _Signature(BaseModel):
    date: datetime


class _CommitDetail(BaseModel):
    committer: _Signature


class _Commit(BaseModel):
    commit: _CommitDetail


class _Entry(BaseModel):
    path: str
    type: str


class _File(BaseModel):
    content: str
    encoding: Literal["base64"]  # GitHub sends "none" and no text for a file over 1 MB


@dataclass(frozen=True)
class Verdict:
    """One scheduled workflow's state, or a whole repository's when it was unreadable."""

    key: str
    state: State
    detail: str


def _declared_crons(text: str) -> list[str]:
    """The crons a workflow file declares; raises if it has a schedule but no readable cron."""
    loaded: object = yaml.safe_load(text)
    if not isinstance(loaded, dict):
        raise ValueError("the workflow file is not a YAML mapping")
    doc = cast("dict[object, object]", loaded)
    trigger = doc.get("on", doc.get(True))  # YAML 1.1 reads a bare `on` key as True
    if not isinstance(trigger, dict) or "schedule" not in trigger:
        return []
    crons = schedule_crons(text)
    if not crons:
        raise ValueError("the file declares a schedule, but no cron could be read from it")
    return crons


def _interval(crons: Sequence[str]) -> timedelta:
    """The longest gap to expect between runs.

    ``cron_interval_minutes`` is exact for a cron that repeats weekly and an average for
    the rest, which would call ``0 8 1-3 * *`` stopped every month. Those get a whole
    month, or a year when they name a month.
    """
    fields = [cron.split() for cron in crons]
    if any(len(field) != 5 for field in fields):
        raise ValueError(f"unreadable cron in {list(crons)}")
    weekly = [cron for cron, field in zip(crons, fields) if field[2] == field[3] == "*"]
    if weekly:
        minutes = cron_interval_minutes(weekly)
        if minutes is None:
            raise ValueError(f"no interval for {weekly}")
        return timedelta(minutes=minutes)
    return timedelta(days=31 if any(field[3] == "*" for field in fields) else 366)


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


def grade(state: str, crons: Sequence[str], runs: Sequence[_Run], declared_at: datetime,
          now: datetime) -> tuple[State, str]:
    """State and one-line reason, from the schedule and its newest runs (newest first)."""
    if state == "disabled_manually":
        return "disabled", "switched off by a person; the file still declares a schedule"
    if state.startswith("disabled_"):
        return "stopped", f"GitHub switched the schedule off ({state}); re-enable it or remove the schedule"
    if state != "active":
        return "unknown", f"unrecognised workflow state {state!r}"
    interval = _interval(crons)
    limit = max(2 * interval, interval + START_DELAY)
    completed = [run for run in runs if run.status == "completed"]
    if not completed:
        age = now - declared_at
        counted = f"{len(runs)} scheduled runs, none completed" if runs else "no scheduled run"
        reason = f"{counted}; the file last changed {_span(age)} ago and a run is due every {_span(interval)}"
        return ("new" if age <= limit else "never_ran"), reason
    age = now - completed[0].created_at
    if age > limit:
        return "stopped", f"last completed scheduled run started {_span(age)} ago; one is due every {_span(interval)}"
    results = [run.conclusion == "success" for run in completed if run.conclusion in FAILED | {"success"}]
    if not results:
        return "unknown", f"none of the last {len(completed)} scheduled runs ended in success or failure"
    counted = f"{results.count(False)} of the last {len(results)} scheduled runs failed"
    if _failing(results, interval):
        return "failing", f"{counted}, newest run {'succeeded' if results[0] else 'failed'}"
    return "ok", counted


def _list_workflows(repo: str, get: Get) -> dict[str, _Workflow]:
    found: dict[str, _Workflow] = {}
    page = 1
    while True:
        batch = _WorkflowPage.model_validate(get(f"/repos/{repo}/actions/workflows?per_page=100&page={page}"))
        found.update((item.path, item) for item in batch.workflows)
        if page * 100 >= batch.total_count:
            return found
        page += 1


def _list_files(repo: str, get: Get, registered: dict[str, _Workflow]) -> list[str]:
    """Workflow files on the default branch. A 404 means "none" only if GitHub knows none."""
    try:
        listing = get(f"/repos/{repo}/contents/{WORKFLOW_DIR}")
    except urllib.error.HTTPError as exc:
        if exc.code == 404 and not any(path.startswith(WORKFLOW_DIR) for path in registered):
            return []
        raise
    entries = TypeAdapter(list[_Entry]).validate_python(listing)
    return [entry.path for entry in entries if entry.type == "file" and entry.path.endswith((".yml", ".yaml"))]


def _check_file(repo: str, path: str, workflow: _Workflow | None, get: Get, now: datetime) -> tuple[State, str] | None:
    """One workflow file's state, or None when it declares no schedule."""
    blob = _File.model_validate(get(f"/repos/{repo}/contents/{urllib.parse.quote(path)}"))
    crons = _declared_crons(base64.b64decode(blob.content).decode())
    if not crons:
        return None
    if workflow is None:
        return "unknown", "the file declares a schedule, but GitHub has no workflow registered for it"
    runs: list[_Run] = []
    if workflow.state == "active":
        query = f"event=schedule&per_page={RUNS_READ}&exclude_pull_requests=true"
        runs = _RunPage.model_validate(get(f"/repos/{repo}/actions/workflows/{workflow.id}/runs?{query}")).workflow_runs
    declared_at = workflow.created_at
    if workflow.state == "active" and not any(run.status == "completed" for run in runs):
        # The schedule may be newer than the workflow, so its clock starts at the file's last change.
        commits = get(f"/repos/{repo}/commits?path={urllib.parse.quote(path)}&per_page=1")
        declared_at = TypeAdapter(list[_Commit]).validate_python(commits)[0].commit.committer.date
    return grade(workflow.state, crons, runs, declared_at, now)


def check_repo(repo: str, get: Get, now: datetime) -> list[Verdict]:
    """One verdict per scheduled workflow. What cannot be read is ``unknown``, never absent."""
    verdicts: list[Verdict] = []
    try:
        registered = _list_workflows(repo, get)
        for path in _list_files(repo, get, registered):
            try:
                graded = _check_file(repo, path, registered.get(path), get, now)
            except GitHubRateLimitFault:
                raise  # every later read would wait out the same limit
            except _READ_ERRORS as exc:
                graded = ("unknown", f"could not be read: {_reason(exc)}")
            if graded is not None:
                verdicts.append(Verdict(f"{repo}/{path.rsplit('/', 1)[-1]}", *graded))
    except _READ_ERRORS as exc:
        verdicts.append(Verdict(repo, "unknown", f"repository could not be read: {_reason(exc)}"))
    return verdicts


def _reason(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}".splitlines()[0][:200]


def build_envelope(verdicts: Sequence[Verdict], *, check_id: str, cadence_minutes: int, now: datetime,
                   deep_link: str | None = None) -> dict[str, object]:
    """The published envelope: one finding per workflow that is not ``ok``, faults first."""
    counts = Counter(verdict.state for verdict in verdicts)
    faults = sum(counts[state] for state in FAULTS)
    status = fleet_check_result.STATUS_ATTENTION if faults else fleet_check_result.STATUS_OK
    if len(verdicts) == counts["unknown"]:  # also true of an empty list: nothing was measured
        status = fleet_check_result.STATUS_ERROR
    listed = ", ".join(f"{count} {state}" for state, count in counts.most_common())
    findings = sorted((v for v in verdicts if v.state != "ok"), key=lambda v: (v.state not in FAULTS, v.key))
    return cast("dict[str, object]", fleet_check_result.build(  # pyright: ignore[reportUnknownMemberType] -- untyped dict
        check_id=check_id, label="Scheduled workflow health", status=status,
        summary=f"{faults} of {len(verdicts)} scheduled workflows need attention ({listed or 'none found'})",
        cadence_minutes=cadence_minutes, deep_link=deep_link, now=now,
        findings=[{"key": v.key, "state": v.state, "detail": v.detail} for v in findings]))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Find scheduled GitHub Actions workflows that stopped, never ran, "
                                                 "or keep failing.")
    parser.add_argument("repos", nargs="+", metavar="OWNER/NAME")
    parser.add_argument("--cadence-minutes", type=int, required=True, help="how often the caller really runs this")
    parser.add_argument("--bucket", help="where to publish the envelope; required unless --dry-run")
    parser.add_argument("--check-id", default=CHECK_ID)
    parser.add_argument("--deep-link", help="page the console links to")
    parser.add_argument("--dry-run", action="store_true", help="print the envelope and publish nothing")
    args = parser.parse_args(argv)
    if not (args.bucket or args.dry_run):
        parser.error("--bucket is required unless --dry-run")
    token = os.environ.get("GH_TOKEN")
    if not token:
        parser.error("set GH_TOKEN")
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    def get(path: str) -> object:
        return api_json("GET", path, token)[0]

    now = datetime.now(timezone.utc)
    verdicts: list[Verdict] = []
    for repo in cast("list[str]", args.repos):
        found = check_repo(repo, get, now)
        logger.info(json.dumps({"event": "workflow_health.repo", "repo": repo,
                                "states": Counter(verdict.state for verdict in found)}))
        verdicts += found
    envelope = build_envelope(verdicts, check_id=str(args.check_id), cadence_minutes=int(args.cadence_minutes),
                              deep_link=cast("str | None", args.deep_link), now=now)
    if args.dry_run:
        print(json.dumps(envelope, indent=2))
        uri = None
    else:
        uri = fleet_check_result.emit(  # pyright: ignore[reportUnknownMemberType] -- untyped dict
            envelope, bucket=str(args.bucket))
    logger.info(json.dumps({"event": "workflow_health.done", "status": envelope["status"],
                            "summary": envelope["summary"], "published": uri}))
    if envelope["status"] == fleet_check_result.STATUS_ERROR or not (uri or args.dry_run):
        return 2
    return 0 if envelope["status"] == fleet_check_result.STATUS_OK else 1


if __name__ == "__main__":
    sys.exit(main())
