"""Read the current state of a host's product units and optionally publish it.

Run ``python -m nousergon_lib.box_units --config FILE [--publish]``. Missing
kernel or systemd values stay null; component failures belong to their own alarms.
"""

from __future__ import annotations

import argparse
import importlib
import json
import math
import os
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal, Protocol, cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from nousergon_lib import rehearsal
from nousergon_lib.fleet_check_result import CHECKS_PREFIX, failure_location
from nousergon_lib.host_release import CommandFailed, run_command, template
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.yaml_strict import safe_load_unique

PROPERTIES = (
    "Id", "LoadState", "ActiveState", "SubState", "Result", "UnitFileState", "InvocationID", "TriggeredBy",
    "ActiveEnterTimestamp", "StateChangeTimestamp", "ExecMainStartTimestamp", "ExecMainExitTimestamp",
    "CPUUsageNSec", "MemoryCurrent", "TasksCurrent", "NRestarts", "ControlGroup", "LastTriggerUSec",
)
MISSING = frozenset({"", "[not set]", "infinity", "18446744073709551615"})
CGROUP_ROOT = Path("/sys/fs/cgroup")
MEMINFO = Path("/proc/meminfo")
Kind = Literal["service", "timer", "slice"]
Nonempty = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    check_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]+$")]
    bucket: Nonempty
    cadence_minutes: Annotated[int, Field(gt=0)]
    grace_minutes: Annotated[int, Field(gt=0)]
    unit_prefixes: Annotated[list[Nonempty], Field(min_length=1)]


class Row(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    unit: str
    kind: Kind
    template: str | None
    active_state: str | None
    sub_state: str | None
    result: str | None
    enabled_state: str | None
    started_by: list[str] | None
    invocation_id: str | None
    since: str | None
    changed: str | None
    last_trigger: str | None
    cpu_seconds: float | None
    avg_cpu_share_pct: float | None
    last_run_seconds: float | None
    memory_current_bytes: int | None
    memory_peak_bytes: int | None
    tasks: int | None
    restarts: int | None


class Host(BaseModel):
    vcpus: int | None
    load_1m: float | None
    mem_available_bytes: int | None


class Document(BaseModel):
    generated_utc: str
    host: Host
    rows: list[Row]


class _S3(Protocol):
    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...  # noqa: N803


def _value(text: str | None) -> str | None:
    return None if text is None or text.strip() in MISSING else text.strip()


def _number(text: str | None) -> int | None:
    value = _value(text)
    if value is None:
        return None
    try:
        number = int(value)
    except ValueError:
        return None
    return number if number >= 0 else None


def _timestamp(text: str | None) -> datetime | None:
    value = _value(text)
    if value is None or not value.startswith("@"):
        return None
    try:
        seconds = float(value[1:])
        if not math.isfinite(seconds) or seconds <= 0:
            return None
        return datetime.fromtimestamp(seconds, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


def _peak(group: str | None) -> int | None:
    if group is None:
        return None
    relative = Path(group.lstrip("/"))
    if ".." in relative.parts:
        return None
    try:
        return _number((CGROUP_ROOT / relative / "memory.peak").read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return None


def _host() -> Host:
    available = None
    try:
        for line in MEMINFO.read_text(encoding="utf-8").splitlines():
            fields = line.split()
            if len(fields) == 3 and fields[0] == "MemAvailable:" and fields[2] == "kB":
                value = _number(fields[1])
                available = value * 1024 if value is not None else None
                break
    except (OSError, UnicodeError):
        pass
    try:
        load = os.getloadavg()[0]
    except OSError:
        load = None
    return Host(vcpus=os.cpu_count(), load_1m=load, mem_available_bytes=available)


def _row(name: str, values: Mapping[str, str], now: datetime, cpus: int | None) -> Row:
    since = _timestamp(values.get("ActiveEnterTimestamp"))
    start = _timestamp(values.get("ExecMainStartTimestamp"))
    end = _timestamp(values.get("ExecMainExitTimestamp"))
    nanoseconds = _number(values.get("CPUUsageNSec"))
    cpu = nanoseconds / 1_000_000_000 if nanoseconds is not None else None
    kind = cast(Kind, name.rsplit(".", 1)[1])
    active = _value(values.get("ActiveState"))
    share = None
    if kind == "service" and active == "active" and since is not None and cpu is not None and cpus:
        elapsed = (now - since).total_seconds()
        if elapsed > 0:
            share = round(cpu / elapsed / cpus * 100, 1)
    triggered = _value(values.get("TriggeredBy"))
    source = template(name)
    return Row(
        unit=name, kind=kind, template=source if source != name else None,
        active_state=active, sub_state=_value(values.get("SubState")), result=_value(values.get("Result")),
        enabled_state=_value(values.get("UnitFileState")), started_by=triggered.split() if triggered else None,
        invocation_id=_value(values.get("InvocationID")), since=_iso(since),
        changed=_iso(_timestamp(values.get("StateChangeTimestamp"))),
        last_trigger=_iso(_timestamp(values.get("LastTriggerUSec"))), cpu_seconds=cpu, avg_cpu_share_pct=share,
        last_run_seconds=(end - start).total_seconds() if start is not None and end is not None and end > start else None,
        memory_current_bytes=_number(values.get("MemoryCurrent")),
        memory_peak_bytes=_peak(_value(values.get("ControlGroup"))), tasks=_number(values.get("TasksCurrent")),
        restarts=_number(values.get("NRestarts")),
    )


def _names(prefixes: Sequence[str]) -> list[str]:
    found: set[str] = set()
    for command in ("list-units", "list-unit-files"):
        flags = ["--all"] if command == "list-units" else []
        answer = run_command(["systemctl", command, *flags, "--plain", "--no-legend", "--full",
                              "--type=service,timer,slice"])
        for line in answer.splitlines():
            if not line.strip():
                continue
            name = line.split()[0]
            if (name.startswith(tuple(prefixes)) and name.endswith((".service", ".timer", ".slice"))
                    and not name.rsplit(".", 1)[0].endswith("@")):
                found.add(name)
    return sorted(found)


def read_units(config: Config, now: datetime) -> tuple[Document, Measurement]:
    """One snapshot and its completeness verdict; missing blocks never look healthy."""
    host = _host()
    rows: list[Row] = []
    complete = False
    detail = "no units found"
    try:
        names = _names(config.unit_prefixes)
        if names:
            answer = run_command(["systemctl", "show", "--timestamp=unix",
                                  "--property=" + ",".join(PROPERTIES), "--", *names])
            blocks: list[dict[str, str]] = []
            current: dict[str, str] = {}
            for line in [*answer.splitlines(), ""]:
                if not line.strip():
                    if current:
                        blocks.append(current)
                        current = {}
                else:
                    key, separator, value = line.partition("=")
                    if not separator or key in current:
                        raise ValueError("invalid property block")
                    current[key] = value
            by_id = {block["Id"]: block for block in blocks if _value(block.get("Id")) is not None}
            rows = [_row(name, by_id[name], now, host.vcpus) for name in names if name in by_id]
            complete = len(blocks) == len(by_id) == len(names) and set(by_id) == set(names)
            detail = f"{len(rows)} units read" if complete else "systemd did not answer every unit"
    except (CommandFailed, OSError, ValueError) as exc:
        detail = f"systemd could not be read: {failure_location(exc)}"
    document = Document(generated_utc=now.astimezone(timezone.utc).isoformat(), host=host, rows=rows)
    measured = Measurement(key="systemd-read", state="ok" if complete else "unknown", detail=detail,
                           observed_at=now, max_age=timedelta(minutes=config.cadence_minutes), final_at=now)
    return document, measured


def _log(step: str, **fields: object) -> None:
    print(json.dumps({"component": "box-units", "step": step,
                      "run_id": os.environ.get("INVOCATION_ID"), **fields}), flush=True)


def measure(config: Config, now: datetime, publish: bool) -> list[Measurement]:
    document, measured = read_units(config, now)
    _log("read", state=measured.state, units=len(document.rows))
    if publish:
        key = rehearsal.namespaced_key(f"{CHECKS_PREFIX}{config.check_id}/units.json", rehearsal.rehearsal_token())
        _ = cast("_S3", importlib.import_module("boto3").client("s3")).put_object(
            Bucket=config.bucket, Key=key, Body=document.model_dump_json().encode(), ContentType="application/json")
        _log("published", units=len(document.rows))
    else:
        print(document.model_dump_json(), flush=True)
    return [measured]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.box_units", description=__doc__, allow_abbrev=False)
    _ = parser.add_argument("--config", type=Path, required=True)
    _ = parser.add_argument("--publish", action="store_true")
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        parser.error("unrecognized arguments")
    try:
        config = Config.model_validate(safe_load_unique(cast(Path, args.config).read_text(encoding="utf-8")))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        _log("config", status="error", reason=failure_location(exc))
        return 1
    now = datetime.now(timezone.utc)
    publish = cast(bool, args.publish)
    return run_check(
        config.check_id, lambda: measure(config, now, publish), label="Host units", expected=("systemd-read",),
        bucket=config.bucket, cadence_minutes=config.cadence_minutes, grace_minutes=config.grace_minutes,
        publish=publish,
    )


if __name__ == "__main__":
    raise SystemExit(main())
