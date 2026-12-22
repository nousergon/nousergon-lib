# Adapted from nousergon/praxis (src/praxis/deploy.py and src/praxis/process.py).
# Modified to support multiple products. See NOTICE and LICENSE-praxis.
"""Reconcile a systemd host to its product's configuration and hash-locked release.

A release is named by the Git tree id of the product's folder in the configuration
repository, so a commit that changes only another product's files builds and restarts
nothing. Every read of a release goes through its path, never its name: a release that
an earlier version named by commit still runs and is still rolled back to.

One path, `Deployer.converge`, installs, upgrades, repairs, rolls back and recovers. It brings
the unit directory to what one release declares, whatever state it finds, so it can be rerun
after a stop at any step. The activation record is written before it starts and is closed only
once the release is proven; an open record always runs the whole path again. What to retire is
read from the links on the host, never from another release's configuration, and what
`[Install]` means is left to `systemctl enable`.

Every open record is bounded, as a Kubernetes rollout is by `progressDeadlineSeconds` and a
systemd unit by `StartLimitBurst`: a rollback or reinstall relinks on every run, but restarts a
worker only when it is down, and only for `ROLLBACK_LIMIT` counted attempts. The record then
waits as `stuck` or, when a release proven live minutes earlier now fails the same check,
`host_fault`, and alarms on its own until it is resolved, superseded by a newer head or set aside.
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib
import json
import operator
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Final, Literal, Protocol, TypedDict, cast

from pydantic import TypeAdapter
from typing_extensions import Required

from nousergon_lib.fleet_check_result import (
    RESEARCH_BUCKET,
    emit_result,  # pyright: ignore[reportUnknownVariableType] -- only typed envelope fields are supplied.
    key_for,
)

INTERVAL_MINUTES: Final = 90
LOCK_WAIT_SECONDS: Final = 3600.0
BUSY: Final = 75
Run = Callable[[Sequence[str]], str]
Publish = Callable[[str, str], None]
#: The unit types a product may install (systemd.unit(5)); device, scope and snapshot have no files.
UNIT_SUFFIXES: Final = frozenset(
    {".service", ".socket", ".timer", ".target", ".path", ".mount", ".automount", ".swap", ".slice"}
)
HEALTH_SECONDS_MAX: Final = 900
#: Counted attempts an open record gets to restore its origin before it waits as stuck or
#: host_fault. A backstop: a normal rollback finishes on its first.
ROLLBACK_LIMIT: Final = 3
#: The longest an operator may let an admission check run before activation.
PREFLIGHT_SECONDS_MAX: Final = 600
#: Evidence kept from a refusing admission check's stdout, masked.
PREFLIGHT_TAIL_CHARS: Final = 2048
#: The most a failed readiness probe may say: keys, and characters per value.
PROBE_KEYS_MAX: Final = 20
PROBE_VALUE_CHARS: Final = 512
#: A failed command's stdout is kept up to this size, unlogged, for a product probe to parse.
STDOUT_KEPT_CHARS: Final = 65536
Phase = Literal["activating", "rolling_back", "stuck", "host_fault"]
PHASES: Final[tuple[Phase, ...]] = ("activating", "rolling_back", "stuck", "host_fault")
#: The phases of a record that has used every counted attempt: no run restarts anything for it.
SPENT: Final[frozenset[Phase]] = frozenset({"stuck", "host_fault"})
#: How `Deployer.converge` treats the workers: a forward activation restarts them, a restore or
#: reinstall only when they are down, and a spent record never.
Restart = Literal["always", "if_down", "never"]
FindingCode = Literal[
    "rollback_open", "rollback_stuck", "host_fault", "preflight_refused", "deferred_after_host_fault", "alert_failed"
]
#: `(code, identity_key, action, clear)`: raise, or with `clear` resolve, the alert of one failure class.
Alert = Callable[[FindingCode, str, str, bool], None]
ProbeDetail = dict[str, str | int | list[str]]
#: A unit file's `[Install]` section header (systemd.syntax(7)).
INSTALL: Final = re.compile(r"^[ \t]*\[Install\][ \t]*$", re.MULTILINE)
#: CloudWatch's static comparisons, and the statistics that tell a failed run's 0 from a good run's 1.
COMPARISONS: Final[Mapping[object, Callable[[float, float], bool]]] = {
    "LessThanThreshold": operator.lt,
    "LessThanOrEqualToThreshold": operator.le,
    "GreaterThanThreshold": operator.gt,
    "GreaterThanOrEqualToThreshold": operator.ge,
}
STATISTICS: Final = ("Sum", "Maximum", "Average", "Minimum")


@dataclass(frozen=True)
class Units:
    """What a release declares about its units. Every unit file it ships is linked. `workers` are
    services: enabled, restarted on every activation, and required to stay the same running process
    through the health window. The units in `enable` start others (timers, paths, sockets): they are
    enabled, started and must be active. A service is refused there, because a crash loop would
    not show."""

    workers: tuple[str, ...] = ()
    enable: tuple[str, ...] = ()

    @property
    def enabled(self) -> tuple[str, ...]:
        return self.workers + self.enable

    def check(self, folder: Path, *, staged: bool = False) -> None:
        """Refuse a folder that holds anything but unit files, that lacks a declared unit, or that
        ships a unit with an `[Install]` section and does not declare it: it would be linked, never
        started, and the run would still report ok. A unit meant to stay off is not shipped, and a
        release meant to run nothing is staged."""
        files = {path.name: path for path in folder.iterdir()}
        if odd := [name for name, path in files.items() if path.suffix not in UNIT_SUFFIXES or not path.is_file()]:
            raise ValueError(f"not unit files: {', '.join(sorted(odd))}")
        if len(set(self.enabled)) != len(self.enabled):
            raise ValueError("a unit is declared twice")
        if any(Path(unit).suffix != ".service" for unit in self.workers):
            raise ValueError("workers takes services only")
        if any(Path(unit).suffix not in (".timer", ".path", ".socket") for unit in self.enable):
            raise ValueError("enable takes timers, paths and sockets only: a service belongs in workers")
        if absent := [unit for unit in self.enabled if "@." in unit or template(unit) not in files]:
            raise ValueError(f"declared but not shipped, or a template without an instance: {', '.join(absent)}")
        if staged:
            return
        undeclared = files.keys() - {template(unit) for unit in self.enabled}
        if idle := sorted(name for name in undeclared if INSTALL.search(files[name].read_text())):
            raise ValueError(f"shipped with [Install] but not declared, so never started: {', '.join(idle)}")


def template(unit: str) -> str:
    """The unit file an instance is started from; any other unit is its own."""
    return re.sub(r"@.+(?=\.)", "@", unit)


@dataclass(frozen=True)
class Preflight:
    """An operator's admission check for a candidate release, run after it is qualified and before
    its activation record is written, as Kubernetes admission refuses a pod before it is scheduled.
    Its exit status alone decides: 0 admits; any other, a timeout or a failure to start refuses."""

    argv: tuple[str, ...]
    timeout_seconds: int

    def __post_init__(self) -> None:
        if not self.argv:
            raise ValueError("a preflight needs a command")
        if not 1 <= self.timeout_seconds <= PREFLIGHT_SECONDS_MAX:
            raise ValueError(f"preflight_timeout_seconds must be between 1 and {PREFLIGHT_SECONDS_MAX}")


@dataclass(frozen=True)
class ReleasePin:
    """What one configuration commit installs, read from that commit's own configuration.

    A staged release is rendered under the deploy root and qualified, but its units are never
    linked into systemd: during a strangler cutover another deployer still owns them. Staging a
    release that was live removes its units, its own deploy timer included, so one bootstrap run
    brings it back. Because the flag is read from each release's configuration, the commit that
    clears it is the one that installs the units.
    """

    version: str
    lock_sha256: str
    units: Units
    staged: bool = False
    #: Read from the candidate release's own configuration, never the running one's.
    preflight: Preflight | None = None


class ProbeFailed(Exception):
    """A readiness probe that ran and reported not ready, raised by a product's `health_probe`.

    `config` is the configuration path the running process reports, None when it reported none:
    it is what tells a worker that runs the current release but is not ready from one still running
    another. `detail` says which of the product's own fields failed; it is bounded and masked here,
    so the product names its fields and this module none."""

    def __init__(self, detail: Mapping[str, object], config: str | None = None) -> None:
        super().__init__("readiness probe reported not ready")
        self.config = config
        self.detail = bounded_detail(detail)


def bounded_detail(detail: Mapping[str, object]) -> ProbeDetail:
    """At most `PROBE_KEYS_MAX` fields, each string masked and cut to `PROBE_VALUE_CHARS`; a value of
    another type is named by its type, never shown."""
    kept: ProbeDetail = {}
    for key in sorted(detail, key=str)[:PROBE_KEYS_MAX]:
        value, name = detail[key], masked(str(key))[:64]
        if isinstance(value, int):
            kept[name] = value
        elif isinstance(value, str):
            kept[name] = masked(value)[:PROBE_VALUE_CHARS]
        elif isinstance(value, list) and all(isinstance(item, str) for item in cast(list[object], value)):
            items, size = list[str](), 0
            for item in cast(list[str], value):
                size += len(item := masked(item))
                if size > PROBE_VALUE_CHARS:
                    break
                items.append(item)
            kept[name] = items
        else:
            kept[name] = f"unsupported {type(cast(object, value)).__name__}"
    return kept


def probe_detail(failure: BaseException | None) -> ProbeDetail | None:
    """What the readiness probe said, when `failure` is, or was caused by, its report."""
    while failure is not None:
        if isinstance(failure, ProbeFailed):
            return failure.detail
        failure = failure.__cause__
    return None


@dataclass(frozen=True)
class HealthObservation:
    """A successful product readiness probe's process ID, None when the probe names no process,
    and its resolved configuration path."""

    pid: str | None
    config: str | None


@dataclass(frozen=True, kw_only=True)
class ReleaseSpec:
    """Product and host facts required to reconcile one installation.

    The hash lock comes from one of two sources, and the verified lock already names
    the packaged release and all its dependencies: a release asset, whose URL template
    takes `{version}`, `{package}` and `{asset}`; or `lock_path`, a file inside the
    fetched configuration checkout (relative to its root), verified against the same
    pinned SHA-256. The loader reads the pin from a configuration file; it is called on
    the fetched configuration and on each release's own copy of it. The renderer runs
    with the staged release's tools and writes into its systemd directory. Qualification
    returns commands to run as the service user. The probe uses the current
    configuration and reports the process and exact config path it observed ready. Any
    exception raised by health_probe is a failed health check. During activation it
    triggers the normal rollback and closes the activation record once restoration
    succeeds. The deploy publishes an error envelope and a zero deploy-ok metric. Logs
    use a recognized probe exception class or a generic failure label and omit the
    exception message. Renderer command failures should raise CommandFailed.

    The units to enable and the workers to restart are declared by each release's own
    configuration, through `ReleasePin.units`.

    The configuration checkout is `<root>/source`: it is this product's own, so no other
    product's deploy can move it between the fetch and the build.

    The optional credential callback receives the running interpreter's bin dir
    and returns a Git credential-helper value. It can prepare scoped credentials
    before returning. All source and host configuration is provided by the caller.
    """

    product: str
    user: str
    group: str
    home: Path
    root: Path
    python: str
    source_repo: str
    config_path: Path
    load_pin: Callable[[Path], ReleasePin]
    render_units: Callable[[Path, Path, Run], None]
    qualify_argv: Callable[[Path], Sequence[Sequence[str]]]
    health_probe: Callable[[Path, Run], HealthObservation]
    metric_namespace: str
    metric_region: str
    package: str = ""
    lock_asset: str = ""
    release_url_template: str = ""
    lock_path: Path | None = None
    source_branch: str = "main"
    health_seconds: float = 120
    credential_helper: Callable[[Path], str] | None = None

    def __post_init__(self) -> None:
        asset = bool(self.lock_asset and self.release_url_template)
        if asset == (self.lock_path is not None):
            raise ValueError("a release spec takes exactly one lock source: lock_asset with its URL, or lock_path")
        for path in (self.config_path, self.lock_path or self.config_path):
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("config_path and lock_path must be relative to the configuration checkout")
        if self.config_path.parent == Path():
            raise ValueError("config_path must be inside the product's own folder")
        if not 0 <= self.health_seconds <= HEALTH_SECONDS_MAX:
            raise ValueError(f"health_seconds must be between 0 and {HEALTH_SECONDS_MAX}")

    @property
    def checkout(self) -> Path:
        return self.root / "source"


class ContractMetric(TypedDict):
    namespace: str
    name: str


class Contract(TypedDict):
    component_id: str
    envelope: str
    interval_minutes: int
    metric: ContractMetric


def contract(product: str, namespace: str) -> Contract:
    """The envelope and metric identities published for a product."""
    check_id = f"{product}_deploy"
    return {
        "component_id": check_id,
        "envelope": f"s3://{RESEARCH_BUCKET}/{key_for(check_id)}",
        "interval_minutes": INTERVAL_MINUTES,
        "metric": {"namespace": namespace, "name": f"{check_id}_ok"},
    }


def alarm_mismatches(alarm: Mapping[str, object], declared: Contract) -> list[str]:
    """Each way a CloudWatch alarm definition (`describe-alarms` / `put-metric-alarm` JSON) fails to
    page on the contract's metric going missing or reporting only failed runs, one line each; empty
    when it does. It must watch the metric, treat missing data as breaching, breach on a window of
    zeros and not on a good run's 1, span more than one run interval, and have actions
    enabled with a target. The contract declares no recovery notice, so `OKActions` is free. A key
    the definition lacks is a mismatch, never a pass."""
    expected = {
        "MetricName": declared["metric"]["name"],
        "Namespace": declared["metric"]["namespace"],
        "TreatMissingData": "breaching",
    }
    problems = [
        f"{key}: alarm {alarm.get(key)!r}, contract {value!r}"
        for key, value in expected.items()
        if alarm.get(key) != value
    ]
    if alarm.get("ActionsEnabled") is not True:  # a disabled alarm changes state and pages nobody
        problems.append(f"ActionsEnabled: alarm {alarm.get('ActionsEnabled')!r}, required True")
    actions = alarm.get("AlarmActions")
    if not (
        isinstance(actions, list)
        and actions
        and all(isinstance(target, str) and target for target in cast(list[object], actions))
    ):
        problems.append(f"AlarmActions: alarm {actions!r}, required at least one target")
    statistic, compare, threshold = alarm.get("Statistic"), alarm.get("ComparisonOperator"), alarm.get("Threshold")
    breaches = COMPARISONS.get(compare) if isinstance(compare, str) else None
    if (
        statistic not in STATISTICS
        or breaches is None
        or not isinstance(threshold, (int, float))
        or not breaches(0, threshold)
        or breaches(1, threshold)
    ):
        problems.append(
            f"condition: alarm {statistic!r} {compare!r} {threshold!r}, required to breach on 0 and not on 1"
        )
    period, periods = alarm.get("Period"), alarm.get("EvaluationPeriods")
    if not (isinstance(period, int) and isinstance(periods, int)):
        problems.append(f"Period x EvaluationPeriods: alarm {period!r} x {periods!r} is not a window")
    elif period * periods <= declared["interval_minutes"] * 60:
        problems.append(
            f"window: alarm {period * periods}s, contract interval "
            f"{declared['interval_minutes'] * 60}s; a healthy run would page"
        )
    return problems


def describe(product: str, namespace: str, alarm: Path | None) -> int:
    """`deploy --contract [--alarm FILE]`: print the contract, or, with an alarm definition,
    `{ok, mismatches, contract}`; non-zero when the alarm does not watch the contract's metric."""
    declared = contract(product, namespace)
    if alarm is None:
        print(json.dumps(declared, sort_keys=True))
        return 0
    problems = alarm_mismatches(cast(dict[str, object], json.loads(alarm.read_text())), declared)
    print(json.dumps({"ok": not problems, "mismatches": problems, "contract": declared}, sort_keys=True))
    return 1 if problems else 0


TAIL_LINES = 8
TAIL_CHARS = 600
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_SECRETS = (
    # Credentials embedded in a URL: https://user:token@host/...
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@"), r"\1[REDACTED]@"),
    (re.compile(r"(?i)\b(authorization|proxy-authorization)\s*:\s*\S+(\s+\S+)?"), r"\1: [REDACTED]"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{16,}"), r"\1 [REDACTED]"),
    (
        re.compile(
            r"(?i)\b([a-z0-9_.-]*(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|credential)s?)"
            r"(\s*[:=]\s*)[\"']?[^\s\"',;]+"
        ),
        r"\1\2[REDACTED]",
    ),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})"), "[REDACTED]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"), "[REDACTED]"),
)
_OPAQUE = re.compile(r"[A-Za-z0-9+/_=-]{32,}")


def _opaque(match: re.Match[str]) -> str:
    # A long run mixing upper case, lower case and digits is treated as a key; a
    # hex object name, a path segment or a word keeps its diagnostic value.
    word = match.group(0)
    mixed = any(c.islower() for c in word) and any(c.isupper() for c in word) and any(c.isdigit() for c in word)
    return "[REDACTED]" if mixed else word


def masked(text: str) -> str:
    """A child's output with terminal codes stripped and credentials masked. Callers mask the
    whole stream before they cut it, so a secret is never split into an unmasked fragment."""
    text = _ANSI.sub("", text)
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return _OPAQUE.sub(_opaque, text)


def failure_tail(text: str) -> str:
    """The last lines of a failed child's stderr, credentials masked, bounded for one log line."""
    text = masked(text)
    lines = [" ".join(line.split()) for line in text.splitlines()]
    tail = " | ".join([line for line in lines if line][-TAIL_LINES:])
    return tail if len(tail) <= TAIL_CHARS else "..." + tail[-(TAIL_CHARS - 3) :]


class CommandFailed(RuntimeError):
    """A failed host command, with its program, exit status and masked stderr tail."""

    def __init__(self, program: str, returncode: int, detail: str, *, stdout: str = "") -> None:
        #: Never logged: kept for a product probe to parse the report it printed before it failed.
        self.stdout = stdout
        self.program, self.returncode, self.detail = program, returncode, detail
        super().__init__(f"adapter command failed: {program} exited {returncode}" + (f": {detail}" if detail else ""))


class Unproven(CommandFailed):
    """A unit that is not in the state the release requires, in this module's own words."""

    def __init__(self, unit: str, detail: str) -> None:
        super().__init__(unit, 1, detail)


class Drift(Unproven):
    """The unit is not installed as the release installs it: converging again repairs it."""


_PROGRAM = re.compile(r"[A-Za-z0-9_.+-]{1,64}")
_KNOWN_FAILURES = frozenset(
    {
        "JSONDecodeError",
        "HTTPError",
        "URLError",
        "ValueError",
        "TypeError",
        "KeyError",
        "RuntimeError",
        "CommandFailed",
        "TimeoutError",
        "TimeoutExpired",
        "PermissionError",
        "FileNotFoundError",
        "OSError",
        "UnreadableRecord",
    }
)


def failure_summary(exc: BaseException) -> str:
    """Log structured failure facts and mask any forwarded diagnostics.

    Free-form messages are forwarded only from failures originating in this
    module. A probe failure reports the command that failed, masked and without its output, or
    else the recognized class of its cause alone.
    """
    if isinstance(exc, Unproven):
        return f"{exc.program}: {exc.detail}"
    if isinstance(exc, ProbeFailed):
        return "health probe reported not ready"
    kind = type(exc).__name__
    if kind not in _KNOWN_FAILURES:
        return "unclassified child failure"
    if isinstance(exc, json.JSONDecodeError):
        return f"{kind} line={exc.lineno} column={exc.colno}"
    if isinstance(exc, CommandFailed) and exc.program == "health-probe" and exc.__cause__ is not None:
        if isinstance(exc.__cause__, CommandFailed):
            return f"health probe failed: {failure_tail(exc.__cause__.program)} exited {exc.__cause__.returncode}"
        cause = type(exc.__cause__).__name__
        return f"health probe failed: {cause if cause in _KNOWN_FAILURES else 'unclassified child failure'}"
    if isinstance(exc, CommandFailed) and _PROGRAM.fullmatch(exc.program):
        return f"{kind}: {exc.program} exited {exc.returncode}" + (
            f": {failure_tail(exc.detail)}" if exc.program == "git" and exc.detail else ""
        )
    if isinstance(exc, urllib.error.HTTPError):
        return f"{kind} status={exc.code}"
    frames = traceback.extract_tb(exc.__traceback__)
    if frames and Path(frames[-1].filename) == Path(__file__):
        message = failure_tail(str(exc))[:200]
        return f"{kind}: {message}" if message else kind
    return kind


def run_command(argv: Sequence[str]) -> str:
    """A command's stdout; a non-zero exit raises `CommandFailed` with its masked stderr tail."""
    done = subprocess.run(list(argv), capture_output=True, text=True, check=False)
    if done.returncode:
        raise CommandFailed(
            Path(argv[0]).name, done.returncode, failure_tail(done.stderr), stdout=done.stdout[:STDOUT_KEPT_CHARS]
        )
    return done.stdout.strip()


def admission(preflight: Preflight) -> tuple[str | None, str]:
    """Run an admission check: None when it admits, else why it refused; and its masked stdout tail,
    which is evidence only and never parsed."""
    try:
        done = subprocess.run(
            list(preflight.argv), capture_output=True, text=True, timeout=preflight.timeout_seconds, check=False
        )
    except subprocess.TimeoutExpired as expired:
        return f"timed out after {preflight.timeout_seconds}s", evidence(expired.stdout)
    except OSError as failure:  # not found, not executable: fails closed
        return f"could not start: {type(failure).__name__}", ""
    return (f"exited {done.returncode}" if done.returncode else None), evidence(done.stdout)


def evidence(stdout: str | bytes | None) -> str:
    """The masked end of a child's stdout, masked whole before it is cut."""
    text = masked(stdout.decode(errors="replace") if isinstance(stdout, bytes) else stdout or "")
    return text if len(text) <= PREFLIGHT_TAIL_CHARS else text[-PREFLIGHT_TAIL_CHARS:]


class _CloudWatch(Protocol):
    def put_metric_data(self, *, Namespace: str, MetricData: list[dict[str, str | int]]) -> object: ...


class _Boto3(Protocol):
    def client(self, service_name: str, *, region_name: str) -> _CloudWatch: ...


class Finding(TypedDict, total=False):
    """One typed envelope finding. `key` and `detail` are what the console shows; `code` is the
    class an alert and a console row branch on."""

    code: Required[FindingCode]
    key: Required[str]
    detail: Required[str]
    target: str
    origin: str | None
    attempts: int
    since: str
    probe: ProbeDetail
    tail: str


def publisher(spec: ReleaseSpec, findings: Sequence[Finding] = ()) -> Publish:
    """Publish the envelope, with the run's typed findings as they stand when it is sent, and a
    binary deploy-ok metric for each deploy result."""
    declared = contract(spec.product, spec.metric_namespace)

    def publish(status: str, summary: str) -> None:
        _ = emit_result(
            check_id=declared["component_id"],
            label=f"{spec.product.title()} deploy",
            status=status,
            summary=summary,
            cadence_minutes=declared["interval_minutes"],
            findings=[dict(finding) for finding in findings],
        )
        boto3 = cast(_Boto3, importlib.import_module("boto3"))
        _ = boto3.client("cloudwatch", region_name=spec.metric_region).put_metric_data(
            Namespace=declared["metric"]["namespace"],
            MetricData=[{"MetricName": declared["metric"]["name"], "Value": int(status == "ok"), "Unit": "Count"}],
        )

    return publish


def write_units(directory: Path, units: Mapping[str, str]) -> None:
    """Write the product's rendered systemd units for its render CLI."""
    directory.mkdir(parents=True, exist_ok=True)
    for unit, body in units.items():
        _ = (directory / unit).write_text(body)


def swap(link: Path, target: Path) -> None:
    """Point `link` at `target` atomically and durably: a rename over the old link, then the
    directory synced so the rename survives a power loss."""
    staged = link.with_name(link.name + ".new")
    staged.unlink(missing_ok=True)
    staged.symlink_to(target)
    _ = staged.replace(link)
    sync(link.parent)


def point(link: Path, target: Path | None) -> None:
    """`swap`, or remove `link` when there is no target."""
    if target is None:
        link.unlink(missing_ok=True)
        sync(link.parent)
    else:
        swap(link, target)


def copy(source: Path, target: Path) -> None:
    """Copy a file, or a symlink as itself, over `target` atomically and durably."""
    staged = target.with_name(target.name + ".new")
    staged.unlink(missing_ok=True)
    _ = shutil.copy2(source, staged, follow_symlinks=False)
    if not staged.is_symlink():
        sync(staged)
    _ = staged.replace(target)
    sync(target.parent)


def sync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_record(path: Path, text: str) -> None:
    """Persist a record atomically: a synced temporary file renamed over it."""
    staged = path.with_name(path.name + ".new")
    _ = staged.write_text(text)
    sync(staged)
    _ = staged.replace(path)
    sync(path.parent)


@dataclass(frozen=True)
class Proof:
    """What was observed when `release` was last proven, kept in `<root>/installed.json`: every
    link of the product in the unit directory, and each worker's systemd invocation in this boot."""

    release: str
    links: dict[str, str]
    boot: str
    invocations: dict[str, str]

    @staticmethod
    def path(root: Path) -> Path:
        return root / "installed.json"

    @classmethod
    def read(cls, root: Path) -> Proof | None:
        """None when nothing valid is recorded: the release is then unproven and converges again."""
        try:
            return TypeAdapter(cls).validate_json(cls.path(root).read_bytes())
        except (FileNotFoundError, ValueError):
            return None

    def write(self, root: Path) -> None:
        write_record(self.path(root), json.dumps(asdict(self), sort_keys=True))


@dataclass(frozen=True)
class Displaced:
    """Another owner's unit files that an activation replaces, by name, and which of their units
    were active. The files are kept in `<root>/displaced` until the record closes: the release is
    then proven, or the rollback has put them back. Their enablement links are never touched:
    `displace` refuses a unit whose other links an activation would change."""

    files: tuple[str, ...] = ()
    active: tuple[str, ...] = ()


class UnreadableRecord(ValueError):
    """The activation record exists and cannot be read. No run guesses what it said."""

    ACTION: Final = "activation.json is unreadable; run deploy --set-aside, then deploy again"


@dataclass(frozen=True)
class Activation:
    """The write-ahead record of one activation: the release `current` named before it (`origin`,
    None for a first install), the `previous` link it replaces (`prior`) and the release it starts
    (`target`). It is the undo and redo image together: a run that finds it open finishes the
    activation forward or restores both links from it, never from what the links say now. A
    record whose origin is its target reinstalls the current release: there is nothing to undo.

    `phase` is the one home of "this activation has failed": `rolling_back` restores the origin,
    and `stuck` or `host_fault` waits once `attempts` reached `ROLLBACK_LIMIT`. `origin_live_before`
    is whether the origin was observed live before the activation began, the evidence that tells a
    host fault from a release fault; None when unknown. `superseded` is the target of the record
    this one replaced."""

    target: Path
    origin: Path | None
    prior: Path | None
    started_at: str
    displaced: Displaced = Displaced()
    phase: Phase = "activating"
    attempts: int = 0
    origin_live_before: bool | None = None
    superseded: Path | None = None

    @staticmethod
    def path(root: Path) -> Path:
        return root / "activation.json"

    @classmethod
    def read(cls, root: Path) -> Activation | None:
        """The open record, or None. An unreadable record raises: never guessed around."""
        try:
            text = cls.path(root).read_bytes()
        except FileNotFoundError:
            return None

        try:
            data = cast(dict[str, object], json.loads(text))

            def release(key: str) -> Path | None:
                value = cast("str | None", data[key])
                return None if value is None else Path(value)

            target = Path(cast(str, data["to"]))
            # Absent from a record written before these fields existed.
            displaced = TypeAdapter(Displaced).validate_python(data.get("displaced", {}))
            # The legacy `<release>/.held` marked a failed activation; deleted with the marker's migration.
            phase = (
                data["phase"] if "phase" in data else ("rolling_back" if (target / ".held").exists() else "activating")
            )
            attempts, live = data.get("attempts", 0), data.get("origin_live_before")
            if phase not in PHASES or type(attempts) is not int or attempts < 0:
                raise ValueError("an unknown phase, or attempts that are not a count")
            if live is not None and not isinstance(live, bool):
                raise ValueError("origin_live_before is not a boolean")
            return cls(
                target,
                release("from"),
                release("previous"),
                str(data["started_at"]),
                displaced,
                phase,
                attempts,
                live,
                release("superseded") if "superseded" in data else None,
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            raise UnreadableRecord(UnreadableRecord.ACTION) from None

    def write(self, root: Path) -> None:
        """Persist the record atomically: a synced temporary file renamed over the record."""
        body = {
            "from": self.origin and str(self.origin),
            "to": str(self.target),
            "previous": self.prior and str(self.prior),
            "started_at": self.started_at,
            "displaced": asdict(self.displaced),
            "phase": self.phase,
            "attempts": self.attempts,
            "origin_live_before": self.origin_live_before,
            "superseded": self.superseded and str(self.superseded),
        }
        write_record(self.path(root), json.dumps(body, sort_keys=True))

    @classmethod
    def close(cls, root: Path) -> None:
        cls.path(root).unlink()
        sync(root)
        shutil.rmtree(root / "displaced", ignore_errors=True)


@dataclass(frozen=True)
class StepResult:
    """One restore step's outcome, logged on a line of its own."""

    step: str
    ok: bool
    error: str | None = None


def unsettled(record: Activation | None) -> str:
    """What a run's summary says of a record still open at its end."""
    if record is None:
        return ""
    return {"stuck": "; rollback stuck", "host_fault": "; host fault"}.get(record.phase, "; rollback incomplete")


def linked(link: Path) -> Path | None:
    return link.resolve() if link.is_symlink() else None


def download(url: str) -> bytes:
    if not url.startswith("https://"):
        raise ValueError("release assets require HTTPS")
    with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310 -- HTTPS checked above.
        return bytes(response.read())


@dataclass
class Deployer:
    spec: ReleaseSpec
    run: Run = run_command
    units_dir: Path = Path("/etc/systemd/system")
    sleep: Callable[[float], None] = time.sleep
    fetch_url: Callable[[str], bytes] = download
    boot_id: Path = Path("/proc/sys/kernel/random/boot_id")
    #: The running release's credential helper lives next to the interpreter.
    bin: Path = field(default_factory=lambda: Path(sys.executable).parent)
    #: Raises and clears the alert of one failure class; None sends none. It never stops a run.
    alert: Alert | None = None
    run_id: str = field(init=False)
    #: This run's typed envelope findings.
    findings: list[Finding] = field(init=False, default_factory=list)
    #: What the last failed readiness probe of this run said.
    probe: ProbeDetail | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        self.run_id = f"{self.spec.product}-deploy:" + time.strftime("%Y-%m-%dT%H:%M:%SZ")

    @contextmanager
    def locked(self, wait: float = LOCK_WAIT_SECONDS) -> Generator[bool]:
        """Hold the host's deploy lock (`flock`, released when the process ends however it ends);
        yields False when another run kept it for `wait` seconds."""
        root = self.spec.root
        root.mkdir(parents=True, exist_ok=True)
        with (root / ".deploy.lock").open("a") as handle:
            deadline = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    if time.monotonic() < deadline:
                        time.sleep(1)
                        continue
                    yield False
                    return
                yield True
                return

    def log(self, step: str, outcome: str, **fields: object) -> None:
        print(
            json.dumps(
                {
                    "component": f"{self.spec.product}_deploy",
                    "run_id": self.run_id,
                    "step": step,
                    "outcome": outcome,
                    **fields,
                },
                sort_keys=True,
            ),
            flush=True,
        )

    def lock(self, release: ReleasePin) -> tuple[str, bytes]:
        """The lock's file name and bytes, from the fetched checkout or the release asset."""
        spec = self.spec
        if spec.lock_path is not None:
            return spec.lock_path.name, (spec.checkout / spec.lock_path).read_bytes()
        url = spec.release_url_template.format(package=spec.package, version=release.version, asset=spec.lock_asset)
        return spec.lock_asset, self.fetch_url(url)

    def venv(self, release: ReleasePin) -> Path:
        """The virtualenv for the pinned release, built in place once from its verified lock
        (each script's shebang names its directory)."""
        target = self.spec.root / "venvs" / release.lock_sha256[:16]
        if not (target / ".complete").exists():
            name, lock = self.lock(release)
            if hashlib.sha256(lock).hexdigest() != release.lock_sha256:
                raise CommandFailed(name, 1, f"v{release.version} lock does not match the pinned SHA-256")
            shutil.rmtree(target, ignore_errors=True)
            _ = self.run([self.spec.python, "-m", "venv", str(target)])
            _ = (target / name).write_bytes(lock)
            _ = self.run(
                [str(target / "bin/pip"), "install", "--no-deps", "--require-hashes", "-r", str(target / name)]
            )
            (target / ".complete").touch()
            self.log("venv", "built", venv=target.name, version=release.version)
        return target

    def fetch(self) -> str:
        """Check out the source branch's head, creating the checkout on first use; the release id
        of the product's folder in it."""
        repo = str(self.spec.checkout)
        helper = self.spec.credential_helper
        auth = ["-c", "credential.helper=", "-c", "credential.useHttpPath=true"]
        if helper is not None:
            auth += ["-c", f"credential.helper={helper(self.bin)}"]
        if not (self.spec.checkout / ".git").exists():
            _ = self.run(["git", "init", "--quiet", repo])
        # Check files out byte for byte: these attributes take precedence over every .gitattributes
        # (gitattributes(5)), one outside the folder included, which the folder's id does not cover.
        attributes = self.spec.checkout / ".git/info/attributes"
        attributes.parent.mkdir(parents=True, exist_ok=True)
        _ = attributes.write_text("* -text -ident -filter -working-tree-encoding\n")
        _ = self.run(["git", "-C", repo, *auth, "fetch", "--quiet", self.spec.source_repo, self.spec.source_branch])
        _ = self.run(["git", "-C", repo, "checkout", "--quiet", "--force", "--detach", "FETCH_HEAD"])
        _ = self.run(["git", "-C", repo, "clean", "--quiet", "-ffdx"])
        folder = self.spec.config_path.parent
        if (self.spec.checkout / folder).resolve() != self.spec.checkout.resolve() / folder:
            raise ValueError("the product's folder is reached through a symlink")  # its id is not its content's
        release = self.run(["git", "-C", repo, "rev-parse", f"HEAD:{folder.as_posix()}"])
        self.log("fetch", "ok", commit=self.run(["git", "-C", repo, "rev-parse", "HEAD"]), release=release)
        return release

    def build(self, release: Path) -> None:
        """Stage configuration and units with the release's own tooling."""
        config = self.spec.checkout / self.spec.config_path
        folder = config.parent.resolve()
        for path in folder.rglob("*"):  # copied content the folder's tree id would not cover
            if path.is_symlink() and not path.resolve().is_relative_to(folder):
                raise ValueError(f"{path.relative_to(folder)} links outside the product's folder")
        staged = release.with_name(release.name + ".new")
        shutil.rmtree(staged, ignore_errors=True)
        _ = shutil.copytree(config.parent, staged / "config")
        (staged / "venv").symlink_to(self.venv(self.spec.load_pin(config)))
        self.spec.render_units(staged, staged / "systemd", self.run)
        units = self.units(staged)
        (units or Units()).check(staged / "systemd", staged=units is None)
        _ = staged.rename(release)

    def qualify(self, release: Path) -> None:
        """Qualify the release as the worker who will run it."""
        worker = [
            "setpriv",
            f"--reuid={self.spec.user}",
            f"--regid={self.spec.group}",
            "--init-groups",
            "env",
            f"HOME={self.spec.home}",
        ]
        for argv in self.spec.qualify_argv(release):
            _ = self.run([*worker, *argv])

    def units(self, release: Path) -> Units | None:
        """What `release` declares, from its own configuration; None for a staged release."""
        pin = self.spec.load_pin(release / "config" / self.spec.config_path.name)
        return None if pin.staged else pin.units

    def links(self) -> dict[str, str]:
        """Every link in the unit directory, by its path there, with its target."""
        return {
            str(path.relative_to(self.units_dir)): os.readlink(path)
            for path in (*self.units_dir.glob("*"), *self.units_dir.glob("*/*"))
            if path.is_symlink() and not path.parent.is_symlink()
        }

    def owned(self) -> dict[str, str]:
        """The links of this product: the unit files `converge` links through `current`, the links
        `systemctl enable` makes to the release it resolved, and the other links that name one of
        those unit files."""
        links = self.links()
        roots = (f"{self.spec.root}/", f"{self.spec.root.resolve()}/")
        own = {name for name, target in links.items() if target.startswith(roots)}
        return {
            name: target
            for name, target in links.items()
            if name in own or (Path(target).parent == self.units_dir and Path(target).name in own)
        }

    def show(self, unit: str, *properties: str) -> list[str]:
        """The unit's systemd properties; one that systemd does not report is an error, not a default."""
        output = self.run(["systemctl", "show", unit, *(f"--property={name}" for name in properties)])
        found = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
        if missing := [name for name in properties if name not in found]:
            raise Unproven(unit, f"systemd reports no {', '.join(missing)}")
        return [found[name] for name in properties]

    def converge(self, release: Path | None, displaced: Displaced, restart: Restart = "always") -> None:
        """Bring the unit directory and systemd to exactly what `release` declares; None or a staged
        release installs nothing. `current` already names it. The new timers are enabled and started
        before any old unit goes, so a renamed deploy timer never leaves the host without one. The
        workers are restarted as `restart` says; linking, reloading and enabling happen in every mode."""
        units = self.units(release) if release else None
        files = sorted(p.name for p in (release / "systemd").iterdir()) if release and units else []
        enabled = units.enabled if units else ()
        enabled_by_systemctl = f"{self.spec.root.resolve()}/releases/"
        this_release = f"{release.resolve()}/systemd/" if units and release else None
        giving_back = [name for name in displaced.files if name not in files]

        def stale() -> list[str]:
            def kept(link: str, target: str) -> bool:
                if target.startswith(enabled_by_systemctl):
                    return this_release is not None and target.startswith(this_release)
                if "/" not in link:  # a unit file, or an alias that systemd 259 links to one
                    return link in files or (Path(target).parent == self.units_dir and Path(target).name in files)
                return Path(link).name in enabled or Path(target).name in giving_back

            return [link for link, target in self.owned().items() if not kept(link, target)]

        for name in files:
            swap(self.units_dir / name, self.spec.root / "current" / "systemd" / name)
        for link, target in self.owned().items():  # aliases and instances, which systemctl refuses to move
            if "/" not in link and Path(target).parent != self.spec.root / "current" / "systemd":
                (self.units_dir / link).unlink()
        if files:
            _ = self.run(["systemctl", "daemon-reload"])
        if enabled:
            _ = self.run(["systemctl", "enable", *enabled])
        starts = units.enable if units else ()
        # Not waited for: a unit may be, or start, the one this deploy runs in.
        if timers := [unit for unit in starts if unit.endswith(".timer")]:
            _ = self.run(["systemctl", "start", "--no-block", *timers])

        retired, owned = stale(), self.owned()
        for unit in sorted({Path(link).name for link in retired} - set(enabled)):
            if "@." not in unit and Path(unit).suffix in UNIT_SUFFIXES and template(unit) in owned:
                self.stop(unit)
        for link in retired:
            (self.units_dir / link).unlink()
        for name in giving_back:
            if not os.path.lexists(self.units_dir / name):
                copy(self.spec.root / "displaced" / name, self.units_dir / name)
        if retired or giving_back:
            _ = self.run(["systemctl", "daemon-reload"])

        restarted = self.restart(release, restart)
        late = [unit for unit in starts if unit not in timers]  # a socket may need the address of a retired one
        late += [unit for unit in displaced.active if template(unit) in giving_back]
        if late:
            _ = self.run(["systemctl", "start", "--no-block", *late])
        self.log(
            "units",
            "converged",
            release=release and release.name,
            retired=retired,
            given_back=giving_back,
            restart=restart,
            restarted=restarted,
        )

    def restart(self, release: Path | None, restart: Restart) -> bool:
        """Restart `release`'s workers as `restart` says; whether they were restarted."""
        units = self.units(release) if release else None
        workers = units.workers if units and release else ()
        restarted = bool(workers) and (restart == "always" or (restart == "if_down" and self.down(release, workers)))
        for worker in workers if restarted else ():
            # A crash loop of the release being left would have used up the start limit of this one.
            with suppress(CommandFailed):  # fails for a unit systemd has not loaded, which has no count
                _ = self.run(["systemctl", "reset-failed", worker])
            _ = self.run(["systemctl", "restart", worker])
        return restarted

    def config(self, release: Path) -> str:
        """The configuration path a process started from `release` reports."""
        return str(release.resolve() / "config" / self.spec.config_path.name)

    def down(self, release: Path | None, workers: Sequence[str]) -> bool:
        """Whether `if_down` restarts the workers: one is not active, or the release they run is not
        proven to be the one `current` names. Unknown counts as another release: a probe that could
        not run, reported no configuration, or reported one without observing a process (no pid),
        which may be the path `current` names rather than what runs, restarts them. A readiness
        report that fails while they run this release is never a reason."""
        if release is None or any(self.show(unit, "ActiveState")[0] != "active" for unit in workers):
            return True
        try:
            observation = self.spec.health_probe(self.spec.root / "current", self.run)
        except ProbeFailed as failure:
            config = failure.config
        except BaseException:  # A product CLI can exit from inside its probe: which release runs is unknown.
            return True
        else:
            config = observation.config if observation.pid is not None else None
        return config != self.config(release)

    def stop(self, unit: str) -> None:
        """Stop a unit that is leaving, unless it is the one this deploy runs in: that one finishes
        its run and is not started again."""
        state, invocation = self.show(unit, "ActiveState", "InvocationID")
        if state not in ("inactive", "failed") and invocation != os.environ.get("INVOCATION_ID"):
            _ = self.run(["systemctl", "stop", unit])

    def observe(self, release: Path) -> Proof:
        """Prove `release` live now, or raise: every file it ships is linked through `current`; every
        unit it enables, of any type, has its own enablement link, is active and was loaded from the
        release's file; and the probe reports ready on this release and, if it names a process, on a
        worker's. systemctl is-enabled is not asked: it
        answers yes for a template instance whose enablement link is gone."""
        units, links = self.units(release), self.owned()
        current, resolved = self.spec.root / "current", release.resolve()
        for name in sorted(p.name for p in (release / "systemd").iterdir()) if units else ():
            if links.get(name) != str(current / "systemd" / name):
                raise Drift(name, "its link was overwritten, masked or removed")
        pids: set[str] = set()
        invocations: dict[str, str] = {}
        for unit in units.enabled if units else ():
            alias = (f"{resolved}/systemd/{unit}", str(self.units_dir / unit))  # systemd 255, systemd 259
            if not any(Path(k).name == unit if "/" in k else v in alias for k, v in links.items()):
                raise Drift(unit, "no enablement link: its [Install] section names none, or it was removed")
            state, file, reload = self.show(unit, "ActiveState", "FragmentPath", "NeedDaemonReload")
            worker = units is not None and unit in units.workers
            if state != "active":
                raise (Unproven if worker else Drift)(unit, f"is {state}")
            if Path(file).resolve() != resolved / "systemd" / template(unit) or reload != "no":
                raise Drift(unit, "systemd has not loaded this release's unit file")
            if worker:  # only services have a main process
                invocations[unit], pid = self.show(unit, "InvocationID", "MainPID")
                pids.add(pid)
        try:
            observation = self.spec.health_probe(current, self.run)
        except ProbeFailed as failure:  # which release runs is compared before what is not ready
            if failure.config != self.config(release):
                raise Unproven("health-probe", "reports another release than the current one") from failure
            raise
        except BaseException as failure:  # A product CLI can exit from inside its probe.
            raise CommandFailed("health-probe", 1, "") from failure
        if pids and observation.pid is not None and observation.pid not in pids:
            raise Unproven("health-probe", "names a process that is no worker's main process")
        if observation.config != self.config(release):
            raise Unproven("health-probe", "reports another release than the current one")
        return Proof(release.name, links, self.boot_id.read_text().strip(), invocations)

    def prove(self, release: Path) -> None:
        """Record `release` as proven: the same units, enabled by the same links, and the same worker
        invocations before and after the health window."""
        self.sleep(self.spec.health_seconds)
        first = self.observe(release)
        self.sleep(self.spec.health_seconds)
        last = self.observe(release)
        if last != first:
            raise Unproven("units", "a worker restarted or a link changed during the health window")
        last.write(self.spec.root)

    def displace(self, release: Path, unfinished: Displaced) -> Displaced:
        """Save the unit files of another owner that activating `release` will replace. Files an
        unfinished activation still holds stay saved. Giving a file back restores nothing else, so a
        unit is refused, with nothing touched, when it is itself a link, has an alias, or is enabled
        by a link that activating `release` would not leave as it is."""
        saved = self.spec.root / "displaced"
        if not unfinished.files:
            shutil.rmtree(saved, ignore_errors=True)  # left by a run that stopped before its record
        units, owned = self.units(release), self.owned()
        names = [p.name for p in sorted((release / "systemd").iterdir())] if units else []
        files = [name for name in names if name not in owned and os.path.lexists(self.units_dir / name)]
        for name in (*files, *(name for name in unfinished.files if name in names)):
            path = self.units_dir / name
            for link, target in self.links().items():
                if link in owned and ("/" not in link or target != str(path)):
                    continue  # ours
                leads_here = (self.units_dir / link).resolve() == path.resolve()
                kept = "/" in link and target == str(path) and units and Path(link).name in units.enabled
                if leads_here and not kept:
                    raise ValueError(f"{name} belongs to another owner and {link} is a link to it: disable it first")
        active: list[str] = []
        for name in files:
            saved.mkdir(exist_ok=True)
            copy(self.units_dir / name, saved / name)
            enabled = [p for p in self.units_dir.glob("*/*") if p.is_symlink() and Path(os.readlink(p)).name == name]
            for unit in {name, *(p.name for p in enabled)}:
                if "@." not in unit and self.show(unit, "ActiveState")[0] in ("active", "activating", "reloading"):
                    active.append(unit)
        return Displaced(
            tuple(dict.fromkeys((*unfinished.files, *files))), tuple(dict.fromkeys((*unfinished.active, *active)))
        )

    def held(self, release: Path) -> bool:
        """Whether `release` must never be started again: `<root>/held/<release>`, which pruning never
        removes, so a held head pruned from `releases/` is still refused rather than rebuilt."""
        marker = self.spec.root / "held" / release.name
        if (release / ".held").exists() and not marker.exists():  # the legacy marker; its migration goes next
            self.hold(release)
        return marker.exists()

    def hold(self, release: Path) -> None:
        folder = self.spec.root / "held"
        folder.mkdir(exist_ok=True)
        (folder / release.name).touch()
        sync(folder)

    def deferred(self, release: Path) -> Path:
        """`<root>/deferred/<release>`: a target whose record closed as a host fault. It was not shown
        at fault, so it is not held, but activating it again at once would cycle on a flapping host:
        it waits for a newer head or a person's set-aside. Pruning never removes it."""
        return self.spec.root / "deferred" / release.name

    def undefer(self) -> None:
        """Remove every deferred marker, clearing its alert first: a clear is idempotent, a lost one is not."""
        folder = self.spec.root / "deferred"
        for marker in sorted(folder.glob("*")):
            self.notify("deferred_after_host_fault", marker.name, "resolved", clear=True)
            marker.unlink()
            self.log("release", "undeferred", release=marker.name)
        shutil.rmtree(folder, ignore_errors=True)

    def live(self, release: Path | None) -> bool:
        """Whether `release` is observed live now: the evidence a host fault is judged by."""
        if release is None:
            return False
        try:
            _ = self.observe(release)
        except Exception:  # unproven for any reason: not live
            return False
        return True

    def admitted(self, release: Path) -> bool:
        """Run the candidate release's own preflight, if it declares one. A refusal is a finding; it
        writes no record and changes nothing on the host."""
        preflight = self.spec.load_pin(release / "config" / self.spec.config_path.name).preflight
        if preflight is None:
            return True
        refusal, tail = admission(preflight)
        if refusal is None:
            self.log("preflight", "admitted", release=release.name)
            return True
        self.log("preflight", "refused", release=release.name, reason=refusal, tail=tail)
        key = f"preflight_refused:{release.name}"
        self.findings.append(
            {"code": "preflight_refused", "key": key, "detail": refusal, "target": release.name, "tail": tail}
        )
        return False

    def notify(self, code: FindingCode, target: str, action: str, *, clear: bool = False) -> None:
        """Send, or clear, the alert of one failure class for one release. The transport dedupes on
        the identity key. Any failure of the hook is logged by type and becomes a finding."""
        if self.alert is None:
            return
        identity = f"{self.spec.product}-deploy:{code}:{target}"
        try:
            self.alert(code, identity, action, clear)
        except Exception as failure:  # an alert never stops the reconcile or the envelope
            kind = type(failure).__name__
            self.log("alert", "failed", code=code, clear=clear, error=kind)
            self.findings.append(
                {"code": "alert_failed", "key": f"alert_failed:{code}", "detail": f"{kind} sending {code}"}
            )

    def report(self, record: Activation) -> None:
        """A record still open at the end of a run: its typed finding and, once spent, its alert."""
        target, origin = record.target.name, record.origin.name if record.origin else None
        codes: dict[Phase, FindingCode] = {"stuck": "rollback_stuck", "host_fault": "host_fault"}
        code = codes.get(record.phase, "rollback_open")
        detail = {
            "rollback_open": f"rollback of {target[:12]} incomplete after {record.attempts} attempts",
            "rollback_stuck": f"release {target[:12]} and its rollback to {(origin or 'nothing')[:12]} both failed",
            "host_fault": f"the host fails health on {(origin or '')[:12]}, a release live before this activation",
        }[code]
        finding: Finding = {"code": code, "key": f"{code}:{target}", "detail": detail, "target": target}
        finding["origin"], finding["attempts"], finding["since"] = origin, record.attempts, record.started_at
        if self.probe is not None:
            finding["probe"] = self.probe
        self.findings.append(finding)
        actions = {
            "rollback_stuck": f"{detail}; push a fix, or run deploy --set-aside",
            "host_fault": f"{detail}; check memory or slice, proxy and disk, not the release",
        }
        if code in actions:
            self.notify(code, target, actions[code])

    def cleared(self, record: Activation) -> None:
        """Clear the alert a spent record raised: it closed, was superseded or was set aside."""
        if record.phase in SPENT:
            code: FindingCode = "host_fault" if record.phase == "host_fault" else "rollback_stuck"
            self.notify(code, record.target.name, "resolved", clear=True)

    def step(self, name: str, action: Callable[[], object]) -> StepResult:
        try:
            _ = action()
        except Exception as failure:  # whatever failed, the rest is still attempted.
            self.probe = probe_detail(failure) or self.probe
            result = StepResult(name, False, failure_summary(failure))
        else:
            result = StepResult(name, True)
        self.log("restore", "ok" if result.ok else "failed", part=name, error=result.error)
        return result

    def restore(self, record: Activation) -> bool:
        """Put both links back as the record found them and converge on the restored release, proven as
        an activation is, or on nothing after a first install; whether the record closed. Every
        step is attempted even when an earlier one fails, and the links are put back on every run.

        A run is a counted attempt, written before it acts, until `ROLLBACK_LIMIT`; only a counted
        attempt may restart a worker, and only one that is down. At the limit the record waits as
        `host_fault` when its origin was live before, every link step passed and only its health
        failed, else as `stuck`, which holds the target. A spent record is still relinked and
        observed on every run, and closes when its origin is proven again."""
        root, origin, reinstall = self.spec.root, record.origin, record.origin == record.target
        counted = record.phase not in SPENT and record.attempts < ROLLBACK_LIMIT
        if counted:
            record = replace(record, attempts=record.attempts + 1)
            record.write(root)  # before acting: a stop after this write cannot reset the bound
        results = [self.step("previous", lambda: point(root / "previous", record.prior))]
        if origin:
            results.append(self.step("current", lambda: point(root / "current", origin)))
        results.append(self.step("units", lambda: self.converge(origin, record.displaced, "never")))
        if counted and all(result.ok for result in results if result.step == "current"):  # never under a stale link
            results.append(self.step("restart", lambda: self.restart(origin, "if_down")))
        if origin:
            results.append(self.step("health", lambda: self.prove(origin)))
        else:
            results.append(self.step("current", lambda: point(root / "current", None)))
        restored = origin.name if origin else None
        if all(result.ok for result in results):
            if not reinstall and record.phase == "host_fault":
                marker = self.deferred(record.target)
                marker.parent.mkdir(exist_ok=True)
                marker.touch()
                sync(marker.parent)
            elif not reinstall:
                self.hold(record.target)
            self.cleared(record)  # before the close: a clear is idempotent, a lost one is not
            Activation.close(root)
            self.log("rollback", "ok", release=record.target.name, restored=restored, attempts=record.attempts)
            return True
        if record.phase not in SPENT and record.attempts >= ROLLBACK_LIMIT:
            links = all(result.ok for result in results if result.step not in ("restart", "health"))
            fault = origin is not None and record.origin_live_before is True and links
            record = replace(record, phase="host_fault" if fault else "stuck")
            record.write(root)
            if record.phase == "stuck" and not reinstall:
                self.hold(record.target)
        self.log(
            "rollback",
            "incomplete" if record.phase not in SPENT else record.phase,
            release=record.target.name,
            restored=restored,
            attempts=record.attempts,
            errors=[result.error for result in results if not result.ok],
        )
        return False

    def prune(self) -> None:
        """Remove every release and virtualenv the links no longer name; called only with no
        activation record open, so neither side of an activation is ever removed."""
        root = self.spec.root
        keep = {release for release in (linked(root / "current"), linked(root / "previous")) if release}
        for old in (root / "releases").iterdir():
            if old not in keep:
                shutil.rmtree(old)
        # The running deployer still imports from its own, which a recovered run may have left behind.
        venvs = {*((release / "venv").resolve() for release in keep), self.bin.parent.resolve()}
        for old in (root / "venvs").iterdir():
            if old not in venvs:
                shutil.rmtree(old)

    def deploy(self) -> tuple[str, str]:
        """One reconciliation to the fetched head: the envelope status and summary. An open
        activation record is settled first; it never ends the run, and one that cannot be settled is
        superseded by a newer head. The one `ok` is returned only for the head's release observed
        live, installed as it was when it was proven; `main` publishes it as an error when `tend`
        left a problem to report. A record still open at the end is reported."""
        self.findings.clear()
        self.probe = None
        try:
            return self.reconcile()
        finally:
            try:
                left = Activation.read(self.spec.root)
            except UnreadableRecord:  # `main` publishes the action for it
                left = None
            if left is not None:
                self.report(left)

    def reconcile(self) -> tuple[str, str]:
        head = self.fetch()
        root = self.spec.root
        if (unfinished := Activation.read(root)) is not None:
            self.log(
                "activation",
                "recover",
                release=unfinished.target.name,
                started_at=unfinished.started_at,
                origin=unfinished.origin.name if unfinished.origin else None,
                phase=unfinished.phase,
                attempts=unfinished.attempts,
            )
            _ = self.settle(unfinished, resumed=True)
            unfinished = Activation.read(root)
        release = root / "releases" / head
        current = linked(root / "current")
        if self.held(release):
            self.log("release", "held", release=head)
            if current and not unfinished:
                self.tend(current)
            return "error", f"{head[:12]} held after a failed activation{unsettled(unfinished)}"
        if self.deferred(release).exists():  # an open record is kept, as for a held head
            self.log("release", "deferred", release=head)
            if current and not unfinished:
                self.tend(current)
            detail = f"{head[:12]} deferred after a host fault"
            self.findings.append(
                {"code": "deferred_after_host_fault", "key": f"deferred_after_host_fault:{head}", "detail": detail}
            )
            self.notify("deferred_after_host_fault", head, f"{detail}; push a newer commit or set the record aside")
            return "error", f"{detail}{unsettled(unfinished)}"
        if unfinished and unfinished.target == release:
            failed = "could not be reinstalled" if unfinished.origin == release else "failed activation"
            return "error", f"{head[:12]} {failed}{unsettled(unfinished)}"
        if current != release or unfinished:
            if not release.exists():
                self.build(release)
            self.qualify(release)
            if not self.admitted(release):
                return "error", f"{head[:12]} refused by its preflight{unsettled(unfinished)}"
            # A superseding record keeps the replaced record's origin, prior and evidence: the
            # predecessor survives a second failure, and a host known faulty is not observed again.
            record = Activation(
                release,
                unfinished.origin if unfinished else current,
                unfinished.prior if unfinished else linked(root / "previous"),
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                self.displace(release, unfinished.displaced if unfinished else Displaced()),
                origin_live_before=unfinished.origin_live_before if unfinished else self.live(current),
                superseded=unfinished.target if unfinished else None,
            )
            if not self.begin(record, replaces=unfinished):
                left = Activation.read(root)
                return "error", f"{head[:12]} failed activation" + (unsettled(left) if left else " and is held")
        self.tend(release)
        if (left := Activation.read(root)) is not None:
            return "error", f"{head[:12]} could not be reinstalled{unsettled(left)}"
        self.prune()
        self.undefer()  # a newer head runs: a deferred one may be retried
        self.log("release", "running", release=head)
        return "ok", f"{head[:12]} running"

    @property
    def problem(self) -> Path:
        """What a run found wrong and has not yet published, kept until a publish succeeds: the host
        may be well again by the next run, which would otherwise report nothing."""
        return self.spec.root / "problem.txt"

    def tend(self, release: Path) -> None:
        """Prove the current release live and still installed as it was when it was proven. One that
        is not converges again; that, or a worker that restarted since the last run in the same
        boot, is a `problem` to publish even though the host is now well."""
        root, proven, live = self.spec.root, Proof.read(self.spec.root), False
        try:
            seen = self.observe(release)
            live = True
            if proven is None or (proven.release, proven.links) != (release.name, seen.links):
                raise Drift("units", "not installed as last proven")
        except Drift as drift:
            found = failure_summary(drift)
            self.log("units", "drifted", release=release.name, reason=found)
            write_record(self.problem, f"{release.name[:12]} reinstalled after {found}")
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            record = Activation(release, release, linked(root / "previous"), now, origin_live_before=live)
            _ = self.begin(record)
            return
        if seen.boot == proven.boot and seen.invocations != proven.invocations:
            restarted = sorted(set(seen.invocations.items()) - set(proven.invocations.items()))
            units = [unit for unit, _ in restarted]
            self.log("worker", "restarted", release=release.name, units=units)
            write_record(self.problem, f"{release.name[:12]} restarted since the last run: {', '.join(units)}")
        if seen != proven:
            seen.write(root)

    def begin(self, record: Activation, replaces: Activation | None = None) -> bool:
        if replaces is not None:
            self.cleared(replaces)  # before the write: a clear is idempotent, a lost one is not
        record.write(self.spec.root)
        self.log(
            "activation", "begin", release=record.target.name, origin=record.origin.name if record.origin else None
        )
        if replaces is not None:
            self.log("activation", "superseded", **{"from": replaces.target.name, "by": record.target.name})
        return self.settle(record)

    def settle(self, record: Activation, *, resumed: bool = False) -> bool:
        """Carry an open record to a consistent host and report whether its target is active: link
        `previous` to its origin and `current` to its target, converge on it, prove it, then close
        the record. Any failure moves the record to `rolling_back`, which `restore` carries on this
        and later runs; a reinstallation of the current release is restored to itself. An activation
        found open by a later run is redone as a counted attempt, at most `ROLLBACK_LIMIT - 1` times, so
        its rollback always keeps one counted attempt that may restart the worker onto the origin.
        Never the run's result: that is `deploy`'s, against the head it fetched."""
        root, release = self.spec.root, record.target
        reinstall = record.origin == release
        if record.phase == "activating" and not reinstall:
            forward = not resumed or record.attempts < ROLLBACK_LIMIT - 1
            if forward and resumed:
                record = replace(record, attempts=record.attempts + 1)
                record.write(root)
            try:
                if not forward:
                    raise Unproven(release.name, f"activation interrupted {record.attempts} times")
                point(root / "previous", record.origin)
                point(root / "current", release)
                self.log("swap", "ok", release=release.name, previous=record.origin.name if record.origin else None)
                self.converge(release, record.displaced)
                self.prove(release)
            except Exception as failure:  # the one boundary: any failure is rolled back.
                self.probe = probe_detail(failure) or self.probe
                fields = {"probe": self.probe} if probe_detail(failure) else {}
                self.log("activate", "failed", release=release.name, reason=failure_summary(failure), **fields)
                record = replace(record, phase="rolling_back")  # one budget per record
                record.write(root)
                self.log("activation", "rolling_back", release=release.name)
            else:
                Activation.close(root)
                self.log("activate", "ok", release=release.name)
                return True
        return self.restore(record) and reinstall


def main(
    spec: ReleaseSpec,
    *,
    publish: Publish | None = None,
    deployer: Deployer | None = None,
    lock_wait: float = LOCK_WAIT_SECONDS,
    alert: Alert | None = None,
) -> int:
    """Reconcile once under the host deploy lock and publish the result."""
    deployer = deployer or Deployer(spec)
    deployer.alert = alert or deployer.alert
    with deployer.locked(lock_wait) as held:
        if not held:
            deployer.log("lock", "busy", waited_seconds=lock_wait, exit=BUSY)
            return BUSY
        status, summary = "error", "deploy failed"
        try:
            status, summary = deployer.deploy()
        except Exception as failure:  # every failure is published.
            deployer.log("deploy", "failed", reason=failure_summary(failure))
            named = UnreadableRecord.ACTION if isinstance(failure, UnreadableRecord) else type(failure).__name__
            summary = f"deploy failed: {named}"
        finally:
            if status == "ok" and deployer.problem.exists():
                status, summary = "error", deployer.problem.read_text()
            try:
                (publish or publisher(spec, deployer.findings))(status, summary)
            except Exception:
                if status != "ok":
                    write_record(deployer.problem, summary)
                raise
            deployer.problem.unlink(missing_ok=True)
    return 0 if status == "ok" else 1


def set_aside(
    spec: ReleaseSpec,
    *,
    deployer: Deployer | None = None,
    lock_wait: float = LOCK_WAIT_SECONDS,
    alert: Alert | None = None,
) -> int:
    """`deploy --set-aside`: under the deploy lock, move the activation record and the unit files it
    keeps for other owners aside, so the next run reconciles to the head from the current link, and
    clear any release deferred after a host fault."""
    deployer = deployer or Deployer(spec)
    deployer.alert = alert or deployer.alert
    with deployer.locked(lock_wait) as held:
        if not held:
            deployer.log("lock", "busy", waited_seconds=lock_wait, exit=BUSY)
            return BUSY
        root = spec.root
        path = Activation.path(root)
        deployer.undefer()  # a person retries what a host fault deferred
        if not path.exists():
            deployer.log("set-aside", "nothing", reason="no activation record")
            return 0
        try:
            record = Activation.read(root)
        except UnreadableRecord:  # set aside unread: that is the action named for it
            record = None
        if record is not None:
            deployer.cleared(record)  # before the rename: a clear is idempotent, a lost one is not
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        displaced = root / "displaced"
        if displaced.exists():  # first: the next run's `displace` deletes it once no record names it
            _ = displaced.rename(root / f"displaced.aside-{stamp}")
        _ = path.rename(root / f"{path.name}.aside-{stamp}")
        sync(root)
        deployer.log(
            "set-aside",
            "ok",
            release=record.target.name if record else None,
            phase=record.phase if record else None,
            aside=stamp,
        )
        return 0
