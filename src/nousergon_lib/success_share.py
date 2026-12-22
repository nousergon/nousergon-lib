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

What counts is an occasion, one time the job was due. It is good if any attempt that belongs to it
finished correctly, so a repaired failure is a rerun and not a failure.

======================  ============================================  ===============================
component               occasion                                      attempts that belong to it
======================  ============================================  ===============================
calendar timer          each time ``OnCalendar=`` names               every start before the next one
interval timer          each start                                    automatic restarts after it
scheduled workflow      each run                                      GitHub's own attempts of the run
======================  ============================================  ===============================

Correct is systemd's "unit succeeded", or GitHub's conclusion ``success``. With ``run_check: true`` it is
also exit status ``run_check.ATTENTION_EXIT``: that check worked, and what it found is not its own
failure. A run that was skipped is not counted. An occasion with no result is missing: it lowers the
share, and where it could decide the outcome the component is ``unknown``, not healthy.

- ``ok``: the share meets the target even if every missing occasion failed.
- ``attention``: it misses the target whatever the missing ones did.
- ``unknown``: anything else, with a day that was not measured, or with nothing measured.

Counting starts with a component's first run. The day a schedule changes, only the runs found are
counted, not those that should have been. ``--days`` (default 3) is how many finished days each run
reads again, so a rerun later than that is not seen; after a longer outage, start the unit once
with more. A day the journal does not reach back to is not stored.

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
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from itertools import takewhile
from pathlib import Path
from typing import Annotated, Literal, NamedTuple, Protocol, cast

import yaml
from cronsim import CronSim
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictInt, StringConstraints, model_validator

from nousergon_lib.cron import schedule_crons
from nousergon_lib.fleet_check_result import CHECKS_PREFIX, failure_location
from nousergon_lib.github_http import api_json
from nousergon_lib.run_check import ATTENTION_EXIT, Measurement, run_check
from nousergon_lib.yaml_strict import safe_load_unique

DAY = timedelta(days=1)
#: A run that takes longer than this grades old figures.
MAX_AGE = timedelta(hours=1)
#: An interval timer drifts, so only a longer gap than two intervals is a missed start. Past this
#: length a whole day without a start would stay unnoticed: use ``OnCalendar=`` there.
MAX_INTERVAL = timedelta(hours=12)
#: Backstop for one host command.
COMMAND_SECONDS = 300

#: systemd's own message ids: ``systemd.catalog`` lists them.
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


class Component(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    #: Who takes the fix as their next item.
    owner: str = Field(min_length=1)
    timer: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9:_.@\\-]*\.timer$")] | None = None
    #: The timer's service runs ``run_check``, so ``ATTENTION_EXIT`` is a correct finish.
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


class Config(BaseModel):
    """The operator's config file."""

    model_config = ConfigDict(extra="forbid", strict=True)

    check_id: Name
    bucket: str = Field(min_length=1)
    cadence_minutes: Annotated[int, Field(gt=0)]
    grace_minutes: Annotated[int, Field(gt=0)]
    #: The one place the target is written.
    target: Annotated[float, Field(gt=0, le=1)]
    window_days: Annotated[int, Field(ge=1, le=366)] = 28
    components: dict[Name, Component] = Field(min_length=1)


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


Days = dict[date, Counts]


class Row(NamedTuple):
    """A stored day, and the schedule its ``due`` was counted from."""

    schedule: str
    counts: Counts


@dataclass
class Run:
    """One start of a unit, from systemd's own journal entries about it."""

    start: datetime
    end: datetime
    restart: bool
    outcome: Literal["good", "bad", "skipped"] | None = None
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


def _journal(*match: str) -> list[dict[str, object]]:
    """What systemd itself logged, oldest first."""
    text = _command("journalctl", "--quiet", "--no-pager", "--output=json", "_PID=1", *match)
    return [cast("dict[str, object]", json.loads(line)) for line in text.splitlines()]


def _time(entry: Mapping[str, object]) -> datetime:
    return datetime.fromtimestamp(int(str(entry["__REALTIME_TIMESTAMP"])) / 1e6, timezone.utc)


def unit_runs(entries: Iterable[Mapping[str, object]], check: bool) -> list[Run]:
    """The runs a unit's journal entries describe, in order of their start. Pure."""
    runs: dict[str, Run] = {}
    restarting = False
    for entry in entries:
        kind = entry.get("MESSAGE_ID")
        if kind == RESTARTING:  # logged under the run that failed: the next start is its rerun
            restarting = True
            continue
        run_id = entry.get("INVOCATION_ID")
        if not isinstance(run_id, str):
            continue
        at = _time(entry)
        if run_id not in runs:
            runs[run_id] = Run(at, at, restarting)
            restarting = False
        run = runs[run_id]
        run.end = at
        if kind == EXITED and entry.get("COMMAND") == "ExecStart":
            run.exit_status = str(entry.get("EXIT_STATUS"))
        elif kind == SUCCEEDED:
            run.outcome = "good"
        elif kind == SKIPPED:
            run.outcome = "skipped"
        elif kind == FAILED:
            found = check and entry.get("UNIT_RESULT") == "exit-code" and run.exit_status == str(ATTENTION_EXIT)
            run.outcome = "good" if found else "bad"
    return list(runs.values())


def _occasion(at: datetime, attempts: Sequence[Run]) -> Occasion | None:
    """The occasion of ``attempts``, or None when every one was skipped: then nothing was due."""
    counted = [run for run in attempts if run.outcome != "skipped"]
    if attempts and not counted:
        return None
    outcomes = [run.outcome for run in counted]
    good = True if "good" in outcomes else False if "bad" in outcomes else None
    return Occasion(at, good, rerun=good is True and outcomes[0] == "bad")


def calendar_occasions(due: Sequence[datetime], runs: Sequence[Run]) -> list[Occasion]:
    """One occasion per due time. A due time that fell inside a run started nothing, so it is not one."""
    starts = [run.start for run in runs]  # one unit runs once at a time, so these are in order

    def inside_a_run(at: datetime) -> bool:
        before = bisect_left(starts, at)
        return before > 0 and at < runs[before - 1].end

    due = [at for at in due if not inside_a_run(at)]
    edges = [bisect_left(starts, at) for at in due]
    found = [_occasion(at, runs[first:after]) for at, first, after in zip(due, edges, [*edges[1:], len(runs)])]
    return [occasion for occasion in found if occasion is not None]


def interval_occasions(interval: timedelta, runs: Sequence[Run], since: datetime, now: datetime) -> list[Occasion]:
    """One occasion per start that is not an automatic restart, and one per start missing from a gap."""
    groups: list[list[Run]] = []
    for run in runs:
        if run.restart and groups:
            groups[-1].append(run)
        else:
            groups.append([run])
    found: list[Occasion] = []
    last = since
    for start, group in [*((group[0].start, group) for group in groups), (now, None)]:
        if start - last > 2 * interval:
            found += [Occasion(last + step * interval, None) for step in range(1, (start - last) // interval)]
        if group is not None:
            last = group[-1].end
            if (occasion := _occasion(start, group)) is not None:
                found.append(occasion)
    return found


def _days(start: datetime, end: datetime) -> list[date]:
    return [start.date() + step * DAY for step in range(((end - timedelta(microseconds=1)).date() - start.date()).days + 1)]


def _due_times(expression: str, start: datetime, end: datetime) -> list[datetime]:
    """When ``OnCalendar=expression`` elapses in ``[start, end)``, by systemd's own reading of it."""
    asked = int((end - start) / timedelta(minutes=1)) + 2
    text = _command("systemd-analyze", "calendar", f"--iterations={asked}",
                    f"--base-time={start - timedelta(seconds=1):%Y-%m-%d %H:%M:%S} UTC", expression)
    # A host in another time zone also prints each local time, on a line that does not end in UTC.
    times = re.findall(r"^ *(?:Next elapse|Iteration #\d+|\(in UTC\)): \w{3} ([\d-]{10} [\d:]{8}) UTC$", text, re.M)
    due = [datetime.fromisoformat(f"{found}+00:00") for found in times]
    if len(due) == asked and due[-1] < end:
        raise ValueError("a calendar timer elapses more than once a minute")
    if not due and "Next elapse: never" not in re.sub(r" +", " ", text):
        raise ValueError("systemd-analyze gave no time that can be read")
    return [moment for moment in due if start <= moment < end]


def timer_days(
    timer: str, check: bool, start: datetime, end: datetime, now: datetime
) -> tuple[str, Days]:
    """The schedule of a timer, and its service's counts for the days in ``[start, end)``."""
    begins = _journal_begins()
    if begins is None or begins > start:
        raise ValueError("the journal does not reach back that far, or may not be read")
    shown = _command("systemctl", "show", timer, "--property=LoadState,Unit,TimersCalendar,TimersMonotonic")
    unit = re.search(r"^Unit=(\S+)$", shown, re.M)
    if "LoadState=loaded\n" not in shown or unit is None:
        raise ValueError("the timer is not loaded")
    calendar = re.findall(r"^TimersCalendar=\{ OnCalendar=(.*?) ; next_elapse=", shown, re.M)
    # OnBootSec= and the like fire once: only these two repeat.
    repeated = re.findall(r"^TimersMonotonic=\{ (OnUnit(?:Ina|A)ctive)USec=(.*?) ; next_elapse=", shown, re.M)
    if bool(calendar) == bool(repeated):
        raise ValueError("the timer has no repeating schedule, or both kinds")
    since = start - DAY  # a run from the day before may still have been going
    runs = unit_runs(_journal(f"UNIT={unit[1]}", f"--since={_stamp(since)}", f"--until={_stamp(now)}"), check)
    if calendar:
        due = sorted({at for expression in calendar for at in _due_times(expression, start, now)})
        schedule, occasions = "; ".join(sorted(calendar)), calendar_occasions(due, runs)
    else:
        spans = [re.search(r"^\s*\S?s: (\d+)$", _command("systemd-analyze", "timespan", text), re.M) for _, text in repeated]
        interval = min(timedelta(microseconds=int(span[1])) for span in spans if span)
        if len(spans) != len([span for span in spans if span]) or not timedelta(0) < interval <= MAX_INTERVAL:
            raise ValueError("an interval that can't be read or is over 12 hours")
        schedule = "; ".join(sorted(f"{name}={text}" for name, text in repeated))
        occasions = interval_occasions(interval, runs, since, now)
    days: Days = {day: Counts() for day in _days(start, end)}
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


def workflow_days(repository: str, workflow: str, start: datetime, end: datetime, token: str) -> tuple[str, Days]:
    """The schedule of a workflow, and the counts of its scheduled runs for the days in ``[start, end)``.

    GitHub starts runs late, even on the next day, and names no due time. So a day's ``due`` is what the
    crons ask for and can differ from its runs; only the sums over the window are compared.
    """
    path = f"/repos/{repository}/contents/.github/workflows/{workflow}"
    text = base64.b64decode(_File.model_validate(api_json("GET", path, token)[0]).content).decode()
    crons = schedule_crons(text)
    if not crons:
        raise ValueError("the workflow declares no schedule that can be read")
    days: Days = {day: Counts() for day in _days(start, end)}
    for cron in crons:
        for at in takewhile(lambda at: at < end, CronSim(cron, start - timedelta(minutes=1))):
            days[at.date()].due += 1
    for run in _workflow_runs(repository, workflow, start, end, token):
        counts = days[run.created_at.astimezone(timezone.utc).date()]
        if run.status != "completed":
            continue
        if run.conclusion == "skipped":
            counts.due -= 1
        elif run.conclusion == "success":
            counts.good += 1
            counts.rerun += run.run_attempt > 1
        else:
            counts.bad += 1
    return "; ".join(sorted(crons)), days


def merge(stored: Mapping[date, Row], schedule: str, read: Days) -> dict[date, Row]:
    """The component's days with what was just read put in. Pure.

    Counting starts with the first run. On the first day of a schedule only the runs found are due: the
    schedule may have begun at any hour. A day stored under another schedule is left alone, because what
    was due then can't be read any more.
    """
    rows = dict(stored)
    for day, counts in sorted(read.items()):
        held, finished = rows.get(day), counts.good + counts.bad
        if held is not None and held.schedule != schedule:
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


def _describe(result: Grade, target: float, owner: str) -> str:
    if result.share is None:
        return f"no run found yet; owner {owner}"
    text = (f"{result.share:g}% of {result.good + result.bad + result.missing} finished correctly, target "
            f"{target * 100:g}%: {result.bad} failed, {result.missing} without a result, {result.rerun} needed a rerun")
    return f"{text}{f', {result.unmeasured} days not measured' if result.unmeasured else ''}; owner {owner}"


def load(cursor: object, components: Sequence[str]) -> dict[str, dict[date, Row]]:
    """Every stored day of ``components``."""
    run = cast("_Cursor", cursor)
    run.execute(DDL)
    run.execute("SELECT component, day, schedule, due, good, rerun, bad FROM component_run_day WHERE component = ANY(%s)",
                (list(components),))
    found: dict[str, dict[date, Row]] = {component: {} for component in components}
    for component, day, schedule, due, good, rerun, bad in run.fetchall():
        found[cast(str, component)][cast(date, day)] = Row(
            cast(str, schedule), Counts(cast(int, due), cast(int, good), cast(int, rerun), cast(int, bad)))
    return found


class _S3(Protocol):
    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...  # noqa: N803


class _Cursor(Protocol):
    def execute(self, query: str, params: Sequence[object] = ...) -> None: ...

    def fetchall(self) -> list[tuple[object, ...]]: ...


def store(database_url: str, read: Mapping[str, tuple[str, Days]], components: Sequence[str]) -> dict[str, dict[date, Row]]:
    """Put what was read into the table in one transaction, and return every stored day of ``components``."""
    import psycopg2

    with closing(psycopg2.connect(database_url, connect_timeout=10)) as conn, conn, conn.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = '30s'")
        rows = load(cursor, components)
        for component, (schedule, days) in read.items():
            rows[component] = merge(rows[component], schedule, days)
            for day in sorted(days.keys() & rows[component].keys()):
                held = rows[component][day]
                counts = held.counts
                cursor.execute(UPSERT, (component, day, held.schedule, counts.due, counts.good, counts.rerun, counts.bad))
    return rows


def _log(step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": "success-share", "step": step, "run_id": run_id, **fields}), flush=True)


def _env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} is not set")
    return value


def _read(component: Component, start: datetime, end: datetime, now: datetime) -> tuple[str, Days]:
    if component.timer is not None:
        return timer_days(component.timer, component.run_check, start, end, now)
    return workflow_days(str(component.repository), str(component.workflow), start, end, _env("GH_TOKEN"))


def measure(config: Config, days: int, publish: bool, now: datetime) -> list[Measurement]:
    """Read the newest ``days`` finished days, store them, then grade every component over the window."""
    run_id = os.environ.get("INVOCATION_ID", "")
    end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    read: dict[str, tuple[str, Days]] = {}
    failed: dict[str, str] = {}
    for name, component in config.components.items():
        try:
            read[name] = _read(component, end - days * DAY, end, now)
        except Exception as exc:  # noqa: BLE001 - reported as unknown, so one bad source stays in its own component
            failed[name] = failure_location(exc)
    _log("read", run_id, read=len(read), failed=failed)
    names = list(config.components)
    rows = (store(_env("DATABASE_URL"), read, names) if publish
            else {name: merge({}, *read[name]) if name in read else {} for name in names})
    window = _days(end - config.window_days * DAY, end)
    measured: list[Measurement] = []
    table: list[dict[str, object]] = []
    for name, component in config.components.items():
        result = grade(rows[name], config.target, window)
        state, detail = result.state, _describe(result, config.target, component.owner)
        if name in failed:
            state, detail = "unknown", f"its record could not be read: {failed[name]}; {detail}"
        measured.append(Measurement(key=name, state=state, detail=detail, observed_at=now, max_age=MAX_AGE, final_at=end))
        table.append({"component": name, "owner": component.owner, **result._asdict(), "state": state,
                      "target": config.target, "as_of": now.isoformat()})
    if publish:
        body = {"generated_at": now.isoformat(), "window_days": config.window_days, "rows": table}
        _ = cast("_S3", importlib.import_module("boto3").client("s3")).put_object(
            Bucket=config.bucket, Key=f"{CHECKS_PREFIX}{config.check_id}/components.json",
            Body=json.dumps(body).encode(), ContentType="application/json")
    _log("graded", run_id, stored=publish, states=Counter(str(row["state"]) for row in table))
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
        expected=frozenset(config.components), bucket=config.bucket, cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes, publish=args.publish)


if __name__ == "__main__":
    sys.exit(main())
