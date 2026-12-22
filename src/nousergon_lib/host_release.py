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
import urllib.request
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Final, Protocol, TypedDict, cast

from pydantic import TypeAdapter

from nousergon_lib.fleet_check_result import (
    RESEARCH_BUCKET,
    emit_result,  # pyright: ignore[reportUnknownVariableType] -- only typed envelope fields are supplied.
    failure_location,
    key_for,
)

INTERVAL_MINUTES: Final = 90
LOCK_WAIT_SECONDS: Final = 3600.0
#: A backstop for one `prepare` command that hangs; timeout(1) then exits 124.
PREPARE_SECONDS: Final = 600
BUSY: Final = 75
Run = Callable[[Sequence[str]], str]
Publish = Callable[[str, str], None]
#: The unit types a product may install (systemd.unit(5)); device, scope and snapshot have no files.
UNIT_SUFFIXES: Final = frozenset(
    {".service", ".socket", ".timer", ".target", ".path", ".mount", ".automount", ".swap", ".slice"}
)
#: A unit file's section headers (systemd.syntax(7)).
SECTION: Final = re.compile(r"^[ \t]*\[([^\]\n]*)\][ \t]*$", re.MULTILINE)
#: The settings that make another unit start this one. An alias alone starts nothing at boot.
STARTED_BY: Final = re.compile(r"^[ \t]*(WantedBy|RequiredBy|UpheldBy)[ \t]*=[ \t]*\S", re.MULTILINE)
#: Enabling a unit with this setting enables the units it names, whoever owns them.
ALSO: Final = re.compile(r"^[ \t]*Also[ \t]*=[ \t]*\S", re.MULTILINE)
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
        """Where the configuration declares `unit`, counted from 0: a refusal never quotes a name."""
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
        if len(set(self.enabled)) != len(self.enabled):
            raise Refused("a unit is declared twice")
        if any(Path(unit).suffix != ".service" for unit in self.workers):
            raise Refused("workers takes services only")
        if any(Path(unit).suffix not in (".timer", ".path", ".socket") for unit in self.enable):
            raise Refused("enable takes timers, paths and sockets only: a service belongs in workers")
        for unit in self.enabled:
            if "@." in unit or template(unit) not in files:
                raise Refused(f"{self.place(unit)} is not shipped, or is a template without an instance")
            install = install_section(files[template(unit)]) or ""
            if ALSO.search(install):
                raise Refused(
                    f"{self.place(unit)} has Also=, which enables units outside this release: declare each unit"
                )
            if not STARTED_BY.search(install):
                raise Refused(f"{self.place(unit)} is started by no other unit at boot")
        if staged:
            return
        declared = {template(unit) for unit in self.enabled}
        for number, (name, path) in enumerate(files.items()):
            if name not in declared and install_section(path) is not None:
                raise Refused(f"units: entry {number} by name has [Install] but is not declared, so would never start")


def install_section(file: Path) -> str | None:
    """The settings of a unit file's `[Install]` sections, or None when it has none."""
    parts = SECTION.split(file.read_text())
    bodies = [body for name, body in zip(parts[1::2], parts[2::2]) if name == "Install"]
    return "".join(bodies) if bodies else None


def template(unit: str) -> str:
    """The unit file an instance is started from; any other unit is its own."""
    return re.sub(r"@.+(?=\.)", "@", unit)


@dataclass(frozen=True, kw_only=True)
class ReleasePin:
    """What one configuration commit installs and how, read from that commit's own configuration:
    the deployer that is running was installed by an earlier one.

    The hash lock already names the packaged release and all its dependencies. It is a release
    asset, whose URL template takes `{version}`, `{package}` and `{asset}`, or `lock_path`, a file
    in the fetched configuration checkout, relative to its root.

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
    package: str = ""
    lock_asset: str = ""
    release_url_template: str = ""
    lock_path: Path | None = None
    #: Commands, run as root, that finish the virtualenv; `{venv}` in them is its final path.
    prepare: tuple[tuple[str, ...], ...] = ()
    staged: bool = False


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
    Qualification returns commands to run as the service user. The probe uses the current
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
    qualify_argv: Callable[[Path], Sequence[Sequence[str]]]
    health_probe: Callable[[Path, Run], HealthObservation]
    metric_namespace: str
    metric_region: str
    source_branch: str = "main"
    credential_helper: Callable[[Path], str] | None = None

    def __post_init__(self) -> None:
        # systemctl links to resolved paths, and the links of a root that is a symlink must match them.
        object.__setattr__(self, "root", self.root.resolve())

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
    """A host command that exited with `returncode`. Its output is dropped: it can hold anything."""

    def __init__(self, returncode: int) -> None:
        self.returncode = returncode
        super().__init__(f"exited {returncode}")


class Unproven(Refused):
    """The host is not in the state the release requires."""


class Drift(Unproven):
    """A unit is not installed as the release installs it: converging again repairs it."""


def reason(failure: BaseException) -> str:
    """What is logged and published of a failure: this package's own words, or its type and location."""
    if isinstance(failure, Refused):
        return str(failure)
    location = failure_location(failure)
    return f"{location} exited {failure.returncode}" if isinstance(failure, CommandFailed) else location


def run_command(argv: Sequence[str]) -> str:
    """A command's stdout; a non-zero exit raises `CommandFailed`."""
    done = subprocess.run(list(argv), capture_output=True, text=True, check=False)
    if done.returncode:
        raise CommandFailed(done.returncode)
    return done.stdout.strip()


class _CloudWatch(Protocol):
    def put_metric_data(self, *, Namespace: str, MetricData: list[dict[str, str | int]]) -> object: ...


class _Boto3(Protocol):
    def client(self, service_name: str, *, region_name: str) -> _CloudWatch: ...


def publisher(spec: ReleaseSpec) -> Publish:
    """Publish the envelope and a binary deploy-ok metric for each deploy result. Both are tried;
    it raises unless both were stored."""
    declared = contract(spec.product, spec.metric_namespace)

    def publish(status: str, summary: str) -> None:
        stored = emit_result(
            check_id=declared["component_id"],
            label=f"{spec.product.title()} deploy",
            status=status,
            summary=summary,
            cadence_minutes=declared["interval_minutes"],
        )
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


@dataclass(frozen=True)
class Activation:
    """The write-ahead record of one activation: the release `current` named before it (`origin`,
    None for a first install), the `previous` link it replaces (`prior`) and the release it starts
    (`target`). It is the undo and redo image together: a run that finds it open finishes the
    activation forward or restores both links from it, never from what the links say now. A
    record whose origin is its target reinstalls the current release: there is nothing to undo."""

    target: Path
    origin: Path | None
    prior: Path | None
    started_at: str
    displaced: Displaced

    @staticmethod
    def path(root: Path) -> Path:
        return root / "activation.json"

    @classmethod
    def read(cls, root: Path) -> Activation | None:
        """The open record, or None. No run guesses what an unreadable one said."""
        try:
            text = cls.path(root).read_bytes()
            record = TypeAdapter(cls).validate_json(text)
            if json.loads(text) != json.loads(record.text()):  # a field missing, filled in from a default
                raise ValueError
            return record
        except FileNotFoundError:
            return None
        except ValueError:
            raise Refused("activation.json is unreadable; set it aside and run the deploy again") from None

    def write(self, root: Path) -> None:
        write_record(self.path(root), self.text())

    def text(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, default=str)

    @classmethod
    def close(cls, root: Path) -> None:
        cls.path(root).unlink()
        sync(root)
        shutil.rmtree(root / "displaced", ignore_errors=True)


def linked(link: Path) -> Path | None:
    return link.resolve() if link.is_symlink() else None


def download(url: str) -> bytes:
    if not url.startswith("https://"):
        raise Refused("release assets require HTTPS")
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
    run_id: str = field(init=False)

    def __post_init__(self) -> None:
        self.run_id = f"{self.spec.product}-deploy:" + time.strftime("%Y-%m-%dT%H:%M:%SZ")

    @contextmanager
    def locked(self, wait: float = LOCK_WAIT_SECONDS) -> Generator[bool]:
        """Hold the host's deploy lock, released when the process ends however it ends; yields False
        when it stayed taken for `wait` seconds.

        This is a contract with the product: the deployer changes nothing on the host without an
        exclusive `flock` on `<root>/.deploy.lock`, so a job that holds a shared one keeps the release
        it runs from in place."""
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

    def lock(self, pin: ReleasePin) -> bytes:
        """The pinned lock, from the fetched checkout or the release asset."""
        if pin.lock_path is not None:
            lock = (self.spec.checkout / pin.lock_path).read_bytes()
        else:
            url = pin.release_url_template.format(package=pin.package, version=pin.version, asset=pin.lock_asset)
            lock = self.fetch_url(url)
        if hashlib.sha256(lock).hexdigest() != pin.lock_sha256:
            raise Refused("the lock does not match the pinned lock_sha256")
        return lock

    def venv(self, pin: ReleasePin) -> Path:
        """The virtualenv of the pinned lock, Python and `prepare` commands, built in place once (each
        script's shebang names its directory). One left unfinished is built again from nothing."""
        identity = hashlib.sha256(json.dumps([pin.lock_sha256, pin.python, pin.prepare]).encode()).hexdigest()
        target = self.spec.root / "venvs" / identity[:16]
        if not (target / ".complete").exists():
            lock, file = self.lock(pin), target / "host.lock"
            shutil.rmtree(target, ignore_errors=True)
            _ = self.run([pin.python, "-m", "venv", str(target)])
            _ = file.write_bytes(lock)
            _ = self.run([str(target / "bin/pip"), "install", "--no-deps", "--require-hashes", "-r", str(file)])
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

    def build(self, release: Path) -> None:
        """Stage configuration and units with the release's own tooling."""
        config = self.spec.checkout / self.spec.config_path
        folder = config.parent.resolve()
        for number, path in enumerate(sorted(folder.rglob("*"))):  # copied content the folder's tree id would not cover
            if path.is_symlink() and not path.resolve().is_relative_to(folder):
                raise Refused(f"entry {number} by path of the product's folder links outside it")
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
        pin = self.pin(release)
        worker = ["setpriv", f"--reuid={pin.user}", f"--regid={pin.group}", "--init-groups", "env", f"HOME={pin.home}"]
        for number, argv in enumerate(self.spec.qualify_argv(release)):
            try:
                _ = self.run([*worker, *argv])
            except CommandFailed as failure:
                raise Refused(f"qualification command {number} exited {failure.returncode}") from None

    def pin(self, release: Path) -> ReleasePin:
        return self.spec.load_pin(release / "config" / self.spec.config_path.name)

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

    def converge(self, release: Path | None, displaced: Displaced) -> None:
        """Bring the unit directory and systemd to exactly what `release` declares; None or a staged
        release installs nothing. `current` already names it. The new timers are enabled and started
        before any old unit goes, so a renamed deploy timer never leaves the host without one."""
        units = self.units(release) if release else None
        files = sorted(p.name for p in (release / "systemd").iterdir()) if release and units else []
        enabled = units.enabled if units else ()
        enabled_by_systemctl = f"{self.spec.root}/releases/"
        this_release = f"{release.resolve()}/systemd/" if units and release else None
        giving_back = [name for name in displaced.files if name not in files]
        self.refuse_foreign(files, displaced.files)

        def stale() -> list[str]:
            def kept(link: str, target: str) -> bool:
                if target.startswith(enabled_by_systemctl):
                    return this_release is not None and target.startswith(this_release)
                if "/" not in link:  # a unit file, or an alias of one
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
        # systemd 252 to 255 link an alias to the release's file, outside its own directories, and then runs
        # it as a second unit. Link it to the unit's own link, as systemd 259 does.
        links = {
            link: target
            for link, target in self.owned().items()
            if "/" not in link and target.startswith(enabled_by_systemctl)
        }
        aliases = {link: Path(target).name for link, target in links.items() if Path(target).name != template(link)}
        for alias, unit in aliases.items():
            swap(self.units_dir / alias, self.units_dir / unit)
        if aliases:
            _ = self.run(["systemctl", "daemon-reload"])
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

        returned = [unit for unit in displaced.active if template(unit) in giving_back]
        for worker in (*(units.workers if units else ()), *returned):
            # A crash loop of the release being left would have used up the start limit of this one.
            with suppress(CommandFailed):  # fails for a unit systemd has not loaded, which has no count
                _ = self.run(["systemctl", "reset-failed", worker])
            _ = self.run(["systemctl", "restart", worker])
        if late := [unit for unit in starts if unit not in timers]:  # may need the address of a retired one
            _ = self.run(["systemctl", "start", "--no-block", *late])
        self.log(
            "units", "converged", release=release and release.name, retired=len(retired), given_back=len(giving_back)
        )

    def refuse_foreign(self, names: Sequence[str], saved: Sequence[str]) -> None:
        """Refuse to replace what another owner has put at a unit path of the product since it was
        installed, a mask included: no copy of it is kept."""
        owned = self.owned()
        for number, name in enumerate(names):
            if name not in owned and name not in saved and os.path.lexists(self.units_dir / name):
                raise Refused(f"units: entry {number} by name was replaced by another owner: move it away")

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
        except BaseException as failure:  # A product CLI can exit from inside its probe.
            raise Unproven(f"health: {reason(failure)}") from failure
        if pids and observation.pid not in pids:
            raise Unproven("health.report names a process that is no worker's main process")
        if observation.config != str(resolved / "config" / self.spec.config_path.name):
            raise Unproven("health.report names another release than the current one")
        return Proof(release.name, links, self.boot_id.read_text().strip(), invocations)

    def prove(self, release: Path | None, record: Activation) -> None:
        """Record `release` as proven: the same units, enabled by the same links, and the same worker
        invocations before and after the health window. What was given back to another owner is
        proven with it, or alone when a first install is undone."""
        if release is None and not self.returned(record.displaced):
            return
        window = self.pin(release or record.target).health_seconds
        looks: list[tuple[Proof | None, dict[str, str]]] = []
        for _ in range(2):
            self.sleep(window)
            looks.append((self.observe(release) if release else None, self.returned(record.displaced)))
        if looks[0] != looks[1]:
            raise Unproven("a worker restarted or a link changed during the health window")
        if proof := looks[1][0]:
            proof.write(self.spec.root)

    def returned(self, displaced: Displaced) -> dict[str, str]:
        """The invocation of each unit that ran before it was displaced and is its owner's again."""
        owned, invocations = self.owned(), dict[str, str]()
        for number, unit in enumerate(displaced.active):
            if template(unit) not in owned:
                state, invocations[unit] = self.show(unit, "ActiveState", "InvocationID")
                if state != "active":
                    raise Unproven(f"displaced unit {number} is not active again")
        return invocations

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
                    raise Refused(
                        f"units: entry {names.index(name)} by name is linked by another owner: disable it first"
                    )
        active: list[str] = []
        for name in files:
            saved.mkdir(exist_ok=True)
            copy(self.units_dir / name, saved / name)
            enabled = [p for p in self.units_dir.glob("*/*") if p.is_symlink() and Path(os.readlink(p)).name == name]
            for unit in {name, *(p.name for p in enabled)}:
                state, invocation = self.show(unit, "ActiveState", "InvocationID") if "@." not in unit else ("", "")
                if state == "activating" and invocation != os.environ.get("INVOCATION_ID"):
                    raise Refused(
                        f"units: entry {names.index(name)} by name is another owner's and starting: run again"
                    )
                if state in ("active", "reloading"):
                    active.append(unit)
        return Displaced(
            tuple(dict.fromkeys((*unfinished.files, *files))), tuple(dict.fromkeys((*unfinished.active, *active)))
        )

    def restore(self, record: Activation) -> bool:
        """Hold `record.target`, put both links back as the record found them and converge on the
        restored release, proven as an activation is, or on nothing after a first install. Every
        step is attempted even when an earlier one fails; whether all of them passed."""
        root, origin = self.spec.root, record.origin
        errors: list[str] = []
        steps: list[Callable[[], object]] = [
            (record.target / ".held").touch,
            lambda: point(root / "previous", record.prior),
            *([lambda: point(root / "current", origin)] if origin else []),
            lambda: self.converge(origin, record.displaced),
            *([] if origin else [lambda: point(root / "current", None)]),
            lambda: self.prove(origin, record),
        ]
        for step in steps:
            try:
                _ = step()
            except Exception as failure:  # whatever failed, the rest is still attempted.
                errors.append(reason(failure))
        self.log("rollback", "incomplete" if errors else "ok", restored=origin.name if origin else None, errors=errors)
        return not errors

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
        left a problem to report."""
        head = self.fetch()
        root = self.spec.root
        if (unfinished := Activation.read(root)) is not None:
            self.log(
                "activation",
                "recover",
                release=unfinished.target.name,
                origin=unfinished.origin.name if unfinished.origin else None,
            )
            _ = self.settle(unfinished)
            unfinished = Activation.read(root)
        release = root / "releases" / head
        current = linked(root / "current")
        incomplete = "; rollback incomplete" if unfinished else ""
        if (release / ".held").exists():
            self.log("release", "held", release=head)
            if current and not unfinished:
                self.tend(current)
            return "error", f"{head[:12]} held after a failed activation{incomplete}"
        if unfinished and unfinished.target == release:
            return "error", f"{head[:12]} could not be reinstalled"
        if current != release or unfinished:
            if not release.exists():
                self.build(release)
            self.qualify(release)
            record = Activation(
                release,
                unfinished.origin if unfinished else current,
                unfinished.prior if unfinished else linked(root / "previous"),
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                self.displace(release, unfinished.displaced if unfinished else Displaced()),
            )
            if not self.begin(record):
                return "error", f"{head[:12]} failed activation and is held" + (
                    "; rollback incomplete" if Activation.read(root) is not None else ""
                )
        self.tend(release)
        if Activation.read(root) is not None:
            return "error", f"{head[:12]} could not be reinstalled"
        self.prune()
        outcome = "running" if self.units(release) else "staged: built and qualified, no unit installed"
        self.log("release", outcome, release=head)
        return "ok", f"{head[:12]} {outcome}"

    @property
    def problem(self) -> Path:
        """What a run found wrong and has not yet published, kept until a publish succeeds: the host
        may be well again by the next run, which would otherwise report nothing."""
        return self.spec.root / "problem.txt"

    def tend(self, release: Path) -> None:
        """Prove the current release live and still installed as it was when it was proven. One that
        is not converges again; that, or a worker that restarted since the last run in the same
        boot, is a `problem` to publish even though the host is now well."""
        root, proven = self.spec.root, Proof.read(self.spec.root)
        try:
            seen = self.observe(release)
            if proven is None or (proven.release, proven.links) != (release.name, seen.links):
                raise Drift("the units are not installed as last proven")
        except Drift as drift:
            names = sorted(p.name for p in (release / "systemd").iterdir()) if self.units(release) else []
            self.refuse_foreign(names, ())
            found = reason(drift)
            self.log("units", "drifted", release=release.name, reason=found)
            write_record(self.problem, f"{release.name[:12]} reinstalled after {found}")
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            _ = self.begin(Activation(release, release, linked(root / "previous"), now, Displaced()))
            return
        if seen.boot == proven.boot and seen.invocations != proven.invocations:
            workers = self.pin(release).units.workers
            units = [
                f"workers[{i}]" for i, w in enumerate(workers) if seen.invocations.get(w) != proven.invocations.get(w)
            ]
            self.log("worker", "restarted", release=release.name, units=units)
            write_record(self.problem, f"{release.name[:12]} restarted since the last run: {', '.join(units)}")
        if seen != proven:
            seen.write(root)

    def begin(self, record: Activation) -> bool:
        record.write(self.spec.root)
        self.log(
            "activation", "begin", release=record.target.name, origin=record.origin.name if record.origin else None
        )
        return self.settle(record)

    def settle(self, record: Activation) -> bool:
        """Carry an open record to a consistent host and report whether its target is active: link
        `previous` to its origin and `current` to its target, converge on it, prove it, then close
        the record. Any failure, or a target already held, is one rollback; a reinstallation of the
        current release has none and is retried by the next run, as is an incomplete rollback. Never
        the run's result: that is `deploy`'s, against the head it fetched."""
        root, release = self.spec.root, record.target
        reinstall = record.origin == release
        if reinstall or not (release / ".held").exists():
            try:
                if not reinstall:
                    point(root / "previous", record.origin)
                point(root / "current", release)
                self.log("swap", "ok", release=release.name, previous=record.origin.name if record.origin else None)
                self.converge(release, record.displaced)
                self.prove(release, record)
            except Exception as failure:  # the one boundary: any failure is rolled back or retried.
                self.log("activate", "failed", release=release.name, reason=reason(failure))
            else:
                Activation.close(root)
                self.log("activate", "ok", release=release.name)
                return True
        if not reinstall and self.restore(record):
            Activation.close(root)
        return False


def main(
    spec: ReleaseSpec,
    *,
    publish: Publish | None = None,
    deployer: Deployer | None = None,
    lock_wait: float = LOCK_WAIT_SECONDS,
) -> int:
    """Reconcile once under the host deploy lock and publish the result."""
    _ = os.umask(0o022)  # the service user reads what this installs
    deployer = deployer or Deployer(spec)
    try:
        with deployer.locked(lock_wait) as held:
            if not held:
                deployer.log("lock", "busy", waited_seconds=lock_wait, exit=BUSY)
                return BUSY
            try:
                status, summary = deployer.deploy()
            except (Exception, SystemExit) as failure:  # every failure is published.
                status, summary = "error", f"deploy failed: {reason(failure)}"
                deployer.log("deploy", "failed", reason=reason(failure))
            if status == "ok" and deployer.problem.exists():
                status, summary = "error", deployer.problem.read_text()
            if status != "ok":
                with suppress(OSError):  # a full disk must not keep the failure from being published
                    write_record(deployer.problem, summary)
            (publish or publisher(spec))(status, summary)
            deployer.problem.unlink(missing_ok=True)
    except Exception as failure:  # its text never leaves: an AWS refusal names the account
        deployer.log("run", "failed", reason=reason(failure))
        return 1
    return 0 if status == "ok" else 1
