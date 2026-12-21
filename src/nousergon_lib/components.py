"""One file per component that runs on its own, and one static check that its four signals exist.

A component is a systemd service (with the timer that starts it), a Lambda, a scheduled rule, a
workflow or a launchd agent. Its row is ``<component_id>.yaml`` and states only what has no other
home::

    component_id: example_nightly
    owning_repo: example
    origin: systemd:example-nightly.service
    cadence_minutes: 1500
    alert: {alarm: example/nightly-alarm.json}   # or {none: why nobody must act}

Everything else is read from where it already lives:

- metric: ``<component_id>_ok``, unless the component writes another one (``metric: {name: ...}``);
- envelope: ``fleet_check_result.key_for(component_id)``, stale after ``cadence_minutes``;
- a host deploy (``<product>_deploy``): metric and interval come from ``host_release.contract``;
- logs: the unit's journal, the Lambda's log group or the workflow's runs, unless stated;
- alert wording, targets and window: the alarm file;
- the schedule: the timer. ``cadence_minutes`` is not the schedule but the longest a healthy
  component goes between two metric points, so it includes the run itself.

A file means the component is in service; to retire a component, delete its file. A helper whose
only job is another component's signal (a heartbeat writer) names it as ``parent_component`` and
has no signals of its own. A unit that another component writes on the host at run time, so that
no render contains it, names that component as ``installed_by``.

``python -m nousergon_lib.components check ROWS --units RENDERED --alarms DIR --namespace NS``
prints every problem and exits 1 when there is one. It makes no network call.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Annotated, Final, cast

import yaml
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from nousergon_lib.fleet_check_result import RESEARCH_BUCKET, key_for
from nousergon_lib.host_release import Contract, alarm_mismatches, contract
from nousergon_lib.systemd_install_guard import Sections, Units, load_units, triggered_service
from nousergon_lib.yaml_strict import safe_load_unique


def _declared(value: str) -> str:
    if value.lower() in {"", "unknown", "tbd", "todo", "n/a", "none"}:
        raise ValueError(f"{value!r} is not a declaration")
    return value


Text = Annotated[str, StringConstraints(strip_whitespace=True), AfterValidator(_declared)]
ComponentId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]*$")]
#: The origin forms an alert's runtime resource can be matched to. A systemd origin names the
#: service, never its timer, and a template's service by instance: that is what an alert reports.
Origin = Annotated[
    str,
    StringConstraints(
        pattern=r"^(systemd:[\w:.-]+(@[\w:.-]+)?\.service"
        r"|aws:(lambda|events|states):[\w./-]+"
        r"|[\w.-]+/\.github/workflows/[\w.-]+\.ya?ml"
        r"|~/Library/LaunchAgents/[\w.-]+\.plist)$"
    ),
]

DEPLOY_SUFFIX: Final = "_deploy"
ALARM_GLOB: Final = "*-alarm.json"
OUTCOME_WRITER: Final = "nousergon_lib.unit_outcome"
#: StandardOutput= values that reach the unit's journal; unset inherits the manager's default, the journal.
_JOURNAL: Final = frozenset({"", "journal", "journal+console", "inherit"})


class _Row(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Metric(_Row):
    """A metric the component writes itself, in the operator's namespace unless it names one."""

    name: Text
    namespace: Text | None = None


class Alert(_Row):
    """The one alarm that pages for the component, or why nobody must act when it stops."""

    alarm: Text | None = None
    none: Text | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> Alert:
        if (self.alarm is None) == (self.none is None):
            raise ValueError("state exactly one of `alarm: <file>` or `none: <reason>`")
        return self


class Component(_Row):
    """One registry row. `log_location` is always set once validated."""

    component_id: ComponentId
    owning_repo: Text
    origin: Origin
    cadence_minutes: Annotated[int, Field(gt=0)] | None = None
    metric: Metric | None = None
    alert: Alert | None = None
    log_location: Text = ""
    runbook: Text | None = None
    parent_component: ComponentId | None = None
    installed_by: ComponentId | None = None

    @model_validator(mode="after")
    def _signals_have_one_home(self) -> Component:
        stated = self.model_fields_set
        own = sorted({"cadence_minutes", "metric", "alert"} & stated)
        if self.parent_component is not None:
            if own:
                raise ValueError(f"{', '.join(own)}: part of {self.parent_component}, which carries the signals")
        elif self.alert is None:
            raise ValueError("alert: missing; name its alarm file, or `none:` with the reason")
        elif self.is_deploy:
            if restated := sorted({"cadence_minutes", "metric"} & stated):
                raise ValueError(f"{', '.join(restated)}: a host deploy's are set by host_release.contract")
        elif "cadence_minutes" not in stated:
            raise ValueError("cadence_minutes: missing; null only when nothing but an event starts it")
        elif self.alert.alarm is not None and self.cadence_minutes is None:
            raise ValueError("cadence_minutes: a missing-data alarm needs the longest healthy gap, not null")
        if self.installed_by is not None and self.service is None:
            raise ValueError("installed_by: only a systemd origin can be written at run time")
        if not self.log_location:
            object.__setattr__(self, "log_location", self._derived_log())
        return self

    def _derived_log(self) -> str:
        if self.service is not None:
            return f"journald:{self.service}"
        if self.origin.startswith("aws:lambda:"):
            return f"cloudwatch-logs:/aws/lambda/{self.origin.removeprefix('aws:lambda:')}"
        if "/.github/workflows/" in self.origin:
            return f"github-actions:{self.origin}"
        raise ValueError(f"log_location: missing, and nothing derives it for {self.origin}")

    @property
    def service(self) -> str | None:
        return self.origin.removeprefix("systemd:") if self.origin.startswith("systemd:") else None

    @property
    def is_deploy(self) -> bool:
        return self.component_id.endswith(DEPLOY_SUFFIX)

    def signals(self, namespace: str) -> Contract | None:
        """The identities the component publishes under, in `host_release.contract`'s shape, or None
        when it is part of another component or only an event starts it."""
        if self.is_deploy:
            return contract(self.component_id.removesuffix(DEPLOY_SUFFIX), namespace)
        if self.cadence_minutes is None:
            return None
        metric = self.metric or Metric(name=f"{self.component_id}_ok")
        return {
            "component_id": self.component_id,
            "envelope": f"s3://{RESEARCH_BUCKET}/{key_for(self.component_id)}",
            "interval_minutes": self.cadence_minutes,
            "metric": {"namespace": metric.namespace or namespace, "name": metric.name},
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


def _assigned(sections: Sections, key: str) -> list[str]:
    pairs = (line.partition("=") for line in sections.get("Service", []))
    return [value.strip() for name, _, value in pairs if name.strip() == key]


def _outcome_problem(row: Component, service: str, sections: Sections, namespace: str) -> str | None:
    """Why the unit's ExecStopPost= does not write this row's metric as the row declares it."""
    _, instance = _template(service)
    for command in _assigned(sections, "ExecStopPost"):
        words = re.split(r"[\s=]+", " ".join(shlex.split(command)).replace("%i", instance).replace("%I", instance))
        if OUTCOME_WRITER not in words or row.component_id not in words:
            continue
        stated = dict(zip(words, words[1:], strict=False))
        expected = {"--namespace": namespace, "--cadence-minutes": str(row.cadence_minutes or "")}
        wrong = [
            f"{flag} {stated.get(flag, '')!r}" for flag, value in expected.items() if stated.get(flag, "") != value
        ]
        return f"its ExecStopPost= says {', '.join(wrong)}; the row says otherwise" if wrong else None
    return f"no ExecStopPost= runs {OUTCOME_WRITER} for {row.component_id}, and the row names no other metric"


def _unit_problems(rows: Mapping[str, Component], units: Units, namespace: str) -> Iterable[str]:
    described: set[str] = set()
    for name, row in rows.items():
        if row.service is None:
            continue
        file, _ = _template(row.service)
        described.add(file)
        sections = units.get(file)
        if (sections is None) == (row.installed_by is None):
            yield (
                f"{name}.yaml: no rendered unit {file} for {row.origin}"
                if sections is None
                else f"{name}.yaml: {file} is rendered, so installed_by does not apply"
            )
        if sections is None:
            continue
        output = _assigned(sections, "StandardOutput")
        if output and output[-1] not in _JOURNAL and row.log_location == f"journald:{row.service}":
            yield f"{name}.yaml: log_location: {file} logs to {output[-1]}, not its journal; state where"
        shared_writer = row.parent_component is None and row.metric is None and not row.is_deploy
        if shared_writer and (problem := _outcome_problem(row, row.service, sections, namespace)):
            yield f"{name}.yaml: metric {name}_ok: {file}: {problem}"
    for unit, sections in units.items():
        if unit.endswith(".service") and unit not in described:
            yield f"{unit}: rendered, but no component file has origin systemd:{unit.replace('@.', '@<instance>.')}"
        if unit.endswith(".timer"):
            target, _ = _template(triggered_service(unit, sections))
            if target not in units:
                yield f"{unit}: starts {target}, which is not rendered"


def _alarm_problems(rows: Mapping[str, Component], alarms: Path, namespace: str) -> Iterable[str]:
    found = {path.relative_to(alarms).as_posix() for path in alarms.rglob(ALARM_GLOB)}
    named: dict[str, str] = {}
    for name, row in rows.items():
        if row.alert is None or (file := row.alert.alarm) is None:
            continue
        if other := named.get(file):
            yield f"{name}.yaml: alarm {file} already pages for {other}; a second row needs its own or `none:`"
        named[file] = name
        if file not in found:
            yield f"{name}.yaml: alarm {file}: no such {ALARM_GLOB} file"
            continue
        try:
            loaded = cast(object, json.loads((alarms / file).read_text(encoding="utf-8")))
        except (OSError, ValueError) as error:
            yield f"{name}.yaml: alarm {file}: unreadable: {type(error).__name__}"
            continue
        declared = row.signals(namespace)
        if not isinstance(loaded, dict) or declared is None:
            yield f"{name}.yaml: alarm {file}: not an alarm definition"
            continue
        alarm = cast(dict[str, object], loaded)
        for problem in alarm_mismatches(alarm, declared):
            yield f"{name}.yaml: alarm {file}: {problem}"
        # The writer sends 0 for a failed run: an alarm on missing data alone would call that healthy.
        threshold = alarm.get("Threshold")
        below = alarm.get("ComparisonOperator") == "LessThanThreshold" and alarm.get("Statistic") != "SampleCount"
        if not (below and isinstance(threshold, (int, float)) and threshold > 0):
            yield f"{name}.yaml: alarm {file}: a failed run's 0 does not fire it; use LessThanThreshold above 0"
        if not str(alarm.get("AlarmDescription") or "").strip():
            yield f"{name}.yaml: alarm {file}: AlarmDescription is empty; it must name the action"
    for file in sorted(found - named.keys()):
        yield f"{file}: no component file names this alarm"


def check(directory: Path, units: Sequence[Path], alarms: Path, namespace: str) -> list[str]:
    """Every way the rows, the rendered units and the alarm files disagree, one line each."""
    problems: list[str] = []
    rendered: Units = {}
    for path in units:
        found = load_units(path)
        if not found:
            problems.append(f"{path}: no rendered units")
        rendered.update(found)
    if not alarms.is_dir():
        problems.append(f"{alarms}: not a directory")
    try:
        rows = load(directory)
    except RegistryError as error:  # against a partial registry every other finding would be noise
        return problems + error.problems
    return [*problems, *_unit_problems(rows, rendered, namespace), *_alarm_problems(rows, alarms, namespace)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.components")
    command = parser.add_subparsers(dest="command", required=True).add_parser("check")
    _ = command.add_argument("directory", type=Path, help="the component files, one per component")
    _ = command.add_argument("--units", type=Path, action="append", default=[], help="rendered units; repeatable")
    _ = command.add_argument(
        "--alarms", type=Path, required=True, help=f"searched for {ALARM_GLOB}; rows name files relative to it"
    )
    _ = command.add_argument("--namespace", required=True, help="the CloudWatch namespace the components write to")
    args = parser.parse_args(argv)
    problems = check(
        cast(Path, args.directory), cast(list[Path], args.units), cast(Path, args.alarms), cast(str, args.namespace)
    )
    for problem in problems:
        print(problem, file=sys.stderr)
    outcome = "failed" if problems else "ok"
    print(json.dumps({"event": "components_check", "outcome": outcome, "problems": len(problems)}, sort_keys=True))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
