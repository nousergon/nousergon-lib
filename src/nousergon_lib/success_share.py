"""Which share of each component's runs finished correctly, reruns included?

    python -m nousergon_lib.success_share --config FILE [--publish]

Once a day this counts the runs of each declared component from the record its runner keeps anyway,
stores one ``component_run_day`` row per component and UTC day, and compares the share of the last
``window_days`` days with one target. No component has to report anything itself.

A component is a systemd timer on this host, read from the journal, or a scheduled GitHub Actions
workflow. The config file is YAML (:class:`Config`)::

    check_id: success-share
    bucket: example-bucket
    cadence_minutes: 1440
    grace_minutes: 120
    target: 0.99
    components:
      nightly-report: {owner: reports, timer: nightly-report.timer}
      stock-check: {owner: shop, timer: stock-check.timer, run_check: true}
      link-scan: {owner: web, repository: acme/widgets, workflow: links.yml}
    releases: [/opt/*/releases/*]
    not_counted: {one-off-import.timer: runs once, by hand}

Setting ``releases`` grades every timer that a release installed: one that no component declares must be
excused in ``not_counted``, with the reason, or the check is not ok.

What counts is an occasion, one time the job was due: each time a calendar timer names (with every start
before the next one), each start of an interval timer (with its automatic restarts), or each scheduled run of
a workflow (with GitHub's own attempts). It is good if any of those attempts finished correctly, so a
repaired failure is a rerun and not a failure, and a success stays one whatever a later attempt does.

Correct is systemd's "unit succeeded", or GitHub's conclusion ``success``. With ``run_check: true`` it is
also ``run_check``'s ``ATTENTION_EXIT`` or ``PAGING_EXIT``: that check worked, and what it found is not its own failure. A skipped
run, or a start that an unmet ``Condition...=`` declined, is not counted. An occasion with no result is
missing and lowers the share: no start came, or a dependency, the start limit or a hung run prevented it.
A run that the end of its boot cut off failed.

- ``ok``: the share meets the target even if every missing occasion failed.
- ``attention``: it misses the target whatever the missing ones did.
- ``unknown``: anything else, with a day that was not measured, or with nothing measured.

One failed run of a daily job keeps the share below 99% for ``window_days``, long after its repair, and nobody can do anything
about it. With ``recent_days`` set, a component below the target is ``attention`` only while its share of those last days is below
it, too (a short window next to the long one, as Google's SRE workbook does for alerts on a service's target), or has a run
without a result, or wasn't read whole. Otherwise it is ``ok`` and its detail says both. Without the setting the long window
alone decides.

Counting starts with a component's first run. The day a schedule changes, only the runs found are
counted, not those that should have been. ``--days`` (default 3) is how many finished days each run
reads again, so a rerun later than that is not seen; after a longer outage, start the unit once
with more. A day the journal does not reach back to is not stored. The day it begins in, such as a new
disk's first, counts from the unit's first run that day, or from the journal's beginning if it has
none. That never replaces a stored day, which may have been read whole before the journal lost
its first hours.

Needs ``DATABASE_URL`` and, with a workflow declared, ``GH_TOKEN`` with read access to Actions and
contents. A timer needs read access to the system journal. Without ``--publish`` nothing is stored or
published, and only the days just read are graded. Needs the ``[postgres]`` extra.
"""

from __future__ import annotations

import argparse
import base64
import importlib
import json
import os
import re
import subprocess
import sys
import urllib.parse
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from itertools import groupby
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, NamedTuple, Protocol, cast

import yaml
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StringConstraints,
    field_validator,
    model_validator,
)

from nousergon_lib.check_settings import CheckSettings
from nousergon_lib.fleet_check_result import CHECKS_PREFIX, failure_location
from nousergon_lib.github_http import api_json
from nousergon_lib.pg_schema import transaction
from nousergon_lib.required_env import required_env
from nousergon_lib.retired_uses import Unit, from_release, loaded_units
from nousergon_lib.run_check import UNIT_SUCCESS_EXITS, Measurement, run_check
from nousergon_lib.step_log import step_log
from nousergon_lib.workflow_health import fires_between, read_schedule
from nousergon_lib.yaml_strict import safe_load_unique

if TYPE_CHECKING:
    from psycopg2.extensions import cursor

DAY = timedelta(days=1)
#: The module's fixed name in each log line.
COMPONENT = "success-share"
#: A run that takes longer than this grades old figures.
MAX_AGE = timedelta(hours=1)
#: The last start before the days that are counted must lie in the day read before them. For a longer
#: interval use ``OnCalendar=``.
MAX_INTERVAL = timedelta(hours=12)
#: Backstop for one host command.
COMMAND_SECONDS = 300

#: systemd's own message ids: ``systemd.catalog`` lists them.
STARTING = "7d4958e842da4a758f6c1cdc7b36dcc5"
STARTED = "39f53479d3a045ac8e11786248231fbf"
SUCCEEDED = "7ad2d189f7e94e70a38c781354912448"
FAILED = "d9b373ed55a64feb8242e02dbe79a49c"
SKIPPED = "0e4284a0caca4bfc81c0bb6786972673"
EXITED = "98e322203f7a4ed290d09fe03c09fe15"
RESTARTING = "5eb03494b6584870a536b337290809b3"

DDL = """CREATE TABLE IF NOT EXISTS component_run_day (
    component text NOT NULL,
    day date NOT NULL,
    schedule text NOT NULL,
    due integer NOT NULL,
    good integer NOT NULL,
    rerun integer NOT NULL,
    bad integer NOT NULL,
    PRIMARY KEY (component, day)
)"""

UPSERT = """INSERT INTO component_run_day (component, day, schedule, due, good, rerun, bad)
    VALUES (%s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (component, day) DO UPDATE SET due = excluded.due, good = excluded.good,
        rerun = excluded.rerun, bad = excluded.bad"""

Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")]
Timer = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9:_.@\\-]*\.timer$")]

#: The key of the measurement that names the timers a release installed and nobody declared.
UNDECLARED = "undeclared"


class Component(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    #: Who takes the fix as their next item.
    owner: str = Field(min_length=1)
    timer: Timer | None = None
    #: The timer's service runs ``run_check``, so ``UNIT_SUCCESS_EXITS`` are correct finishes.
    run_check: bool = False
    repository: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")] | None = None
    workflow: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]+\.ya?ml$")] | None = None

    @model_validator(mode="after")
    def _one_source(self) -> Component:
        workflow = self.repository is not None and self.workflow is not None
        if workflow == (self.timer is not None) or (self.repository is None) != (self.workflow is None):
            raise ValueError("name either a timer, or a repository and a workflow")
        if self.run_check and self.timer is None:
            raise ValueError("run_check describes a timer's service")
        return self


class Config(CheckSettings):
    """The operator's config file."""

    bucket: str = Field(min_length=1)
    #: The one place the target is written.
    target: Annotated[float, Field(gt=0, le=1)]
    window_days: Annotated[int, Field(ge=1, le=366)] = 28
    #: The short window that must miss the target as well. At least as long as the job's own interval, or it has no run to grade.
    #: Each run reads these days again, so it has the limit of ``--days``.
    recent_days: Annotated[int, Field(ge=1, le=31)] | None = None
    components: dict[Name, Component] = Field(min_length=1)
    #: ``fnmatch`` patterns of the files that releases install; ``*`` crosses folders. Empty turns this part off.
    releases: list[Annotated[str, StringConstraints(min_length=1)]] = Field(default_factory=list)
    #: A timer that a release installs and that is left out on purpose, with the reason.
    not_counted: dict[Timer, Annotated[str, StringConstraints(min_length=1)]] = Field(default_factory=dict)

    @field_validator("check_id")
    @classmethod
    def _check_id_starts_alphanumeric(cls, value: str) -> str:
        if not re.match(r"^[A-Za-z0-9]", value):
            raise ValueError("check_id must start with a letter or digit")
        return value

    @model_validator(mode="after")
    def _excused_need_releases(self) -> Config:
        if self.recent_days is not None and self.recent_days >= self.window_days:
            raise ValueError("recent_days must be shorter than window_days")
        if self.not_counted and not self.releases:
            raise ValueError("not_counted needs releases: without them nothing is known to be installed")
        if UNDECLARED in self.components:
            raise ValueError(f"a component may not be named {UNDECLARED}: that is the key of the new measurement")
        return self


class Occasion(NamedTuple):
    """One time a job was due: ``good`` is None when no run of it has a result."""

    at: datetime
    good: bool | None
    rerun: bool = False


@dataclass
class Counts:
    """One day of one component. ``due`` beyond ``good`` and ``bad`` is what has no result."""

    due: int = 0
    good: int = 0
    rerun: int = 0
    bad: int = 0
    #: Whether the record that was read covers the whole day. Not stored.
    whole: bool = True


Days = dict[date, Counts]


class Row(NamedTuple):
    """A stored day, and the schedule its ``due`` was counted from."""

    schedule: str
    counts: Counts


#: How one attempt ended. None: it has no result yet.
Outcome = Literal["good", "bad", "skipped"] | None


@dataclass
class Run:
    """One start of a unit, from systemd's own journal entries about it."""

    start: datetime
    end: datetime
    restart: bool
    outcome: Outcome = None
    exit_status: str = ""


#: Plain English output, whatever the host is set to.
_PLAIN = {"LC_ALL": "C.UTF-8", "SYSTEMD_COLORS": "0", "SYSTEMD_PAGER": ""}


def _command(*argv: str) -> str:
    """The output of a host command. Its failure says only its exit status: its text can hold anything."""
    done = subprocess.run(argv, capture_output=True, text=True, timeout=COMMAND_SECONDS, check=False, env={**os.environ, **_PLAIN})
    if done.returncode:
        raise RuntimeError(f"{argv[0]} exited {done.returncode}")
    return done.stdout


def _stamp(moment: datetime) -> str:
    return f"@{moment.timestamp():.6f}"


def _journal_begins() -> datetime | None:
    """When systemd's oldest entry was written, or None when none may be read.

    Only the first line is read. ``--lines=1 --until=`` is no substitute: systemd 252 finds nothing with it.
    """
    argv = ("journalctl", "--quiet", "--no-pager", "--output=json", "_PID=1")
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env={**os.environ, **_PLAIN}) as reader:
        assert reader.stdout is not None  # noqa: S101 - PIPE was asked for
        line = reader.stdout.readline()
        reader.kill()
    return _time(cast("dict[str, object]", json.loads(line))) if line else None


#: What ``_boot_runs`` reads. An entry has about 35 fields, and a unit that runs every minute logs 5,760 entries a day.
_FIELDS = "_BOOT_ID,MESSAGE,MESSAGE_ID,INVOCATION_ID,JOB_RESULT,UNIT_RESULT,COMMAND,EXIT_STATUS"


def _journal(*match: str) -> list[dict[str, object]]:
    """What systemd itself logged, oldest first."""
    text = _command("journalctl", "--quiet", "--no-pager", "--output=json", f"--output-fields={_FIELDS}", "_PID=1", *match)
    return [cast("dict[str, object]", json.loads(line)) for line in text.splitlines()]


def _time(entry: Mapping[str, object]) -> datetime:
    return datetime.fromtimestamp(int(str(entry["__REALTIME_TIMESTAMP"])) / 1e6, timezone.utc)


def _boot() -> str:
    """The boot the host is in, as the journal writes it."""
    return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip().replace("-", "")


def unit_runs(entries: Iterable[Mapping[str, object]], check: bool, boot: str) -> list[Run]:
    """The runs a unit's journal entries describe, in order of their start. Pure.

    Each boot is read on its own, so nothing that was pending when it ended reaches the next. A run without
    a result failed if its boot has ended, and is still going if that is ``boot``, the host's present one.
    """
    runs: list[Run] = []
    for booted, logged in groupby(entries, key=lambda entry: entry.get("_BOOT_ID")):
        found = _boot_runs(logged, check)
        runs += found if booted == boot else [replace(run, outcome=run.outcome or "bad") for run in found]
    return runs


def _boot_runs(entries: Iterable[Mapping[str, object]], check: bool) -> list[Run]:
    """The runs of one boot.

    A start opens a run and its result closes it. A start that fails before its process begins, such as one
    without its ``EnvironmentFile=``, has only the result ``resources``, which does both. What systemd logs
    afterwards about a start that a dependency, a condition or the start limit refused carries the last
    run's id, and must not change it.
    """
    runs: list[Run] = []
    by_id: dict[object, Run] = {}
    restarting = False
    for entry in entries:
        kind, run_id, at = entry.get("MESSAGE_ID"), entry.get("INVOCATION_ID"), _time(entry)
        if kind == RESTARTING:  # logged under the run that failed: the next start is its rerun
            restarting = True
            continue
        if entry.get("JOB_RESULT", "done") != "done":  # that start was refused, so the next one is not a rerun
            restarting = False
        # An unmet Condition...= shares its message id with "Started" and "Finished": only the text differs.
        if kind == STARTED and " was skipped because " in str(entry.get("MESSAGE")):
            runs.append(Run(at, at, False, "skipped"))
            restarting = False
            continue
        run = by_id.get(run_id)
        opens = kind in (STARTING, STARTED) or (kind == FAILED and entry.get("UNIT_RESULT") == "resources")
        if run is None and run_id and opens:
            run = by_id[run_id] = Run(at, at, restarting)
            runs.append(run)
            restarting = False
        if run is None or run.outcome is not None:
            continue
        run.end = at
        if kind == EXITED and entry.get("COMMAND") == "ExecStart":
            run.exit_status = str(entry.get("EXIT_STATUS"))
        elif kind == SUCCEEDED:
            run.outcome = "good"
        elif kind == SKIPPED:
            run.outcome = "skipped"
        elif kind == FAILED:
            found = check and entry.get("UNIT_RESULT") == "exit-code" and run.exit_status in map(str, UNIT_SUCCESS_EXITS)
            run.outcome = "good" if found else "bad"
    return runs


def _occasion(at: datetime, outcomes: Sequence[Outcome]) -> Occasion | None:
    """The occasion whose attempts ended like this, or None when every one was skipped: then nothing was due."""
    counted = [outcome for outcome in outcomes if outcome != "skipped"]
    if outcomes and not counted:
        return None
    good = True if "good" in counted else False if "bad" in counted else None
    return Occasion(at, good, rerun=good is True and counted[0] == "bad")


def calendar_occasions(due: Sequence[datetime], runs: Sequence[Run]) -> list[Occasion]:
    """One occasion per due time.

    A due time inside a run started nothing. If that run finished well it did the work and the due time is
    not an occasion; a run that hung or failed blocked it, and it stays one without a result.
    """
    starts = [run.start for run in runs]  # one unit runs once at a time, so these are in order

    def done_by_a_run(at: datetime) -> bool:
        before = bisect_left(starts, at)
        return before > 0 and at < runs[before - 1].end and runs[before - 1].outcome in ("good", "skipped")

    due = [at for at in due if not done_by_a_run(at)]
    edges = [bisect_left(starts, at) for at in due]
    found = [_occasion(at, [run.outcome for run in runs[first:after]]) for at, first, after in zip(due, edges, [*edges[1:], len(runs)])]
    return [occasion for occasion in found if occasion is not None]


class Interval(NamedTuple):
    """How an interval timer repeats."""

    every: timedelta
    #: Counted from the end of the last run (``OnUnitInactiveSec=``) or from its start.
    from_end: bool
    #: How late systemd may start it: ``AccuracySec=`` and ``RandomizedDelaySec=``. A start lost from an
    #: interval that is no longer than this looks like a late one, and does not show.
    delay: timedelta


def interval_occasions(timer: Interval, runs: Sequence[Run], since: datetime, now: datetime) -> list[Occasion]:
    """One occasion per start that is not an automatic restart, and one per start that did not come when due."""
    groups: list[list[Run]] = []
    for run in runs:
        if run.restart and groups:
            groups[-1].append(run)
        else:
            groups.append([run])
    found: list[Occasion] = []
    expected = since
    for start, group in [*((group[0].start, group) for group in groups), (now, None)]:
        late = start - expected
        # Under half an interval late, on a host that is slow to start it, no start was lost.
        missed = round(late / timer.every) if late > timer.delay else 0
        found += [Occasion(expected + step * timer.every, None) for step in range(missed)]
        if group is not None:
            occasion = _occasion(start, [run.outcome for run in group])
            end = group[-1].end
            if occasion is not None and not occasion.good and end - start >= timer.every:
                expected = start + timer.every  # the starts that a hung run blocked are missing too
            else:
                expected = end + timer.every if timer.from_end else max(start + timer.every, end)
            if occasion is not None:
                found.append(occasion)
    return found


def _days(start: datetime, end: datetime) -> list[date]:
    return [start.date() + step * DAY for step in range(((end - timedelta(microseconds=1)).date() - start.date()).days + 1)]


def _due_times(expression: str, start: datetime, end: datetime) -> list[datetime]:
    """When ``OnCalendar=expression`` elapses in ``[start, end)``, by systemd's own reading of it."""
    most = int((end - start) / timedelta(minutes=1)) + 2
    asked, due = 16, [start]
    while due[-1] < end and asked < 4 * most:  # systemd is slow for a named time zone, so ask for few first
        text = _command("systemd-analyze", "calendar", f"--iterations={min(asked, most)}",
                        f"--base-time={start - timedelta(seconds=1):%Y-%m-%d %H:%M:%S} UTC", expression)
        # A host in another time zone also prints each local time, on a line that does not end in UTC.
        # systemd 252 writes "Iter. #2" where 255 writes "Iteration #2".
        times = re.findall(r"^ *(?:Next elapse|Iter\S* #\d+|\(in UTC\)): \w{3} ([\d-]{10} [\d:]{8}) UTC$", text, re.M)
        due = [datetime.fromisoformat(f"{found}+00:00") for found in times]
        if len(due) < min(asked, most):
            break
        asked *= 4
    # Too few would read as one long occasion, and so as healthy.
    if not due or due[-1] < end:
        raise ValueError("the calendar ends, elapses more than once a minute, or can't be read")
    return [moment for moment in due if start <= moment < end]


def _span(text: str) -> timedelta:
    found = re.search(r"^\s*\S?s: (\d+)$", _command("systemd-analyze", "timespan", text), re.M)
    if found is None:
        raise ValueError("a time span that can't be read")
    return timedelta(microseconds=int(found[1]))


def timer_days(
    timer: str, check: bool, start: datetime, end: datetime, now: datetime
) -> tuple[str, Days]:
    """The schedule of a timer, and its service's counts for the days in ``[start, end)``."""
    begins = _journal_begins()
    if begins is None or begins >= end:
        raise ValueError("the journal holds none of these days, or may not be read")
    shown = _command("systemctl", "show", timer, "--property=LoadState,Unit,TimersCalendar,TimersMonotonic,AccuracyUSec,RandomizedDelayUSec")
    unit = re.search(r"^Unit=(\S+)$", shown, re.M)
    if "LoadState=loaded\n" not in shown or unit is None:
        raise ValueError("the timer is not loaded")
    calendar = re.findall(r"^TimersCalendar=\{ OnCalendar=(.*?) ; next_elapse=", shown, re.M)
    # OnBootSec= and the like fire once: only these two repeat.
    repeated = re.findall(r"^TimersMonotonic=\{ (OnUnit(?:Ina|A)ctive)USec=(.*?) ; next_elapse=", shown, re.M)
    if bool(calendar) == bool(repeated):
        raise ValueError("the timer has no repeating schedule, or both kinds")
    since = start - DAY  # a run from the day before may still have been going
    runs = unit_runs(_journal(f"UNIT={unit[1]}", f"--since={_stamp(since)}", f"--until={_stamp(now)}"), check, _boot())
    first, cut = begins, None
    if begins > start:  # a new host starts its timers some time after its journal; without a run that day all are missing
        start, cut = begins, begins.date()
        first = runs[0].start if runs and runs[0].start.date() == cut else begins
    if calendar:
        due = sorted({at for expression in calendar for at in _due_times(expression, start, now)})
        due = due[max(0, bisect_right(due, first) - 1):]
        schedule, occasions = "; ".join(sorted(calendar)), calendar_occasions(due, runs)
    else:
        delays = re.findall(r"^(?:Accuracy|RandomizedDelay)USec=(.+)$", shown, re.M)
        if len(repeated) != 1 or len(delays) != 2:
            raise ValueError("more than one interval, or no accuracy and delay")
        [(kind, text)] = repeated
        interval = Interval(_span(text), kind == "OnUnitInactive", _span(delays[0]) + _span(delays[1]))
        if not timedelta(0) < interval.every <= MAX_INTERVAL:
            raise ValueError("an interval of zero or over 12 hours")
        schedule, occasions = f"{kind}={text}", interval_occasions(interval, runs, max(since, first), now)
    days: Days = {day: Counts(whole=day != cut) for day in _days(start, end)}
    for occasion in occasions:
        if start <= occasion.at < end:
            counts = days[occasion.at.date()]
            counts.due += 1
            counts.good += occasion.good is True
            counts.bad += occasion.good is False
            counts.rerun += occasion.rerun
    return schedule, days


class _WorkflowRun(BaseModel):
    id: StrictInt
    event: Literal["schedule"]  # what the query asked for; anything else is a wrong answer
    created_at: AwareDatetime  # when it was due, more or less; a rerun does not change it
    status: str
    conclusion: str | None
    run_attempt: Annotated[StrictInt, Field(ge=1)]


class _RunPage(BaseModel):
    total_count: Annotated[StrictInt, Field(ge=0)]
    workflow_runs: list[_WorkflowRun]


class _File(BaseModel):
    content: str
    encoding: Literal["base64"]  # GitHub sends "none" and no text for a file over 1 MB


def _workflow_runs(repository: str, workflow: str, start: datetime, end: datetime, token: str) -> list[_WorkflowRun]:
    created = f"{start:%Y-%m-%dT%H:%M:%SZ}..{end - timedelta(seconds=1):%Y-%m-%dT%H:%M:%SZ}"
    query = urllib.parse.urlencode({"event": "schedule", "created": created, "per_page": 100})
    found: dict[int, _WorkflowRun] = {}
    page = 1
    while True:
        path = f"/repos/{repository}/actions/workflows/{workflow}/runs?{query}&page={page}"
        batch = _RunPage.model_validate(api_json("GET", path, token)[0])
        found.update((run.id, run) for run in batch.workflow_runs)
        if len(found) >= batch.total_count or not batch.workflow_runs:
            break
        page += 1
    if len(found) != batch.total_count or not all(start <= run.created_at < end for run in found.values()):
        raise ValueError("GitHub's run list does not match its own count or the days asked for")
    return list(found.values())


def _attempts(repository: str, run: _WorkflowRun, token: str) -> list[_WorkflowRun]:
    """Every attempt of ``run``, oldest first. GitHub's run list shows only the latest."""
    earlier = [_WorkflowRun.model_validate(api_json("GET", f"/repos/{repository}/actions/runs/{run.id}/attempts/{number}", token)[0])
               for number in range(1, run.run_attempt)]
    if any((found.id, found.run_attempt) != (run.id, number) for number, found in enumerate(earlier, 1)):
        raise ValueError("GitHub answered with another attempt than the one asked for")
    return [*earlier, run]


def _outcome(attempt: _WorkflowRun) -> Outcome:
    if attempt.status != "completed":
        return None
    return "good" if attempt.conclusion == "success" else "skipped" if attempt.conclusion == "skipped" else "bad"


def workflow_days(repository: str, workflow: str, start: datetime, end: datetime, token: str) -> tuple[str, Days]:
    """The schedule of a workflow, and the counts of its scheduled runs for the days in ``[start, end)``.

    GitHub starts runs late, even on the next day, and names no due time. So a day's ``due`` is what the
    crons ask for, each in its own timezone and counted for its UTC day as the runs are. It can differ from
    the day's runs; only the sums over the window are compared.
    """
    path = f"/repos/{repository}/contents/.github/workflows/{workflow}"
    text = base64.b64decode(_File.model_validate(api_json("GET", path, token)[0]).content).decode()
    schedules = read_schedule(text)
    if not schedules:
        raise ValueError("the workflow declares no schedule that can be read")
    days: Days = {day: Counts() for day in _days(start, end)}
    for schedule in schedules:
        for at in fires_between(schedule, start, end):
            days[at.date()].due += 1
    for run in _workflow_runs(repository, workflow, start, end, token):
        counts = days[run.created_at.astimezone(timezone.utc).date()]
        occasion = _occasion(run.created_at, [_outcome(attempt) for attempt in _attempts(repository, run, token)])
        if occasion is None:
            counts.due -= 1
            continue
        counts.good += occasion.good is True
        counts.bad += occasion.good is False
        counts.rerun += occasion.rerun
    named = (cron if zone == "UTC" else f"{cron} {zone}" for cron, zone in schedules)
    return "; ".join(sorted(named)), days


def merge(stored: Mapping[date, Row], schedule: str, read: Days) -> dict[date, Row]:
    """The component's days with what was just read put in. Pure.

    Counting starts with the first run. On the first day of a schedule only the runs found are due: the
    schedule may have begun at any hour. A day stored under another schedule is left alone, because what
    was due then can't be read any more. So is a stored day that the journal now holds only a part of.
    """
    rows = dict(stored)
    for day, counts in sorted(read.items()):
        held, finished = rows.get(day), counts.good + counts.bad
        if held is not None and held.schedule != schedule:
            continue
        if held is not None and not counts.whole:
            continue
        earlier = [other for other in rows if other < day]
        if not earlier and not finished:
            continue
        same = bool(earlier) and rows[max(earlier)].schedule == schedule
        rows[day] = Row(schedule, replace(counts, due=counts.due if same else finished))
    return rows


class Grade(NamedTuple):
    state: Literal["ok", "attention", "unknown"]
    share: float | None
    good: int
    bad: int
    missing: int
    rerun: int
    #: Days of the window, since the first stored one, that were never measured.
    unmeasured: int


def grade(rows: Mapping[date, Row], target: float, window: Sequence[date]) -> Grade:
    """The share over ``window`` and whether it meets ``target``. Pure."""
    counted = [rows[day].counts for day in window if day in rows]
    good, bad, rerun = (sum(getattr(counts, name) for counts in counted) for name in ("good", "bad", "rerun"))
    missing = max(0, sum(counts.due for counts in counted) - good - bad)
    unmeasured = sum(day not in rows for day in window if rows and day >= min(rows))
    total, wanted = good + bad + missing, Fraction(str(target))
    if not total:
        return Grade("unknown", None, good, bad, missing, rerun, unmeasured)
    if Fraction(good + missing, total) < wanted:
        state = "attention"
    else:
        state = "ok" if Fraction(good, total) >= wanted and not unmeasured else "unknown"
    # Rounded down, so that nothing short of every run reads as 100%.
    return Grade(state, good * 10_000 // total / 100, good, bad, missing, rerun, unmeasured)


def recovered(read: Days, target: float, recent: Sequence[date]) -> bool:
    """Whether the ``recent`` days meet ``target`` by themselves. Pure.

    They come from the runner's record as this run has just read it, because a stored day doesn't say whether that record was whole.
    """
    if not all(day in read and read[day].whole for day in recent):
        return False
    result = grade({day: Row("", read[day]) for day in recent}, target, recent)
    return result.state == "ok" and not result.missing


def _describe(result: Grade, target: float, owner: str) -> str:
    if result.share is None:
        return f"no run found yet; owner {owner}"
    text = (f"{result.share:g}% of {result.good + result.bad + result.missing} finished correctly, target "
            f"{target * 100:g}%: {result.bad} failed, {result.missing} without a result, {result.rerun} needed a rerun")
    return f"{text}{f', {result.unmeasured} days not measured' if result.unmeasured else ''}; owner {owner}"


def load(cursor: cursor, components: Sequence[str]) -> dict[str, dict[date, Row]]:
    """Every stored day of ``components``."""
    cursor.execute(DDL)
    cursor.execute("SELECT component, day, schedule, due, good, rerun, bad FROM component_run_day WHERE component = ANY(%s)",
                   (list(components),))
    found: dict[str, dict[date, Row]] = {component: {} for component in components}
    for component, day, schedule, *counts in cursor.fetchall():
        found[component][day] = Row(schedule, Counts(*counts))
    return found


class _S3(Protocol):
    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...  # noqa: N803


def store(database_url: str, read: Mapping[str, tuple[str, Days]], components: Sequence[str]) -> dict[str, dict[date, Row]]:
    """Put what was read into the table in one transaction, and return every stored day of ``components``."""
    with transaction(database_url, COMPONENT) as cursor:
        rows = load(cursor, components)
        for component, (schedule, days) in read.items():
            rows[component] = merge(rows[component], schedule, days)
            for day in sorted(days.keys() & rows[component].keys()):
                held = rows[component][day]
                counts = held.counts
                cursor.execute(UPSERT, (component, day, held.schedule, counts.due, counts.good, counts.rerun, counts.bad))
    return rows


def undeclared(config: Config, units: Iterable[Unit], now: datetime) -> Measurement:
    """The timers a release installed that the config does not declare, and the excuses that excuse nothing.

    A timer that a release installed must be declared or excused, or the check is not ok.
    """
    installed = {unit.name for unit in units if unit.name.endswith(".timer") and from_release(unit, config.releases)}
    declared = {component.timer for component in config.components.values() if component.timer is not None}
    missing = installed - declared - set(config.not_counted)
    stale = [timer for timer in config.not_counted if timer not in installed or timer in declared]
    found = [f"{timer} is neither declared nor excused" for timer in missing]
    found += [f"not_counted: {timer} excuses nothing; remove it" for timer in stale]
    if installed:
        state, detail = ("attention", "; ".join(sorted(found))) if found else (
            "ok", f"{len(installed)} timers from releases, all declared or excused")
    else:
        state, detail = "unknown", "no loaded timer comes from a release"
    return Measurement(key=UNDECLARED, state=state, detail=detail, observed_at=now, max_age=MAX_AGE, final_at=now)


def _read(component: Component, start: datetime, end: datetime, now: datetime) -> tuple[str, Days]:
    if component.timer is not None:
        return timer_days(component.timer, component.run_check, start, end, now)
    return workflow_days(str(component.repository), str(component.workflow), start, end, required_env("GH_TOKEN"))


def measure(config: Config, days: int, publish: bool, now: datetime) -> list[Measurement]:
    """Read the newest ``days`` finished days, store them, then grade every component over the window."""
    run_id = os.environ.get("INVOCATION_ID", "")
    end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    days = max(days, config.recent_days or 0)
    read: dict[str, tuple[str, Days]] = {}
    failed: dict[str, str] = {}
    for name, component in config.components.items():
        try:
            read[name] = _read(component, end - days * DAY, end, now)
        except Exception as exc:  # noqa: BLE001 - reported as unknown, so one bad source stays in its own component
            failed[name] = failure_location(exc)
    step_log(COMPONENT, "read", run_id, read=len(read), failed=failed)
    names = list(config.components)
    rows = (store(required_env("DATABASE_URL"), read, names) if publish
            else {name: merge({}, *read[name]) if name in read else {} for name in names})
    window = _days(end - config.window_days * DAY, end)
    measured: list[Measurement] = []
    table: list[dict[str, object]] = []
    for name, component in config.components.items():
        result = grade(rows[name], config.target, window)
        state, detail = result.state, _describe(result, config.target, component.owner)
        if (state == "attention" and config.recent_days is not None and name in read
                and recovered(read[name][1], config.target, window[-config.recent_days:])):
            state, detail = "ok", f"{detail}; repaired: the last {config.recent_days} days meet the target"
        if name in failed:
            state, detail = "unknown", f"its record could not be read: {failed[name]}; {detail}"
        measured.append(Measurement(key=name, state=state, detail=detail, observed_at=now, max_age=MAX_AGE, final_at=end))
        table.append({"component": name, "owner": component.owner, **result._asdict(), "state": state,
                      "target": config.target, "as_of": now.isoformat()})
    if config.releases:
        try:
            measured.append(undeclared(config, loaded_units(), now))
        except Exception as exc:  # noqa: BLE001 - reported as unknown, as a component's unreadable source is
            measured.append(Measurement(key=UNDECLARED, state="unknown",
                                        detail=f"the host's units could not be read: {failure_location(exc)}",
                                        observed_at=now, max_age=MAX_AGE, final_at=end))
    if publish:
        body = {"generated_at": now.isoformat(), "window_days": config.window_days, "rows": table}
        _ = cast("_S3", importlib.import_module("boto3").client("s3")).put_object(
            Bucket=config.bucket, Key=f"{CHECKS_PREFIX}{config.check_id}/components.json",
            Body=json.dumps(body).encode(), ContentType="application/json")
    step_log(COMPONENT, "graded", run_id, stored=publish, states=Counter(str(row["state"]) for row in table))
    return measured


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.success_share", description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--days", type=int, choices=range(1, 32), default=3, metavar="N",
                        help="newest finished UTC days to read again, 1 to 31 (default %(default)s)")
    parser.add_argument("--publish", action="store_true", help="store and publish; only the unit file passes this")
    args = parser.parse_args(argv)
    try:
        config = Config.model_validate(safe_load_unique(args.config.read_text(encoding="utf-8")))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(json.dumps({"component": "success-share", "step": "config", "status": "error",
                          "reason": failure_location(exc)}), flush=True)
        return 1
    now = datetime.now(timezone.utc)
    return run_check(
        config.check_id, lambda: measure(config, args.days, args.publish, now), label="Share of runs that finished correctly",
        expected=frozenset([*config.components, *([UNDECLARED] if config.releases else [])]),
        bucket=config.bucket, cadence_minutes=config.cadence_minutes, grace_minutes=config.grace_minutes,
        publish=args.publish)


if __name__ == "__main__":
    sys.exit(main())
