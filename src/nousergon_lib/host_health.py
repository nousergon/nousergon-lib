"""What no unit can report about itself, for one systemd host.

    python -m nousergon_lib.host_health --config host-health.yaml

`unit_outcome` records how each run ended from inside the unit, so it cannot speak for a unit that
never runs or does not call it. Each run of this check reads systemd, the unit files and the
certificates from outside and reports:

- a timer that stopped, can never fire, or last fired longer ago than the `X-DeadManStaleness=` in
  its own `[Unit]` section;
- an enabled long-running service that is down, or a probed one that does not answer;
- a failed unit whose `ExecStopPost=` does not run `unit_outcome`;
- a certificate with too few days left;
- as counts, never failures: unit files that still point at a retired path prefix, and timers that
  declare no staleness.

It publishes a fleet check envelope, the metric `<check_id>_healthy` (1 only when everything was read
and nothing was found; alarm on below 1 with missing data breaching) and, when the health changed,
one Postgres row. An input that cannot be read is an `unknown/` finding: the envelope is `error`, the
metric 0 and the exit status 1. A broken unit is this check working: `attention`, 0 and exit 0. A
unit whose non-zero exit is its own report declares `X-FailureIsFinding=yes`.

Memory, swap and disk belong to the CloudWatch agent. Host facts come only from the config file.
Schedule one run in the first five minutes of each UTC hour, the only time Postgres is written.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import re
import ssl
import time
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import closing
from datetime import datetime, timezone
from fnmatch import fnmatch
from pathlib import Path
from typing import Annotated, ClassVar, Final, Protocol, cast

import requests
import yaml
from pydantic import BaseModel, ConfigDict, Field

from nousergon_lib.fleet_check_result import (
    emit_result,  # pyright: ignore[reportUnknownVariableType] -- only typed envelope fields are supplied.
)
from nousergon_lib.host_release import Run, failure_summary, run_command

PROBE_SECONDS: Final = 5
OUTCOME_WRITER: Final = "nousergon_lib.unit_outcome"

_PROPERTIES = (
    "Id,LoadState,ActiveState,SubState,Result,ExecMainStatus,ExecStopPost,UnitFileState,Type,FragmentPath,"
    "DropInPaths,Unit,NextElapseUSecRealtime,NextElapseUSecMonotonic,LastTriggerUSec,ActiveEnterTimestamp"
)
_ENABLED = {"enabled", "enabled-runtime"}
_PARKED = {"disabled", "masked", "masked-runtime", "linked", "bad"}
_HEALTHY_RESULTS = {"success", "exec-condition"}  # exec-condition: systemd declined the run on purpose
_NEVER = {"", "0", "n/a", "infinity"}
_UNIT_SUFFIXES = {".service", ".timer", ".socket", ".path", ".mount", ".slice", ".target"}
_SPAN = re.compile(r"(\d+)\s*(min|[smhdw])\s*")
_SPAN_SECONDS = {"s": 1, "m": 60, "min": 60, "h": 3600, "d": 86400, "w": 604800}
_DDL = """CREATE TABLE IF NOT EXISTS {table} (
    observed_at timestamptz PRIMARY KEY,
    duration_seconds double precision NOT NULL CHECK (duration_seconds >= 0),
    model_cost_usd numeric NOT NULL CHECK (model_cost_usd = 0),
    result jsonb
)"""

Props = dict[str, str]


class _Strict(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True)


class Probe(_Strict):
    """A service that must be running and answer HTTP; `any_status` accepts any answer as alive."""

    unit: str
    url: str
    any_status: bool = False


class Config(_Strict):
    check_id: str
    label: str
    cadence_minutes: Annotated[int, Field(gt=0)]
    region: str
    metric_namespace: str
    database_url_parameter: str
    table: Annotated[str, Field(pattern=r"^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)?$")]
    state_dir: Path
    unit_dir: Path = Path("/etc/systemd/system")
    ignore_units: tuple[str, ...] = ()
    probes: tuple[Probe, ...] = ()
    certificates: tuple[Path, ...] = ()
    certificate_min_days: int = 14
    legacy_prefixes: tuple[str, ...] = ()


class _CloudWatch(Protocol):
    def put_metric_data(self, *, Namespace: str, MetricData: list[dict[str, str | int]]) -> object: ...


class _Boto3(Protocol):
    def client(self, service_name: str, *, region_name: str) -> _CloudWatch: ...


def span_seconds(text: str) -> int:
    """A systemd time span such as `26h` or `1h 30min`, in seconds."""
    if not re.fullmatch(rf"(?:{_SPAN.pattern})+", text):
        raise ValueError("not a time span")
    return sum(int(number) * _SPAN_SECONDS[unit] for number, unit in cast(list[tuple[str, str]], _SPAN.findall(text)))


def moment(text: str) -> datetime | None:
    """A `systemctl show` timestamp (read with TZ=UTC); None when systemd has none."""
    if text in _NEVER:
        return None
    return datetime.strptime(text, "%a %Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)


def declared(props: Props, key: str) -> str | None:
    """An `X-` key of the unit's `[Unit]` section, each drop-in over the fragment. systemd ignores
    these keys, so `systemctl show` cannot report them."""
    found = None
    for path in filter(None, (props.get("FragmentPath"), *props.get("DropInPaths", "").split())):
        section = ""
        for line in (raw.strip() for raw in Path(path).read_text().splitlines()):
            if line.startswith("["):
                section = line
            elif section == "[Unit]" and line.partition("=")[0].strip() == key:
                found = line.partition("=")[2].strip()
    return found


class Checker:
    def __init__(self, config: Config, run: Run = run_command, now: datetime | None = None) -> None:
        self.config: Config = config
        self.run: Run = run
        self.now: datetime = now or datetime.now(timezone.utc)
        self.units: dict[str, Props] = {}
        self.rows: list[dict[str, str | None]] = []
        self.findings: dict[str, str] = {}
        self.undeclared: list[str] = []
        self.legacy: set[str] = set()

    def guarded(self, what: str, step: Callable[[], object]) -> None:
        """Run one step; any failure is an `unknown/` finding, never a healthy or missing one."""
        try:
            _ = step()
        except Exception as failure:  # noqa: BLE001 -- whatever broke, this input was not read.
            self.findings[f"unknown/{what}"] = f"{type(failure).__name__}: {failure_summary(failure)}"

    def unknown(self) -> bool:
        return any(key.startswith("unknown/") for key in self.findings)

    def ignored(self, unit: str) -> bool:
        return any(fnmatch(unit, pattern) for pattern in self.config.ignore_units)

    def ours(self, props: Props) -> bool:
        return props.get("FragmentPath", "").startswith(f"{self.config.unit_dir}/")

    def collect(self) -> None:
        self.guarded("units", self.check_units)
        for probe in self.config.probes:
            self.guarded(f"probe {probe.unit}", lambda p=probe: self.check_probe(p))
        for path in self.config.certificates:
            self.guarded(f"certificate {path}", lambda p=path: self.check_certificate(p))
        if self.config.legacy_prefixes:
            self.guarded("legacy units", self.find_legacy_units)

    def check_units(self) -> None:
        shown = self.run(["systemctl", "show", "--all", f"--property={_PROPERTIES}", "*.service", "*.timer"])
        for block in re.split(r"\n\s*\n", shown):
            props = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            props["wired"] = "yes" if OUTCOME_WRITER in block else ""
            unit = props.get("Id", "")
            if unit and not self.ignored(unit) and not self.ignored(props.get("Unit", "")):
                self.units[unit] = props
        timers = {
            unit: props.get("Unit", "")
            for unit, props in self.units.items()
            if unit.endswith(".timer") and props.get("UnitFileState") not in _PARKED
        }
        if not timers:
            raise ValueError("systemctl reported no enabled timer")
        driven = {service: timer for timer, service in timers.items()}
        for unit in [u for u in self.units if u.endswith(".service")]:
            self.guarded(unit, lambda u=unit: self.check_service(u, driven.get(u)))
        for timer, service in timers.items():
            self.guarded(timer, lambda t=timer, s=service: self.check_timer(t, s))

    def check_service(self, unit: str, timer: str | None) -> None:
        props = self.units[unit]
        load, active, sub, result = (props.get(k, "") for k in ("LoadState", "ActiveState", "SubState", "Result"))
        # systemd resets Result to success when a run starts: a run in flight has no verdict yet.
        in_flight = sub != "auto-restart" and (active in {"activating", "deactivating"} or sub == "running")
        problem = ""
        if load not in {"loaded", "masked", "not-found"} or (timer and load != "loaded"):
            problem = f"unit is {load or 'unreadable'}: it cannot start"
        elif load == "loaded" and not in_flight and result not in _HEALTHY_RESULTS:
            if not props["wired"] and declared(props, "X-FailureIsFinding") != "yes":
                problem = f"last run failed: result={result or 'unreadable'}, exit={props.get('ExecMainStatus', '?')}"
        if (
            not problem
            and active not in {"active", "activating", "reloading"}
            and not timer
            and props.get("Type") != "oneshot"
            and props.get("UnitFileState") in _ENABLED
            and self.ours(props)
        ):
            problem = f"enabled long-running service is {active or 'unreadable'}"
        if problem:
            self.findings[f"{'timer' if timer else 'service'}/{unit}"] = problem
        if timer:
            ran = self.units[timer].get("LastTriggerUSec", "") not in _NEVER
            verdict = result if ran and not in_flight else None
            self.rows.append({"unit": unit, "timer": timer, "last_result": verdict, "silent": "ran" if ran else None})

    def check_timer(self, timer: str, service: str) -> None:
        props, key = self.units[timer], f"timer/{service}"
        next_run = {props.get("NextElapseUSecRealtime", ""), props.get("NextElapseUSecMonotonic", "")}
        limit, problem = declared(props, "X-DeadManStaleness"), ""
        if not service or (service.endswith(".service") and service not in self.units):
            raise ValueError("systemctl did not report the unit this timer starts")
        if props.get("ActiveState") != "active":
            problem = f"{timer} is enabled but {props.get('ActiveState') or 'unreadable'}: it will not fire"
        elif props.get("SubState") != "running" and next_run <= _NEVER:
            problem = f"{timer} has no next run: it will never fire again"
        elif limit is not None:
            # A timer that never fired is late once it has been armed for longer than its limit.
            since = moment(props.get("LastTriggerUSec", "")) or moment(props.get("ActiveEnterTimestamp", ""))
            if since is None:
                raise ValueError("no trigger or activation time")
            if not 0 <= (self.now - since).total_seconds() <= span_seconds(limit):
                problem = f"late: last fired or armed {since:%Y-%m-%dT%H:%MZ}, limit {limit}"
        if limit is None and self.ours(props):  # a vendor timer cannot declare one
            self.undeclared.append(timer)
        if problem:
            self.findings[key] = "; ".join(filter(None, (self.findings.get(key), problem)))

    def check_probe(self, probe: Probe) -> None:
        key = f"service/{probe.unit}"
        if self.units[probe.unit].get("SubState") != "running":
            _ = self.findings.setdefault(key, "probed service is not running")
            return
        try:
            status = requests.get(probe.url, timeout=PROBE_SECONDS, allow_redirects=False).status_code
        except requests.RequestException as failure:
            self.findings[key] = f"running, but its probe got no answer: {type(failure).__name__}"
            return
        if status != 200 and not probe.any_status:
            self.findings[key] = f"running, but its probe answered {status}"

    def check_certificate(self, path: Path) -> None:
        end = self.run(["openssl", "x509", "-noout", "-enddate", "-in", str(path)]).removeprefix("notAfter=")
        days = int((ssl.cert_time_to_seconds(end) - self.now.timestamp()) // 86400)
        if days < self.config.certificate_min_days:
            self.findings[f"certificate/{path}"] = f"{days} days left"

    def find_legacy_units(self) -> None:
        """Unit files on disk, loaded or not, that link into a retired prefix or name it."""
        root = self.config.unit_dir
        retired = re.compile(f"(?:{'|'.join(map(re.escape, self.config.legacy_prefixes))})(?![\\w.-])")
        files = {path: path.name for path in root.iterdir() if path.suffix in _UNIT_SUFFIXES}
        files |= {path: path.parent.name.removesuffix(".d") for path in root.glob("*.d/*.conf")}
        for path, unit in files.items():
            if retired.match(str(path.resolve())) or any(
                retired.search(line)
                for line in path.read_text().splitlines()
                if not line.lstrip().startswith(("#", ";"))
            ):
                self.legacy.add(unit)

    def status(self) -> str:
        return "error" if self.unknown() else "attention" if self.findings else "ok"

    def summary(self) -> str:
        kinds = Counter(key.split("/", 1)[0] for key in self.findings)
        found = ", ".join(f"{count} {kind}" for kind, count in sorted(kinds.items())) or "all healthy"
        text = f"{len(self.units)} units: {found}; {len(self.undeclared)} timers declare no staleness"
        return text + (f"; {len(self.legacy)} units on a retired path" if self.config.legacy_prefixes else "")

    def all_findings(self) -> list[dict[str, str]]:
        notes = {"undeclared_timers": sorted(self.undeclared), "legacy_units": sorted(self.legacy)}
        details = self.findings | {key: f"{len(names)}: {', '.join(names)}" for key, names in notes.items() if names}
        return [{"key": key, "detail": detail} for key, detail in details.items()]

    def record(self, started: float) -> None:
        """One history row when the health changed, inside the hourly write window (so the database can
        idle). The receipt follows the commit; a lost receipt costs one extra row."""
        from krepis.agent_slot.metrics import connect_store, metrics_write_window

        verdicts = sorted((str(row["unit"]), str(row["last_result"])) for row in self.rows)
        health = [self.status(), sorted(self.findings), sorted(self.legacy), verdicts]
        fingerprint = hashlib.sha256(json.dumps(health).encode()).hexdigest()
        receipt = self.config.state_dir / "recorded"
        if metrics_write_window(self.now) is None or (receipt.exists() and receipt.read_text() == fingerprint):
            return
        result = {"check_id": self.config.check_id, "status": self.status(), "summary": self.summary()}
        body = json.dumps({**result, "findings": self.all_findings(), "units": self.rows})
        with closing(connect_store(self.config.database_url_parameter, region=self.config.region)) as connection:
            cursor = connection.cursor()
            _ = cursor.execute(_DDL.format(table=self.config.table))
            _ = cursor.execute(
                f"INSERT INTO {self.config.table} VALUES (%s, %s, 0, %s::jsonb) ON CONFLICT DO NOTHING",  # noqa: S608 -- the table name is pattern-checked config.
                (self.now, time.monotonic() - started, body),
            )
            connection.commit()
        _ = receipt.write_text(fingerprint)

    def publish_metric(self) -> None:
        boto3 = cast(_Boto3, cast(object, importlib.import_module("boto3")))
        _ = boto3.client("cloudwatch", region_name=self.config.region).put_metric_data(
            Namespace=self.config.metric_namespace,
            MetricData=[
                {"MetricName": f"{self.config.check_id}_healthy", "Value": int(self.status() == "ok"), "Unit": "Count"}
            ],
        )

    def publish(self, started: float) -> bool:
        """Publish everything, the envelope last so that it reports any other failed output."""
        self.guarded("history", lambda: self.record(started))
        self.guarded("metric", self.publish_metric)
        uri = emit_result(
            check_id=self.config.check_id,
            label=self.config.label,
            status=self.status(),
            summary=self.summary(),
            cadence_minutes=self.config.cadence_minutes,
            findings=self.all_findings(),
        )
        return uri is not None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.host_health")
    _ = parser.add_argument("--config", type=Path, required=True)
    _ = parser.add_argument("--dry-run", action="store_true", help="check and print; publish nothing")
    args = parser.parse_args(argv)
    config = Config.model_validate(yaml.safe_load(cast(Path, args.config).read_text()))
    os.environ.update(TZ="UTC", LC_ALL="C")  # systemctl prints timestamps in the caller's zone
    started = time.monotonic()
    checker = Checker(config)
    checker.collect()
    published = cast(bool, args.dry_run) or checker.publish(started)
    line = {
        "component": config.check_id,
        "run_id": os.environ.get("INVOCATION_ID", f"{checker.now:%Y-%m-%dT%H:%M:%SZ}"),
        "step": "publish",
        "outcome": checker.status() if published else "unpublished",
        "summary": checker.summary(),
        "findings": checker.all_findings(),
    }
    print(json.dumps(line, sort_keys=True), flush=True)
    return 0 if published and not checker.unknown() else 1


if __name__ == "__main__":
    raise SystemExit(main())
