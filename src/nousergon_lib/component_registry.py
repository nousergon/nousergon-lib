"""Every component's declaration: one YAML file per component, read from several folders at once.

A component is one thing that runs on its own. Its file, ``<component_id>.yaml``, says who owns it, where it
runs, and where its signals, logs and alerts are. Each product keeps its own folder of them.

:func:`load` reads any number of folders as one registry. An id or alias declared in two folders is an error,
because one of the two would silently win. It returns all rows or raises, because a reader with part of a
registry takes the missing components for undeclared.

``python -m nousergon_lib.component_registry FOLDER... [--beside FOLDER]`` also checks every field of the rows
in FOLDER. With ``--send-index FILE`` it instead writes every named alert entry's ``send`` decision, by class, to FILE. ``--beside`` names folders that were checked elsewhere: they count only for ids and anchors.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, ClassVar, Literal, cast

import yaml
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from nousergon_lib.yaml_strict import safe_load_unique

#: The longest a component may be declared before it is deployed.
PENDING_MAX = timedelta(days=14)

Text = Annotated[str, StringConstraints(pattern=r"^\S(?s:.*\S)?$")]


def _inside_repository(path: str) -> str:
    if path.startswith("/") or ".." in path.split("/") or set(path) & set("*?["):
        raise ValueError("a source path is relative, has no .. part and names one file or folder, not a pattern")
    return path


SourcePath = Annotated[Text, AfterValidator(_inside_repository)]
RepositoryName = Annotated[str, StringConstraints(pattern=r"^[\w.-]+$")]
Minutes = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Row = dict[str, object]


def _calendar_date(value: str) -> str:
    _ = date.fromisoformat(value)
    return value


#: A day written as quoted text, which YAML does not turn into a date.
WaitDate = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$"), AfterValidator(_calendar_date)]

#: Kinds whose alert reaches a person whatever its row says: trading, the order book, money, security, data loss and
#: a host or service that is down or out of disk or memory. No row may store an alert whose name or component matches.
ALWAYS_SEND_PATTERN = re.compile(
    r"secur|secret|credential|leak|trad(?:e|er|ing)|\border|broker|payment|billing|money|(?<![a-z])balance|"
    r"data[ _-]?loss|deleted|outage|unreachable|(?<![a-z])(?:down|disk|memory|oom)(?![a-z])",
    re.IGNORECASE,
)
#: Components that carry the alarm of the alert pipeline itself, so a send gate can never mute its own failure.
ALWAYS_SEND_COMPONENTS: frozenset[str] = frozenset({"alert-sorter", "workflow-health"})


class _Model(BaseModel):
    # Readers get the file's own value, not the one checked here, so nothing is stripped or converted: another type
    # is refused, and so is a misspelt key, which would read as declared and do nothing.
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", strict=True)


class Signal(_Model):
    status: Literal["emitted", "absent", "n/a", "unknown"]
    reason: Text | None = None

    @model_validator(mode="after")
    def _reason_given(self) -> Signal:
        if self.status != "emitted" and self.reason is None:
            raise ValueError("a signal that is not emitted needs a reason")
        return self


class Signals(_Model):
    execution: Signal
    cost: Signal
    resource: Signal
    data: Signal
    outcome: Signal


class AlertException(_Model):
    """An alert that is not repaired automatically although the component is, or a known wait, or only a send.

    An entry with only ``name`` and ``send`` decides whether the alert reaches a person and nothing else: who
    handles it is unchanged.
    """

    #: The class of alert the component sends, or its cloud alarm's name. Without one, every alert not named beside it.
    name: Text | None = None
    goes_to: Literal["incident", "person"] | None = None
    #: The first step for whoever gets it.
    action: Text | None = None
    #: A known wait: the alert is reported as waiting, not filed, through the end of this day in UTC. The alert
    #: sorter refuses one more than 30 days ahead. Such an entry gives ``reason`` instead of ``goes_to`` and ``action``.
    wait_until: Annotated[date | WaitDate, Field(union_mode="left_to_right")] | None = None
    reason: Text | None = None
    #: Whether the alert reaches a person: ``page`` (chat with a buzz), ``silent`` (chat, no buzz) or ``stored`` (the
    #: alert log and the console only). Absent leaves the sender's behaviour as it is.
    send: Literal["page", "silent", "stored"] | None = None

    @model_validator(mode="after")
    def _send_names_its_kind(self) -> AlertException:
        if self.send is not None and self.name is None:
            raise ValueError("send needs the name of the alert class it decides, which senders look it up by")
        return self

    @model_validator(mode="after")
    def _routed_or_waiting(self) -> AlertException:
        if self.wait_until is not None:
            if self.reason is None or self.goes_to is not None or self.action is not None:
                raise ValueError("a wait gives wait_until and reason, without goes_to or action")
        elif self.reason is not None or (self.goes_to is None) != (self.action is None):
            raise ValueError("an alert entry gives goes_to and action, or wait_until and reason, or only name and send")
        elif self.goes_to is None and (self.send is None or self.name is None):
            raise ValueError("an entry without goes_to and action only decides a send: it needs name and send")
        return self


class Component(_Model):
    """The fields of one file."""

    component_id: Text
    owning_repo: RepositoryName
    substrate: Literal[
        "lambda",
        "eventbridge",
        "ec2-spot",
        "ec2-always-on",
        "shared-box",
        "laptop-launchd",
        "github-actions",
        "step-functions",
    ]
    substrate_reason: Text | None = None
    #: What runs it, such as ``systemd:<unit>`` or ``<repo>/.github/workflows/<file>``.
    origin: Text
    origin_reason: Text | None = None
    owner: Text
    alias_ids: list[Text] = []
    parent_component: Text | None = None
    parent_component_reason: Text | None = None
    #: The day it was first declared. Git can't tell: moving the file to another repository starts a new history.
    onboarded_on: date | None = None

    lifecycle: Literal["in-service", "pending", "disabled", "deprecated", "retired"]
    lifecycle_reason: Text | None = None
    lifecycle_owner: Text | None = None
    lifecycle_reexam: Annotated[date | Text | None, Field(union_mode="left_to_right")] = None
    pending_since: date | None = None
    promotes_when: Text | None = None

    #: The cadence is a number of minutes or one of the console's calendar symbols, with where it was read from.
    cadence_minutes: Minutes | None = None
    cadence: Literal["saturday_sf", "weekday_sf", "eod_sf", "continuous", "event_driven"] | None = None
    interval_minutes: Minutes | None = None
    cadence_source: Text | None = None
    #: The component whose own health shows that an event-driven one could still be started.
    event_trigger_anchor: Text | None = None
    event_trigger_anchor_reason: Text | None = None

    signals: Signals
    #: Each of these may be "unknown", with a reason.
    authority_tier: Text
    authority_tier_reason: Text | None = None
    log_location: Text
    log_location_reason: Text | None = None
    alert_channel: Text
    alert_channel_reason: Text | None = None
    severity_source: Text
    severity_source_reason: Text | None = None
    console_surface: Text
    console_surface_reason: Text | None = None
    retention: Text
    retention_reason: Text | None = None

    produces: list[Text] = []
    consumes: list[Text] = []

    #: How a failure here is repaired without a person: the files and folders of owning_repo that hold the
    #: component's code, and the command, run from that repository's root, that proves a repair.
    source_paths: Annotated[list[SourcePath], Field(min_length=1)] | None = None
    check: Text | None = None
    alerts: Annotated[list[AlertException], Field(min_length=1)] | None = None

    @model_validator(mode="after")
    def _one_exception_for_each_alert(self) -> Component:
        names = [alert.name for alert in self.alerts or []]
        if len(set(names)) != len(names):
            raise ValueError("two entries of alerts have the same name, or none: only one of them would count")
        return self

    @model_validator(mode="after")
    def _always_send_is_never_stored(self) -> Component:
        """A stored trading, security, data-loss or box-down alert, or a muted alarm of the alert pipeline, is lost."""
        for alert in self.alerts or []:
            if alert.send != "stored":
                continue
            if self.component_id in ALWAYS_SEND_COMPONENTS or ALWAYS_SEND_PATTERN.search(
                f"{alert.name or ''} {self.component_id}"
            ):
                raise ValueError("an alert that must always reach a person can't have send: stored")
        return self

    @model_validator(mode="after")
    def _repair_is_whole(self) -> Component:
        if (self.source_paths is None) != (self.check is None):
            raise ValueError("source_paths and check are given together or not at all")
        return self

    @model_validator(mode="after")
    def _unknown_says_why(self) -> Component:
        for identity in ("component_id", "owning_repo", "origin", "owner"):
            if str(getattr(self, identity)).lower() == "unknown":
                raise ValueError(f"{identity} is unknown: a component nobody can place can't be declared")
        claims = ("authority_tier", "log_location", "alert_channel", "severity_source", "console_surface", "retention")
        for claim in claims:
            if str(getattr(self, claim)).lower() == "unknown" and getattr(self, f"{claim}_reason") is None:
                raise ValueError(f"{claim} is unknown, which needs {claim}_reason")
        return self

    @model_validator(mode="after")
    def _every_field_is_read(self) -> Component:
        """A field that its reader ignores in this row would look declared and do nothing."""
        pending, off = self.lifecycle == "pending", self.lifecycle != "in-service"
        read_only_when = {
            "event_trigger_anchor": (self.cadence == "event_driven", "cadence is event_driven"),
            "event_trigger_anchor_reason": (self.event_trigger_anchor is not None, "event_trigger_anchor is given"),
            "parent_component_reason": (self.parent_component is not None, "parent_component is given"),
            "pending_since": (pending, "lifecycle is pending"),
            "promotes_when": (pending, "lifecycle is pending"),
            "lifecycle_reason": (off, "lifecycle is not in-service"),
            "lifecycle_owner": (off, "lifecycle is not in-service"),
            "lifecycle_reexam": (off, "lifecycle is not in-service"),
        }
        for field, (is_read, when) in read_only_when.items():
            if getattr(self, field) is not None and not is_read:
                raise ValueError(f"{field} is read only when {when}")
        return self

    @model_validator(mode="after")
    def _repository_owns_workflow(self) -> Component:
        if self.substrate == "github-actions" and not self.origin.startswith(f"{self.owning_repo}/"):
            raise ValueError("a github-actions origin starts with owning_repo and a slash")
        return self

    @model_validator(mode="after")
    def _off_is_a_decision(self) -> Component:
        if self.lifecycle == "in-service":
            return self
        if None in (self.lifecycle_reason, self.lifecycle_owner, self.lifecycle_reexam):
            raise ValueError("a component not in service needs lifecycle_reason, lifecycle_owner and lifecycle_reexam")
        if self.cadence_minutes is not None or self.cadence is not None:
            raise ValueError("a component not in service has no cadence: it is not expected to run")
        if self.lifecycle == "pending":
            since, until = self.pending_since, self.lifecycle_reexam
            if since is None or self.promotes_when is None or not isinstance(until, date):
                raise ValueError(
                    "a pending component needs promotes_when, and dates for pending_since and lifecycle_reexam"
                )
            if not timedelta(0) < until - since <= PENDING_MAX:
                raise ValueError(f"lifecycle_reexam is within {PENDING_MAX.days} days after pending_since")
        return self

    @model_validator(mode="after")
    def _one_traceable_cadence(self) -> Component:
        given = [value for value in (self.cadence_minutes, self.cadence) if value is not None]
        if len(given) > 1:
            raise ValueError("state cadence_minutes or cadence, not both")
        if bool(given) != (self.cadence_source is not None):
            raise ValueError("a cadence and its cadence_source go together")
        if (self.cadence == "continuous") != (self.interval_minutes is not None):
            raise ValueError("cadence continuous and interval_minutes go together")
        return self


class RegistryError(ValueError):
    """The folders can't be read as one registry; `problems` has one line per fault, without rejected values."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems: list[str] = list(problems)
        super().__init__("\n".join(problems))


def _names(row: Row) -> list[str]:
    """The ids a row answers to. Rows checked elsewhere may state one alias without a list."""
    aliases: object = row.get("alias_ids") or []
    listed = cast(list[object], aliases) if isinstance(aliases, list) else [aliases]
    return [cast(str, row["component_id"]), *(str(alias).strip() for alias in listed)]


def _read(folders: Sequence[Path], strict: Sequence[Path] = ()) -> tuple[dict[Path, Row], list[str]]:
    rows: dict[Path, Row] = {}
    problems: list[str] = []
    ids: dict[str, Path] = {}
    claimed: dict[str, Path] = {}
    for folder in folders:
        try:
            files = sorted(folder.iterdir())
        except OSError as error:
            problems.append(f"{folder}: unreadable: {type(error).__name__}")
            continue
        if not files:
            problems.append(f"{folder}: no component files")
        for path in files:
            if path.suffix not in (".yaml", ".yml"):
                problems.append(f"{path}: not a component file")
                continue
            try:
                text = path.read_text(encoding="utf-8")
                loaded = safe_load_unique(text) if folder in strict else cast(object, yaml.safe_load(text))
            except Exception as error:  # noqa: BLE001 - PyYAML lets a bad explicit tag out as KeyError and more, with its text
                mark = cast("yaml.Mark | None", getattr(error, "problem_mark", None))
                problems.append(
                    f"{path}: unreadable: {type(error).__name__}{f' at line {mark.line + 1}' if mark else ''}"
                )
                continue
            row = cast(Row, loaded) if isinstance(loaded, dict) else {}
            component_id = row.get("component_id")
            if not isinstance(component_id, str) or not component_id or component_id != component_id.strip():
                problems.append(f"{path}: not a mapping with a component_id, free of outer spaces")
                continue
            others = {ids.setdefault(component_id, path)}
            for name in _names(row):
                other = claimed.setdefault(name, path)
                # A folder checked elsewhere may hold an alias twice; its readers have always accepted that.
                if folder in strict or other.parent != folder:
                    others.add(other)
            for other in sorted(others - {path}):
                problems.append(f"{path}: its component_id or an alias is also declared by {other}")
            rows[path] = row
    return rows, problems


def load(*folders: Path) -> dict[str, tuple[Row, Path]]:
    """Every row in `folders` with the file it came from, by component id, or a :class:`RegistryError`.

    Only `check` holds a file to its component's name. A folder of gathered rows may use other names.
    """
    rows, problems = _read(folders)
    if not rows and not problems:
        problems = ["no folder to read"]
    if problems:
        raise RegistryError(problems)
    return {cast(str, row["component_id"]): (row, path) for path, row in rows.items()}


def check(folders: Sequence[Path], beside: Sequence[Path] = ()) -> list[str]:
    """Every fault in the rows of `folders`, one line each."""
    rows, problems = _read([*folders, *beside], strict=folders)
    declared = {name for row in rows.values() for name in _names(row)}
    checked = [path for path in rows if path.parent in folders]
    if not checked and not problems:
        problems = ["no component was checked"]
    for path in checked:
        try:
            component = Component.model_validate(rows[path])
        except ValidationError as error:
            for item in error.errors(include_url=False, include_input=False, include_context=False):
                # A key nobody declared is input, so it is not printed. A comma in an unquoted {status, reason} makes one.
                unknown = item["type"] in ("extra_forbidden", "invalid_key")
                place = ".".join(map(str, item["loc"][:-1] if unknown else item["loc"])) or "row"
                problems.append(f"{path}: {place}: {'a key the schema does not have' if unknown else item['msg']}")
            continue
        if path.name != f"{component.component_id}.yaml":
            problems.append(f"{path}: the file is named after its component_id, with .yaml")
        for field in ("parent_component", "event_trigger_anchor"):
            target = cast("str | None", getattr(component, field))
            if target is not None and target not in declared - set(_names(rows[path])):
                problems.append(f"{path}: {field} names no other declared component")
    return problems


#: The version of the send index that :func:`send_index` writes and krepis's ``alert_send`` reads.
SEND_INDEX_SCHEMA_VERSION = 1


def send_index(rows: dict[str, tuple[Row, Path]]) -> tuple[dict[str, object], list[str]]:
    """The send decision of every named alert entry, by alert class, and one line per fault.

    An entry is validated again here, because a folder gathered from another repository was checked there with
    that repository's rules. A class two rows decide is a fault: which of them wins would be an accident.
    """
    kinds: dict[str, dict[str, str]] = {}
    problems: list[str] = []
    for component_id, (row, path) in sorted(rows.items()):
        entries: object = row.get("alerts") or []
        for entry in cast(list[object], entries) if isinstance(entries, list) else [entries]:
            try:
                alert = AlertException.model_validate(entry)
            except ValidationError:
                problems.append(f"{path}: an alerts entry is not valid")
                continue
            if alert.send is None or alert.name is None:
                continue
            if alert.send == "stored" and (
                component_id in ALWAYS_SEND_COMPONENTS or ALWAYS_SEND_PATTERN.search(f"{alert.name} {component_id}")
            ):
                problems.append(f"{path}: {alert.name} must always reach a person and can't be stored")
                continue
            if alert.name in kinds:
                problems.append(f"{path}: {alert.name} is also decided by {kinds[alert.name]['component_id']}")
                continue
            kinds[alert.name] = {"send": alert.send, "component_id": component_id}
    return {"schema_version": SEND_INDEX_SCHEMA_VERSION, "kinds": kinds}, problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.component_registry")
    _ = parser.add_argument("folders", nargs="+", type=Path, help="folders whose rows are checked")
    _ = parser.add_argument("--beside", action="append", default=[], type=Path, help="a folder checked elsewhere")
    _ = parser.add_argument(
        "--send-index", type=Path, help="write the send decision of every alert class in the folders to this file"
    )
    _ = parser.add_argument(
        "--muted-topic",
        action="append",
        default=[],
        metavar="TOPIC=SIBLING",
        help="with --send-index: the topic without an email subscriber that a non-paging alert goes to instead",
    )
    args = parser.parse_args(argv)
    folders, beside = cast(list[Path], args.folders), cast(list[Path], args.beside)
    out = cast("Path | None", args.send_index)
    if out is not None:
        try:
            index, problems = send_index(load(*folders))
        except RegistryError as error:
            index, problems = {}, error.problems
        muted: dict[str, str] = {}
        for pair in cast(list[str], args.muted_topic):
            topic, _, sibling = pair.partition("=")
            if not topic or not sibling or topic in muted:
                problems.append("--muted-topic takes TOPIC=SIBLING, once for each topic")
            muted[topic] = sibling
        index["muted_topics"] = muted
        for problem in problems:
            print(problem, file=sys.stderr)
        if problems:
            return 1  # a partial index would quietly route its missing classes the old way
        _ = out.write_text(json.dumps(index, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        print(f"send index: {len(cast(dict[str, object], index['kinds']))} alert classes from {len(folders)} folders")
        return 0
    problems = check(folders, beside)
    for problem in problems:
        print(problem, file=sys.stderr)
    if not problems:
        print(f"component registry: {len(load(*folders))} components in {len(folders)} folders are valid")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
