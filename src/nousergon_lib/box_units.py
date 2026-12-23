"""One record of what runs on this host now: every systemd unit of the operator's products, with its state,
memory and CPU.

    python -m nousergon_lib.box_units --config FILE [--publish]

The console's host pages used to be fed by scripts that are being archived, and ``success_share`` keeps only
daily run counts. This reads systemd directly and writes one document::

    {"generated_utc", "host": {"vcpus", "load_1m", "mem_available_bytes"},
     "rows": [{"unit", "kind", "template", "active_state", ...}]}

The config file is YAML (:class:`Config`)::

    check_id: box-units
    bucket: example-bucket
    cadence_minutes: 15
    grace_minutes: 5
    unit_prefixes: [crucible-, robodashboard-]

A value that systemd or the kernel does not give is ``null``, never ``0``: an unloaded unit's memory, a
finished unit's start time and a unit with no control group all read as unknown, and a zero would read as
measured. The run states one measurement, ``systemd-read``, through
:func:`nousergon_lib.run_check.run_check`: ``ok`` when every name systemd listed gave a row, ``unknown``
when there is no name at all or systemd's answer for a name is missing or has no ``Id``. A unit in a failed
state is a row, not a finding: each component has its own alarm.

Names come from both ``list-units`` and ``list-unit-files``, because systemd unloads a finished oneshot that
nothing refers to: it is gone from the first list and still in the second. A template itself
(``name@.service``) has no state to read and is left out; its instances are kept.

One JSON line is printed per step, carrying the run id from ``INVOCATION_ID``. A command line, an
environment or a unit's text is never printed or stored.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal, Protocol, cast

import yaml
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictFloat, StrictInt, StringConstraints

from nousergon_lib import rehearsal
from nousergon_lib.fleet_check_result import CHECKS_PREFIX, failure_location
from nousergon_lib.host_release import run_command
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.yaml_strict import safe_load_unique

#: The unit types a product installs and this reads; a timer, its service and the slice it runs in.
UNIT_TYPES = "service,timer,slice"
#: The properties read for every unit, in one ``systemctl show`` call.
PROPERTIES: tuple[str, ...] = (
    "Id",
    "LoadState",
    "ActiveState",
    "SubState",
    "Result",
    "UnitFileState",
    "InvocationID",
    "TriggeredBy",
    "ActiveEnterTimestamp",
    "StateChangeTimestamp",
    "ExecMainStartTimestamp",
    "ExecMainExitTimestamp",
    "CPUUsageNSec",
    "MemoryCurrent",
    "TasksCurrent",
    "NRestarts",
    "ControlGroup",
    "LastTriggerUSec",
)
#: What systemd writes for a property it does not have a value for. ``18446744073709551615`` is (uint64) -1.
MISSING: frozenset[str] = frozenset({"", "[not set]", "infinity", "18446744073709551615"})
#: Cgroup v2's peak memory of the unit's tree.
MEMORY_PEAK = "memory.peak"


class _S3(Protocol):
    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...  # noqa: N803


#: What a command answers: ``nousergon_lib.host_release.run_command``'s stdout.
Run = Callable[[Sequence[str]], str]


class Config(BaseModel):
    """The operator's config file."""

    model_config = ConfigDict(extra="forbid", strict=True)

    check_id: str
    bucket: str
    #: How often the caller really runs this, and how late a run may be before its record is stale.
    cadence_minutes: Annotated[int, Field(gt=0)]
    grace_minutes: Annotated[int, Field(gt=0)]
    #: The name prefixes of the operator's products' units; a unit that starts with none is ignored.
    unit_prefixes: list[Annotated[str, StringConstraints(min_length=1)]] = Field(min_length=1)


class Row(BaseModel):
    """One unit, as systemd and the kernel answered for it now. A value neither gave is ``None``."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    unit: str
    kind: Literal["service", "timer", "slice"]
    #: ``name@.service`` for an instance of ``name@x.service``; ``None`` for any other unit.
    template: str | None = None
    active_state: str | None = None
    sub_state: str | None = None
    result: str | None = None
    enabled_state: str | None = None
    #: The units that started this one, as systemd names them.
    started_by: tuple[str, ...] = ()
    invocation_id: str | None = None
    #: When the unit entered its active state, and when its state last changed.
    since: AwareDatetime | None = None
    changed: AwareDatetime | None = None
    #: A timer's most recent fire.
    last_trigger: AwareDatetime | None = None
    #: CPU seconds the unit's processes used, and their share of one period of every CPU since it started.
    cpu_seconds: StrictFloat | None = None
    avg_cpu_share_pct: float | None = None
    #: The main process's last run: its end minus its start, only when it ended after it started.
    last_run_seconds: StrictFloat | None = None
    memory_current_bytes: StrictInt | None = None
    memory_peak_bytes: StrictInt | None = None
    tasks: StrictInt | None = None
    restarts: StrictInt | None = None


class Host(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    vcpus: StrictInt | None = None
    load_1m: StrictFloat | None = None
    mem_available_bytes: StrictInt | None = None


def _value(text: str) -> str | None:
    """A property's value, or ``None`` for what systemd writes for a value it does not have."""
    return None if text in MISSING else text


def _number(text: str | None) -> int | None:
    if text is None:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _moment(text: str | None) -> datetime | None:
    """A ``@<seconds>`` timestamp, in UTC; ``None`` for a missing one or ``@0``."""
    if text is None or not text.startswith("@"):
        return None
    seconds = _number(text[1:])
    if seconds is None or seconds <= 0:
        return None
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


def _float(text: str | None) -> float | None:
    if text is None:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def kind(unit: str) -> Literal["service", "timer", "slice"]:
    """The unit's type, from its name. Only the three types this reads reach here."""
    return cast("Literal['service', 'timer', 'slice']", unit.rsplit(".", 1)[-1])


def template(unit: str) -> str | None:
    """The unit file an instance is started from; ``None`` for a unit that is its own."""
    stem, dot, suffix = unit.rpartition(".")
    name, at, instance = stem.partition("@")
    return f"{name}@{dot}{suffix}" if at and instance else None


def is_template(unit: str) -> bool:
    """Whether the name is a template itself, ``name@.service``, which has no state of its own."""
    stem, _, _ = unit.rpartition(".")
    return "@" in stem and not stem.partition("@")[2]


def wanted(names: Iterable[str], prefixes: Sequence[str]) -> list[str]:
    """The distinct names that start with a prefix, sorted, without a template itself."""
    kept = {name for name in names if name and name.startswith(tuple(prefixes)) and not is_template(name)}
    return sorted(kept)


def listed(text: str) -> list[str]:
    """The first column of ``systemctl list-units``/``list-unit-files`` output."""
    names: list[str] = []
    for line in text.splitlines():
        columns = line.split()
        if columns and columns[0].rsplit(".", 1)[-1] in ("service", "timer", "slice"):
            names.append(columns[0])
    return names


def listed_names(run: Run) -> list[str]:
    """Every name systemd has a unit file for or has loaded, from both of its lists."""
    found: list[str] = []
    for subcommand in ("list-units", "list-unit-files"):
        found += listed(run(["systemctl", subcommand, "--all", "--plain", "--no-legend", "--full",
                             f"--type={UNIT_TYPES}"]))
    return found


def blocks(text: str) -> Iterator[dict[str, str]]:
    """The ``Key=value`` lines of ``systemctl show``, grouped into the blocks of its empty-line separators."""
    block: dict[str, str] = {}
    for line in [*text.splitlines(), ""]:
        if not line.strip():
            if block:
                yield block
                block = {}
            continue
        key, has_value, value = line.partition("=")
        if has_value:
            block[key] = value


def read_blocks(run: Run, names: Sequence[str]) -> dict[str, dict[str, str]]:
    """Every block one ``systemctl show`` answers for these names, keyed by its ``Id``."""
    arguments = ["systemctl", "show", "--timestamp=unix", *(f"--property={name}" for name in PROPERTIES), "--", *names]
    found: dict[str, dict[str, str]] = {}
    for block in blocks(run(arguments)):
        found.setdefault(block.get("Id", ""), block)
    return found


def peak_bytes(control_group: str | None) -> int | None:
    """Cgroup v2's peak memory of the unit's tree, or ``None`` when it has no control group or file."""
    if not control_group or control_group == "/":
        return None
    try:
        return int((Path("/sys/fs/cgroup") / control_group.lstrip("/") / MEMORY_PEAK).read_text().strip())
    except (OSError, ValueError):
        return None


def row_of(unit: str, block: Mapping[str, str], *, now: datetime, vcpus: int) -> Row:
    """One unit's row. ``unknown`` values stay ``None``; only a value both sides gave becomes a figure."""
    active = _value(block.get("ActiveState", ""))
    started = _moment(_value(block.get("ActiveEnterTimestamp", "")))
    exited = _moment(_value(block.get("ExecMainExitTimestamp", "")))
    began = _moment(_value(block.get("ExecMainStartTimestamp", "")))
    cpu = _float(_value(block.get("CPUUsageNSec", "")))
    cpu_seconds = None if cpu is None else cpu / 1e9
    share = None
    if kind(unit) == "service" and active == "active" and started is not None and cpu_seconds is not None:
        elapsed = (now - started).total_seconds()
        if elapsed > 0 and vcpus > 0:
            share = round(cpu_seconds / elapsed / vcpus * 100, 1)
    last_run = None
    if began is not None and exited is not None and exited > began:
        last_run = round((exited - began).total_seconds(), 3)
    triggered_by = _value(block.get("TriggeredBy", ""))
    return Row(
        unit=unit,
        kind=kind(unit),
        template=template(unit),
        active_state=active,
        sub_state=_value(block.get("SubState", "")),
        result=_value(block.get("Result", "")),
        enabled_state=_value(block.get("UnitFileState", "")),
        started_by=tuple(part for part in (triggered_by or "").split() if part),
        invocation_id=_value(block.get("InvocationID", "")),
        since=started,
        changed=_moment(_value(block.get("StateChangeTimestamp", ""))),
        last_trigger=_moment(_value(block.get("LastTriggerUSec", ""))),
        cpu_seconds=cpu_seconds,
        avg_cpu_share_pct=share,
        last_run_seconds=last_run,
        memory_current_bytes=_number(_value(block.get("MemoryCurrent", ""))),
        memory_peak_bytes=peak_bytes(_value(block.get("ControlGroup", ""))),
        tasks=_number(_value(block.get("TasksCurrent", ""))),
        restarts=_number(_value(block.get("NRestarts", ""))),
    )


def host_now() -> Host:
    """The host's size and last minute's load, and the free memory the kernel now reports."""
    vcpus, load, available = None, None, None
    try:
        vcpus = os.cpu_count()
    except NotImplementedError:  # pragma: no cover - a platform that has no count
        vcpus = None
    try:
        load = os.getloadavg()[0]
    except OSError:  # the load average can be unavailable on a container's host
        load = None
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                available = int(line.split()[1]) * 1024
                break
    except (OSError, ValueError, IndexError):
        available = None
    return Host(vcpus=vcpus, load_1m=load, mem_available_bytes=available)


def build(names: Sequence[str], found: Mapping[str, Mapping[str, str]], *, now: datetime,
          vcpus: int) -> tuple[list[Row], list[str]]:
    """The rows for the names that answered, and the names whose answer has no ``Id`` of its own."""
    rows: list[Row] = []
    missing: list[str] = []
    for unit in names:
        block = found.get(unit)
        if block is None:
            missing.append(unit)
            continue
        rows.append(row_of(unit, block, now=now, vcpus=vcpus))
    return rows, missing


def read(config: Config, run: Run, *, now: datetime) -> tuple[list[Row], list[str]]:
    """The names systemd lists, and the rows of those that answered. Rows are in order of unit."""
    names = wanted(listed_names(run), config.unit_prefixes)
    if not names:
        return [], []
    return build(names, read_blocks(run, names), now=now, vcpus=os.cpu_count() or 0)


def key_bodies(rows: Sequence[Row]) -> list[dict[str, object]]:
    """The document's rows as plain JSON, in order of unit; a timestamp in ISO 8601 at UTC."""
    return [json.loads(row.model_dump_json()) for row in rows]


def document(rows: Sequence[Row], now: datetime) -> dict[str, object]:
    """The record: when it was made, the host it describes, and every row."""
    return {
        "generated_utc": now.astimezone(timezone.utc).isoformat(),
        "host": host_now().model_dump(mode="json"),
        "rows": key_bodies(sorted(rows, key=lambda row: row.unit)),
    }


def publish(bucket: str, check_id: str, body: Mapping[str, object]) -> None:
    """Store the document where the console reads it, as ``repo_lines`` stores its rows."""
    key = rehearsal.namespaced_key(f"{CHECKS_PREFIX}{check_id}/units.json", rehearsal.rehearsal_token())
    _ = cast("_S3", importlib.import_module("boto3").client("s3")).put_object(
        Bucket=bucket, Key=key, Body=json.dumps(body, sort_keys=True).encode(), ContentType="application/json")


def _log(step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": "box-units", "step": step, "run_id": run_id, **fields}), flush=True)


def measure(config: Config, run: Run, *, storing: bool, now: datetime) -> list[Measurement]:
    """Read every unit, state the one measurement, and publish the document when asked to."""
    run_id = os.environ.get("INVOCATION_ID", "")
    rows, missing = read(config, run, now=now)
    total = len(rows) + len(missing)
    if missing or not total:
        state = "unknown"
        detail = ("no unit name matched the configured prefixes" if not total
                  else f"{len(missing)} of {total} unit names gave no answer")
    else:
        state, detail = "ok", f"{len(rows)} units read"
    _log("read", run_id, rows=len(rows), missing=len(missing), state=state)
    if storing:
        publish(config.bucket, config.check_id, document(rows, now))
        _log("published", run_id, rows=len(rows))
    return [Measurement(key="systemd-read", state=state, detail=detail, observed_at=now,
                        max_age=timedelta(minutes=config.cadence_minutes), final_at=now)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.box_units", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--config", type=Path, required=True)
    _ = parser.add_argument("--publish", action="store_true", help="store the document; only the unit file passes this")
    args = parser.parse_args(argv)
    try:
        config = Config.model_validate(safe_load_unique(cast(Path, args.config).read_text(encoding="utf-8")))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(json.dumps({"component": "box_units", "step": "config", "status": "error",
                          "reason": failure_location(exc)}), flush=True)
        return 1
    now = datetime.now(timezone.utc)  # before run_check starts, which refuses an ok that became final later
    return run_check(
        config.check_id, lambda: measure(config, run_command, storing=args.publish, now=now),
        label="Units on the host", expected=frozenset({"systemd-read"}), bucket=config.bucket,
        cadence_minutes=config.cadence_minutes, grace_minutes=config.grace_minutes,
        publish=args.publish)


if __name__ == "__main__":
    sys.exit(main())
