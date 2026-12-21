# Adapted from nousergon/praxis (src/praxis/deploy.py and src/praxis/process.py).
# Modified to support multiple products. See NOTICE and LICENSE-praxis.
"""Reconcile a systemd host to its product's configuration and hash-locked release.

A release is named by the Git tree id of the product's folder in the configuration
repository, so a commit that changes only another product's files builds and restarts
nothing. Every read of a release goes through its path, never its name: a release that
an earlier version named by commit still runs and is still rolled back to.

The activation record is written before either link moves. It is the source of truth
for rollback and interrupted activation recovery. Every successful run proves, through
the product's readiness probe, that the fetched head's release is live (and, for a
product with a long-running worker, that the worker's main process reports it) before
publishing its success metric.
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib
import json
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
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from typing import Final, Protocol, TypedDict, cast

from pydantic import TypeAdapter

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


@dataclass(frozen=True)
class ReleasePin:
    """What one configuration commit installs, read from that commit's own configuration.

    A staged release is rendered under the deploy root and qualified, but its units are never
    linked into systemd: during a strangler cutover another deployer still owns them. Because the
    flag is read from each release's configuration, the commit that clears it is the one that
    installs the units.
    """

    version: str
    lock_sha256: str
    staged: bool = False
    #: This release's worker, when the configuration rather than the spec names it.
    worker_unit: str | None = None


@dataclass(frozen=True)
class HealthObservation:
    """A successful product readiness probe's process ID and resolved configuration path."""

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

    `worker_unit` names a long-running service restarted on every activation and proven
    to be the process the probe observed. Without one, an activation reloads and enables
    units only, and liveness rests on the probe resolving the activated release's
    configuration. A `ReleasePin.worker_unit` takes precedence for that release.

    The configuration checkout is `<root>/source`: it is this product's own, so no other
    product's deploy can move it between the fetch and the build.

    With `timer_units` left None, the units to enable are those of the activated release
    that carry installation config in their `[Install]` section (systemd.unit(5)), and
    all of them but the worker are started; a first-install rollback disables and stops
    them. An explicit `timer_units` tuple instead enables the worker and those timers,
    starts the timers, and on a failed first install disables the worker and
    `rollback_stop_units`.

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
    worker_unit: str | None = None
    timer_units: tuple[str, ...] | None = None
    rollback_stop_units: tuple[str, ...] = ()
    source_branch: str = "main"
    health_seconds: float = 120
    credential_helper: Callable[[Path], str] | None = None

    def __post_init__(self) -> None:
        asset = bool(self.lock_asset and self.release_url_template)
        if asset == (self.lock_path is not None):
            raise ValueError("a release spec takes exactly one lock source: lock_asset with its URL, or lock_path")
        if self.lock_path is not None and (self.lock_path.is_absolute() or ".." in self.lock_path.parts):
            raise ValueError(f"lock_path {self.lock_path} must be relative to the configuration checkout")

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
    page on the contract's metric going missing, one line each; empty when it does. It must watch
    the metric, treat missing data as breaching, span more than one run interval, and have actions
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
    if not (isinstance(actions, list) and actions):
        problems.append(f"AlarmActions: alarm {actions!r}, required at least one target")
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

    def __init__(self, program: str, returncode: int, detail: str) -> None:
        self.program, self.returncode, self.detail = program, returncode, detail
        super().__init__(f"adapter command failed: {program} exited {returncode}" + (f": {detail}" if detail else ""))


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
    }
)


def failure_summary(exc: BaseException) -> str:
    """Log structured failure facts and mask any forwarded diagnostics.

    Free-form messages are forwarded only from failures originating in this
    module. A probe failure reports the command that failed, masked and without its output, or
    else the recognized class of its cause alone.
    """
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
        raise CommandFailed(Path(argv[0]).name, done.returncode, failure_tail(done.stderr))
    return done.stdout.strip()


class _CloudWatch(Protocol):
    def put_metric_data(self, *, Namespace: str, MetricData: list[dict[str, str | int]]) -> object: ...


class _Boto3(Protocol):
    def client(self, service_name: str, *, region_name: str) -> _CloudWatch: ...


def publisher(spec: ReleaseSpec) -> Publish:
    """Publish the envelope and a binary deploy-ok metric for each deploy result."""
    declared = contract(spec.product, spec.metric_namespace)

    def publish(status: str, summary: str) -> None:
        _ = emit_result(
            check_id=declared["component_id"],
            label=f"{spec.product.title()} deploy",
            status=status,
            summary=summary,
            cadence_minutes=declared["interval_minutes"],
        )
        boto3 = cast(_Boto3, importlib.import_module("boto3"))
        _ = boto3.client("cloudwatch", region_name=spec.metric_region).put_metric_data(
            Namespace=declared["metric"]["namespace"],
            MetricData=[{"MetricName": declared["metric"]["name"], "Value": int(status == "ok"), "Unit": "Count"}],
        )

    return publish


#: Keys that make a unit file installable: without one of them `systemctl enable` changes nothing.
_INSTALL_KEYS: Final = frozenset({"WantedBy", "RequiredBy", "UpheldBy", "Alias", "Also"})


def installable(directory: Path) -> tuple[str, ...]:
    """The units in a rendered systemd directory that `systemctl enable` acts on: those whose
    `[Install]` section names WantedBy=, RequiredBy=, UpheldBy=, Alias= or Also=
    (systemd.unit(5)). A template is named by its DefaultInstance=. systemctl skips a template
    that has installation config but no default instance with only a warning, so that is refused
    here rather than left silently disabled."""
    names: list[str] = []
    for path in sorted(directory.iterdir()):
        if not path.is_file():
            continue
        section, install, instance = "", False, ""
        for raw in path.read_text().splitlines():
            line = raw.strip()
            if not line or line[0] in "#;":
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1]
            elif section == "Install":
                key, _, value = (part.strip() for part in line.partition("="))
                install = install or (key in _INSTALL_KEYS and bool(value))
                instance = value if key == "DefaultInstance" else instance
        if not install:
            continue
        if "@." not in path.name:
            names.append(path.name)
        elif instance:
            names.append(path.name.replace("@.", f"@{instance}.", 1))
        else:
            raise ValueError(f"{path.name} is a template with [Install] but no DefaultInstance=")
    return tuple(names)


@dataclass(frozen=True)
class Plan:
    """What activating one release does to systemd. A staged release does nothing to it."""

    staged: bool
    worker: str | None = None
    enable: tuple[str, ...] = ()
    start: tuple[str, ...] = ()
    #: Disabled and stopped when a first install rolls back.
    stop: tuple[str, ...] = ()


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


def links_to(link: Path, *targets: Path) -> bool:
    """Whether `link` is a symlink whose own text is one of `targets`."""
    return link.is_symlink() and os.readlink(link) in {str(target) for target in targets}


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


@dataclass(frozen=True)
class Displaced:
    """Another owner's unit files that an activation replaces, by name, and which of their units
    were enabled and active. The files are kept in `<root>/displaced` until the record closes:
    the release is then proven and later rollbacks go to releases that own the units, or the
    rollback has put the files back."""

    files: tuple[str, ...] = ()
    enabled: tuple[str, ...] = ()
    active: tuple[str, ...] = ()


@dataclass(frozen=True)
class Activation:
    """The write-ahead record of one activation: the release `current` named before it (`origin`,
    None for a first install), the `previous` link it replaces (`prior`) and the release it starts
    (`target`). It is the undo and redo image together: a run that finds it open finishes the
    activation forward or restores both links from it, never from what the links say now."""

    target: Path
    origin: Path | None
    prior: Path | None
    started_at: str
    displaced: Displaced = Displaced()

    @staticmethod
    def path(root: Path) -> Path:
        return root / "activation.json"

    @classmethod
    def read(cls, root: Path) -> Activation | None:
        """The open record, or None. An unreadable record raises: never guessed around."""
        try:
            data = cast(dict[str, object], json.loads(cls.path(root).read_text()))
        except FileNotFoundError:
            return None

        def release(key: str) -> Path | None:
            value = cast("str | None", data[key])
            return None if value is None else Path(value)

        try:
            # Absent from a record written before this field existed.
            displaced = TypeAdapter(Displaced).validate_python(data.get("displaced", {}))
            return cls(
                Path(cast(str, data["to"])), release("from"), release("previous"), str(data["started_at"]), displaced
            )
        except (KeyError, TypeError) as malformed:
            raise ValueError(f"{cls.path(root)} is not an activation record: {malformed!r}") from malformed

    def write(self, root: Path) -> None:
        """Persist the record atomically: a synced temporary file renamed over the record."""
        path = self.path(root)
        staged = path.with_name(path.name + ".new")
        body = {
            "from": self.origin and str(self.origin),
            "to": str(self.target),
            "previous": self.prior and str(self.prior),
            "started_at": self.started_at,
            "displaced": asdict(self.displaced),
        }
        with staged.open("w") as handle:
            _ = handle.write(json.dumps(body, sort_keys=True))
            handle.flush()
            os.fsync(handle.fileno())
        _ = staged.replace(path)
        sync(root)

    @classmethod
    def close(cls, root: Path) -> None:
        cls.path(root).unlink()
        sync(root)
        shutil.rmtree(root / "displaced", ignore_errors=True)


def linked(link: Path) -> Path | None:
    return link.resolve() if link.is_symlink() else None


def download(url: str) -> bytes:
    if not url.startswith("https://"):
        raise ValueError("release assets require HTTPS")
    with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310 -- HTTPS checked above.
        return bytes(response.read())


class StaleRelease(CommandFailed):
    """The product is healthy but runs another release than `current` links."""


@dataclass
class Deployer:
    spec: ReleaseSpec
    run: Run = run_command
    units_dir: Path = Path("/etc/systemd/system")
    sleep: Callable[[float], None] = time.sleep
    fetch_url: Callable[[str], bytes] = download
    #: The running release's credential helper lives next to the interpreter.
    bin: Path = field(default_factory=lambda: Path(sys.executable).parent)
    run_id: str = field(init=False)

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
        _ = self.run(["git", "-C", repo, *auth, "fetch", "--quiet", self.spec.source_repo, self.spec.source_branch])
        _ = self.run(["git", "-C", repo, "checkout", "--quiet", "--force", "--detach", "FETCH_HEAD"])
        folder = self.spec.config_path.parent
        release = self.run(["git", "-C", repo, "rev-parse", f"HEAD:{'' if folder == Path() else folder.as_posix()}"])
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
        _ = self.plan(staged)  # an uninstallable render is refused before it can be activated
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

    def plan(self, release: Path) -> Plan:
        """What activating `release` does to systemd, from that release's own configuration and
        rendered units, never from the running deployer's."""
        spec = self.spec
        pin = spec.load_pin(release / "config" / spec.config_path.name)
        if pin.staged:
            return Plan(staged=True)
        worker = pin.worker_unit or spec.worker_unit
        if spec.timer_units is None:
            enable = installable(release / "systemd")
            start = tuple(unit for unit in enable if unit != worker)
        else:
            enable, start = tuple(unit for unit in (worker, *spec.timer_units) if unit), spec.timer_units
        stop = (worker, *spec.rollback_stop_units, *(enable if spec.timer_units is None else ()))
        return Plan(False, worker, enable, start, tuple(dict.fromkeys(unit for unit in stop if unit)))

    def links(self, release: Path, plan: Plan) -> dict[str, str]:
        """Every name `release` installs in the unit directory, with the unit file it names: each
        file, and each enabled instance of a template. Left to itself `systemctl enable` links an
        instance to the release it resolved, which keeps running that release's file after `current`
        moves and dangles once it is pruned."""
        if plan.staged:
            return {}
        links = {name: name for name in sorted(p.name for p in (release / "systemd").iterdir())}
        for unit in plan.enable:
            template = f"{unit.partition('@')[0]}@{Path(unit).suffix}"
            if unit not in links and template in links:
                links[unit] = template
        return links

    def drifted(self, release: Path) -> dict[str, str]:
        """Each unit of the current release that is no longer installed as the release installs it,
        and why: its link overwritten, masked or removed, its enablement gone, or its timer not
        running. Units are asked about one at a time: systemctl answers yes for several when any
        one of them is."""
        plan = self.plan(release)
        links = self.links(release, plan)
        current = self.spec.root / "current" / "systemd"
        drifted = {
            name: "link overwritten or missing"
            for name, file in links.items()
            if not links_to(self.units_dir / name, current / file)
        }
        enabled = [] if plan.staged else [unit for unit in installable(release / "systemd") if unit in plan.enable]
        queries = [("is-enabled", unit, "not enabled") for unit in enabled]
        queries += [("is-active", unit, "timer not active") for unit in plan.enable if unit.endswith(".timer")]
        for query, unit, reason in queries:
            try:
                _ = self.run(["systemctl", query, "--quiet", unit])
            except CommandFailed:
                _ = drifted.setdefault(unit, reason)
        if drifted:
            self.log("units", "drifted", release=release.name, units=drifted)
        return drifted

    def show(self, unit: str, *properties: str) -> list[str]:
        """The unit's systemd properties; one that systemd does not report is an error, not a default."""
        output = self.run(["systemctl", "show", unit, *(f"--property={name}" for name in properties)])
        found = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
        if missing := [name for name in properties if name not in found]:
            raise CommandFailed("systemctl", 1, f"no {', '.join(missing)} for {unit}")
        return [found[name] for name in properties]

    def restarted(self, worker: str) -> bool:
        """Whether systemd restarted the worker by itself within one contract interval. A worker in
        a restart loop is active, with a consistent process, whenever a run happens to look between
        two crashes; a single recovered crash clears after the interval. An activation's own restart
        resets the count."""
        restarts, started = self.show(worker, "NRestarts", "ExecMainStartTimestampMonotonic")
        if not (restarts.isdecimal() and started.isdecimal()):
            raise CommandFailed("systemctl", 1, f"unreadable restart count for {worker}")
        age = time.clock_gettime(time.CLOCK_MONOTONIC) - int(started) / 1_000_000
        return int(restarts) > 0 and age < INTERVAL_MINUTES * 60

    def displace(self, release: Path, current: Path | None) -> Displaced:
        """Save the unit files that activating `release` will replace and neither it nor `current`
        installed, with the state of their units, so that a rollback gives them back."""
        saved = self.spec.root / "displaced"
        shutil.rmtree(saved, ignore_errors=True)  # left by a run that stopped before its record
        links = self.links(release, self.plan(release))
        own = self.links(current, self.plan(current)) if current else {}
        files = [
            name
            for name, file in links.items()
            if name not in own
            and os.path.lexists(link := self.units_dir / name)
            and not links_to(link, self.spec.root / "current" / "systemd" / file)
        ]
        if not files:
            return Displaced()
        saved.mkdir()
        for name in files:
            copy(self.units_dir / name, saved / name)
        units = [name for name, file in links.items() if "@." not in name and (name in files or file in files)]
        states = {unit: self.show(unit, "UnitFileState", "ActiveState") for unit in units}
        displaced = Displaced(
            tuple(files),
            tuple(unit for unit, (enabled, _) in states.items() if enabled == "enabled"),
            tuple(unit for unit, (_, active) in states.items() if active == "active"),
        )
        self.log("units", "displaced", release=release.name, **asdict(displaced))
        return displaced

    def reinstate(self, name: str) -> None:
        """Put a displaced unit file back, unless its owner already has."""
        installed = self.units_dir / name
        if installed.is_symlink() or not installed.exists():
            copy(self.spec.root / "displaced" / name, installed)

    def retire(self, release: Path, plan: Plan, leaving: Path | None) -> bool:
        """Undo what `leaving` installed that `release` does not: disable and stop the units it
        enabled (and its worker) that `release` does not enable, stop the units whose files
        `release` drops, and unlink those files' links. Called with `current` already on
        `release`; a dropped link is first pointed at `leaving`'s copy so systemctl still resolves
        it. `systemctl disable` also removes the link of a unit whose file lies outside systemd's
        own directories (systemctl(1)), so a link may be gone at any later step, and an interrupted
        run is repeated by first restoring the links of the units to disable. Only links that name
        `current` or `leaving` are this deployer's. Whether any link was removed."""
        if leaving is None or (old := self.plan(leaving)).staged:
            return False
        kept, current = self.links(release, plan), self.spec.root / "current"
        disable = [unit for unit in old.enable if unit not in plan.enable]
        dropped: list[str] = []
        for name, file in self.links(leaving, old).items():
            link, own = self.units_dir / name, leaving / "systemd" / file
            if not os.path.lexists(link):
                needed = name in disable
            else:
                needed = name not in kept and links_to(link, own, current / "systemd" / file)
            if needed:
                swap(link, own)
                if name not in kept:
                    dropped.append(name)
        stop = [name for name in dropped if "@." not in name]
        stop += [old.worker] if old.worker and old.worker != plan.worker else []
        if disable:
            _ = self.run(["systemctl", "disable", "--now", *disable])
        if rest := [unit for unit in dict.fromkeys(stop) if unit not in disable]:
            _ = self.run(["systemctl", "stop", *rest])
        for name in dropped:
            (self.units_dir / name).unlink(missing_ok=True)
        if dropped:
            sync(self.units_dir)
        return bool(dropped)

    def activate(self, release: Path, leaving: Path | None = None) -> None:
        """Retire what `leaving` installed and `release` does not, link the release's units through
        `current`, reload, enable them, restart the worker if there is one and start the rest; a
        staged release installs nothing in systemd."""
        plan = self.plan(release)
        retired = self.retire(release, plan, leaving)
        if plan.staged:
            if retired:
                _ = self.run(["systemctl", "daemon-reload"])
            self.log("units", "staged", release=release.name)
            return
        self.install(plan, self.links(release, plan), plan.worker)

    def repair(self, release: Path, drifted: Mapping[str, str]) -> None:
        """Reinstall the current release's drifted units. The worker restarts only when its own
        unit file was the one replaced."""
        plan = self.plan(release)
        links = {name: file for name, file in self.links(release, plan).items() if name in drifted}
        worker = plan.worker
        replaced = worker in links and not links_to(
            self.units_dir / worker, self.spec.root / "current" / "systemd" / worker
        )
        self.install(plan, links, worker if replaced else None)

    def install(self, plan: Plan, links: Mapping[str, str], restart: str | None) -> None:
        """Install `links` through `current`, reload, enable, restart the worker if asked, start the rest."""
        current = self.spec.root / "current"
        for name, file in links.items():
            swap(self.units_dir / name, current / "systemd" / file)
        _ = self.run(["systemctl", "daemon-reload"])
        if plan.enable:
            _ = self.run(["systemctl", "enable", *plan.enable])
        if restart:
            _ = self.run(["systemctl", "restart", restart])
        if plan.start:
            _ = self.run(["systemctl", "start", *plan.start])

    def live(self, release: Path) -> str | None:
        """Prove that every unit is installed as the release installs it, that the probe reports
        ready on the expected release and, with a worker, that the systemd main process is the one
        it observed and is not in a restart loop; the worker's main PID, if any."""
        if drifted := self.drifted(release):
            raise CommandFailed("installed-units", 1, f"drifted: {', '.join(drifted)}")
        current = self.spec.root / "current"
        worker = self.plan(release).worker
        pid = None
        if worker:
            _ = self.run(["systemctl", "is-active", "--quiet", worker])
            pid = self.run(["systemctl", "show", worker, "-p", "MainPID", "--value"])
            if self.restarted(worker):
                self.log("worker", "restarting", release=release.name, unit=worker)
                raise CommandFailed(worker, 1, "systemd restarted the worker within the last interval")
        try:
            observation = self.spec.health_probe(current, self.run)
        except BaseException as failure:  # A product CLI can exit from inside its probe.
            raise CommandFailed("health-probe", 1, "") from failure
        if worker and observation.pid != pid:
            raise CommandFailed(worker, 1, f"health is for generation {observation.pid}, not main PID {pid}")
        expected = str(release.resolve() / "config" / self.spec.config_path.name)
        if observation.config != expected:
            runs = "the worker runs" if worker else "the probe reports"
            raise StaleRelease(worker or self.spec.product, 1, f"{runs} {observation.config}, not {expected}")
        return pid

    def health(self, release: Path) -> None:
        """The activated release is live on `release`, and its worker, if any, still on the same
        main process after the window."""
        window = self.spec.health_seconds
        self.sleep(window)
        first = self.live(release)
        self.sleep(window)
        if self.live(release) != first:
            raise CommandFailed(self.plan(release).worker or "", 1, "the worker restarted during the health window")

    def restore(self, record: Activation) -> list[str]:
        """Hold `record.target`, then put both links back as the record found them, the restored
        release proven healthy as an activation is, or remove a first install; and give back the
        unit files the target displaced, enabled and active as they were. Every step is
        attempted even when an earlier one fails; the failures are returned, and any failure is an
        incomplete rollback."""
        root = self.spec.root
        current, origin, displaced = root / "current", record.origin, record.displaced
        errors: list[str] = []
        put_back: list[Callable[[], object]] = [partial(self.reinstate, name) for name in displaced.files]
        resume: list[Callable[[], object]] = [
            partial(self.run, ["systemctl", verb, *units])
            for verb, units in (("enable", displaced.enabled), ("start", displaced.active))
            if units
        ]
        reload = partial(self.run, ["systemctl", "daemon-reload"])
        steps: list[Callable[[], object]] = [
            (record.target / ".held").touch,
            lambda: point(root / "previous", record.prior),
        ]
        if origin is not None:  # restored only when the same health proof holds for it
            steps += [
                lambda: swap(current, origin),
                lambda: self.activate(origin, record.target),
                *([*put_back, reload, *resume] if put_back else []),
                lambda: self.health(origin),
            ]
        else:
            try:
                plan = self.plan(record.target)
            except (CommandFailed, OSError, ValueError, KeyError, TypeError) as failure:
                errors.append(failure_summary(failure))
                explicit = (self.spec.worker_unit, *self.spec.rollback_stop_units)
                plan = Plan(False, stop=tuple(unit for unit in explicit if unit))
            links: dict[str, str] = {}
            try:
                links = self.links(record.target, plan)
            except OSError as failure:
                errors.append(failure_summary(failure))

            def relink(name: str) -> None:  # systemctl refuses a unit an earlier attempt unlinked
                if not os.path.lexists(link := self.units_dir / name):
                    swap(link, record.target / "systemd" / links[name])

            def unlink(name: str) -> None:  # `disable` may have removed it already
                if (link := self.units_dir / name).is_symlink():
                    link.unlink()

            stop = plan.stop
            if stop:
                steps += [partial(relink, name) for name in stop if name in links]
                steps.append(lambda: self.run(["systemctl", "disable", "--now", *stop]))
            steps += [partial(unlink, name) for name in links]
            steps += [*put_back, lambda: point(current, None)]
            if not plan.staged:
                steps += [reload, *resume]
        for step in steps:
            try:
                _ = step()
            except (CommandFailed, OSError) as failure:
                errors.append(failure_summary(failure))
        self.log("rollback", "incomplete" if errors else "ok", restored=origin.name if origin else None, errors=errors)
        return errors

    def prune(self) -> None:
        """Remove every release and virtualenv the links no longer name; called only with no
        activation record open, so neither side of an activation is ever removed."""
        root = self.spec.root
        keep = {release for release in (linked(root / "current"), linked(root / "previous")) if release}
        for old in (root / "releases").iterdir():
            if old not in keep:
                shutil.rmtree(old)
        venvs = {(release / "venv").resolve() for release in keep}
        for old in (root / "venvs").iterdir():
            if old not in venvs:
                shutil.rmtree(old)

    def deploy(self) -> tuple[str, str]:
        """One reconciliation to the fetched head: the envelope status and summary. An open
        activation record is settled first; it never ends the run, which then reconciles to the
        head. The one `ok` is returned only for the head's release observed live."""
        head = self.fetch()
        root = self.spec.root
        if (open_record := Activation.read(root)) is not None:
            self.log(
                "activation",
                "recover",
                release=open_record.target.name,
                started_at=open_record.started_at,
                origin=open_record.origin.name if open_record.origin else None,
            )
            _ = self.settle(open_record)
            if Activation.read(root) is not None:
                return "error", (f"activation of {open_record.target.name[:12]} still open: rollback incomplete")
        release = root / "releases" / head
        current = linked(root / "current")
        drifted = self.drifted(current) if current else {}
        held = (release / ".held").exists()
        if current and drifted and (held or current == release):  # a new release links its own units
            self.repair(current, drifted)
        if held:
            self.log("release", "held", release=head)
            return "error", f"{head[:12]} held after a failed activation"
        if current != release:
            if not release.exists():
                self.build(release)
            self.qualify(release)
            record = Activation(
                release,
                current,
                linked(root / "previous"),
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                self.displace(release, current),
            )
            record.write(root)
            self.log("activation", "begin", release=head, origin=current.name if current else None)
            if not self.settle(record):
                return "error", f"{head[:12]} failed activation and is held" + (
                    "; rollback incomplete" if Activation.read(root) is not None else ""
                )
        _ = self.live(release)  # the head's release live: the only success
        if drifted:  # red once: something else on the host writes this product's units
            return "error", f"{head[:12]} running; repaired units: {', '.join(drifted)}"
        self.prune()
        self.log("release", "running", release=head)
        return "ok", f"{head[:12]} running"

    def settle(self, record: Activation) -> bool:
        """Carry an open record to a consistent host and report whether its target is active: link
        `previous` to its origin and `current` to its target, restart onto it and prove it healthy,
        then close it. A failure, or a target already held, is one rollback; the record closes only
        once that rollback is complete, so an incomplete one is retried by the next run. Never the
        run's result: that is `deploy`'s, against the head it fetched."""
        root, release = self.spec.root, record.target
        if not (release / ".held").exists():
            try:
                point(root / "previous", record.origin)
                point(root / "current", release)
                self.log("swap", "ok", release=release.name, previous=record.origin.name if record.origin else None)
                self.activate(release, record.origin)
                self.health(release)
            except (CommandFailed, OSError) as failure:
                self.log("activate", "failed", release=release.name, reason=failure_summary(failure))
            else:
                Activation.close(root)
                self.log("activate", "ok", release=release.name)
                return True
        if not self.restore(record):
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
    deployer = deployer or Deployer(spec)
    with deployer.locked(lock_wait) as held:
        if not held:
            deployer.log("lock", "busy", waited_seconds=lock_wait, exit=BUSY)
            return BUSY
        status, summary = "error", "deploy failed"
        try:
            status, summary = deployer.deploy()
        except (CommandFailed, OSError, ValueError) as failure:
            deployer.log("deploy", "failed", reason=failure_summary(failure))
            summary = f"deploy failed: {type(failure).__name__}"
        finally:
            (publish or publisher(spec))(status, summary)
    return 0 if status == "ok" else 1
