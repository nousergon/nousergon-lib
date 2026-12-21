"""One file per systemd component, and one static check that its signals would work in fact.

A component is a systemd service with the timer that starts it. Its row is ``<component_id>.yaml``
and states only what has no other home::

    component_id: example_nightly
    owning_repo: example
    origin: systemd:example-nightly.service
    cadence_minutes: 1500
    alert: {alarm: example/nightly-alarm.json}   # or {none: why nobody must act}

``cadence_minutes`` is not the schedule, which the timer owns. It is the longest a healthy component
goes between two metric points, so it includes the run itself; null means only an event starts it.
A file means the component is in service; to retire a component, delete its file.

Everything else is derived, and the check accepts only what it can prove from the rendered files:

- Default: the unit's ``ExecStopPost=`` runs ``nousergon_lib.unit_outcome``, one point per run, 1 or
  0, in ``<component_id>_ok``. Its alarm is Minimum over one period longer than the cadence, so a
  single failed run fires it whatever else ran in that period.
- ``metric: {name: ...}``, a heartbeat sent only while healthy, and ``<product>_deploy``, a
  reconciler (``host_release.contract`` has its metric and interval) whose next success repairs the
  last failure. The unit cannot show who writes these, so an alarm is required: a Sum below 1 in
  every period, which fires when nothing succeeded for the whole window.
- ``none:`` proves only that each run is recorded. Its reason must also say where a stop would show.
- Logs: the unit's journal. A unit that logs elsewhere is refused.
- ``parent_component``: a helper whose only job is that component's signal; it has none of its own.
- ``installed_by``: the component, itself rendered, that writes this unit on the host at run time.

``python -m nousergon_lib.components check ROWS --units RENDERED --alarms DIR --namespace NS
--bucket B`` prints every problem and exits 1 when there is one. It makes no network call.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Annotated, Final, Literal, cast

import yaml
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from nousergon_lib.fleet_check_result import key_for
from nousergon_lib.host_release import Contract, alarm_mismatches, contract
from nousergon_lib.systemd_install_guard import Sections, Units, load_units, triggered_service
from nousergon_lib.yaml_strict import safe_load_unique


def _declared(value: str) -> str:
    if value.lower() in {"", "unknown", "tbd", "todo", "n/a", "none"}:
        raise ValueError(f"{value!r} is not a declaration")
    return value


Text = Annotated[str, StringConstraints(strip_whitespace=True), AfterValidator(_declared)]
ComponentId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]*$")]
#: Names the service, never its timer, and a template's service by instance: what an alert reports.
Origin = Annotated[str, StringConstraints(pattern=r"^systemd:[\w:.-]+(@[\w:.-]+)?\.service$")]

DEPLOY_SUFFIX: Final = "_deploy"
ALARM_GLOB: Final = "*-alarm.json"
OUTCOME_WRITER: Final = "nousergon_lib.unit_outcome"
_PYTHON: Final = re.compile(r"[-:+!@]*\S*/python[\d.]*")
#: What keeps a unit's output in its own journal: the first value is systemd's default. Standard
#: output's `inherit` is absent on purpose: it copies standard input, which is /dev/null.
_JOURNAL: Final = {
    "StandardOutput": ("journal", "journal+console"),
    "StandardError": ("inherit", "journal", "journal+console"),
    "LogNamespace": ("",),
}


class _Row(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Metric(_Row):
    """A metric the component sends only while it is healthy."""

    name: Text


class Alert(_Row):
    """The one alarm that pages for the component, or why nobody must act when it stops."""

    alarm: Text | None = None
    none: Text | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> Alert:
        if (self.alarm is None) == (self.none is None):
            raise ValueError("state exactly one of `alarm: <file>` or `none: <reason>`")
        return self


class Alarm(_Row):
    """The alarm shapes accepted, as PutMetricAlarm input. Any other key or value is refused; the
    fields typed loosely here are compared with the component's contract by `alarm_mismatches`."""

    AlarmName: Text
    AlarmDescription: Text  # what to do when it fires: the action's one home
    Namespace: str
    MetricName: str
    Dimensions: Annotated[list[object], Field(max_length=0)] = []  # the writers send none
    Statistic: Literal["Minimum", "Sum"]
    Period: Annotated[int, Field(ge=60)]
    EvaluationPeriods: Annotated[int, Field(ge=1)]
    DatapointsToAlarm: int | None = None
    ComparisonOperator: Literal["LessThanThreshold"]
    Threshold: Annotated[float, Field(gt=0, le=1)]  # 0 is below it, 1 is not
    Unit: Literal["Count"] = "Count"
    TreatMissingData: str
    ActionsEnabled: bool
    AlarmActions: list[Text]
    OKActions: list[str] = []
    InsufficientDataActions: list[str] = []


class Component(_Row):
    """One registry row."""

    component_id: ComponentId
    owning_repo: Text
    origin: Origin
    cadence_minutes: Annotated[int, Field(gt=0)] | None = None
    metric: Metric | None = None
    alert: Alert | None = None
    runbook: Text | None = None
    parent_component: ComponentId | None = None
    installed_by: ComponentId | None = None

    @model_validator(mode="after")
    def _signals_have_one_home(self) -> Component:
        stated = self.model_fields_set
        if self.parent_component is not None:
            if own := sorted({"cadence_minutes", "metric", "alert"} & stated):
                raise ValueError(f"{', '.join(own)}: part of {self.parent_component}, which carries the signals")
            return self
        if self.alert is None:
            raise ValueError("alert: missing; name its alarm file, or `none:` with the reason")
        if self.is_deploy:
            if restated := sorted({"cadence_minutes", "metric"} & stated):
                raise ValueError(f"{', '.join(restated)}: a host deploy's are set by host_release.contract")
        elif "cadence_minutes" not in stated:
            raise ValueError("cadence_minutes: missing; null only when nothing but an event starts it")
        elif self.alert.alarm is not None and self.cadence_minutes is None:
            raise ValueError("cadence_minutes: a missing-data alarm needs the longest healthy gap, not null")
        if self.per_run and self.installed_by is not None:
            raise ValueError("installed_by: no rendered unit shows its outcome; name a parent_component or metric")
        if not self.per_run and self.alert.alarm is None:
            raise ValueError("alert: only an alarm can show that this metric is sent, so `none:` is not accepted")
        return self

    @property
    def service(self) -> str:
        return self.origin.removeprefix("systemd:")

    @property
    def log_location(self) -> str:
        return f"journald:{self.service}"

    @property
    def is_deploy(self) -> bool:
        return self.component_id.endswith(DEPLOY_SUFFIX)

    @property
    def per_run(self) -> bool:
        """Whether its metric is the outcome writer's: one point per run, 1 or 0."""
        return self.parent_component is None and self.metric is None and not self.is_deploy

    def signals(self, namespace: str, bucket: str) -> Contract | None:
        """The identities the component publishes under, in `host_release.contract`'s shape, or None
        when it is part of another component or only an event starts it."""
        if self.is_deploy:
            return contract(self.component_id.removesuffix(DEPLOY_SUFFIX), namespace)
        if self.cadence_minutes is None:
            return None
        return {
            "component_id": self.component_id,
            "envelope": f"s3://{bucket}/{key_for(self.component_id)}",
            "interval_minutes": self.cadence_minutes,
            "metric": {
                "namespace": namespace,
                "name": self.metric.name if self.metric else f"{self.component_id}_ok",
            },
        }


class RegistryError(ValueError):
    """The rows cannot be read as a registry; `problems` has one line per fault."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems: list[str] = list(problems)
        super().__init__("\n".join(problems))


def _reasons(error: ValidationError) -> list[str]:
    found: list[str] = []
    for item in error.errors(include_url=False, include_input=False):
        where = ".".join(str(part) for part in item["loc"])
        found.append(f"{where}: {item['msg']}" if where else item["msg"].removeprefix("Value error, "))
    return found


def load(directory: Path) -> dict[str, Component]:
    """Every row under `directory` by component id, all of them or a `RegistryError`: a reader with
    part of a registry would treat the missing components as unregistered."""
    rows: dict[str, Component] = {}
    origins: dict[str, str] = {}
    problems: list[str] = []
    files = sorted(path for path in directory.glob("*") if path.is_file() and path.suffix in (".yaml", ".yml"))
    if not files:
        raise RegistryError([f"{directory}: no component files"])
    for path in files:
        try:
            row = Component.model_validate(safe_load_unique(path.read_text(encoding="utf-8")))
        except ValidationError as error:
            problems += [f"{path}: {reason}" for reason in _reasons(error)]
            continue
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
            problems.append(f"{path}: unreadable: {' '.join(str(error).split())}")
            continue
        if path.name != f"{row.component_id}.yaml":  # one directory, so ids are unique by file name
            problems.append(f"{path}: component_id {row.component_id} belongs in {row.component_id}.yaml")
            continue
        if (other := origins.setdefault(row.origin, path.name)) != path.name:
            problems.append(f"{path}: origin {row.origin} is already declared by {other}")
        rows[row.component_id] = row
    for row in rows.values():
        for field, target in (("parent_component", row.parent_component), ("installed_by", row.installed_by)):
            if target is not None and (target == row.component_id or target not in rows):
                problems.append(f"{directory / row.component_id}.yaml: {field} {target} has no row of its own")
        if row.parent_component in rows and rows[row.parent_component].parent_component is not None:
            problems.append(f"{directory / row.component_id}.yaml: {row.parent_component} is itself part of another")
    if problems:
        raise RegistryError(problems)
    return rows


def _template(unit: str) -> tuple[str, str]:
    """`name@instance.service` as its template file and instance; any other unit as itself."""
    base, at, rest = unit.partition("@")
    return (f"{base}@.{rest.rpartition('.')[2]}", rest.rpartition(".")[0]) if at else (unit, "")


def _effective(sections: Sections) -> dict[str, list[str]]:
    """The [Service] assignments systemd acts on: continued lines joined, and an empty value clearing
    what was assigned before it (systemd.syntax(7))."""
    settings: dict[str, list[str]] = {}
    lines = "\n".join(sections.get("Service", [])).replace("\\\n", " ").splitlines()
    for key, _, value in (line.partition("=") for line in lines):
        settings[key.strip()] = [*settings.get(key.strip(), []), value.strip()] if value.strip() else []
    return settings


def _outcome_problem(row: Component, service: dict[str, list[str]], namespace: str, bucket: str) -> str | None:
    """Why the unit would not record each run as the row declares it."""
    if service.get("Type", [])[-1:] != ["oneshot"] or service.get("RemainAfterExit"):
        return "only a plain Type=oneshot run ends and is recorded; a long-running service names a `metric`"
    _, instance = _template(row.service)
    commands = [shlex.split(line.replace("%i", instance)) for line in service.get("ExecStopPost", [])]
    writers = [words for words in commands if OUTCOME_WRITER in words]
    if len(writers) != 1:
        return f"{len(writers)} ExecStopPost= lines run {OUTCOME_WRITER}, not one"
    at = writers[0].index(OUTCOME_WRITER)
    interpreter, *options = writers[0][:at]
    if not _PYTHON.fullmatch(interpreter) or options not in (["-m"], ["-I", "-m"]):
        return f"its ExecStopPost= does not run `python -m {OUTCOME_WRITER}`"
    component, *arguments = writers[0][at + 1 :] or [""]
    stated = dict(zip(arguments[::2], arguments[1::2], strict=False))
    cadence = None if row.cadence_minutes is None else str(row.cadence_minutes)
    expected = {"--namespace": namespace, "--bucket": bucket, "--cadence-minutes": cadence}
    wrong = [f"{flag} {stated.get(flag)}, not {value}" for flag, value in expected.items() if stated.get(flag) != value]
    if component != row.component_id:
        wrong.insert(0, f"component {component!r}, not {row.component_id!r}")
    return f"its ExecStopPost= says {'; '.join(wrong)}" if wrong else None


def _unit_problems(rows: Mapping[str, Component], units: Units, namespace: str, bucket: str) -> Iterable[str]:
    timed: set[str] = set()
    for unit, sections in units.items():
        if unit.endswith(".timer"):
            target, _ = _template(triggered_service(unit, sections))
            timed.add(target)
            if target not in units:
                yield f"{unit}: starts {target}, which is not rendered"
    for name, row in rows.items():
        file, _ = _template(row.service)
        if file not in units:
            if row.installed_by is None:
                yield f"{name}.yaml: no rendered unit {file} for {row.origin}"
            elif _template(rows[row.installed_by].service)[0] not in units:
                yield f"{name}.yaml: installed_by {row.installed_by}, which has no rendered unit itself"
            continue
        if row.installed_by is not None:
            yield f"{name}.yaml: {file} is rendered, so installed_by does not apply"
        service = _effective(units[file])
        if not service.get("ExecStart"):
            yield f"{name}.yaml: {file} starts nothing: it has no ExecStart="
        for key, allowed in _JOURNAL.items():
            if (value := (service.get(key) or [allowed[0]])[-1]) not in allowed:
                yield f"{name}.yaml: {file} sets {key}={value}, so its logs are not in {row.log_location}"
        if row.per_run and (problem := _outcome_problem(row, service, namespace, bucket)):
            yield f"{name}.yaml: metric {name}_ok: {file}: {problem}"
        if row.per_run and row.cadence_minutes is None and file in timed:
            yield f"{name}.yaml: cadence_minutes: a timer starts {file}, so null would hide that it stopped"
    described = {_template(row.service)[0] for row in rows.values()}
    for unit in units:
        if unit.endswith(".service") and unit not in described:
            yield f"{unit}: rendered, but no component file has origin systemd:{unit.replace('@.', '@<instance>.')}"


def _shape_problem(row: Component, alarm: Alarm, cadence_minutes: int) -> str | None:
    """Why the alarm would miss a failure, or page for a healthy component, given how the metric is sent."""
    if row.per_run:
        # One period holds every run between two points, so Minimum sees any 0 and a gap is a full period.
        if (alarm.Statistic, alarm.EvaluationPeriods, alarm.DatapointsToAlarm or 1) != ("Minimum", 1, 1):
            return "one failed run must fire it: use Minimum with EvaluationPeriods 1"
    elif alarm.Statistic != "Sum" or (alarm.DatapointsToAlarm or alarm.EvaluationPeriods) != alarm.EvaluationPeriods:
        return f"it must fire when nothing succeeds for over {cadence_minutes} min: use Sum with every period breaching"
    return None


def _alarm_problems(rows: Mapping[str, Component], alarms: Path, namespace: str, bucket: str) -> Iterable[str]:
    found = {path.relative_to(alarms).as_posix() for path in alarms.rglob(ALARM_GLOB)}
    named: dict[str, str] = {}
    titles: dict[str, str] = {}
    for name, row in rows.items():
        declared = row.signals(namespace, bucket)
        if row.alert is None or (file := row.alert.alarm) is None or declared is None:
            continue
        where = f"{name}.yaml: alarm {file}"
        if other := named.get(file):
            yield f"{where} already pages for {other}; each component needs its own"
        named[file] = name
        if file not in found:
            yield f"{where}: no such {ALARM_GLOB} file"
            continue
        try:
            text = (alarms / file).read_text(encoding="utf-8")
            alarm = Alarm.model_validate_json(text)
        except ValidationError as error:
            yield from (f"{where}: {reason}" for reason in _reasons(error))
            continue
        for problem in alarm_mismatches(cast(dict[str, object], json.loads(text)), declared):
            yield f"{where}: {problem}"
        if problem := _shape_problem(row, alarm, declared["interval_minutes"]):
            yield f"{where}: {problem}"
        if (other := titles.setdefault(alarm.AlarmName, file)) != file:
            yield f"{where}: AlarmName {alarm.AlarmName} is also {other}'s, so one would overwrite the other"
    for file in sorted(found - named.keys()):
        yield f"{file}: no component file names this alarm"


def check(directory: Path, units: Sequence[Path], alarms: Path, namespace: str, bucket: str) -> list[str]:
    """Every way the rows, the rendered units and the alarm files disagree, one line each."""
    problems: list[str] = []
    rendered: Units = {}
    for path in units:
        found = load_units(path)
        if not found:
            problems.append(f"{path}: no rendered units")
        problems += [f"{path / unit}: rendered twice" for unit in found if unit in rendered]
        problems += [f"{drop_in}: drop-ins are not read; render the whole unit" for drop_in in path.glob("*.d")]
        rendered.update(found)
    if not alarms.is_dir():
        problems.append(f"{alarms}: not a directory")
    try:
        rows = load(directory)
    except RegistryError as error:  # against a partial registry every other finding would be noise
        return problems + error.problems
    problems += _unit_problems(rows, rendered, namespace, bucket)
    return [*problems, *_alarm_problems(rows, alarms, namespace, bucket)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.components")
    command = parser.add_subparsers(dest="command", required=True).add_parser("check")
    _ = command.add_argument("directory", type=Path, help="the component files, one per component")
    _ = command.add_argument("--units", type=Path, action="append", default=[], help="rendered units; repeatable")
    _ = command.add_argument(
        "--alarms", type=Path, required=True, help=f"searched for {ALARM_GLOB}; rows name files relative to it"
    )
    _ = command.add_argument("--namespace", required=True, help="the CloudWatch namespace the components write to")
    _ = command.add_argument("--bucket", required=True, help="the bucket that holds the fleet-check envelopes")
    args = parser.parse_args(argv)
    problems = check(
        cast(Path, args.directory),
        cast(list[Path], args.units),
        cast(Path, args.alarms),
        cast(str, args.namespace),
        cast(str, args.bucket),
    )
    for problem in problems:
        print(problem, file=sys.stderr)
    outcome = "failed" if problems else "ok"
    print(json.dumps({"event": "components_check", "outcome": outcome, "problems": len(problems)}, sort_keys=True))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
