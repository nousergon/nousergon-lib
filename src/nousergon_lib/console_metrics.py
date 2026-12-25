"""Copy the fleet's check results and component rows into three Postgres tables, once an hour, for the console.

Each run reads the component registry from a repository and the check results from S3, and writes them to Postgres,
where the console's dashboards read them:

- ``component``: one row per component of the registry, every file of each ``observability.d`` folder in
  ``--registry-repo`` at its default branch's newest commit, which the log names. A row's product is the first
  folder of its path. The registry is read whole or not at all: a file that can't be read makes the run an error
  and nothing is written, because a table with part of the registry shows the missing components as gone. Rows
  that left the registry leave the table.
- ``check_result``: the newest ``latest.json`` that :func:`nousergon_lib.run_check.run_check` published for each
  check a component reports through. A component reports through its own id unless its row names another check
  under ``state_from``, as an event-driven component does when a scheduled check tests it. A check with no file
  has no row, which the console shows as unknown, never as healthy. The table is replaced in each run.
  A row that names CloudWatch ``alarms`` instead of a check gets its result from them, under its own id and as of
  this read: the worst state counts, ``ALARM`` before not enough data before ``OK``. An alarm that could not
  be read, or does not exist, shows as unknown and the run's verdict names it.
  A check whose file cannot be read keeps its last result, here and in this job's own ``rows.json``, which ages to
  stale, and the run's verdict names it; the other checks are still written.
  With ``--workflow-check``, a GitHub Actions workflow that publishes no check of its own, and whose row names none,
  gets its result from the ``rows.json`` of that check (:mod:`nousergon_lib.workflow_health`). It is stored under
  that check's id, a slash and the workflow's origin, which ``component`` then names in ``state_from``. A workflow
  that the check did not grade stays unknown. While that file is missing or can't be read, the last results stay and age.
  With ``--units-check SUBSTRATE=CHECK_ID`` (repeatable), a systemd unit on a host of that substrate whose row names no
  check gets its result from the ``units.json`` that :mod:`nousergon_lib.box_units` publishes under that check id, stored
  under the check id, a slash and the unit (:func:`unit_results`). A timer's result is that of the service it starts,
  and its time is the timer's last trigger, so a job that stopped weeks ago reads stale, never fresh; a timer that is
  not active is an error. A running service is as of the snapshot. A unit that the snapshot can't tell is not graded:
  its last shown result stays and ages. That is one absent from the snapshot, never run, with a value systemd did not
  give, or behind a timer whose service has not run since the host restarted (``changed`` is null: systemd forgets the
  last result at boot, while a persistent timer still gives its last trigger, so the pair would read ok after a failed
  run).
- ``metric_day``: one number per check, metric, subject and day, for the metrics a row declares under ``metrics``
  (``name``, ``block``, ``unit`` and, when the check measures several things, ``subject``: the row field that
  names each one, such as a repository). A number comes from a row with a ``day`` in the check's ``rows`` list,
  in ``latest.json`` or its ``rows.json``, or from a finding with a numeric ``value``, which counts for the day
  the check ran. The newest read of a day wins, so a check states a day figure, never a count per run.

The view ``component_now`` joins each component to its check's result and says its state: ``unknown`` with no
result, ``stale`` when a scheduled component's result is older than its cadence, or the check's if that is longer,
times 1.5 plus two hours, and otherwise the result's own status. An event-driven component is never stale. A cadence given as a calendar
symbol counts as the longest ordinary gap it allows: a week for Saturday, three days, a weekend, for a trading day.

The console's dashboards read the views ``component_now``, ``metric_day_product``, ``metric_latest`` and
``run_success_7d`` by name and column, so renaming one breaks them. ``metric_latest`` has a row for every declared
metric: its newest day with a figure in the last seven days (a day's row may appear only once the day has ended),
that figure, and the mean of the seven days ending then. With no data the figures are empty, so a metric that is
declared but never reported reads as unknown.

Why once an hour, in one connection: the database is billed by the time it is awake, so every write of the hour
goes in one transaction and the database wakes at most 24 times a day. ``run_check`` itself never connects to
it, and the console can lag a result by up to an hour; the age on each row shows by how much.

Each run also replaces ``ops/checks/<check id>/rows.json`` with one row per component (``component_id``,
``product``, ``owning_repo``, ``lifecycle``, ``state``, ``summary``, ``ran_at``), judged by the rule above. The
console's home page reads that one file, so it shows every product without waking the database. Without
``--publish`` the rows are printed instead.

The verdict comes from :func:`nousergon_lib.run_check.run_check` with three declared keys: ``registry``,
``results`` and ``store``. Each is ``ok``, or ``unknown`` when that step could not be done in full.

``python -m nousergon_lib.console_metrics --help`` lists the arguments. It reads ``GITHUB_TOKEN`` (read access to
the registry repository's contents) and, with ``--publish``, ``DATABASE_URL``, and then writes; without it
nothing is written and the rows are printed. Needs the ``[console-metrics]`` extra.
"""

from __future__ import annotations

import argparse
import importlib
import json
import math
import re
import tempfile
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, NamedTuple, Protocol, cast
from uuid import uuid4

from botocore.exceptions import (  # pyright: ignore[reportMissingTypeStubs]  # botocore ships no stubs; botocore-stubs is not a dependency
    ClientError,
)
from pydantic import AwareDatetime, BaseModel, ConfigDict, TypeAdapter, ValidationError

from nousergon_lib import component_registry
from nousergon_lib.argument_pattern import argument_pattern
from nousergon_lib.component_registry import Component as Component_
from nousergon_lib.component_registry import Metric
from nousergon_lib.fleet_check_result import CHECKS_PREFIX, failure_location
from nousergon_lib.repo_lines import fetch, newest
from nousergon_lib.required_env import required_env
from nousergon_lib.run_check import Measurement, run_check, store_rows
from nousergon_lib.step_log import step_log
from nousergon_lib.yaml_strict import safe_load_unique

#: A read that takes longer than this grades old figures.
MAX_AGE = timedelta(minutes=30)
#: A scheduled component's result is stale when it is older than its cadence times this, plus the slack.
STALE_FACTOR = 1.5
STALE_SLACK_MINUTES = 120
#: Minutes a calendar cadence allows between two runs. A trading day allows a weekend, so Monday is not late.
CALENDAR_MINUTES = {"saturday_sf": 7 * 1440, "weekday_sf": 3 * 1440, "eod_sf": 3 * 1440}
EXPECTED = ("registry", "results", "store")
_NOT_FOUND = frozenset({"NoSuchKey", "404", "NotFound"})
_SEGMENT = r"^[A-Za-z0-9._-]+$"

DDL = """CREATE TABLE IF NOT EXISTS component (
    component_id text PRIMARY KEY,
    product text NOT NULL,
    owning_repo text NOT NULL,
    lifecycle text NOT NULL,
    cadence_minutes integer,
    state_from text NOT NULL,
    declared_metrics jsonb NOT NULL,
    loaded_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS check_result (
    check_id text PRIMARY KEY,
    status text NOT NULL,
    summary text NOT NULL,
    ran_at timestamptz NOT NULL,
    cadence_minutes integer,
    run_id text,
    loaded_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS metric_day (
    check_id text NOT NULL,
    metric text NOT NULL,
    subject text NOT NULL,
    day date NOT NULL,
    value double precision NOT NULL,
    unit text NOT NULL,
    block text NOT NULL,
    run_id text,
    loaded_at timestamptz NOT NULL,
    PRIMARY KEY (check_id, metric, subject, day)
)"""
VIEW = """CREATE OR REPLACE VIEW component_now AS
SELECT c.component_id, c.product, c.owning_repo, c.lifecycle, c.cadence_minutes, c.state_from,
    CASE
        WHEN r.check_id IS NULL THEN 'unknown'
        WHEN c.cadence_minutes IS NOT NULL
            AND r.ran_at < now() - (greatest(c.cadence_minutes, r.cadence_minutes) * %s + %s) * interval '1 minute' THEN 'stale'
        ELSE r.status
    END AS state,
    now() - r.ran_at AS age, r.status AS result_status, r.summary, r.ran_at, r.run_id
FROM component c LEFT JOIN check_result r ON r.check_id = c.state_from"""
#: The numbers of the metrics each component declares, with the declaration's unit and block.
METRIC_VIEWS = """CREATE OR REPLACE VIEW metric_day_product AS
SELECT c.product, c.component_id, m.check_id, m.metric, m.subject, m.day, m.value,
    d.declared->>'unit' AS unit, d.declared->>'block' AS block
FROM metric_day m
JOIN component c ON c.state_from = m.check_id
JOIN LATERAL jsonb_array_elements(c.declared_metrics) AS d(declared) ON d.declared->>'name' = m.metric;
CREATE OR REPLACE VIEW metric_latest AS
WITH declared AS (
    SELECT c.product, c.component_id, d.declared->>'name' AS metric, d.declared->>'unit' AS unit,
        d.declared->>'block' AS block
    FROM component c CROSS JOIN LATERAL jsonb_array_elements(c.declared_metrics) AS d(declared)
)
SELECT m.product, m.component_id, m.metric, m.unit, m.block, l.value AS latest, l.day AS latest_day,
    (SELECT avg(p.value) FROM metric_day_product p
     WHERE p.component_id = m.component_id AND p.metric = m.metric AND p.subject = ''
        AND p.day BETWEEN l.day - 6 AND l.day) AS avg_7d
FROM declared m
LEFT JOIN LATERAL (
    SELECT p.day, p.value FROM metric_day_product p
    WHERE p.component_id = m.component_id AND p.metric = m.metric AND p.subject = ''
        AND p.day BETWEEN current_date - 7 AND current_date
    ORDER BY p.day DESC LIMIT 1
) l ON true"""
#: Runs and good runs of the last seven whole days, from the table success_share writes and owns.
RUN_VIEW = """CREATE OR REPLACE VIEW run_success_7d AS
SELECT c.product, c.component_id, sum(r.due) AS runs, sum(r.good) AS ok_runs
FROM component_run_day r JOIN component c ON c.component_id = r.component
WHERE r.day BETWEEN current_date - 7 AND current_date - 1
GROUP BY c.product, c.component_id"""
UPSERT_COMPONENT = """INSERT INTO component (component_id, product, owning_repo, lifecycle, cadence_minutes, state_from,
        declared_metrics, loaded_at)
    VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s)
    ON CONFLICT (component_id) DO UPDATE SET product = excluded.product, owning_repo = excluded.owning_repo,
        lifecycle = excluded.lifecycle, cadence_minutes = excluded.cadence_minutes, state_from = excluded.state_from,
        declared_metrics = excluded.declared_metrics, loaded_at = excluded.loaded_at"""
DELETE_GONE = "DELETE FROM component WHERE component_id <> ALL(%s)"
#: The table is what this run wrote to ``rows.json``, no more and no less, so that a run after a failed write leaves
#: nothing behind that the home page doesn't show. What an unread check keeps is decided once, in ``last_results``.
DELETE_RESULTS = "DELETE FROM check_result"
INSERT_RESULT = """INSERT INTO check_result (check_id, status, summary, ran_at, cadence_minutes, run_id, loaded_at)
    VALUES (%s, %s, %s, %s, %s, %s, %s)"""
UPSERT_METRIC = """INSERT INTO metric_day (check_id, metric, subject, day, value, unit, block, run_id, loaded_at)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (check_id, metric, subject, day) DO UPDATE SET value = excluded.value, unit = excluded.unit,
        block = excluded.block, run_id = excluded.run_id, loaded_at = excluded.loaded_at
    WHERE excluded.loaded_at >= metric_day.loaded_at"""


class _Envelope(BaseModel):
    """The fields of ``latest.json`` this reads. ``run_id`` and ``rows`` are optional."""

    model_config = ConfigDict(extra="ignore")

    check_id: str
    status: Literal["ok", "attention", "error"]
    summary: str
    ran_at: AwareDatetime
    cadence_minutes: int | None = None
    run_id: str | None = None
    rows: list[object] = []
    findings: list[object] = []


class _RowsDocument(BaseModel):
    model_config = ConfigDict(extra="ignore")

    rows: list[object]


class _WorkflowRow(BaseModel):
    model_config = ConfigDict(extra="ignore")

    origin: str
    state: Literal["ok", "attention", "error"]
    detail: str


class _WorkflowDocument(BaseModel):
    """What workflow_health stores: the state of each workflow file that it graded."""

    model_config = ConfigDict(extra="ignore")

    generated_utc: AwareDatetime
    rows: list[_WorkflowRow]


class _UnitRow(BaseModel):
    """The fields of one :mod:`nousergon_lib.box_units` row that a unit's result reads."""

    model_config = ConfigDict(extra="ignore")

    unit: str
    kind: str
    active_state: str | None = None
    result: str | None = None
    started_by: list[str] | None = None
    changed: AwareDatetime | None = None
    last_trigger: AwareDatetime | None = None


class _UnitsDocument(BaseModel):
    """What box_units publishes: one snapshot of a host's units."""

    model_config = ConfigDict(extra="ignore")

    generated_utc: AwareDatetime
    rows: list[_UnitRow]


class _ShownRow(BaseModel):
    model_config = ConfigDict(extra="ignore")

    check_id: str = ""
    status: str | None = None
    summary: str | None = None
    ran_at: AwareDatetime | None = None
    cadence_minutes: int | None = None
    run_id: str | None = None


class _ShownDocument(BaseModel):
    """What :func:`component_rows` stored on an earlier run."""

    model_config = ConfigDict(extra="ignore")

    rows: list[_ShownRow]


@dataclass(frozen=True)
class Component:
    component_id: str
    product: str
    owning_repo: str
    lifecycle: str
    cadence_minutes: int | None
    state_from: str
    metrics: tuple[Metric, ...]
    alarms: tuple[str, ...] = ()
    #: The path of its file with the repository's name, for a GitHub Actions workflow that names no check.
    workflow: str | None = None
    #: Its host's substrate and systemd unit, for a unit that names no check (``origin: systemd:<unit>``).
    substrate: str = ""
    unit: str | None = None


@dataclass(frozen=True)
class Result:
    check_id: str
    status: str
    summary: str
    ran_at: datetime
    cadence_minutes: int | None
    run_id: str | None


@dataclass(frozen=True)
class MetricDay:
    check_id: str
    metric: str
    subject: str
    day: date
    value: float
    unit: str
    block: str
    run_id: str | None


class Tables(NamedTuple):
    """The parameter tuples of each write, in the order of its statement."""

    component: list[tuple[object, ...]]
    check_result: list[tuple[object, ...]]
    metric_day: list[tuple[object, ...]]


class _Body(Protocol):
    def read(self) -> bytes: ...


class _S3(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, _Body]: ...  # noqa: N803 - boto3's names


class _CloudWatch(Protocol):
    def describe_alarms(
        self, *, AlarmNames: list[str], AlarmTypes: list[str]  # noqa: N803 - boto3's names
    ) -> Mapping[str, object]: ...


#: Every kind of alarm that CloudWatch has, as its answer names them. Without a list it leaves some out.
ALARM_KINDS = ("MetricAlarms", "CompositeAlarms", "LogAlarms")


class Unreadable(Exception):  # noqa: N818 - an outcome of one input, not a fault of the run
    """Why an input could not be read. Its text is published, so it holds only names from configuration."""


def registry_folders(tree: Path) -> dict[Path, str]:
    """Every ``observability.d`` folder of the repository at ``tree``, with the path of the folder that holds it."""
    folders = sorted(folder for folder in tree.rglob("observability.d") if folder.is_dir())
    return {folder: "" if folder.parent == tree else folder.parent.relative_to(tree).as_posix() for folder in folders}


def read_product_map(path: Path | None) -> dict[str, str]:
    """Folder name to product name. A folder it does not name keeps its own name."""
    if path is None:
        return {}
    try:
        return TypeAdapter(dict[str, str]).validate_python(safe_load_unique(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise Unreadable(f"the product map is not a mapping of names to names: {type(exc).__name__}") from None


def _cadence(row: Component_) -> int | None:
    if row.cadence_minutes is not None:
        return math.ceil(row.cadence_minutes)
    if row.cadence == "continuous":
        return math.ceil(row.interval_minutes) if row.interval_minutes is not None else None
    return CALENDAR_MINUTES.get(row.cadence or "")


def _pairs(given: Sequence[str]) -> dict[str, str]:
    """``NAME=VALUE`` arguments as a mapping."""
    return {name: value for name, _, value in (pair.partition("=") for pair in given)}


def _systemd_unit(origin: str) -> str | None:
    """The unit an ``origin`` names, or ``None`` when it names none."""
    unit = origin.removeprefix("systemd:")
    return unit if unit != origin and unit else None


def components(
    loaded: Mapping[str, tuple[component_registry.Row, Path]], folders: Mapping[Path, str], products: Mapping[str, str]
) -> list[Component]:
    """One :class:`Component` per row, or :class:`component_registry.RegistryError` with every fault.

    ``folders`` gives the path of the folder that holds each file's ``observability.d``. Its first part names the
    product through ``products``; a folder at the top of the repository is named by each row's owning repository.

    Two components that report
    through one check may not declare one metric two ways, because the table would keep only one of them.
    """
    problems: list[str] = []
    found: list[Component] = []
    declared: dict[tuple[str, str], Metric] = {}
    for component_id, (raw, path) in sorted(loaded.items()):
        folder = folders.get(path.parent, "").partition("/")[0]
        try:
            row = Component_.model_validate(raw)
        except ValidationError as error:
            for item in error.errors(include_url=False, include_input=False, include_context=False):
                problems.append(f"{component_id}: {'.'.join(map(str, item['loc'])) or 'row'}: {item['msg']}")
            continue
        state_from = row.state_from or component_id
        metrics = tuple(row.metrics)
        for metric in metrics:
            if declared.setdefault((state_from, metric.name), metric) != metric:
                problems.append(f"{component_id}: metric {metric.name} of {state_from} is declared two ways")
        if row.cadence_minutes is None and row.cadence not in (None, "event_driven") and _cadence(row) is None:
            problems.append(f"{component_id}: its cadence has no number of minutes")
        repo = row.owning_repo or folder
        key = folder or repo
        found.append(Component(component_id=component_id, product=products.get(key, key), owning_repo=repo,
                               lifecycle=row.lifecycle, cadence_minutes=_cadence(row), state_from=state_from,
                               metrics=metrics, alarms=tuple(row.alarms or ()),
                               workflow=row.origin if row.substrate == "github-actions" and not row.state_from else None,
                               substrate=row.substrate,
                               unit=_systemd_unit(row.origin) if not row.state_from and not row.alarms else None))
    if problems:
        raise component_registry.RegistryError(problems)
    return found


def read_registry(registry_repo: str, token: str, product_map: Path | None) -> tuple[list[Component], str]:
    """The registry at the repository's newest commit, and that commit."""
    products = read_product_map(product_map)
    owner, _, name = registry_repo.partition("/")
    with tempfile.TemporaryDirectory(prefix="console-metrics-") as temporary:
        commit = newest(owner, name, token).sha
        fetch(owner, name, commit, token, Path(temporary))
        trees = list(Path(temporary).iterdir())
        if len(trees) != 1:
            raise Unreadable("the repository's archive does not hold one folder")
        folders = registry_folders(trees[0])
        try:
            return components(component_registry.load(*folders), folders, products), commit
        except component_registry.RegistryError as exc:
            # Name each file by its path in the repository, not by the temporary folder it was read from.
            raise component_registry.RegistryError([problem.replace(f"{trees[0]}/", "") for problem in exc.problems]
                                                   ) from None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _day(value: object) -> date | None:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def day_rows(check_id: str, rows: Sequence[object], metrics: Sequence[Metric], run_id: str | None) -> list[MetricDay]:
    """A :class:`MetricDay` for each declared metric with a number in each row that has a ``day``.

    A row without a day, a value that is not a number (a boolean is not one) and a declared subject field
    without a name leave that value out. Undeclared fields are not read.
    """
    found: list[MetricDay] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        fields = cast("dict[str, object]", row)
        day = _day(fields.get("day"))
        if day is None:
            continue
        for metric in metrics:
            value = _number(fields.get(metric.name))
            subject = fields.get(metric.subject) if metric.subject else ""
            if value is None or not isinstance(subject, str) or (metric.subject and not subject):
                continue
            found.append(MetricDay(check_id, metric.name, subject, day, value, metric.unit, metric.block, run_id))
    return found


def finding_rows(envelope: _Envelope, metrics: Sequence[Metric]) -> list[MetricDay]:
    """A :class:`MetricDay` for each finding whose key is a declared metric and whose ``value`` is a number."""
    by_name = {metric.name: metric for metric in metrics}
    found: list[MetricDay] = []
    for finding in envelope.findings:
        if not isinstance(finding, dict):
            continue
        fields = cast("dict[str, object]", finding)
        metric, value = by_name.get(str(fields.get("key"))), _number(fields.get("value"))
        if metric is not None and value is not None:
            day = envelope.ran_at.astimezone(timezone.utc).date()
            found.append(MetricDay(envelope.check_id, metric.name, "", day, value, metric.unit, metric.block,
                                   envelope.run_id))
    return found


def _get_json(s3: _S3, bucket: str, key: str) -> object | None:
    """The object's JSON, or ``None`` when there is no such object."""
    try:
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except ClientError as exc:
        response = cast("Mapping[str, Mapping[str, object]]", exc.response)
        if response.get("Error", {}).get("Code") in _NOT_FOUND:
            return None
        raise
    return cast(object, json.loads(body))


def read_results(
    s3: _S3, bucket: str, found: Sequence[Component]
) -> tuple[dict[str, Result], list[MetricDay], dict[str, str]]:
    """Each check's newest result and its metric rows, and each check whose files could not be read, with why."""
    metrics: dict[str, dict[str, Metric]] = {}
    for component in found:
        if component.alarms:
            continue
        metrics.setdefault(component.state_from, {}).update({metric.name: metric for metric in component.metrics})
    results: dict[str, Result] = {}
    rows: dict[tuple[str, str, str, date], MetricDay] = {}
    unreadable: dict[str, str] = {}
    for check_id, declared in sorted(metrics.items()):
        wanted = list(declared.values())
        try:
            raw = _get_json(s3, bucket, f"{CHECKS_PREFIX}{check_id}/latest.json")
            if raw is None:
                continue
            envelope = _Envelope.model_validate(raw)
            if envelope.check_id != check_id:
                raise ValueError("the file names another check")
            # The history first, so that the newest run's own figures win a day both state.
            history = _get_json(s3, bucket, f"{CHECKS_PREFIX}{check_id}/rows.json") if wanted else None
            history_rows = _RowsDocument.model_validate(history).rows if history is not None else []
        except (ClientError, ValueError) as exc:
            unreadable[check_id] = type(exc).__name__
            continue
        results[check_id] = Result(check_id, envelope.status, envelope.summary, envelope.ran_at,
                                   envelope.cadence_minutes, envelope.run_id)
        for item in [*day_rows(check_id, history_rows, wanted, envelope.run_id),
                     *day_rows(check_id, envelope.rows, wanted, envelope.run_id), *finding_rows(envelope, wanted)]:
            rows[(item.check_id, item.metric, item.subject, item.day)] = item
    return results, list(rows.values()), unreadable


def read_alarms(
    connect: Callable[[], _CloudWatch], found: Sequence[Component], now: datetime
) -> tuple[dict[str, Result], dict[str, str]]:
    """The result of each component that names alarms, and why each unread one is unknown.

    ``connect`` gives the client. Whatever fails here makes only these components unknown, never the others.
    An unread one keeps no earlier result: an event-driven component is never stale, so it would read as ok for good.
    """
    results: dict[str, Result] = {}
    unread: dict[str, str] = {}
    for component in found:
        if not component.alarms:
            continue
        states: dict[str, str] = {}
        try:
            answer = connect().describe_alarms(AlarmNames=list(component.alarms),
                                               AlarmTypes=[kind.removesuffix("s") for kind in ALARM_KINDS])
        except Exception as exc:  # noqa: BLE001 - no region, no credentials, a refusal: each leaves it unread
            unread[component.component_id] = type(exc).__name__
        else:
            for kind in ALARM_KINDS:
                for alarm in cast("list[Mapping[str, str]]", answer.get(kind, [])):
                    states[alarm["AlarmName"]] = alarm["StateValue"]
            missing = [name for name in component.alarms if name not in states]
            if missing:
                unread[component.component_id] = f"no alarm {', '.join(missing)}"
        shown = [states.get(name, "not read") for name in component.alarms]
        status = "attention" if "ALARM" in shown else "ok" if set(shown) == {"OK"} else "unknown"
        summary = "; ".join(f"{name}: {value}" for name, value in zip(component.alarms, shown))
        results[component.component_id] = Result(component.component_id, status, summary, now, None, None)
    return results, unread


def pointed_to(check_id: str, found: Sequence[Component], held: Collection[str]) -> list[Component]:
    """``found``, with each workflow that has no result of its own pointed to its row of ``check_id``. Pure.

    ``held`` names the checks that have a result, or have one that could not be read. A key of its own per workflow
    keeps the two sources apart: a component's own result, once there is one, wins whatever its age.
    """
    return [replace(item, state_from=f"{check_id}/{item.workflow}") if item.workflow and item.component_id not in held else item
            for item in found]


def read_workflows(s3: _S3, bucket: str, check_id: str, cadence_minutes: int | None) -> dict[str, Result]:
    """The result of each workflow that ``check_id`` graded. Raises when its document is missing or can't be read."""
    raw = _get_json(s3, bucket, f"{CHECKS_PREFIX}{check_id}/rows.json")
    if raw is None:
        raise FileNotFoundError(check_id)
    document = _WorkflowDocument.model_validate(raw)
    return {key: Result(key, row.state, row.detail, document.generated_utc, cadence_minutes, None)
            for row in document.rows for key in [f"{check_id}/{row.origin}"]}


def pointed_to_units(substrate: str, check_id: str, found: Sequence[Component], held: Collection[str]) -> list[Component]:
    """``found``, with each unit on a ``substrate`` host that has no result of its own pointed to its row of
    ``check_id``. Pure. As in :func:`pointed_to`, a component's own result wins whatever its age."""
    return [replace(item, state_from=f"{check_id}/{item.unit}")
            if item.unit and item.substrate == substrate and item.component_id not in held else item
            for item in found]


def _unit_result(key: str, unit: str, rows: Mapping[str, _UnitRow], taken: datetime) -> Result | None:
    """The result of one unit in a snapshot taken at ``taken``, or ``None`` when it can't be told (module docstring)."""
    row = rows.get(unit)
    if row is None:
        return None
    if row.kind == "timer":
        if row.active_state is None:
            return None
        if row.active_state != "active":
            return Result(key, "error", f"{unit} is {row.active_state}, so it starts nothing", taken, None, None)
        service = next((r for r in rows.values() if r.kind == "service" and unit in (r.started_by or [])), None)
        if service is None or row.last_trigger is None or service.result is None or service.changed is None:
            return None
        failed = service.result != "success" or service.active_state == "failed"
        return Result(key, "error" if failed else "ok", f"{service.unit} {service.result}, started by {unit}",
                      row.last_trigger, None, None)
    if row.active_state is None or row.result is None:
        return None
    if row.result != "success" or row.active_state == "failed":
        return Result(key, "error", f"{unit} {row.active_state}, {row.result}", taken, None, None)
    if row.active_state == "active":
        return Result(key, "ok", f"{unit} running", taken, None, None)
    if row.changed is None:
        return None
    return Result(key, "ok", f"{unit} {row.active_state}, {row.result}", row.changed, None, None)


def unit_results(document: _UnitsDocument, check_id: str, keys: Collection[str]) -> dict[str, Result]:
    """The result of each ``check_id/unit`` in ``keys`` that the snapshot can tell. Pure."""
    rows = {row.unit: row for row in document.rows}
    found: dict[str, Result] = {}
    for key in keys:
        result = _unit_result(key, key.removeprefix(f"{check_id}/"), rows, document.generated_utc)
        if result is not None:
            found[key] = result
    return found


def read_units(s3: _S3, bucket: str, check_id: str, keys: Collection[str]) -> dict[str, Result]:
    """The result of each unit in ``keys`` from ``check_id``'s ``units.json``. Raises when it is missing or unreadable."""
    raw = _get_json(s3, bucket, f"{CHECKS_PREFIX}{check_id}/units.json")
    if raw is None:
        raise FileNotFoundError(check_id)
    return unit_results(_UnitsDocument.model_validate(raw), check_id, keys)


def state(component: Component, result: Result | None, now: datetime) -> str:
    """The state ``component_now`` shows, by the same rule as its SQL: unknown, stale or the result's status."""
    if result is None:
        return "unknown"
    if component.cadence_minutes is not None and now - result.ran_at > timedelta(
        minutes=max(component.cadence_minutes, result.cadence_minutes or 0) * STALE_FACTOR + STALE_SLACK_MINUTES
    ):
        return "stale"
    return result.status


def component_rows(found: Sequence[Component], results: Mapping[str, Result], states: Sequence[str]) -> list[dict[str, object]]:
    """One row per component with its judged state, for ``rows.json``. Pure."""
    rows: list[dict[str, object]] = []
    for item, shown in zip(found, states, strict=True):
        result = results.get(item.state_from)
        rows.append({"component_id": item.component_id, "product": item.product, "owning_repo": item.owning_repo,
                     "lifecycle": item.lifecycle, "state": shown, "summary": result.summary if result else None,
                     "ran_at": result.ran_at.isoformat() if result else None, "check_id": item.state_from,
                     "status": result.status if result else None, "cadence_minutes": result.cadence_minutes if result else None,
                     "run_id": result.run_id if result else None})
    return rows


def last_results(s3: _S3, bucket: str, check_id: str, wanted: Collection[str]) -> dict[str, Result]:
    """The results named in ``wanted`` that the last ``rows.json`` of this job shows.

    That file is the only place a result is kept from: the database is replaced by what the file shows, in every run,
    which also repairs a database that missed a write.

    A missing file has none. One that can't be read raises, so that the run doesn't replace it with less.
    """
    raw = _get_json(s3, bucket, f"{CHECKS_PREFIX}{check_id}/rows.json") if wanted else None
    if raw is None:
        return {}
    return {row.check_id: Result(row.check_id, row.status, row.summary, row.ran_at, row.cadence_minutes, row.run_id)
            for row in _ShownDocument.model_validate(raw).rows
            if row.check_id in wanted and row.status is not None and row.summary is not None and row.ran_at is not None}


def tables(found: Sequence[Component], results: Mapping[str, Result], metric_rows: Sequence[MetricDay],
           loaded_at: datetime) -> Tables:
    """The parameter tuples of the three writes. Pure."""
    return Tables(
        component=[
            (item.component_id, item.product, item.owning_repo, item.lifecycle, item.cadence_minutes, item.state_from,
             json.dumps([metric.model_dump(exclude_none=True) for metric in item.metrics]), loaded_at)
            for item in found
        ],
        check_result=[
            (item.check_id, item.status, item.summary, item.ran_at, item.cadence_minutes, item.run_id, loaded_at)
            for _, item in sorted(results.items())
        ],
        metric_day=[
            (item.check_id, item.metric, item.subject, item.day, item.value, item.unit, item.block, item.run_id,
             loaded_at)
            for item in metric_rows
        ],
    )


def store(database_url: str, schema: str, rows: Tables) -> bool:
    """Write the three tables and the views in one connection and one transaction.

    ``run_success_7d`` reads ``component_run_day``, which success_share creates. Until it exists that view is not
    made and this returns ``False``; everything else is still written.
    """
    import psycopg2
    from psycopg2 import sql

    with closing(psycopg2.connect(database_url, connect_timeout=10)) as conn, conn, conn.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = '60s'")
        cursor.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
        # New tables go to the schema; component_run_day is found in public, where success_share keeps it.
        cursor.execute(sql.SQL("SET LOCAL search_path TO {}, public").format(sql.Identifier(schema)))
        cursor.execute(DDL)
        cursor.execute(VIEW, (STALE_FACTOR, STALE_SLACK_MINUTES))
        cursor.execute(METRIC_VIEWS)
        cursor.execute("SELECT to_regclass('component_run_day') IS NOT NULL")
        runs = cast("tuple[bool]", cursor.fetchone())[0]
        if runs:
            cursor.execute(RUN_VIEW)
        cursor.executemany(UPSERT_COMPONENT, rows.component)
        cursor.execute(DELETE_GONE, ([row[0] for row in rows.component],))
        cursor.execute(DELETE_RESULTS)
        cursor.executemany(INSERT_RESULT, rows.check_result)
        cursor.executemany(UPSERT_METRIC, rows.metric_day)
    return runs


@dataclass(frozen=True)
class Options:
    bucket: str
    registry_repo: str
    product_map: Path | None
    schema: str
    check_id: str
    workflow_check: str | None
    publish: bool
    #: Substrate to the box_units check of its host.
    units_checks: Mapping[str, str] = field(default_factory=dict[str, str])


@dataclass(frozen=True)
class _Read:
    """What one read of the results found: the checks, their results, their metric rows and what is shown."""

    components: list[Component]
    results: dict[str, Result]
    workflows: dict[str, Result]
    units: dict[str, Result]
    metric_rows: list[MetricDay]
    unreadable: dict[str, str]
    shown: dict[str, Result]


class _Stated:
    """States a key of the run's verdict, for the one run ``run_id`` observed at ``now``."""

    def __init__(self, options: Options, run_id: str, now: datetime) -> None:
        self._options = options
        self._run_id = run_id
        self._now = now

    def __call__(self, key: str, ok: bool, detail: str) -> Measurement:
        step_log(self._options.check_id, key, self._run_id, state="ok" if ok else "unknown", detail=detail)
        return Measurement(key=key, state="ok" if ok else "unknown", detail=detail, observed_at=self._now,
                           max_age=MAX_AGE, final_at=self._now)


def _read_all(options: Options, s3: _S3, client: Callable[[str], object], found: list[Component], now: datetime) -> _Read:
    """Read every check's result, the alarms, the workflows and what the last ``rows.json`` shows.

    Its errors pass through to :func:`measure`, which reports no result as read.
    """
    results, metric_rows, unreadable = read_results(s3, options.bucket, found)
    if any(item.alarms for item in found):
        alarmed, unread = read_alarms(lambda: cast("_CloudWatch", client("cloudwatch")), found, now)
        results, unreadable = {**results, **alarmed}, {**unreadable, **unread}
    workflows: dict[str, Result] = {}
    kept = list(unreadable)
    if check := options.workflow_check:
        found = pointed_to(check, found, {*results, *unreadable})
        keys = {item.state_from for item in found if item.state_from.startswith(f"{check}/")}
        try:
            graded = read_workflows(s3, options.bucket, check, results[check].cadence_minutes if check in results else None)
            workflows = {key: graded[key] for key in keys & graded.keys()}
        except (ClientError, FileNotFoundError, ValueError) as exc:
            unreadable = {f"{check}/rows.json": type(exc).__name__, **unreadable}
            kept += sorted(keys)
        results = {**results, **workflows}
    units: dict[str, Result] = {}
    for substrate, check in sorted(options.units_checks.items()):
        found = pointed_to_units(substrate, check, found, {*results, *unreadable})
        keys = {item.state_from for item in found if item.state_from.startswith(f"{check}/")}
        try:
            told = read_units(s3, options.bucket, check, keys)
        except (ClientError, FileNotFoundError, ValueError) as exc:
            unreadable = {f"{check}/units.json": type(exc).__name__, **unreadable}
            told = {}
        units.update(told)
        kept += sorted(keys - told.keys())
    results = {**results, **units}
    shown = {**last_results(s3, options.bucket, options.check_id, set(kept) - results.keys()), **results}
    return _Read(found, results, workflows, units, metric_rows, unreadable, shown)


def measure(options: Options, now: datetime) -> list[Measurement]:
    """Read the registry and the results, write them, and state each expected key."""
    run_id = uuid4().hex
    token = required_env("GITHUB_TOKEN")
    database_url = required_env("DATABASE_URL") if options.publish else ""
    boto3 = importlib.import_module("boto3")
    s3 = cast("_S3", boto3.client("s3"))
    stated = _Stated(options, run_id, now)

    found: list[Component] | None = None
    commit = ""
    try:
        found, commit = read_registry(options.registry_repo, token, options.product_map)
        detail = ""
        step_log(options.check_id, "fetch", run_id, repo=options.registry_repo, commit=commit)
    except component_registry.RegistryError as exc:
        detail = f"{len(exc.problems)} faults, the first: {exc.problems[0]}"
    except Unreadable as exc:
        detail = str(exc)
    except Exception as exc:  # noqa: BLE001 - any failure to read leaves the registry unread, never partial
        detail = f"could not be read: {failure_location(exc)}"
    if found is None:
        skipped = "not read, because the registry could not be read"
        return [stated("registry", False, detail), stated("results", False, skipped),
                stated("store", False, "nothing written, because the registry could not be read")]
    checks = {item.state_from for item in found}
    with_metrics = sum(bool(item.metrics) for item in found)
    registry = stated("registry", True,
                      f"{len(found)} components at {commit[:12]}, {with_metrics} with metrics, {len(checks)} checks to read")
    try:
        read = _read_all(options, s3, lambda name: cast("object", boto3.client(name)), found, now)
        found = read.components
        results, workflows, units, metric_rows, unreadable, shown = (
            read.results, read.workflows, read.units, read.metric_rows, read.unreadable, read.shown)
    except Exception as exc:  # noqa: BLE001 - listing or credentials failed for every check
        return [registry, stated("results", False, f"could not be read: {failure_location(exc)}"),
                stated("store", False, "nothing written, because no result could be read")]
    states = [state(item, shown.get(item.state_from), now) for item in found]
    counts = ", ".join(f"{states.count(name)} {name}" for name in sorted(set(states)))
    detail = f"{len(results) - len(workflows) - len(units)} of {len(checks)} checks have a result"
    if options.workflow_check:
        detail += f", {len(workflows)} workflows have theirs from {options.workflow_check}"
    if options.units_checks:
        detail += f", {len(units)} units have theirs from {', '.join(sorted(options.units_checks.values()))}"
    detail += f"; components: {counts}"
    if unreadable:
        named = ", ".join(f"{check_id} ({why})" for check_id, why in sorted(unreadable.items()))
        detail = f"{len(unreadable)} checks could not be read: {named}. {detail}"
    measured = [registry, stated("results", not unreadable, detail)]
    rows = tables(found, shown, metric_rows, now)
    try:
        # Before the database: the home page reads this file, and must not wait on, or wake, the database.
        store_rows(options.check_id, component_rows(found, shown, states), bucket=options.bucket, now=now,
                   publish=options.publish)
    except Exception as exc:  # noqa: BLE001 - the page keeps the old file, which ages; the verdict says why
        return [*measured, stated("store", False, f"nothing written: rows.json could not be written: {failure_location(exc)}")]
    if not options.publish:
        print(json.dumps({"metric_rows": len(rows.metric_day)}), flush=True)
        return [*measured, stated("store", True, "nothing written: a dry run")]
    try:
        runs = store(database_url, options.schema, rows)
    except Exception as exc:  # noqa: BLE001 - the transaction rolled back, so nothing was written
        return [*measured, stated("store", False, f"nothing written: {failure_location(exc)}")]
    written = (f"wrote {len(rows.component)} components, {len(rows.check_result)} results and "
               f"{len(rows.metric_day)} metric rows")
    if again := shown.keys() - results.keys():
        # One producer's bad file must not freeze every other check's page; it keeps its last result.
        written += f", {len(again)} of them the last result of a check that could not be read"
    if not runs:
        return [*measured, stated("store", False, f"{written}; run_success_7d not made: component_run_day is missing")]
    return [*measured, stated("store", True, written)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.console_metrics", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--bucket", required=True, help="S3 bucket of the check results")
    _ = parser.add_argument("--registry-repo", required=True, metavar="OWNER/NAME",
                            type=argument_pattern(r"[A-Za-z0-9_.-]+/(?!\.{1,2}\Z)[A-Za-z0-9_.-]+", "OWNER/NAME"),
                            help="GitHub repository whose observability.d folders hold the registry")
    _ = parser.add_argument("--product-map", type=Path, help="YAML file of registry folder name to product name")
    _ = parser.add_argument("--schema", default="console", type=argument_pattern(r"[a-z_][a-z0-9_]*", "a schema name"),
                            help="Postgres schema of the tables; default %(default)s")
    _ = parser.add_argument("--check-id", default="console-metrics", type=argument_pattern(_SEGMENT, "a check id"),
                            help="default %(default)s")
    _ = parser.add_argument("--workflow-check", type=argument_pattern(_SEGMENT, "a check id"), metavar="CHECK_ID",
                            help="the check whose rows give the state of workflows that publish none")
    _ = parser.add_argument("--units-check", action="append", default=[], metavar="SUBSTRATE=CHECK_ID",
                            type=argument_pattern(r"^[a-z0-9-]+=[A-Za-z0-9._-]+$", "SUBSTRATE=CHECK_ID"),
                            help="the box_units check whose snapshot gives the state of that substrate's systemd units; "
                                 "repeatable")
    _ = parser.add_argument("--cadence-minutes", type=int, required=True, help="minutes between scheduled runs")
    _ = parser.add_argument("--grace-minutes", type=int, required=True, help="minutes a run may be late")
    _ = parser.add_argument("--publish", action="store_true", help="write and publish; only the scheduled unit does")
    args = parser.parse_args(argv)
    options = Options(bucket=cast(str, args.bucket), registry_repo=cast(str, args.registry_repo),
                      product_map=cast("Path | None", args.product_map), schema=cast(str, args.schema),
                      check_id=cast(str, args.check_id), workflow_check=cast("str | None", args.workflow_check),
                      publish=cast(bool, args.publish),
                      units_checks=_pairs(cast("list[str]", args.units_check)))
    now = datetime.now(timezone.utc)
    return run_check(
        options.check_id, lambda: measure(options, now), label="Console tables", expected=EXPECTED,
        bucket=options.bucket, cadence_minutes=cast(int, args.cadence_minutes),
        grace_minutes=cast(int, args.grace_minutes), publish=options.publish,
    )


if __name__ == "__main__":
    raise SystemExit(main())
