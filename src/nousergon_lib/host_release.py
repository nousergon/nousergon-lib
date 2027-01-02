# Adapted from nousergon/praxis (src/praxis/deploy.py and src/praxis/process.py).
# Modified to support multiple products. See NOTICE and LICENSE-praxis.
"""Reconcile a systemd host to its product's configuration and hash-locked release.

A release is named by the Git tree id of the product's folder in the configuration
repository, so a commit that changes only another product's files builds and restarts
nothing. Where that folder leaves the version to the host (`ReleaseSpec.choose`), the chosen one
follows the id, so a failed version stays held until there is a newer one or the folder changes.
Every read of a release goes through its path, never its name: a release that
an earlier version named by commit still runs and is still rolled back to.

One path, `Deployer.converge`, installs, upgrades, repairs, rolls back and recovers. It brings
the unit directory to what one release declares, whatever state it finds, so it can be rerun
after a stop at any step. The activation record is written before it starts and is closed only
once the release is proven; an open record always runs the whole path again. What to retire is
read from the links on the host, never from another release's configuration, and what
`[Install]` means is left to `systemctl enable`.

As with deb-systemd-invoke and Ansible handlers, a changed timer is restarted without
interpreting its schedule. Its job must tolerate an extra run because a restart can fire
it immediately for a missed run with `Persistent=true` or an elapsed `OnBootSec=` (systemd.timer(5)).

Every open record is bounded, as a Kubernetes rollout is by `progressDeadlineSeconds` and a
systemd unit by `StartLimitBurst`: a rollback or reinstall relinks on every run, but restarts a
worker only when it is down, and only for `ROLLBACK_LIMIT` counted attempts. The record then
waits as `stuck` or, when a release proven live minutes earlier now fails the same check,
`host_fault`, and alarms on its own until it is resolved, superseded by a newer head or set aside.

A candidate is proven in two phases, as Kubernetes separates `progressDeadlineSeconds` from
`minReadySeconds`: readiness is observed at once and retried until `health_seconds` have elapsed,
then the ready workers are soaked for `soak_seconds` (the same `health_seconds` when unset), and
must still be the same process with the same links. Readiness that arrives within its deadline is
not rolled back for having been slow. Every later run gives a program that runs the same
`health_seconds` to answer, as Kubernetes' `failureThreshold` lets a probe fail more than once; a stopped
worker or a changed unit is repaired at once, and a watched release (below) is judged at once.

A release that goes bad after it was proven is watched for the time its configuration names
(`Watch`): when two runs in a row end with its workers or its health
bad, the release before it comes back, and the bad
one is held, as after a failed activation.

The deployer never replaces a unit that it did not make, wherever systemd loads it from: it changes
nothing, and the run says which unit to move away (it is in one of the directories that
`systemd-analyze unit-paths` prints). So a product whose units another deployer
installed is moved once by hand, after that deployer has stopped installing them:

    systemctl stop UNIT... && systemctl disable UNIT...
    mv /etc/systemd/system/UNIT /some/folder/        # for each that is still there

Then run this deployer once. To go back, do the same with every unit of this product, its deploy
timer first, move the old files back, and enable and start them.
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib
import json
import math
import operator
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Final, Literal, NamedTuple, Protocol, TypedDict, cast, get_args

from pydantic import TypeAdapter
from typing_extensions import Required

from nousergon_lib import deploy_idle, fleet_check_result
from nousergon_lib.fleet_check_result import (
    RESEARCH_BUCKET,
    failure_location,
    key_for,
)

INTERVAL_MINUTES: Final = 90
LOCK_WAIT_SECONDS: Final = 3600.0
#: A backstop for one `prepare` command that hangs; timeout(1) then exits 124.
PREPARE_SECONDS: Final = 600
#: Counted attempts an open record gets to restore its origin before it waits as stuck or
#: host_fault. A backstop: a normal rollback finishes on its first.
ROLLBACK_LIMIT: Final = 3
#: Runs in a row that must end with a watched release unhealthy before it is rolled back.
WATCH_LIMIT: Final = 2
#: Notes kept while nothing can be published, the newest. A backstop: weeks of runs that each find something new.
MAX_NOTES: Final = 1000
#: The longest an operator may let an admission check run before activation; timeout(1) then exits 124.
PREFLIGHT_SECONDS_MAX: Final = 600
#: A failed command's stdout is kept up to this size, unlogged, for a product probe to read.
STDOUT_KEPT_CHARS: Final = 65536
Phase = Literal["activating", "rolling_back", "stuck", "host_fault"]
#: The phases of a record that has used every counted attempt: no run restarts anything for it.
SPENT: Final[frozenset[Phase]] = frozenset({"stuck", "host_fault"})
#: How `Deployer.converge` treats the workers: a forward activation restarts them, or reloads them
#: when the release says they can take it in place (`ReleasePin.reload`), a restore or reinstall
#: restarts them only when they are down, and a spent record never.
Restart = Literal["always", "reload", "if_down", "never"]
#: How long `timeout` waits after its TERM before it kills a reload's command; inside the deadline.
RELOAD_KILL_GRACE_SECONDS: Final = 10
#: How often a reload's confirmation is looked for.
RELOAD_POLL_SECONDS: Final = 5.0
FindingCode = Literal[
    "rollback_open", "rollback_stuck", "host_fault", "preflight_refused", "deferred_after_host_fault", "alert_failed"
]
#: `(code, identity_key, action, clear)`: raise, or with `clear` resolve, the alert of one failure class.
Alert = Callable[[FindingCode, str, str, bool], None]
BUSY: Final = 75
Run = Callable[[Sequence[str]], str]
Publish = Callable[[str, str], None]
#: The unit types a product may install (systemd.unit(5)); device, scope and snapshot have no files,
#: and slices, mounts, automounts and swaps are left out because systemd makes units of those names
#: by itself.
UNIT_SUFFIXES: Final = frozenset({".service", ".socket", ".timer", ".target", ".path"})
#: A unit file's section headers (systemd.syntax(7)).
SECTION: Final = re.compile(r"^[ \t]*\[([^\]\n]*)\][ \t]*$", re.MULTILINE)
#: The settings that make another unit start this one.
STARTED_BY: Final = re.compile(r"^[ \t]*(WantedBy|RequiredBy|UpheldBy)[ \t]*=[ \t]*\S", re.MULTILINE)
#: The settings with which a unit file installs or enables names other than its own. systemd expands,
#: unquotes and joins their lines, so they are refused, not read: any line that begins with the word is.
#: A line ends at a NUL too; `read_text` has made a line end of every carriage return.
NAMING: Final = re.compile(r"(?:^|\0)[^\w#;\n\0]*(Alias|Also)\b", re.MULTILINE)
#: A unit name that systemctl takes as it is written; it escapes any other character.
UNIT_NAME: Final = re.compile(r"[A-Za-z0-9:_.\\@-]+")
#: CloudWatch's static comparisons that a 0 can breach and a 1 not.
COMPARISONS: Final[Mapping[object, Callable[[float, float], bool]]] = {
    "LessThanThreshold": operator.lt,
    "LessThanOrEqualToThreshold": operator.le,
}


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

    def place(self, unit: str) -> str:
        """Where the configuration declares `unit`, counted from 0: only a name to move away is quoted."""
        return f"workers[{self.workers.index(unit)}]" if unit in self.workers else f"enable[{self.enable.index(unit)}]"

    def check(self, folder: Path, *, staged: bool = False) -> None:
        """Refuse a folder that holds anything but unit files, that lacks a declared unit, or that
        ships a unit with an `[Install]` section and does not declare it: it would be linked, never
        started, and the run would still report ok. A unit meant to stay off is not shipped, and a
        release meant to run nothing is staged. A declared unit that nothing starts at boot is refused."""
        files = {path.name: path for path in sorted(folder.iterdir())}
        for number, path in enumerate(files.values()):
            if path.suffix not in UNIT_SUFFIXES or not path.is_file():
                raise Refused(f"units: entry {number} by name is not a unit file")
            if template(path.name) != path.name:
                raise Refused(f"units: entry {number} by name is an explicit instance: ship its template")
            if found := NAMING.search(text := path.read_text(errors="replace")):
                line = text.count("\n", 0, found.start(1)) + 1
                raise Refused(f"units: entry {number} by name has {found[1]}= on line {line}, which is not supported")
        if len(set(self.enabled)) != len(self.enabled):
            raise Refused("a unit is declared twice")
        if any(Path(unit).suffix != ".service" for unit in self.workers):
            raise Refused("workers takes services only")
        if any(Path(unit).suffix not in (".timer", ".path", ".socket") for unit in self.enable):
            raise Refused("enable takes timers, paths and sockets only: a service belongs in workers")
        for unit in self.enabled:
            if "@." in unit or template(unit) not in files:
                raise Refused(f"{self.place(unit)} is not shipped, or is a template without an instance")
            if not UNIT_NAME.fullmatch(unit):
                raise Refused(f"{self.place(unit)} is not a name that systemctl takes as it is written")
            if not STARTED_BY.search(install_section(files[template(unit)]) or ""):
                raise Refused(f"{self.place(unit)} is started by no other unit at boot")
        if staged:
            return
        declared = {template(unit) for unit in self.enabled}
        for number, (name, path) in enumerate(files.items()):
            if name not in declared and install_section(path) is not None:
                raise Refused(f"units: entry {number} by name has [Install] but is not declared, so would never start")


def install_section(file: Path) -> str | None:
    """The settings of a unit file's `[Install]` sections, or None when it has none."""
    parts = SECTION.split(file.read_text(errors="replace"))
    bodies = [body for name, body in zip(parts[1::2], parts[2::2]) if name == "Install"]
    return "".join(bodies) if bodies else None


def template(unit: str) -> str:
    """The unit file an instance is started from; any other unit is its own."""
    return re.sub(r"@.+(?=\.)", "@", unit)


def worker_files(folder: Path, workers: Sequence[str]) -> dict[str, bytes]:
    """What systemd makes `workers` from, by path in the unit `folder`: each one's own file, or the
    template of an instance, and the files of its drop-in folder (`NAME.d`, systemd.unit(5))."""
    names = {name for unit in workers for name in (unit, template(unit))}
    files = [file for entry in folder.iterdir() if entry.name in names or entry.name.removesuffix(".d") in names
             for file in (entry.iterdir() if entry.is_dir() else [entry])]
    return {str(file.relative_to(folder)): file.read_bytes() for file in files}


@dataclass(frozen=True)
class Reload:
    """How a release that the running workers can take in place is activated: `systemctl reload`
    (their units' `ExecReload`, as nginx and PostgreSQL reload) instead of a restart, so no worker
    drains. `check` exits 0 when the running release, whose configuration file replaces `{origin}` in
    it, may be reloaded to this one; the deployer asks only when both share the virtualenv and the
    files that the workers' units are made of (`worker_files`). A change to any other unit, such as
    the timer of a side job, takes effect without the workers. A reload is confirmed when the health report names this release's configuration,
    within `seconds`, before the health window starts; a refusal or no confirmation rolls it back.
    A reloaded worker may finish its work in hand from the release it started on, so `in_use`, when
    given, prints the release directories the running workers still read, one per line, and prune
    keeps them; one that fails keeps every release for that run."""

    check: tuple[str, ...]
    seconds: int
    in_use: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Preflight:
    """An operator's admission check for a candidate release, run after it is qualified and before
    its activation record is written, as Kubernetes admission refuses a pod before it is scheduled.
    Its exit status alone decides: 0 admits; any other, a timeout or a failure to start refuses."""

    argv: tuple[str, ...]
    timeout_seconds: int

    def __post_init__(self) -> None:
        if not self.argv:
            raise Refused("a preflight needs a command")
        if not 1 <= self.timeout_seconds <= PREFLIGHT_SECONDS_MAX:
            raise Refused(f"preflight_timeout_seconds must be between 1 and {PREFLIGHT_SECONDS_MAX}")


#: The GitHub release tag a version is published under.
GITHUB_RELEASE_TAG_TEMPLATE: Final = "v{version}"
#: GitHub release downloads for a `nousergon/<package>` repository at that tag.
GITHUB_RELEASE_URL_TEMPLATE: Final = (
    "https://github.com/nousergon/{package}/releases/download/" + GITHUB_RELEASE_TAG_TEMPLATE + "/{asset}"
)


@dataclass(frozen=True, kw_only=True)
class ReleasePin:
    """What one configuration commit installs and how, read from that commit's own configuration:
    the deployer that is running was installed by an earlier one.

    The hash lock already names the packaged release and all its dependencies. It is a release
    asset, whose URL template takes `{version}`, `{package}` and `{asset}` and defaults to the
    GitHub release download that the release channel publishes to, or `lock_path`, a file in the
    fetched configuration checkout, relative to its root.

    A staged release is rendered under the deploy root and qualified, but its units are never
    linked into systemd: during a strangler cutover another deployer still owns them. Staging a
    release that was live removes its units, its own deploy timer included, so one bootstrap run
    brings it back. Because the flag is read from each release's configuration, the commit that
    clears it is the one that installs the units.
    """

    version: str
    lock_sha256: str
    units: Units
    python: str
    #: Who runs the qualification commands.
    user: str
    group: str
    home: Path
    health_seconds: float
    #: How long the ready workers are soaked before proof; None uses `health_seconds`.
    soak_seconds: float | None = None
    #: How long after its activation the release is watched (`Watch`); 0: it is only reported.
    watch_seconds: float = 0
    package: str = ""
    lock_asset: str = ""
    release_url_template: str = GITHUB_RELEASE_URL_TEMPLATE
    lock_path: Path | None = None
    #: Commands, run as root, that finish the virtualenv; `{venv}` in them is its final path.
    prepare: tuple[tuple[str, ...], ...] = ()
    staged: bool = False
    #: Read from the candidate release's own configuration, never the running one's.
    preflight: Preflight | None = None
    reload: Reload | None = None


def release_asset_url(template: str, package: str, version: str, asset: str) -> str:
    """Where a release's asset is served: a URL template filled in. The release channel writes the
    packaged wheel's lock line with it and the deployer fetches the lock with it, so both build the
    address one way; `GITHUB_RELEASE_URL_TEMPLATE` is the template unless a pin names another."""
    return template.format(package=package, version=version, asset=asset)


@dataclass(frozen=True)
class HealthObservation:
    """A successful product readiness probe's process ID, None when the probe names no process,
    and its resolved configuration path."""

    pid: str | None
    config: str | None


@dataclass(frozen=True, kw_only=True)
class ReleaseSpec:
    """The facts about a product and its host that no release changes, and what reads a release.

    `load_pin` is called on the fetched configuration and on each release's own copy of it. The
    renderer runs with the staged release's tools and writes into its systemd directory.
    Qualification returns commands to run as the service user; when it is asked for a rehearsal, it
    leaves out those that change anything outside this host. The probe uses the current
    configuration and reports the process and exact config path it observed ready; anything it
    raises is a failed health check, which rolls an activation back.

    The configuration checkout is `<root>/source`: it is this product's own, so no other
    product's deploy can move it between the fetch and the build.

    The optional credential callback receives the running interpreter's bin dir
    and returns a Git credential-helper value. It can prepare scoped credentials
    before returning.
    """

    product: str
    root: Path
    source_repo: str
    config_path: Path
    load_pin: Callable[[Path], ReleasePin]
    render_units: Callable[[Path, Path, Run], None]
    qualify_argv: Callable[[Path, bool], Sequence[Sequence[str]]]
    health_probe: Callable[[Path, Run], HealthObservation]
    metric_namespace: str
    metric_region: str
    source_branch: str = "main"
    credential_helper: Callable[[Path], str] | None = None
    #: Called on the fetched configuration, with the current release. When that configuration leaves the version to the
    #: host, it returns the one it chose and the text of the same file with that version in it; otherwise None.
    choose: Callable[[Path, Path | None, Run], Choice | None] | None = None

    def __post_init__(self) -> None:
        # systemctl links to resolved paths, and the links of a root that is a symlink must match them.
        object.__setattr__(self, "root", self.root.resolve())

    @property
    def checkout(self) -> Path:
        return self.root / "source"

    def pin(self, release: Path) -> ReleasePin:
        return self.load_pin(release / "config" / self.config_path.name)


class Choice(NamedTuple):
    """A version that the host chose. A release's own copy of the configuration gets `text`, so it always names one
    version. The fetched file is only read."""

    version: str
    text: str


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
    page on the contract's metric going missing or on one failed run, one line each, never quoting
    the alarm; empty when it does. It must watch the metric, treat missing data as breaching, breach
    on a 0 and not on a good run's 1, look at more than one run interval, and have actions enabled
    with a target. How often a product runs is its own timer's fact, so many runs can share a period:
    only the minimum of one period shows every failure among them. The contract declares no recovery
    notice, so `OKActions` is free. A key the definition lacks is a mismatch, never a pass."""
    expected = {
        "MetricName": declared["metric"]["name"],
        "Namespace": declared["metric"]["namespace"],
        "TreatMissingData": "breaching",
        "Statistic": "Minimum",
        "EvaluationPeriods": 1,
    }
    problems = [f"{key}: not {value!r}" for key, value in expected.items() if alarm.get(key) != value]
    if alarm.get("ActionsEnabled") is not True:  # a disabled alarm changes state and pages nobody
        problems.append("ActionsEnabled: not True")
    actions = alarm.get("AlarmActions")
    if not (
        isinstance(actions, list)
        and actions
        and all(isinstance(target, str) and target for target in cast(list[object], actions))
    ):
        problems.append("AlarmActions: not a list of at least one target")
    compare, threshold = alarm.get("ComparisonOperator"), alarm.get("Threshold")
    breaches = COMPARISONS.get(compare) if isinstance(compare, str) else None
    if (
        breaches is None
        or not isinstance(threshold, (int, float))
        or not breaches(0, threshold)
        or breaches(1, threshold)
    ):
        problems.append("condition: does not breach on 0 and not on 1")
    period, interval = alarm.get("Period"), declared["interval_minutes"] * 60
    if not isinstance(period, int) or period <= interval:
        problems.append(f"Period: not over {interval}; a healthy run would page")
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


class Refused(ValueError):
    """A refusal in this package's own words: they name a section, a position in it (counted from 0)
    or an exit status, and never quote a value, a name or an output that comes from elsewhere."""


class CommandFailed(RuntimeError):
    """A host command that exited with `returncode`. Raw output is never logged or published:
    it can hold anything. `stdout` is kept for a product probe. The qualification exception is
    structured records with string step/outcome fields: only their last five are logged, nested
    under `line`, never published. Producers must keep these diagnostic records safe to log."""

    def __init__(
        self, returncode: int, *, stdout: str = "", structured_lines: Sequence[dict[str, object]] = ()
    ) -> None:
        self.returncode, self.stdout = returncode, stdout
        self.structured_lines = list(structured_lines)
        super().__init__(f"exited {returncode}")


class Unproven(Refused):
    """The host is not in the state the release requires."""


class Drift(Unproven):
    """A unit is not installed as the release installs it: converging again repairs it."""


class Stopped(Unproven):
    """A worker of the current release is stopped (`inactive` or `failed`). `Restart=` never undoes a
    stop job, such as the one a `Requires=` dependency's stop or restart sends, so the deploy starts it
    as it repairs drift: a reinstall whose counted attempts restart only a worker that is down."""


class ProbeFailed(Refused):
    """A readiness probe that ran and reported not ready, raised by a product's `health_probe` in
    the product's own words (which of its probe's places failed, never what it printed).

    `config` is the configuration path the running process reports, None when it reported none: it
    tells a worker that runs the current release but is not ready from one still running another.
    It is compared, never logged."""

    def __init__(self, message: str, config: str | None = None) -> None:
        super().__init__(message)
        self.config = config


def reason(failure: BaseException) -> str:
    """What is logged and published of a failure: this package's own words, or its type and location."""
    if isinstance(failure, Refused):
        return str(failure)
    location = failure_location(failure)
    return f"{location} exited {failure.returncode}" if isinstance(failure, CommandFailed) else location


def run_command(argv: Sequence[str], *, show_failure: bool = False) -> str:
    """A command's stdout; a non-zero exit raises `CommandFailed`. `show_failure` prints what it said
    first, which no run on a host may do."""
    done = subprocess.run(list(argv), capture_output=True, text=True, check=False)
    if done.returncode:
        if show_failure:
            print(done.stdout + done.stderr, file=sys.stderr)
        structured_lines: list[dict[str, object]] = []
        for stream in (done.stdout, done.stderr):
            for line in stream.splitlines():
                try:
                    record = cast(object, json.loads(line))
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict):
                    fields = cast(dict[str, object], record)
                    if isinstance(fields.get("step"), str) and isinstance(fields.get("outcome"), str):
                        structured_lines.append(fields)
        raise CommandFailed(
            done.returncode, stdout=done.stdout[:STDOUT_KEPT_CHARS], structured_lines=structured_lines
        )
    return done.stdout.strip()


class _CloudWatch(Protocol):
    def put_metric_data(self, *, Namespace: str, MetricData: list[dict[str, str | int]]) -> object: ...


class _Boto3(Protocol):
    def client(self, service_name: str, *, region_name: str) -> _CloudWatch: ...


class Finding(TypedDict, total=False):
    """One typed envelope finding, in this package's own words. `key` and `detail` are what the
    console shows; `code` is the class an alert and a console row branch on."""

    code: Required[FindingCode]
    key: Required[str]
    detail: Required[str]
    target: str
    origin: str | None
    attempts: int
    since: str


def publisher(
    spec: ReleaseSpec, findings: Sequence[Finding] = (), *, deployer: Deployer | None = None
) -> Publish:
    """Publish the envelope, with the run's typed findings as they stand when it is sent, and a
    binary deploy-ok metric for each deploy result. Both are tried; it raises unless both were stored."""
    declared = contract(spec.product, spec.metric_namespace)
    if deployer is not None:
        findings = deployer.findings

    def publish(status: str, summary: str) -> None:
        envelope = fleet_check_result.build(
            check_id=declared["component_id"],
            label=f"{spec.product.title()} deploy",
            status=status,
            summary=summary,
            cadence_minutes=declared["interval_minutes"],
            findings=[dict(finding) for finding in findings],
        )
        # Activation and rollback replace the symlink. Refreshing installed.json after a
        # worker restart leaves the link's own timestamp alone.
        current = spec.root / "current"
        with suppress(OSError, ValueError, RuntimeError):
            proof = Proof.read(spec.root)
            release = linked(current)
            if (
                proof
                and release
                and (deployer is None or deployer.observed == proof)
                and release.name == proof.release
                and release.parent == (spec.root / "releases").resolve()
                and Activation.read(spec.root) is None
            ):
                pin = spec.pin(release)
                if pin.package.strip() and pin.version.strip():
                    since = datetime.fromtimestamp(current.lstat().st_mtime, timezone.utc)
                    envelope.update(
                        release={"package": pin.package, "version": pin.version, "lock_sha256": pin.lock_sha256},
                        live_since=since.isoformat()
                    )
        stored = fleet_check_result.emit(envelope)
        boto3 = cast(_Boto3, importlib.import_module("boto3"))
        _ = boto3.client("cloudwatch", region_name=spec.metric_region).put_metric_data(
            Namespace=declared["metric"]["namespace"],
            MetricData=[
                {
                    "MetricName": declared["metric"]["name"],
                    "Value": int(status == "ok" and stored is not None),
                    "Unit": "Count",
                }
            ],
        )
        if stored is None:
            raise Refused("the check result was not stored")

    return publish


def write_units(directory: Path, units: Mapping[str, str]) -> None:
    """Write the product's rendered systemd units for its render CLI."""
    directory.mkdir(parents=True, exist_ok=True)
    for unit, body in units.items():
        _ = (directory / unit).write_text(body)


def point(link: Path, target: Path | None) -> None:
    """Point `link` at `target`, or remove it without one, atomically and durably: a rename over the
    old link, then the directory synced so the change survives a power loss."""
    if target is None:
        link.unlink(missing_ok=True)
    else:
        staged = link.with_name(link.name + ".new")
        staged.unlink(missing_ok=True)
        staged.symlink_to(target)
        _ = staged.replace(link)
    sync(link.parent)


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
    phase: Phase = "activating"
    attempts: int = 0
    origin_live_before: bool | None = None
    superseded: Path | None = None

    def timer_changed(self, release: Path, unit: str) -> bool:
        """Compare with either release that could still be loaded, including on rollback."""
        other = self.origin if release == self.target else self.target
        name = template(unit)
        current = (release / "systemd" / name).read_bytes()
        for prior in (other, self.superseded):
            if prior is None:
                continue
            try:
                previous = (prior / "systemd" / name).read_bytes()
            except FileNotFoundError:
                continue  # a new timer
            if previous != current:
                return True
        return False

    @staticmethod
    def path(root: Path) -> Path:
        return root / "activation.json"

    @classmethod
    def read(cls, root: Path) -> Activation | None:
        """The open record, or None. No run guesses what an unreadable one said."""
        try:
            data = cast(object, json.loads(cls.path(root).read_bytes()))
            if not isinstance(data, dict):
                raise ValueError
            data = cast(dict[str, object], data)
            if frozenset(data) == PRAXIS_RECORD:
                # Written by Praxis's own deployer, which this one replaced (praxis/src/praxis/deploy.py
                # before host_deploy); a host stopped mid-activation in the cutover holds one, which only
                # `Deployer.settle_replaced` acts on and never rewrites. The same fields under its names,
                # and the same `.held` marker. Deleted with that marker's migration, once no Praxis host
                # predates the cutover.
                data = {
                    "target": data["to"],
                    "origin": data["from"],
                    "prior": data["previous"],
                    "started_at": data["started_at"],
                }
            if not BOUNDED.intersection(data) and isinstance(target := data.get("target"), str):
                # Written before the record was bounded. The legacy `<release>/.held` marked a failed
                # activation; deleted with that marker's migration.
                held = (Path(target) / ".held").exists()
                data |= {"phase": "rolling_back" if held else "activating", "attempts": 0}
                data |= {"origin_live_before": None, "superseded": None}
            attempts, live = data.get("attempts"), data.get("origin_live_before")
            if type(attempts) is not int or attempts < 0 or not (live is None or type(live) is bool):
                raise ValueError  # pydantic would read "1" as a count and 1 as true
            record = TypeAdapter(cls).validate_python(data)
            if data != json.loads(record.text()):  # a field missing, filled in from a default
                raise ValueError
            return record
        except FileNotFoundError:
            return None
        except ValueError:
            raise Refused("activation.json is unreadable; run deploy --set-aside, then deploy again") from None

    @classmethod
    def replaced(cls, root: Path) -> bool:
        """Whether the open record is the replaced deployer's (`PRAXIS_RECORD`): read, never rewritten."""
        with suppress(OSError, ValueError):
            data = cast(object, json.loads(cls.path(root).read_bytes()))
            return isinstance(data, dict) and frozenset(cast(dict[str, object], data)) == PRAXIS_RECORD
        return False

    def write(self, root: Path) -> None:
        write_record(self.path(root), self.text())

    def text(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, default=str)

    @classmethod
    def close(cls, root: Path) -> None:
        cls.path(root).unlink()
        sync(root)


@dataclass(frozen=True)
class Watch:
    """What an activation that was proven leaves behind, until `until`: the release that one replaced, and how
    many runs in a row ended with the new one unhealthy. Only a release that was live, and that installs units, is worth
    going back to: there is no watch after a fix of a broken release, a first install or a staged release."""

    release: str
    origin: str
    until: float
    failed: int = 0

    @staticmethod
    def path(root: Path) -> Path:
        return root / "watch.json"

    @classmethod
    def read(cls, root: Path, release: Path) -> Watch | None:
        """The watch on `release`, if one is open. Without a file that reads, nothing is rolled back."""
        try:
            watch = TypeAdapter(cls).validate_json(cls.path(root).read_bytes())
        except (FileNotFoundError, ValueError):
            return None
        return watch if watch.release == release.name and time.time() < watch.until else None

    def write(self, root: Path) -> None:
        write_record(self.path(root), json.dumps(asdict(self), sort_keys=True))


#: The record's fields that bound it; a record with none of them was written before they existed.
BOUNDED: Final = frozenset({"phase", "attempts", "origin_live_before", "superseded"})
#: The fields of the activation record of Praxis's own deployer, which this one replaced.
PRAXIS_RECORD: Final = frozenset({"from", "to", "previous", "started_at"})


def unsettled(record: Activation | None, problem: str | None) -> str:
    """What a run's summary says of a record still open at its end, and why its last step failed."""
    if record is None:
        return ""
    state = {"stuck": "rollback stuck", "host_fault": "host fault"}.get(record.phase, "rollback incomplete")
    return f"; {state}: {problem}" if problem else f"; {state}"


def short(release: str) -> str:
    """A release's name for people: the start of its folder's id and, where the host chose it, the version."""
    folder, _, version = release.partition("-")
    return f"{folder[:12]} ({version})" if version else folder[:12]


def linked(link: Path) -> Path | None:
    return link.resolve() if link.is_symlink() else None


def download(url: str) -> bytes:
    if not url.startswith("https://"):
        raise Refused("release assets require HTTPS")
    with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310 -- HTTPS checked above.
        return bytes(response.read())


@contextmanager
def deploy_lock(root: Path, *, shared: bool = True, wait: float = LOCK_WAIT_SECONDS) -> Generator[bool]:
    """Hold the deploy lock of the product under `root`, released when the process ends however it
    ends; yields False when it stayed taken for `wait` seconds. A job that holds it shared, which
    needs only to read the file, keeps the release it runs from in place: the deployer waits."""
    with (root / ".deploy.lock").open("r" if shared else "a") as handle:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(handle, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
            except BlockingIOError:
                if time.monotonic() < deadline:
                    time.sleep(1)
                    continue
                yield False
                return
            yield True
            return


@dataclass
class Deployer:
    spec: ReleaseSpec
    run: Run = run_command
    units_dir: Path = Path("/etc/systemd/system")
    sleep: Callable[[float], None] = time.sleep
    #: Elapsed time for deadlines (`reload`); with `sleep`, what a test replaces.
    clock: Callable[[], float] = time.monotonic
    fetch_url: Callable[[str], bytes] = download
    boot_id: Path = Path("/proc/sys/kernel/random/boot_id")
    #: The running release's credential helper lives next to the interpreter.
    bin: Path = field(default_factory=lambda: Path(sys.executable).parent)
    #: Raises and clears the alert of one failure class; None sends none. It never stops a run.
    alert: Alert | None = None
    run_id: str = field(init=False)
    #: An earlier installation proof cannot speak for a failed or skipped observation this run.
    observed: Proof | None = field(init=False, default=None)
    #: This run's typed envelope findings.
    findings: list[Finding] = field(init=False, default_factory=list)
    #: What this run found wrong or repaired (`note`).
    notes: list[str] = field(init=False, default_factory=list)
    #: The files of notes that `pending` has read, so the next publication tells them.
    told: list[Path] = field(init=False, default_factory=list)

    def __post_init__(self) -> None:
        self.run_id = f"{self.spec.product}-deploy:" + time.strftime("%Y-%m-%dT%H:%M:%SZ")

    def locked(self, wait: float = LOCK_WAIT_SECONDS) -> AbstractContextManager[bool]:
        """The host's deploy lock, held exclusively: nothing on the host changes without it."""
        self.spec.root.mkdir(parents=True, exist_ok=True)
        return deploy_lock(self.spec.root, shared=False, wait=wait)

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

    def lock(self, pin: ReleasePin) -> bytes:
        """The pinned lock, from the fetched checkout or the release asset."""
        if pin.lock_path is not None:
            lock = (self.spec.checkout / pin.lock_path).read_bytes()
        else:
            url = release_asset_url(pin.release_url_template, pin.package, pin.version, pin.lock_asset)
            lock = self.fetch_url(url)
        if hashlib.sha256(lock).hexdigest() != pin.lock_sha256:
            raise Refused("the lock does not match the pinned lock_sha256")
        return lock

    def install(self, python: str, target: Path, lock: bytes) -> None:
        """Make the virtualenv at `target` with `python` and install the pinned lock into it, so that the
        lock is the whole truth: every requirement is pinned, hashed and installed without its
        dependencies. The lock is written into `target` first, and stays there afterwards. pip keeps no copy
        of what it downloads: each release is installed once, and the copies would stay for good."""
        _ = self.run([python, "-m", "venv", str(target)])
        file = target / "host.lock"
        _ = file.write_bytes(lock)
        _ = self.run([str(target / "bin/pip"), "install", "--no-cache-dir", "--no-deps", "--require-hashes", "-r", str(file)])

    def venv(self, pin: ReleasePin) -> Path:
        """The virtualenv of the pinned lock, Python and `prepare` commands, built in place once (each
        script's shebang names its directory). One left unfinished is built again from nothing."""
        identity = hashlib.sha256(json.dumps([pin.lock_sha256, pin.python, pin.prepare]).encode()).hexdigest()
        target = self.spec.root / "venvs" / identity[:16]
        if not (target / ".complete").exists():
            shutil.rmtree(target, ignore_errors=True)
            self.install(pin.python, target, self.lock(pin))
            for number, argv in enumerate(pin.prepare):
                command = [part.replace("{venv}", str(target)) for part in argv]
                try:
                    _ = self.run(["timeout", "--kill-after=10", str(PREPARE_SECONDS), *command])
                except CommandFailed as failure:
                    raise Refused(f"prepare[{number}] exited {failure.returncode}") from None
            (target / ".complete").touch()
            self.log("venv", "built", venv=target.name)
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
            raise Refused("the product's folder is reached through a symlink")  # its id is not its content's
        commit, release = (
            self.run(["git", "-C", repo, "rev-parse", name]) for name in ("HEAD", f"HEAD:{folder.as_posix()}")
        )
        if not re.fullmatch(r"[0-9a-f]{40,64}", commit) or not re.fullmatch(r"[0-9a-f]{40,64}", release):
            raise Refused("git names no commit or folder id")
        self.log("fetch", "ok", commit=commit, release=release)
        return release

    def choose(self, head: str) -> tuple[str, Choice | None]:
        """The id of the release to run for the fetched `head`, and what the host chose for it, if the configuration
        leaves the version to the host: then the id ends with it."""
        if self.spec.choose is None:
            return head, None
        config = self.spec.checkout / self.spec.config_path
        choice = self.spec.choose(config, linked(self.spec.root / "current"), self.run)
        if choice is None:
            return head, None
        self.log("choose", "ok", version=choice.version)
        return f"{head}-{choice.version}", choice

    def build(self, release: Path, choice: Choice | None = None) -> None:
        """Stage configuration and units with the release's own tooling. The lock must install the version that the
        configuration names, because that is the one that is published as live."""
        config = self.spec.checkout / self.spec.config_path
        folder = config.parent.resolve()
        for number, path in enumerate(sorted(folder.rglob("*"))):  # copied content the folder's tree id would not cover
            if path.is_symlink() and not path.resolve().is_relative_to(folder):
                raise Refused(f"entry {number} by path of the product's folder links outside it")
        staged = release.with_name(release.name + ".new")
        shutil.rmtree(staged, ignore_errors=True)
        _ = shutil.copytree(config.parent, staged / "config")
        own = staged / "config" / config.name
        if choice:
            _ = own.write_text(choice.text, encoding="utf-8")
        pin = self.spec.load_pin(own)
        if choice and pin.version != choice.version:
            raise Refused("the configuration does not take the chosen version")
        (staged / "venv").symlink_to(self.venv(pin))
        if pin.package:
            read = "import importlib.metadata as m, sys; print(m.version(sys.argv[1]))"
            if self.run([str(staged / "venv/bin/python"), "-I", "-c", read, pin.package]) != pin.version:
                raise Refused("the lock installs another version of deploy.package than deploy.release.version")
        self.spec.render_units(staged, staged / "systemd", self.run)
        units = self.units(staged)
        (units or Units()).check(staged / "systemd", staged=units is None)
        _ = staged.rename(release)

    def qualify(self, release: Path, *, rehearsal: bool = False) -> None:
        """Qualify the release as the worker who will run it."""
        pin = self.pin(release)
        worker = ["setpriv", f"--reuid={pin.user}", f"--regid={pin.group}", "--init-groups", "env", f"HOME={pin.home}"]
        for number, argv in enumerate(self.spec.qualify_argv(release, rehearsal)):
            try:
                _ = self.run([*worker, *argv])
            except CommandFailed as failure:
                for record in failure.structured_lines[-5:]:
                    self.log("qualify", "reported", command=number, line=record)
                raise Refused(f"qualification command {number} exited {failure.returncode}") from None

    def pin(self, release: Path) -> ReleasePin:
        return self.spec.pin(release)

    def units(self, release: Path) -> Units | None:
        """What `release` declares; None for a staged release."""
        pin = self.pin(release)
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
        own = {name for name, target in links.items() if target.startswith(f"{self.spec.root}/")}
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
            raise Unproven(f"systemd reports no {', '.join(missing)}")
        return [found[name] for name in properties]

    def converge(self, release: Path | None, restart: Restart = "always") -> None:
        """Bring the unit directory and systemd to exactly what `release` declares; None or a staged
        release installs nothing. `current` already names it. The new timers are enabled and started
        before any old unit goes, so a renamed deploy timer never leaves the host without one. The
        workers are restarted as `restart` says; linking, reloading and enabling happen in every mode."""
        units = self.units(release) if release else None
        files = {path.name for path in (release / "systemd").iterdir()} if release and units else set[str]()
        enabled = units.enabled if units else ()
        enabled_by_systemctl = f"{self.spec.root}/releases/"
        this_release = f"{release.resolve()}/systemd/" if units and release else None

        def stale() -> dict[str, str]:
            def kept(link: str, target: str) -> bool:
                if target.startswith(enabled_by_systemctl):
                    return this_release is not None and target.startswith(this_release)
                if "/" not in link:  # a unit file, or an instance of one
                    return link in files or (Path(target).parent == self.units_dir and Path(target).name in files)
                return Path(link).name in enabled

            return {link: target for link, target in self.owned().items() if not kept(link, target)}

        shipped = self.spec.root / "current" / "systemd"
        for link, target in self.owned().items():  # instances, which systemctl refuses to move
            if "/" not in link and Path(target).parent != shipped:
                self.unlink(link, target)
        for name in sorted(files - self.owned().keys()):
            self.link(name, shipped / name)
        if files:
            _ = self.run(["systemctl", "daemon-reload"])
        if enabled:
            _ = self.run(["systemctl", "enable", *enabled])
        starts = units.enable if units else ()
        timers = [unit for unit in starts if unit.endswith(".timer")]
        changed: list[str] = []
        if timers and release and (record := Activation.read(self.spec.root)):
            changed = [unit for unit in timers if record.timer_changed(release, unit)]
        # Not waited for: a unit may be, or start, the one this deploy runs in.
        if changed:
            _ = self.run(["systemctl", "restart", "--no-block", *changed])
        if unchanged := [unit for unit in timers if unit not in changed]:
            _ = self.run(["systemctl", "start", "--no-block", *unchanged])

        retired, owned = stale(), self.owned()
        for unit in sorted({Path(link).name for link in retired} - set(enabled)):
            if "@." not in unit and Path(unit).suffix in UNIT_SUFFIXES and template(unit) in owned:
                self.stop(unit)
        for link, target in retired.items():
            self.unlink(link, target)
        if retired:
            _ = self.run(["systemctl", "daemon-reload"])

        restarted = self.reload(release) if restart == "reload" and release else self.restart(release, restart)
        if late := [unit for unit in starts if unit not in timers]:  # may need the address of a retired one
            _ = self.run(["systemctl", "start", "--no-block", *late])
        self.log(
            "units",
            "converged",
            release=release and release.name,
            retired=len(retired),
            restart=restart,
            restarted=restarted,
            timers_restarted=changed,
        )

    def reloadable(self, origin: Path | None, release: Path) -> bool:
        """Whether the running workers can take `release` in place: it declares a reload, `origin` is
        another release with the same virtualenv and the same `worker_files`, every worker is active,
        and the release's own check, run here, says the running configuration may be reloaded to it."""
        pin, units = self.pin(release), self.units(release)
        if pin.reload is None or units is None or not units.workers or origin is None:
            return False
        if origin.resolve() == release.resolve() or (origin / "venv").resolve() != (release / "venv").resolve():
            return False
        before, after = (worker_files(side / "systemd", units.workers) for side in (origin, release))
        if before != after or any(self.show(w, "ActiveState")[0] != "active" for w in units.workers):
            return False
        try:
            check = [part.replace("{origin}", self.config(origin)) for part in pin.reload.check]
            _ = self.bounded(check, pin.reload.seconds)
        except CommandFailed as failure:
            self.log("reload", "restart", release=release.name, check_exit=failure.returncode)
            return False
        return True

    def bounded(self, argv: Sequence[str], seconds: int) -> str:
        """`argv` run under `timeout`, killed `RELOAD_KILL_GRACE_SECONDS` after its TERM: a product
        command (`Reload.check`, `Reload.in_use`) never stalls a run past `seconds`."""
        left = seconds - RELOAD_KILL_GRACE_SECONDS
        return self.run(["timeout", f"--kill-after={RELOAD_KILL_GRACE_SECONDS}", str(max(left, 1)), *argv])

    def job(self, unit: str, run: Run | None = None) -> str | None:
        """The id of the job systemd holds for `unit` (queued or running), or None; asked through
        `run`, a bounded runner where a deadline applies, else `self.run`."""
        found = (run or self.run)(["systemctl", "show", unit, "--property=Job", "--value"]).strip()
        return None if found in ("", "0") else found

    def reload(self, release: Path) -> list[str]:
        """Reload `release`'s workers, then wait until the health report names `release`'s
        configuration and no worker still holds a job, looking every `RELOAD_POLL_SECONDS`. The reload
        job is queued (`--no-block`), so `timeout` bounds only the client: a job still running when the
        report names the release is waited for, and a job left past the deadline makes the rollback
        restart that worker (`down`, `restart`). One monotonic deadline, `Reload.seconds` from the
        first reload, bounds the whole wait, and each reload, probe and job query is killed at it
        (`timeout`), so a hung `ExecReload`, report or `systemctl show` cannot outlast it. Where the configuration
        declares each one that was reloaded."""
        units, pin = self.units(release), self.pin(release)
        workers, limit = (units.workers if units else ()), (pin.reload.seconds if pin.reload else 0)
        deadline = self.clock() + limit

        def bounded(argv: Sequence[str]) -> str:
            # Truncated, and the kill grace inside it: a killed command still ends by the deadline.
            left = math.floor(deadline - self.clock()) - RELOAD_KILL_GRACE_SECONDS
            if left <= 0:
                raise Unproven(f"the reload was not confirmed in {limit}s")
            return self.run(["timeout", f"--kill-after={RELOAD_KILL_GRACE_SECONDS}", str(left), *argv])

        for worker in workers:  # queued, not awaited: the job itself is bounded by the wait below
            _ = bounded(["systemctl", "reload", "--no-block", worker])
        while True:
            try:
                seen = self.spec.health_probe(self.spec.root / "current", bounded).config
            except Unproven:
                raise
            except BaseException as failure:  # A product CLI can exit from inside its probe.
                seen = failure.config if isinstance(failure, ProbeFailed) else None
            # A job still running, even after the report names the release, is waited for, not failed.
            busy = seen == self.config(release) and any(self.job(worker, bounded) for worker in workers)
            if self.clock() > deadline:  # a confirmation that arrives late is no confirmation
                raise Unproven(f"the reload was not confirmed in {limit}s")
            if seen == self.config(release) and not busy:
                self.log("reload", "confirmed", release=release.name, seconds=round(limit - deadline + self.clock(), 1))
                return [f"workers[{number}]" for number in range(len(workers))]
            if self.clock() + RELOAD_POLL_SECONDS >= deadline:
                raise Unproven(f"the reload was not confirmed in {limit}s")
            self.sleep(RELOAD_POLL_SECONDS)

    def restart(self, release: Path | None, restart: Restart) -> list[str]:
        """Restart `release`'s workers as `restart` says; where the configuration declares each one
        that was restarted. `if_down` chooses them one by one, so a healthy worker keeps its work."""
        units = self.units(release) if release else None
        workers = units.workers if units else ()
        chosen = list(workers) if restart == "always" else []
        if restart == "if_down" and workers:
            chosen = self.down(release, workers)
        for worker in chosen:
            # A hung reload job: cancelled first, so the restart is not merged into or queued behind it.
            if job := self.job(worker):
                with suppress(CommandFailed):  # it finished meanwhile
                    _ = self.run(["systemctl", "cancel", job])
            # A crash loop of the release being left would have used up the start limit of this one.
            with suppress(CommandFailed):  # fails for a unit systemd has not loaded, which has no count
                _ = self.run(["systemctl", "reset-failed", worker])
            _ = self.run(["systemctl", "restart", worker])
        return [units.place(worker) for worker in chosen] if units else []

    def config(self, release: Path) -> str:
        """The configuration path a process started from `release` reports."""
        return str(release.resolve() / "config" / self.spec.config_path.name)

    def down(self, release: Path | None, workers: Sequence[str]) -> list[str]:
        """The workers `if_down` restarts: each one that is not active or holds a job (a reload whose
        `ExecReload` hung: active and healthy, yet no later reload can run), and every one when the
        release they run is not proven to be the one `current` names. Unknown counts as another release: a
        probe that could not run, reported no configuration, or reported one without observing a
        process (no pid), which may be the path `current` names rather than what runs, restarts them
        all. A readiness report that fails while they run this release is never a reason."""
        if release is None:
            return list(workers)
        inactive = [unit for unit in workers if self.show(unit, "ActiveState")[0] != "active" or self.job(unit)]
        if len(inactive) == len(workers):
            return inactive
        try:
            observation = self.spec.health_probe(self.spec.root / "current", self.run)
        except ProbeFailed as failure:
            config = failure.config
        except BaseException:  # A product CLI can exit from inside its probe: which release runs is unknown.
            return list(workers)
        else:
            config = observation.config if observation.pid is not None else None
        return inactive if config == self.config(release) else list(workers)

    def refuse_foreign(self, *releases: Path | None) -> None:
        """Refuse when a file name that one of `releases` brings to systemd is somebody else's: of a
        unit file or template it ships or an instance it enables. A staged release brings none. A name
        is taken when any directory systemd loads units from holds a file, link or mask called that,
        other than this product's own link. Runtime, transient and generated units are files there
        too; a template and an explicit instance of it are two names."""
        names: set[str] = set()
        for release in filter(None, releases):
            try:
                units = self.units(release)
            except Exception:  # its configuration no longer reads; its files still name what it installed.
                units = Units()
            if units is not None:
                names |= {*(file.name for file in (release / "systemd").glob("*")), *units.enabled}
        folders = [Path(line) for line in self.run(["systemd-analyze", "unit-paths"]).splitlines() if line.strip()]
        if self.units_dir not in folders:
            raise Refused("systemd-analyze unit-paths does not list the unit directory")
        ours = {self.units_dir / name for name in self.owned()}
        taken = {name for name in names for f in folders if f / name not in ours and os.path.lexists(f / name)}
        # `systemctl enable` reads [Install] in a unit's own drop-ins too.
        for drop in (d for name in names for f in folders for d in (f / f"{name}.d").glob("*.conf")):
            if drop.is_file() and NAMING.search(drop.read_text(errors="replace")):
                taken.add(f"{drop.parent.name}/{drop.name}")
        if taken:
            raise Refused(
                f"a unit of another owner has a name of this product: {', '.join(sorted(taken))}: move it away"
            )

    def link(self, name: str, target: Path) -> None:
        """Link a free unit path; whatever appeared there meanwhile is never replaced."""
        try:
            (self.units_dir / name).symlink_to(target)
        except FileExistsError:
            raise Refused(f"{name} was put at a unit path of this product during the run: move it away") from None
        sync(self.units_dir)

    def unlink(self, link: str, target: str) -> None:
        """Remove a link of the product, unless it is no longer the one that was read."""
        if self.links().get(link) == target:
            (self.units_dir / link).unlink()
        elif os.path.lexists(self.units_dir / link):
            raise Refused(f"{link} was put at a unit path of this product during the run: move it away")

    def stop(self, unit: str) -> None:
        """Stop a unit that is leaving, unless it is the one this deploy runs in: that one finishes
        its run and is not started again."""
        state, invocation = self.show(unit, "ActiveState", "InvocationID")
        if state not in ("inactive", "failed") and invocation != os.environ.get("INVOCATION_ID"):
            _ = self.run(["systemctl", "stop", unit])

    def observe(self, release: Path) -> Proof:
        """Prove `release` live now, or raise: every file it ships is linked through `current`; every
        unit it enables, of any type, has its own enablement link, is active and is loaded from the
        release's file; and the probe reports ready on this release and, if it names a process, on a
        worker's. Two answers of systemd are not used: is-enabled is yes for a template instance whose
        enablement link is gone, and in 255 NeedDaemonReload is yes on every unit once any file of the
        host has changed. It reloads first instead, so what it shows is what the files say now."""
        self.observed = None
        units = self.units(release)
        if units:
            _ = self.run(["systemctl", "daemon-reload"])
        links = self.owned()
        current, resolved = self.spec.root / "current", release.resolve()
        for number, name in enumerate(sorted(p.name for p in (release / "systemd").iterdir()) if units else ()):
            if links.get(name) != str(current / "systemd" / name):
                raise Drift(f"units: the link to entry {number} by name was overwritten, masked or removed")
        pids: set[str] = set()
        invocations: dict[str, str] = {}
        for unit in units.enabled if units else ():
            place = units.place(unit) if units else ""
            if not any("/" in link and Path(link).name == unit for link in links):
                raise Drift(f"{place} has no enablement link")
            state, file = self.show(unit, "ActiveState", "FragmentPath")
            worker = units is not None and unit in units.workers
            if state != "active":
                if worker and state in ("inactive", "failed"):
                    raise Stopped(f"{place} is {state}")
                raise (Unproven if worker else Drift)(f"{place} is not active")
            if Path(file).resolve() != resolved / "systemd" / template(unit):
                raise Drift(f"{place}: systemd has not loaded this release's unit file")
            if worker:  # only services have a main process
                invocations[unit], pid = self.show(unit, "InvocationID", "MainPID")
                if pid == "0":  # RemainAfterExit=, or a process systemd lost
                    raise Unproven(f"{place} has no running main process")
                pids.add(pid)
        try:
            observation = self.spec.health_probe(current, self.run)
        except ProbeFailed as failure:  # which release runs is compared before what is not ready
            if failure.config not in (None, self.config(release)):
                raise Unproven("health.report names another release than the current one") from failure
            raise Unproven(f"health: {reason(failure)}") from failure
        except BaseException as failure:  # A product CLI can exit from inside its probe.
            raise Unproven(f"health: {reason(failure)}") from failure
        if pids and observation.pid not in pids:
            raise Unproven("health.report names a process that is no worker's main process")
        if observation.config != self.config(release):
            raise Unproven("health.report names another release than the current one")
        self.observed = Proof(release.name, links, self.boot_id.read_text().strip(), invocations)
        return self.observed

    def ready(self, release: Path, limit: float, *at_once: type[Unproven]) -> tuple[Proof, float]:
        """The first proof `release` gives within `limit` seconds, and how long it took. What `at_once`
        names is raised at once: waiting cannot mend it."""
        started = self.clock()
        while True:
            try:
                return self.observe(release), self.clock() - started
            except at_once:
                raise
            except Unproven as failure:
                elapsed = self.clock() - started
                if elapsed >= limit:
                    raise failure
                self.sleep(min(5, limit - elapsed))

    def prove(self, release: Path) -> float:
        """Record `release` as proven: ready within `health_seconds`, then the same units, enabled by
        the same links, and the same worker invocations after `soak_seconds` (or `health_seconds`
        when unset). Returns how many seconds readiness took."""
        pin = self.pin(release)
        limit = pin.health_seconds
        first, ready_after = self.ready(release, limit, Drift)
        soak = limit if pin.soak_seconds is None else pin.soak_seconds
        self.sleep(soak)
        last = self.observe(release)
        if last != first:
            raise Unproven("a worker restarted or a link changed during the health window")
        last.write(self.spec.root)
        return float(ready_after)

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
        """Remove every deferred marker once its alert's clear is queued: the queue, not the marker,
        keeps the alert's identity until the clear is delivered."""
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
        """Run the candidate release's own preflight, if it declares one, bounded as `prepare` is. A
        refusal is a finding; it writes no record and changes nothing on the host."""
        preflight = self.pin(release).preflight
        if preflight is None:
            return True
        try:
            _ = self.run(["timeout", "--kill-after=10", str(preflight.timeout_seconds), *preflight.argv])
        except CommandFailed as failure:  # 124 timed out, 126 and 127 could not start
            refusal = f"preflight exited {failure.returncode}"
        else:
            self.log("preflight", "admitted", release=release.name)
            return True
        self.log("preflight", "refused", release=release.name, reason=refusal)
        key = f"preflight_refused:{release.name}"
        self.findings.append({"code": "preflight_refused", "key": key, "detail": refusal, "target": release.name})
        return False

    @property
    def clears(self) -> Path:
        """`<root>/clears/<code>/<release>`: an alert's clear that is not yet delivered. It is written
        before the clear is sent and removed only once the hook took it, so the record the alert
        belonged to can close at once and a clear that failed is sent again by every later run."""
        return self.spec.root / "clears"

    def notify(self, code: FindingCode, target: str, action: str, *, clear: bool = False) -> None:
        """Send, or clear, the alert of one failure class for one release. The transport dedupes on
        the identity key. A clear is queued first and dequeued once delivered; a raise drops a
        queued clear of the same identity, which would resolve the new page. Any failure of the
        hook is logged by type and becomes a finding."""
        if self.alert is None:
            return
        pending = self.clears / code / target
        if clear:
            pending.parent.mkdir(parents=True, exist_ok=True)
            pending.touch()
            sync(pending.parent)
        elif pending.exists():
            pending.unlink()
            sync(pending.parent)
        identity = f"{self.spec.product}-deploy:{code}:{target}"
        try:
            self.alert(code, identity, action, clear)
        except Exception as failure:  # an alert never stops the reconcile or the envelope
            kind = type(failure).__name__
            self.log("alert", "failed", code=code, clear=clear, error=kind)
            self.findings.append(
                {"code": "alert_failed", "key": f"alert_failed:{code}", "detail": f"{kind} sending {code}"}
            )
            return
        if clear:
            pending.unlink()
            sync(pending.parent)

    def deliver_clears(self) -> None:
        """Send again every clear that an earlier run queued and could not deliver."""
        codes = get_args(FindingCode)
        for pending in sorted(self.clears.glob("*/*")) if self.alert else ():
            if (code := pending.parent.name) in codes:
                self.log("alert", "clear_retried", code=code, release=pending.name)
                self.notify(cast(FindingCode, code), pending.name, "resolved", clear=True)

    def report(self, record: Activation) -> None:
        """A record still open at the end of a run: its typed finding and, once spent, its alert."""
        target, origin = record.target.name, record.origin.name if record.origin else None
        codes: dict[Phase, FindingCode] = {"stuck": "rollback_stuck", "host_fault": "host_fault"}
        code = codes.get(record.phase, "rollback_open")
        detail = {
            "rollback_open": f"rollback of {short(target)} incomplete after {record.attempts} attempts",
            "rollback_stuck": f"release {short(target)} and its rollback to {short(origin or 'nothing')} both failed",
            "host_fault": f"the host fails health on {short(origin or '')}, a release live before this activation",
        }[code]
        finding: Finding = {"code": code, "key": f"{code}:{target}", "detail": detail, "target": target}
        finding["origin"], finding["attempts"], finding["since"] = origin, record.attempts, record.started_at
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

    def step(self, name: str, action: Callable[[], object]) -> str | None:
        """Run one restore step, logged on a line of its own; why it failed, None when it passed."""
        try:
            _ = action()
        except Exception as failure:  # whatever failed, the rest is still attempted.
            error = reason(failure)
        else:
            error = None
        self.log("restore", "failed" if error else "ok", part=name, error=error)
        return error

    def restore(self, record: Activation) -> list[str]:
        """Put both links back as the record found them and converge on the restored release, proven as
        an activation is, or on nothing after a first install; why each step that failed did, empty
        when the record closed. Every step is attempted even when an earlier one fails, and the links
        are put back on every run.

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
        results = {"previous": self.step("previous", lambda: point(root / "previous", record.prior))}
        if origin:
            results["current"] = self.step("current", lambda: point(root / "current", origin))
        results["units"] = self.step("units", lambda: self.converge(origin, "never"))
        if counted and results.get("current") is None:  # never under a stale link
            results["restart"] = self.step("restart", lambda: self.restart(origin, "if_down"))
        if origin:
            results["health"] = self.step("health", lambda: self.prove(origin))
        else:
            results["current"] = self.step("current", lambda: point(root / "current", None))
        restored, errors = origin.name if origin else None, [error for error in results.values() if error]
        if not errors:
            if not reinstall and record.phase == "host_fault":
                marker = self.deferred(record.target)
                marker.parent.mkdir(exist_ok=True)
                marker.touch()
                sync(marker.parent)
            elif not reinstall:
                self.hold(record.target)
            self.cleared(record)  # queued before the close, and sent until it is delivered
            Activation.close(root)
            self.log("rollback", "ok", release=record.target.name, restored=restored, attempts=record.attempts)
            return []
        if record.phase not in SPENT and record.attempts >= ROLLBACK_LIMIT:
            links = not any(error for step, error in results.items() if step not in ("restart", "health"))
            fault = origin is not None and record.origin_live_before is True and links
            record = replace(record, phase="host_fault" if fault else "stuck")
            record.write(root)
            if record.phase == "stuck" and not reinstall:
                self.hold(record.target)
        self.log(
            "rollback",
            record.phase if record.phase in SPENT else "incomplete",
            release=record.target.name,
            restored=restored,
            attempts=record.attempts,
            errors=errors,
        )
        return errors

    def in_use(self) -> set[Path] | None:
        """The releases the current release's `Reload.in_use` names; None when it cannot tell."""
        current = linked(self.spec.root / "current")
        stated = self.pin(current).reload if current else None
        if stated is None or stated.in_use is None:
            return set()
        try:
            output = self.bounded(stated.in_use, stated.seconds)
        except CommandFailed as failure:
            self.log("prune", "skipped", reason="in_use failed", exit=failure.returncode)
            return None
        releases = (self.spec.root / "releases").resolve()
        named = (Path(line.strip()).resolve() for line in output.splitlines() if line.strip())
        return {self.spec.root / "releases" / path.name for path in named if path.parent == releases}

    def prune(self) -> None:
        """Remove every release and virtualenv the links no longer name and no reloaded worker still
        reads (`in_use`); called only with no activation record open, so neither side of an
        activation is ever removed."""
        root = self.spec.root
        keep = {release for release in (linked(root / "current"), linked(root / "previous")) if release}
        if (using := self.in_use()) is None:
            return
        keep |= using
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
        self.observed = None
        self.findings.clear()
        try:
            try:
                self.deliver_clears()
                outcome = self.reconcile()
            except (Exception, SystemExit) as failure:
                if red := self.watch():
                    return "error", f"{reason(failure)}; {red}"
                raise
            if red := self.watch():
                return "error", red if outcome[0] == "ok" else f"{outcome[1]}; {red}"
            return outcome
        finally:
            try:
                left = Activation.read(self.spec.root)
            except Refused:  # unreadable: `main` publishes the action for it
                left = None
            if left is not None:
                self.report(left)

    def reconcile(self) -> tuple[str, str]:
        head = self.fetch()
        root = self.spec.root
        problem, unfinished = None, Activation.read(root)
        if unfinished and Activation.replaced(root):
            if problem := self.settle_replaced(unfinished):
                return "error", f"the replaced deployer's activation of {short(unfinished.target.name)}: {problem}"
            unfinished = None
        self.refuse_foreign(linked(root / "current"), *((unfinished.target, unfinished.origin) if unfinished else ()))
        if unfinished:
            self.log(
                "activation",
                "recover",
                release=unfinished.target.name,
                origin=unfinished.origin.name if unfinished.origin else None,
                phase=unfinished.phase,
                attempts=unfinished.attempts,
            )
            problem = self.settle(unfinished, resumed=True)
            unfinished = Activation.read(root)
        current = linked(root / "current")
        incomplete = unsettled(unfinished, problem)

        def stay(why: str) -> tuple[str, str]:
            """The head can't run, so the release that runs is looked after."""
            if current and not unfinished and (problem := self.tend(current)):
                return "error", f"{why}; {short(current.name)} could not be reinstalled: {problem}"
            return "error", f"{why}{incomplete}"

        try:
            head, choice = self.choose(head)
        except Exception as failure:
            return stay(reason(failure))
        release = root / "releases" / head
        held, deferred = self.held(release), self.deferred(release).exists()
        if held or deferred:
            self.log("release", "deferred" if deferred else "held", release=head)
            if held:
                return stay(f"{short(head)} held after a failed activation")
            detail = f"{short(head)} deferred after a host fault"
            key = f"deferred_after_host_fault:{head}"
            self.findings.append({"code": "deferred_after_host_fault", "key": key, "detail": detail})
            self.notify("deferred_after_host_fault", head, f"{detail}; push a newer commit or set the record aside")
            return stay(detail)
        if unfinished and unfinished.target == release:
            failed = "could not be reinstalled" if unfinished.origin == release else "failed activation"
            return "error", f"{short(head)} {failed}{incomplete}"
        if current != release or unfinished:
            try:
                if not release.exists():
                    self.build(release, choice)
                self.refuse_foreign(release)
                self.qualify(release)
                admitted = self.admitted(release)
            except Exception as failure:
                if current and not unfinished and (problem := self.tend(current)):
                    raise Refused(f"{reason(failure)}; {short(current.name)} could not be reinstalled: {problem}") from failure
                raise
            if not admitted:
                return stay(f"{short(head)} refused by its preflight")
            # A superseding record keeps the replaced record's origin, prior and evidence: the
            # predecessor survives a second failure, and a host known faulty is not observed again.
            record = Activation(
                release,
                unfinished.origin if unfinished else current,
                unfinished.prior if unfinished else linked(root / "previous"),
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                origin_live_before=unfinished.origin_live_before if unfinished else self.live(current),
                superseded=unfinished.target if unfinished else None,
            )
            reload = not unfinished and self.reloadable(current, release)
            self.log("activation", "mode", release=head, mode="reload" if reload else "restart")
            if problem := self.begin(record, replaces=unfinished, reload=reload):
                left = Activation.read(root)
                return "error", f"{short(head)} failed activation" + (
                    unsettled(left, problem) if left else f" and is held: {problem}"
                )
        if problem := self.tend(release):
            left = unsettled(Activation.read(root), problem) or f": {problem}"
            return "error", f"{short(head)} could not be reinstalled{left}"
        self.prune()
        self.undefer()  # a newer head runs: a deferred one may be retried
        outcome = "running" if self.units(release) else "staged: built and qualified, no unit installed"
        self.log("release", outcome, release=head)
        return "ok", f"{short(head)} {outcome}"

    def rehearse(self) -> str:
        """Fetch the head, build it and qualify it, and stop there: no unit, link or record of this host
        changes, and nothing outside it. A later `deploy` of the same head activates what this built.
        The head's release id."""
        head, choice = self.choose(self.fetch())
        release = self.spec.root / "releases" / head
        if not release.exists():
            self.build(release, choice)
        self.refuse_foreign(release)
        self.qualify(release, rehearsal=True)
        self.log("release", "rehearsed", release=head, lock_sha256=self.pin(release).lock_sha256)
        return head

    def note(self, fault: str) -> None:
        """Keeps what this run found wrong or repaired until a publication has told it: the host may be well again by
        the next run, which would otherwise report nothing. Each note is a file of its own, as in a maildir, so none
        is written over or removed with another."""
        fault = " ".join(fault.split())
        if fault in self.pending():
            return
        self.notes.append(fault)
        with suppress(OSError):  # a full disk must not keep the run from its repair, nor its failure from being told
            (folder := self.spec.root / "problems").mkdir(exist_ok=True)
            write_record(folder / f"{time.time_ns()}.txt", fault)
            for old in deploy_idle.untold(self.spec.root)[:-MAX_NOTES]:
                old.unlink()

    def pending(self) -> list[str]:
        """What no publication has told yet, of earlier runs and of this one, each once and the newest last."""
        found: list[str] = []
        files: list[Path] = []
        self.told = []
        try:
            files = deploy_idle.untold(self.spec.root)
        except OSError as failure:
            found.append(f"what earlier runs noted cannot be listed: {reason(failure)}")
        for file in files:
            try:
                found.append(file.read_text(encoding="utf-8"))
                self.told.append(file)
            except (OSError, UnicodeError) as failure:  # the file stays, and each run says so
                found.append(f"{file.name} cannot be read: {reason(failure)}")
        return list(dict.fromkeys([*found, *self.notes]))

    def tend(self, release: Path) -> str | None:
        """Prove the current release live and still installed as it was when it was proven. One that
        is not converges again; that, or an automatic worker restart since the last run in the same
        boot, is a `problem` to publish even though the host is now well. Why a repair failed, if one did."""
        root, proven, live = self.spec.root, Proof.read(self.spec.root), False
        try:
            # A running program may be too busy to answer once. It gets as long as it gets to start, except while
            # it is watched: there each run counts, and waiting could outlast the watch.
            limit = 0 if Watch.read(root, release) else self.pin(release).health_seconds
            seen, late = self.ready(release, limit, Drift, Stopped)
            if late >= 5:
                self.log("health", "answered_late", release=release.name, seconds=round(late, 1))
            live = True
            if proven is None or (proven.release, proven.links) != (release.name, seen.links):
                raise Drift("the units are not installed as last proven")
        except (Drift, Stopped) as drift:
            found = reason(drift)
            if isinstance(drift, Stopped):
                self.log("worker", "stopped", release=release.name, reason=found, action="starting it")
            else:
                self.log("units", "drifted", release=release.name, reason=found)
            self.note(f"{short(release.name)} reinstalled after {found}")
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            return self.begin(Activation(release, release, linked(root / "previous"), now, origin_live_before=live))
        if seen.boot == proven.boot and seen.invocations != proven.invocations:
            units = self.pin(release).units
            failed: list[str] = []
            deliberate: list[str] = []
            for worker in units.workers:
                if seen.invocations.get(worker) == proven.invocations.get(worker):
                    continue
                # Restart= increments NRestarts. An explicit restart resets it to zero.
                try:
                    count = self.run(["systemctl", "show", worker, "--property=NRestarts", "--value"]).strip()
                except (CommandFailed, OSError, UnicodeError):
                    count = ""
                (deliberate if count == "0" else failed).append(units.place(worker))
            self.log("worker", "restarted", release=release.name, failed=failed, deliberate=deliberate)
            if failed:
                self.note(f"{short(release.name)} restarted since the last run: {', '.join(failed)}")
        if seen != proven:
            seen.write(root)
        return None

    def watch(self) -> str | None:
        """The last step of a run, however the rest of it ended: is a watched release (`Watch`) well now? Its workers
        and its health say so, never an activation record: a stopped worker is started here first, because something
        else may have stopped it, and only one that does not come up counts. At `WATCH_LIMIT` the release before it
        comes back. What a counted run found; None when it did not count."""
        root, release = self.spec.root, linked(self.spec.root / "current")
        if not release or not (watch := Watch.read(root, release)) or Activation.replaced(root):
            return None
        bad: Unproven | None = None
        try:
            try:
                _ = self.observe(release)
            except Stopped as stopped:
                self.refuse_foreign(release)
                self.note(f"{short(release.name)} started again after {reason(stopped)}")
                try:
                    self.restart(release, "if_down")
                except CommandFailed as failure:
                    raise Unproven(f"its worker does not start: {reason(failure)}") from None
                self.prove(release)
        except Drift:
            pass  # its files or timers are not as installed: that says nothing of the release
        except Unproven as failure:  # systemd itself not answering is no fault of the release: that ends the run
            bad = failure
        if bad is None:
            if watch.failed:
                replace(watch, failed=0).write(root)
            return None
        red = f"{short(release.name)} is unhealthy after its activation ({reason(bad)})"
        watch = replace(watch, failed=watch.failed + 1)
        watch.write(root)
        self.log("watch", "failed", release=release.name, failed=watch.failed, limit=WATCH_LIMIT, reason=red)
        origin = root / "releases" / watch.origin
        barred = self.held(origin) or self.deferred(origin).exists() or not origin.is_dir()
        if watch.failed < WATCH_LIMIT or barred:
            return red
        self.refuse_foreign(origin)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        back = Activation(release, origin, None, now, phase="rolling_back", origin_live_before=True)
        failed = self.begin(back, replaces=Activation.read(root))
        Watch.path(root).unlink()
        left = Activation.read(root)
        return red + (unsettled(left, failed) if left else f"; {short(origin.name)} is back")

    def watchable(self, record: Activation) -> bool:
        """Whether the release that this proven activation replaced is worth going back to. Never fails: the
        activation has succeeded, and an older release whose configuration no longer reads is just not watched."""
        if not record.origin or not record.origin_live_before or record.superseded:
            return False  # `superseded`: it was seen live before an earlier activation, not before this one
        with suppress(Exception):
            return bool(self.units(record.origin) and self.units(record.target))
        return False

    def begin(self, record: Activation, replaces: Activation | None = None, *, reload: bool = False) -> str | None:
        if replaces is not None:
            self.cleared(replaces)  # queued before the write, and sent until it is delivered
        record.write(self.spec.root)
        self.log(
            "activation", "begin", release=record.target.name, origin=record.origin.name if record.origin else None
        )
        if replaces is not None:
            self.log("activation", "superseded", **{"from": replaces.target.name, "by": record.target.name})
        return self.settle(record, reload=reload)

    def settle_replaced(self, record: Activation) -> str | None:
        """Carry an open record of the deployer this one replaced (`Activation.replaced`); None when its
        target is proven and the record closed. Which deployer runs is chosen by `current`, since the
        unit links lead through it, so the record stays in that deployer's format and every step is
        one it also takes, in its order: either deployer can finish it after a stop at any point.

        Only while `current` names the target (its units run this deployer) does this one act: it
        finishes the activation forward, and a target that fails, or that deployer already held, is
        handed back. The handover is that deployer's own rollback without its restore: the
        target's `.held` marker first, then `previous`, then `current` last, then a daemon reload, so
        the next timer run is the replaced deployer's, which restarts and proves its release and
        closes the record. That holds whichever deploy unit systemd still has loaded only because
        both units run one command through `current` (Praxis: `praxis deploy`), so the deployer that
        starts is always the one of the release `current` names. Its release's configuration is never read here. A record with no origin
        has no deployer to hand back to and stays open for an operator."""
        root, target, origin = self.spec.root, record.target, record.origin
        if linked(root / "current") != target.resolve():
            self.log("activation", "left to the replaced deployer", release=target.name)
            return "open; current names the replaced deployer's release, whose next run settles it"
        problem = "held by the replaced deployer"
        if not (target / ".held").exists():
            try:
                point(root / "previous", origin)
                self.converge(target, "always")
                ready_after = self.prove(target)
            except Exception as failure:  # the one boundary: any failure is handed back
                problem = reason(failure)
                self.log("activate", "failed", release=target.name, reason=problem)
            else:
                Activation.close(root)
                self.log(
                    "activate",
                    "ok",
                    release=target.name,
                    record="replaced deployer's",
                    ready_after_seconds=round(ready_after, 1),
                    ready_limit_seconds=self.pin(target).health_seconds,
                )
                return None
        if origin is None:
            return f"{problem}; no release to hand back to"
        (target / ".held").touch()
        sync(target)
        point(root / "previous", record.prior)
        point(root / "current", origin)
        _ = self.run(["systemctl", "daemon-reload"])
        self.log("activation", "handed back", release=target.name, restoring=origin.name, reason=problem)
        return f"{problem}; handed back to the replaced deployer, whose next run restores {short(origin.name)}"

    def settle(self, record: Activation, *, resumed: bool = False, reload: bool = False) -> str | None:
        """Carry an open record to a consistent host; None when its target is active, else why not: link
        `previous` to its origin and `current` to its target, converge on it, prove it, then close
        the record. Any failure moves the record to `rolling_back`, which `restore` carries on this
        and later runs; a reinstallation of the current release is restored to itself. An activation
        found open by a later run is redone as a counted attempt, at most `ROLLBACK_LIMIT - 1` times, so
        its rollback always keeps one counted attempt that may restart the worker onto the origin.
        Never the run's result: that is `deploy`'s, against the head it fetched."""
        root, release = self.spec.root, record.target
        reinstall = record.origin == release
        problem: str | None = None
        if record.phase == "activating" and not reinstall:
            forward = not resumed or record.attempts < ROLLBACK_LIMIT - 1
            if forward and resumed:
                record = replace(record, attempts=record.attempts + 1)
                record.write(root)
            try:
                if not forward:
                    raise Unproven(f"activation interrupted {record.attempts} times")
                point(root / "previous", record.origin)
                point(root / "current", release)
                self.log("swap", "ok", release=release.name, previous=record.origin.name if record.origin else None)
                self.converge(release, "reload" if reload and not resumed else "always")
                ready_after = self.prove(release)
            except Exception as failure:  # the one boundary: any failure is rolled back.
                problem = reason(failure)
                self.log("activate", "failed", release=release.name, reason=problem)
                record = replace(record, phase="rolling_back")  # one budget per record
                record.write(root)
                self.log("activation", "rolling_back", release=release.name)
            else:
                Watch.path(root).unlink(missing_ok=True)
                seconds = self.pin(release).watch_seconds
                if seconds and record.origin and self.watchable(record):
                    Watch(release.name, record.origin.name, time.time() + seconds).write(root)
                Activation.close(root)
                self.log(
                    "activate",
                    "ok",
                    release=release.name,
                    ready_after_seconds=round(ready_after, 1),
                    ready_limit_seconds=self.pin(release).health_seconds,
                )
                return None
        errors = self.restore(record)
        if reinstall and not errors:
            return None
        return "; ".join(filter(None, (problem, *errors))) or "rolled back"


def main(
    spec: ReleaseSpec,
    *,
    publish: Publish | None = None,
    deployer: Deployer | None = None,
    lock_wait: float = LOCK_WAIT_SECONDS,
    alert: Alert | None = None,
) -> int:
    """Reconcile once under the host deploy lock and publish the result."""
    _ = os.umask(0o022)  # the service user reads what this installs
    deployer = deployer or Deployer(spec)
    deployer.alert = alert or deployer.alert
    try:
        with deployer.locked(lock_wait) as held:
            if not held:
                deployer.log("lock", "busy", waited_seconds=lock_wait, exit=BUSY)
                return BUSY
            try:
                status, summary = deployer.deploy()
            except (Exception, SystemExit) as failure:  # every failure is published.
                status, summary = "error", f"deploy failed: {reason(failure)}"
            if status != "ok":
                deployer.note(summary := " ".join(summary.split()))
            if told := deployer.pending():
                # First what made this run fail, then what it repaired and what earlier runs could not tell, newest first.
                failed = [summary] if status != "ok" else []
                status, summary = "error", "; ".join(dict.fromkeys([*failed, *reversed(told)]))
                deployer.log("deploy", "failed", reason=summary)
            (publish or publisher(spec, deployer=deployer))(status, summary)
            for note in deployer.told:
                note.unlink()
    except Exception as failure:  # its text never leaves: an AWS refusal names the account
        deployer.log("run", "failed", reason=reason(failure))
        return 1
    return 0 if status == "ok" else 1


def set_aside(
    spec: ReleaseSpec,
    *,
    deployer: Deployer | None = None,
    lock_wait: float = LOCK_WAIT_SECONDS,
    alert: Alert | None = None,
) -> int:
    """`deploy --set-aside`: under the deploy lock, move the activation record aside, so the next run
    reconciles to the head from the current link, and clear any release deferred after a host fault."""
    deployer = deployer or Deployer(spec)
    deployer.alert = alert or deployer.alert
    with deployer.locked(lock_wait) as held:
        if not held:
            deployer.log("lock", "busy", waited_seconds=lock_wait, exit=BUSY)
            return BUSY
        root = deployer.spec.root
        path = Activation.path(root)
        deployer.undefer()  # a person retries what a host fault deferred
        if not path.exists():
            deployer.log("set-aside", "nothing", reason="no activation record")
            return 0
        try:
            record = Activation.read(root)
        except Refused:  # set aside unread: that is the action named for it
            record = None
        if record is not None:
            deployer.cleared(record)  # queued before the rename, and sent until it is delivered
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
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


def rehearse(spec: ReleaseSpec, *, deployer: Deployer | None = None, lock_wait: float = LOCK_WAIT_SECONDS) -> int:
    """`Deployer.rehearse` under the host deploy lock. The result is only logged: a published one would
    be read as the real host's."""
    _ = os.umask(0o022)
    deployer = deployer or Deployer(spec)
    try:
        with deployer.locked(lock_wait) as held:
            if not held:
                deployer.log("lock", "busy", waited_seconds=lock_wait, exit=BUSY)
                return BUSY
            _ = deployer.rehearse()
    except (Exception, SystemExit) as failure:
        deployer.log("rehearse", "failed", reason=reason(failure))
        return 1
    return 0
