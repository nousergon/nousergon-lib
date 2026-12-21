"""Which components of a host are supposed to run, and are they all working?

A component is a systemd service with the timer that starts it. Each has one file, named
``<component_id>.yaml``, for as long as it is in service; delete the file to retire it::

    component_id: example_nightly
    owning_repo: example
    origin: systemd:example-nightly.service
    cadence_minutes: 1500          # the longest healthy gap between the ends of two runs;
                                   # null when only an event starts it
    paused_until: 2027-01-15       # optional: not graded up to and including this day

A long-running service has no runs to record. It names the component whose runs prove it is working,
such as the product's deploy check: ``proven_by: example_deploy`` in place of ``cadence_minutes``.

``check ROWS --units RENDERED --bucket B`` is static: every rendered service has a file, and its unit
records each run with ``nousergon_lib.unit_outcome`` under the same id, bucket and cadence.

``status --rows ROWS --bucket B --namespace NS --region R`` runs on a timer. It reads the record of
every declared component. One is bad when its record is

- missing: a new component is bad until its first run, so start it once when you add it;
- unreadable, malformed, or another component's;
- older than its cadence plus GRACE_MINUTES, both times taken from S3's clock, never a unit's or
  this host's (an event-driven component has no age limit); or
- not ok.

It saves its own record, publishes how many are bad as the metric ``components_bad``, then sends one
message per component that turned bad, holding the record's summary and findings, and one when that
ends. This is the one place that pages: a check only publishes its record. One alarm on the metric,
above 0 or missing, covers this command's own death too. So its row, ``components_status``, is not
graded, and its unit does not run ``unit_outcome``, which would replace the record kept here.

That record says which components were already told, and only a confirmed send marks one, so a failure
repeats a message rather than loses it. krepis's dedup marker is not used for this: its write errors
are swallowed, and it is also written for a message that krepis held back from the chat. Its 24-hour
chat cooldown still applies, so a record that cannot be saved does not send a message every pass.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Annotated, Final, Literal, cast

import yaml
from krepis import alerts
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from nousergon_lib import fleet_check_result
from nousergon_lib.rehearsal import rehearsal_token
from nousergon_lib.systemd_install_guard import Sections, Units, load_units, triggered_service
from nousergon_lib.unit_outcome import COMPONENT_ID, DEADLINE_SECONDS, Aws, aws_client, die_after, fetch
from nousergon_lib.yaml_strict import safe_load_unique

STATUS_ID: Final = "components_status"
METRIC: Final = "components_bad"
GRACE_MINUTES: Final = 5
STATUS_DEADLINE_SECONDS: Final = 300
#: How long a recovery stays in the record, so that its message is retried until it is delivered.
RECOVERED_FOR: Final = timedelta(days=1)
#: The most of a record's summary and findings that one message carries.
DETAIL_CHARS: Final = 1000
OUTCOME_WRITER: Final = "nousergon_lib.unit_outcome"
_PYTHON: Final = re.compile(r"[-:+!@]*\S*/python[\d.]*")
_SPAN: Final = re.compile(r"(\d+) ?(s|sec|m|min|h|hr)?")

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
ComponentId = Annotated[str, StringConstraints(pattern=COMPONENT_ID)]
#: Names the service, never its timer, and a template's service by instance: what an alert reports.
Origin = Annotated[str, StringConstraints(pattern=r"^systemd:[\w:.-]+(@[\w:.-]+)?\.service$")]


class Component(BaseModel):
    """One registry row."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    component_id: ComponentId
    owning_repo: Text
    origin: Origin
    cadence_minutes: Annotated[int, Field(gt=0)] | None = None
    proven_by: ComponentId | None = None
    paused_until: date | None = None
    runbook: Text | None = None

    @model_validator(mode="after")
    def _one_proof(self) -> Component:
        if ("cadence_minutes" in self.model_fields_set) == (self.proven_by is not None):
            raise ValueError("state exactly one of cadence_minutes (null if only an event starts it) or proven_by")
        if self.paused_until is not None and self.proven_by is not None:
            raise ValueError(f"paused_until: pause {self.proven_by}, which proves this one")
        return self

    @property
    def service(self) -> str:
        return self.origin.removeprefix("systemd:")


class RegistryError(ValueError):
    """The rows cannot be read as a registry; `problems` has one line per fault."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems: list[str] = list(problems)
        super().__init__("\n".join(problems))


def _reasons(error: ValidationError) -> list[str]:
    """Where and why, never the rejected value."""
    items = error.errors(include_url=False, include_input=False)
    return [f"{'.'.join(map(str, item['loc'])) or 'row'}: {item['msg']}" for item in items]


def load(directory: Path) -> dict[str, Component]:
    """Every row under `directory` by component id, all of them or a `RegistryError`: a reader with
    part of a registry would treat the missing components as unregistered."""
    rows: dict[str, Component] = {}
    origins: dict[str, str] = {}
    problems: list[str] = []
    files = sorted(path for path in directory.glob("*") if path.suffix in (".yaml", ".yml"))
    if not files:
        raise RegistryError([f"{directory}: no component files"])
    for path in files:
        try:
            row = Component.model_validate(safe_load_unique(path.read_text(encoding="utf-8")))
        except ValidationError as error:
            problems += [f"{path}: {reason}" for reason in _reasons(error)]
            continue
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
            problems.append(f"{path}: unreadable: {type(error).__name__}")
            continue
        if path.name != f"{row.component_id}.yaml":  # one directory, so ids are unique by file name
            problems.append(f"{path}: component_id {row.component_id} belongs in {row.component_id}.yaml")
        if (other := origins.setdefault(row.origin, path.name)) != path.name:
            problems.append(f"{path}: origin {row.origin} is already declared by {other}")
        rows[row.component_id] = row
    for name, row in rows.items():
        prover = rows.get(row.proven_by or name)
        if row.proven_by and (prover is None or not prover.cadence_minutes or row.proven_by == STATUS_ID):
            problems.append(f"{directory / name}.yaml: proven_by {row.proven_by} has no graded row with a cadence")
    if problems:
        raise RegistryError(problems)
    return rows


# ── check: the rows against the rendered units ─────────────────────────────────────────────────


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


def _outlasts_writer(span: str) -> bool:
    """Whether a systemd time span leaves the writer its deadline and its own start-up time."""
    if span == "infinity":
        return True
    if (match := _SPAN.fullmatch(span)) is None:
        return False
    unit = {"m": 60, "h": 3600}.get((match[2] or "s")[0], 1)
    return int(match[1]) * unit >= DEADLINE_SECONDS + 20


def _outcome_problem(row: Component, service: Mapping[str, list[str]], bucket: str) -> str | None:
    """Why the unit would not record each run as the row declares it."""
    _, instance = _template(row.service)
    try:
        commands = [shlex.split(line.replace("%i", instance)) for line in service.get("ExecStopPost", [])]
    except ValueError:
        return "an ExecStopPost= has unbalanced quotes"
    writers = [words for words in commands if OUTCOME_WRITER in words]
    if row.component_id == STATUS_ID:
        return f"runs {OUTCOME_WRITER}, which would replace the record `status` keeps" if writers else None
    if len(writers) != 1:
        return f"{len(writers)} ExecStopPost= lines run {OUTCOME_WRITER}, not one"
    at = writers[0].index(OUTCOME_WRITER)
    interpreter, *options = writers[0][:at]
    if not _PYTHON.fullmatch(interpreter) or options not in (["-m"], ["-I", "-m"]):
        return f"its ExecStopPost= does not run `python -m {OUTCOME_WRITER}`"
    component, *arguments = writers[0][at + 1 :] or [""]
    stated = dict(zip(arguments[::2], arguments[1::2], strict=False))
    cadence = None if row.cadence_minutes is None else str(row.cadence_minutes)
    expected = {"--unit": "%n", "--bucket": bucket, "--cadence-minutes": cadence}
    wrong = ["component id"] if component != row.component_id else []
    if wrong := [*wrong, *(flag for flag, value in expected.items() if stated.get(flag) != value)]:
        return f"its ExecStopPost= does not state this row's (--bucket: this check's) {', '.join(wrong)}"
    for key in ("TimeoutSec", "TimeoutStopSec"):
        if (spans := service.get(key)) and not _outlasts_writer(spans[-1]):
            return f"{key}= may cut off {OUTCOME_WRITER}, which needs {DEADLINE_SECONDS + 20}s"
    return None


def _unit_problems(rows: Mapping[str, Component], units: Units, bucket: str) -> Iterable[str]:
    timers = [unit for unit in units if unit.endswith(".timer")]
    timed = {_template(triggered_service(timer, units[timer]))[0]: timer for timer in timers}
    for service, timer in timed.items():
        if service not in units:
            yield f"{timer}: starts {service}, which is not rendered"
    for name, row in rows.items():
        file, _ = _template(row.service)
        if file not in units:
            # A long-running service may be written on the host by another component; its prover may not.
            if row.proven_by is None:
                yield f"{name}.yaml: no rendered unit {file} for {row.origin}"
            continue
        service = _effective(units[file])
        ends = service.get("Type", [])[-1:] == ["oneshot"] and not service.get("RemainAfterExit")
        if ends != (row.proven_by is None):
            yield f"{name}.yaml: {file}: a plain Type=oneshot takes cadence_minutes, any other service proven_by"
        elif ends and (problem := _outcome_problem(row, service, bucket)):
            yield f"{name}.yaml: {file}: {problem}"
        if ends and row.cadence_minutes is None and file in timed:
            yield f"{name}.yaml: cadence_minutes: {timed[file]} starts {file}, so null would hide that it stopped"
    described = {_template(row.service)[0] for row in rows.values()}
    for unit in units:
        if unit.endswith(".service") and unit not in described:
            yield f"{unit}: rendered, but no component file has origin systemd:{unit.replace('@.', '@<instance>.')}"


def check(directory: Path, units: Sequence[Path], bucket: str) -> list[str]:
    """Every way the rows and the rendered units disagree, one line each."""
    problems: list[str] = []
    rendered: Units = {}
    for path in units:
        found = load_units(path)
        if not found:
            problems.append(f"{path}: no rendered units")
        problems += [f"{path / unit}: rendered twice" for unit in found if unit in rendered]
        for drop_in in path.glob("*.d"):  # systemd also reads other kinds, such as an instance's
            if not (drop_in.name.endswith(".service.d") and (path / drop_in.stem).is_file()):
                problems.append(f"{drop_in}: only drop-ins of a rendered service are read")
        rendered.update(found)
    try:
        return [*problems, *_unit_problems(load(directory), rendered, bucket)]
    except RegistryError as error:  # against a partial registry every other finding would be noise
        return problems + error.problems


# ── status: the rows against what each component last recorded ─────────────────────────────────


class _Record(BaseModel):
    """What grading needs of a stored `fleet_check_result` envelope."""

    check_id: str
    status: Literal["ok", "attention", "error"]
    summary: str
    findings: list[dict[str, object]] = []


class _Finding(BaseModel):
    """One component in this command's own record: bad since a time, or recovered at one."""

    key: str
    state: str
    detail: str
    since: AwareDatetime
    recovered_at: AwareDatetime | None = None
    told: bool = False


class _Previous(BaseModel):
    findings: list[dict[str, object]]


def _grade(row: Component, s3: Aws, bucket: str, today: date) -> tuple[str, str]:
    """The component's state, `ok` and `paused` being the good ones, and its one-line reason."""
    if row.paused_until is not None and today <= row.paused_until:
        return "paused", f"paused until {row.paused_until}"
    try:
        found = fetch(s3, bucket, row.component_id)
        if found is None:
            return "missing", "it has no record: it has not run since it was declared"
        body, reply = found
        headers = cast(dict[str, dict[str, str]], reply["ResponseMetadata"])["HTTPHeaders"]
        age = parsedate_to_datetime(headers["date"]) - cast(datetime, reply["LastModified"])
        record = _Record.model_validate_json(body)
    except Exception as error:  # noqa: BLE001 -- whatever stops the reading, the state is unknown, so bad.
        return "unreadable", f"its record could not be read: {type(error).__name__}"
    if record.check_id != row.component_id:
        return "misplaced", "its record was written by another component"
    if row.cadence_minutes is not None and age > timedelta(minutes=row.cadence_minutes + GRACE_MINUTES):
        minutes = int(age.total_seconds() // 60)
        return "stale", f"its last record is {minutes} minutes old; one is due every {row.cadence_minutes}"
    if record.status == "ok":
        return "ok", ""
    details = [f"- {item['detail']}" for item in record.findings if item.get("detail")]
    return record.status, "\n".join([record.summary, *details])[:DETAIL_CHARS]


def _previous(s3: Aws, bucket: str) -> dict[str, _Finding]:
    """The components this command last reported. An unreachable record raises: guessing would repeat
    every message."""
    found = fetch(s3, bucket, STATUS_ID)
    try:
        listed = _Previous.model_validate_json(found[0]).findings if found else []
        entries = [_Finding.model_validate(item) for item in listed if "since" in item]
    except ValidationError:
        _log("previous", "malformed")
        return {}
    return {entry.key: entry for entry in entries}


def _findings(states: Mapping[str, tuple[str, str]], before: Mapping[str, _Finding], now: datetime) -> list[_Finding]:
    """What is bad now, since when, and what recovered after it was told, until that is told too."""
    listed: list[_Finding] = []
    for name, (state, detail) in states.items():
        if state not in ("ok", "paused"):
            old = before.get(name)
            same = (
                old if old and old.recovered_at is None else _Finding(key=name, state=state, detail=detail, since=now)
            )
            listed.append(same.model_copy(update={"state": state, "detail": detail}))
    bad = {finding.key for finding in listed}
    for name, old in before.items():
        recovered_at = old.recovered_at or now
        if name not in bad and old.told and now - recovered_at < RECOVERED_FOR:
            state, detail = states.get(name, ("removed", "it is no longer graded"))
            listed.append(old.model_copy(update={"state": state, "detail": detail, "recovered_at": recovered_at}))
    return listed


def _delivered(finding: _Finding, row: Component | None, bucket: str) -> bool:
    """Send one message, and say whether it reached the chat."""
    episode = f"components:{finding.key}:{finding.since.isoformat()}"
    over = finding.recovered_at is not None
    journal = f"journalctl -u {row.service}" if row else ""
    try:
        result = alerts.publish(
            f"{finding.key} is {finding.state}{f': {finding.detail}' if finding.detail else ''}",
            severity="info" if over else "error",
            source="components-status",
            sns=False,  # the alarm on the metric is the second channel
            state="cleared" if over else "opened",
            identity_key=episode,
            dedup_key=f"{episode}:cleared" if over else episode,
            dedup_window_min=0,
            chat_cooldown="key",
            dedup_bucket=bucket,
            parse_mode=None,
            action=None if over else f"{journal}{f'; {row.runbook}' if row and row.runbook else ''}",
        )
    except Exception as error:  # noqa: BLE001 -- the number is out; the next pass sends this again.
        _log("message", "failed", component=finding.key, state=finding.state, reason=type(error).__name__)
        return False
    chat = result.telegram.ok and result.telegram_destination is not None and not result.streak_held
    sent = chat or (result.digest is not None and result.digest.ok)
    _log("message", "sent" if sent else "held", component=finding.key, state=finding.state)
    return sent


def _log(step: str, outcome: str, **fields: object) -> None:
    print(json.dumps({"event": "components", "step": step, "outcome": outcome, **fields}, sort_keys=True), flush=True)


def status(directory: Path, bucket: str, namespace: str, region: str) -> int:
    """Grade every declared component, save the result, publish the number of bad ones, then tell."""
    if rehearsal_token():
        raise RegistryError(["status cannot be rehearsed: its number and its messages are real"])
    rows = load(directory)
    if STATUS_ID not in rows:
        raise RegistryError([f"{directory}: no {STATUS_ID}.yaml, the row of this command itself"])
    now = datetime.now(timezone.utc)
    s3 = aws_client("s3", region)
    before = _previous(s3, bucket)
    graded = [row for name, row in rows.items() if row.proven_by is None and name != STATUS_ID]
    states = {row.component_id: _grade(row, s3, bucket, now.date()) for row in graded}
    paused = sorted(name for name, (state, _) in states.items() if state == "paused")
    if len(paused) == len(states):
        raise RegistryError([f"{directory}: no component to grade"])
    findings = {finding.key: finding for finding in _findings(states, before, now)}
    bad = [name for name, finding in findings.items() if finding.recovered_at is None]

    def save() -> bool:
        envelope = fleet_check_result.build(
            check_id=STATUS_ID,
            label="Components",
            status=fleet_check_result.STATUS_ATTENTION if bad else fleet_check_result.STATUS_OK,
            summary=f"{len(bad)} of {len(states)} components are bad, {len(paused)} paused",
            cadence_minutes=rows[STATUS_ID].cadence_minutes,
            findings=[
                *(finding.model_dump(mode="json", exclude_none=True) for finding in findings.values()),
                *({"key": name, "state": "paused", "detail": states[name][1]} for name in paused),
            ],
            now=now,
        )
        saved = fleet_check_result.emit(envelope, bucket=bucket, client=s3) is not None
        if not saved:
            _log("record", "failed")
        return saved

    if not save():
        return 1
    _ = aws_client("cloudwatch", region).put_metric_data(
        Namespace=namespace, MetricData=[{"MetricName": METRIC, "Value": len(bad), "Unit": "Count"}]
    )
    _log("status", "bad" if bad else "ok", graded=len(states), bad=bad, paused=paused)
    for name, finding in list(findings.items()):
        if (finding.told and name in bad) or not _delivered(finding, rows.get(name), bucket):
            continue
        if name in bad:
            findings[name] = finding.model_copy(update={"told": True})
        else:
            del findings[name]
        if not save():
            return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.components")
    commands = parser.add_subparsers(dest="command", required=True)
    static = commands.add_parser("check", help="the component files against the rendered units")
    _ = static.add_argument("rows", type=Path, help="the component files, one per component")
    _ = static.add_argument("--units", type=Path, action="append", required=True, help="rendered units; repeatable")
    live = commands.add_parser("status", help="the component files against what each component last recorded")
    _ = live.add_argument("--rows", type=Path, required=True, help="the component files, one per component")
    _ = live.add_argument("--namespace", required=True, help=f"CloudWatch namespace of {METRIC}")
    _ = live.add_argument("--region", required=True)
    for command in (static, live):
        _ = command.add_argument("--bucket", required=True, help="the bucket that holds the fleet-check envelopes")
    args = parser.parse_args(argv)
    rows, bucket = cast(Path, args.rows), cast(str, args.bucket)
    if args.command == "check":
        problems = check(rows, cast(list[Path], args.units), bucket)
        _log("check", "failed" if problems else "ok", problems=len(problems))
    else:
        die_after(STATUS_DEADLINE_SECONDS)
        try:
            return status(rows, bucket, cast(str, args.namespace), cast(str, args.region))
        except RegistryError as error:
            problems = error.problems
        except Exception as error:  # noqa: BLE001 -- no number is published, so the alarm fires.
            problems = [f"status not measured: {type(error).__name__}"]
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
