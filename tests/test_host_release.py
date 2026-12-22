# Adapted from nousergon/praxis (tests/test_deploy.py).
# Modified to support multiple products. See NOTICE and LICENSE-praxis.
"""A host release must be hash-locked, qualified, and observed live before success."""

import contextlib
import hashlib
import json
import os
import shlex
import shutil
import sys
import threading
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from nousergon_lib import host_release as deploy
from nousergon_lib.host_release import CommandFailed

MAIN, OTHER = "100", "200"
LIMIT = deploy.ROLLBACK_LIMIT
PRODUCT = "example"
WORKER = f"{PRODUCT}.service"
DEPLOY = f"{PRODUCT}-deploy.service"
TIMER = f"{PRODUCT}-deploy.timer"
BEAT = f"{PRODUCT}-beat.service"
BEAT_TIMER = f"{PRODUCT}-beat.timer"
INSTALL = "[Install]\nWantedBy=timers.target\n"


class Systemd:
    """systemctl against a unit directory, as systemd 255 behaves; `live_host_release.py` runs the
    real one of the CI runner (259, which links an alias to the unit's own link). `enable`
    links to the resolved file, replaces an enablement link of another release but exits 1 on an
    alias or instance link of one, keeps an enablement link that already leads to the file, and exits
    0 having done nothing for a unit without install settings or with only Also=. Starting or
    stopping an unknown unit exits 5; `show` answers for any name."""

    def __init__(self, units_dir: Path) -> None:
        self.units_dir = units_dir
        self.invocations: dict[str, str] = {}  # of the active units
        self.states: dict[str, str] = {}  # of units in any state but active or inactive
        self.count = 0
        self.loaded = self.tree()  # what systemd read at its last reload

    def tree(self) -> dict[str, str]:
        paths = [path for path in self.units_dir.rglob("*") if path.is_symlink() or path.is_file()]
        return {
            str(path.relative_to(self.units_dir)): os.readlink(path) if path.is_symlink() else path.read_text()
            for path in paths
        }

    @property
    def active(self) -> set[str]:
        return set(self.invocations)

    def file(self, unit: str) -> Path | None:
        found = [self.units_dir / name for name in (unit, deploy.template(unit)) if (self.units_dir / name).exists()]
        return found[0] if found else None

    def install(self, file: Path) -> dict[str, list[str]]:
        settings: dict[str, list[str]] = {}
        for line in file.read_text().partition("[Install]")[2].splitlines():
            key, separator, value = line.partition("=")
            if separator:  # an empty value resets the setting
                settings[key] = [*settings.get(key, []), *value.split()] if value else []
        return settings

    def enable(self, unit: str) -> bool:
        if (file := self.file(unit)) is None:
            return False
        outside = file.is_symlink() and Path(os.readlink(file)).parent != self.units_dir
        target = file.resolve() if outside else file
        settings = self.install(file)
        wants = [f"{name}.wants/{unit}" for name in settings.get("WantedBy", [])]
        done = True
        for name in [*settings.get("Alias", []), *([unit] if outside and unit != file.name else [])]:
            link = self.units_dir / name
            if not os.path.lexists(link):
                link.symlink_to(target)
            done = done and link.is_symlink() and os.readlink(link) == str(target)
        for name in wants:
            link = self.units_dir / name
            link.parent.mkdir(exist_ok=True)
            if not link.exists() or link.resolve() != file.resolve():
                link.unlink(missing_ok=True)
                link.symlink_to(target)
        return done

    def start(self, unit: str) -> None:
        self.count += 1
        self.invocations[unit] = f"invocation-{self.count}"

    def __call__(self, verb: str, *argv: str) -> str:
        units = [word for word in argv if not word.startswith("-")]
        if verb == "enable" and False in list(map(self.enable, units)):
            raise CommandFailed("systemctl", 1, "")
        if verb in {"enable", "daemon-reload"}:
            self.loaded = self.tree()
        if verb == "show":
            known = {
                "ActiveState": self.states.get(units[0], "active" if units[0] in self.invocations else "inactive"),
                "InvocationID": self.invocations.get(units[0], ""),
                "FragmentPath": str(self.file(units[0]) or ""),
                "NeedDaemonReload": "no" if self.loaded == self.tree() else "yes",
                **({"MainPID": "0"} if units[0].endswith(".service") else {}),
            }
            asked = [word.removeprefix("--property=") for word in argv if word.startswith("--property=")]
            return "\n".join(f"{name}={known[name]}" for name in asked if name in known)
        if verb == "reset-failed" and units[0] not in self.invocations:
            raise CommandFailed("systemctl", 1, "")  # not loaded
        for unit in units if verb in {"start", "restart", "stop"} else ():
            if self.file(unit) is None and (verb != "stop" or unit not in self.invocations):
                raise CommandFailed("systemctl", 5, "")
            if verb == "stop":
                self.invocations.pop(unit, None)
            elif verb == "restart" or unit not in self.invocations:
                self.start(unit)
        return ""


class Host:
    """A fake host: config checkout, release assets, commands and worker readiness."""

    def __init__(self, tmp_path: Path, *, product: str = PRODUCT) -> None:
        self.product = product
        self.worker = f"{product}.service"
        self.deploy_unit, self.timer = f"{product}-deploy.service", f"{product}-deploy.timer"
        self.beat, self.beat_timer = f"{product}-beat.service", f"{product}-beat.timer"
        self.root, self.units_dir = tmp_path / product, tmp_path / "units"
        self.checkout = self.root / "source"
        self.config_path = Path(product) / "config.yaml"
        self.units_dir.mkdir()
        self.systemd = Systemd(self.units_dir)
        self.commit, self.lock = "a" * 40, b"lock-1"
        self.served = b""
        self.urls: list[str] = []
        self.fail: set[str] = set()
        self.fail_once: set[str] = set()
        self.stopped = False
        self.unhealthy = False
        #: One-shot raw reports of the readiness probe, by the release it is asked about.
        self.report_once: dict[str, str] = {}
        #: Releases whose readiness probe reports not ready, as a product's probe does.
        self.bad: set[str] = set()
        #: Extra keys of the configuration's release pin.
        self.pin_extra: dict[str, object] = {}
        self.passed_at: float | None = None
        self.pids = iter([MAIN] * 100)
        self.stale = 0
        self.running: str | None = None
        self.generation: str | None = None
        self.calls: list[str] = []
        self.unit_content = {
            self.worker: "[Service]\nUser=worker\n[Install]\nWantedBy=multi-user.target\n",
            self.deploy_unit: "[Service]\n",
            self.timer: f"[Timer]\n{INSTALL}",
            self.beat: "[Service]\n",
            self.beat_timer: f"[Timer]\n{INSTALL}",
        }

    def load_pin(self, path: Path) -> deploy.ReleasePin:
        pin = json.loads(path.read_text())
        if preflight := pin.pop("preflight", None):
            pin["preflight"] = deploy.Preflight(tuple(preflight["argv"]), preflight["timeout_seconds"])
        units = deploy.Units((self.worker,), (self.timer, self.beat_timer))
        return deploy.ReleasePin(**pin, units=units)

    def command(self, release: Path) -> list[str]:
        return [str(release / "venv/bin" / self.product), "--config", str(release / "config/config.yaml")]

    def render(self, release: Path, out: Path, run: deploy.Run) -> None:
        _ = run([*self.command(release), "deploy", "--render", str(out)])

    def qualify(self, release: Path) -> list[list[str]]:
        argv = self.command(release)
        return [[*argv, "config", "check"], [*argv, "qualify"]]

    def probe(self, current: Path, run: deploy.Run) -> deploy.HealthObservation:
        """A product's probe: its report is printed on stdout whether or not it is ready."""
        try:
            report = run([*self.command(current), "health", "--ready"])
        except CommandFailed as failure:
            if not failure.stdout:
                raise
            state = json.loads(failure.stdout)
            raise deploy.ProbeFailed({k: v for k, v in state.items() if k != "release"}, state["release"]) from failure
        state = json.loads(report)
        if current.resolve().name in self.bad:
            raise deploy.ProbeFailed({"live": 1, "started": 1, "unstarted": ["slot-2", "slot-3"]}, state["release"])
        return deploy.HealthObservation(str(state["pid"]), state["release"])

    def helper(self, bin_dir: Path) -> str:
        return "!" + shlex.join([str(bin_dir / "git-credential-github-app"), "--mode", "deploy"])

    @property
    def config(self) -> deploy.ReleaseSpec:
        return deploy.ReleaseSpec(
            product=self.product,
            package=f"{self.product}-wheel",
            lock_asset=f"{self.product}-host.lock",
            release_url_template="https://releases.invalid/{package}/v{version}/{asset}",
            user="worker",
            group="worker",
            home=self.root.parent / "home",
            root=self.root,
            python="/usr/bin/python3",
            source_repo="example/host-config",
            config_path=self.config_path,
            load_pin=self.load_pin,
            render_units=self.render,
            qualify_argv=self.qualify,
            health_probe=self.probe,
            metric_namespace="Example/Infra",
            metric_region="example-region",
            health_seconds=0,
            credential_helper=self.helper,
        )

    def run(self, argv: Sequence[str]) -> str:
        line = " ".join(argv)
        self.calls.append(line)
        if once := {word for word in self.fail_once if word in line}:
            self.fail_once -= once
            raise CommandFailed(Path(argv[0]).name, 1, "refused")
        if any(word in line for word in self.fail):
            raise CommandFailed(Path(argv[0]).name, 1, "refused")
        answer = ""
        if argv[0] == "systemctl":
            answer = self.systemd(*argv[1:])
        if argv[:2] == ["git", "init"]:
            (Path(argv[3]) / ".git").mkdir(parents=True)
        elif "checkout" in argv and "FETCH_HEAD" in argv:
            path = self.checkout / self.config_path
            path.parent.mkdir(parents=True, exist_ok=True)
            pin = {"version": "1.0", "lock_sha256": hashlib.sha256(self.lock).hexdigest(), **self.pin_extra}
            _ = path.write_text(json.dumps(pin))
        elif "rev-parse" in argv:
            return self.commit
        elif argv[1:3] == ["-m", "venv"]:
            (Path(argv[3]) / "bin").mkdir(parents=True)
        elif "--render" in argv:
            deploy.write_units(Path(argv[-1]), self.shipped())
        elif line == f"systemctl restart {self.worker}":
            self.running = os.path.realpath(self.root / "current/config/config.yaml")
        elif self.stopped and "--property=ActiveState" in argv and argv[2] == self.worker:
            return answer.replace("=active", "=inactive")
        elif "--property=MainPID" in argv and argv[2] == self.worker:
            main = next(self.pids)
            self.generation = OTHER if self.stale else main
            self.stale = max(self.stale - 1, 0)
            answer = answer.replace("MainPID=0", f"MainPID={main}").replace("InvocationID=", f"InvocationID={main}-")
        elif "health" in argv:
            asked = Path(os.path.realpath(argv[argv.index("--config") + 1])).parent.parent.name
            if (report := self.report_once.pop(asked, None)) is not None:
                return report
            state = self.health(ready="--ready" in argv)
            if not state["healthy"]:
                raise CommandFailed(self.product, 1, "not ready", stdout=json.dumps(state))
            return json.dumps(state)
        return answer

    def health(self, *, ready: bool = False) -> dict[str, object]:
        return {
            "pid": self.generation,
            "release": self.running,
            "healthy": not self.unhealthy and (ready or self.passed_at is not None),
            "passed": self.passed_at is not None,
        }

    def fetch_url(self, url: str) -> bytes:
        self.urls.append(url)
        return self.served or self.lock

    def shipped(self) -> dict[str, str]:
        return self.unit_content

    def deployer(self) -> deploy.Deployer:
        return deploy.Deployer(
            self.config, run=self.run, units_dir=self.units_dir, sleep=lambda _: None, fetch_url=self.fetch_url
        )

    def deploy(self) -> tuple[str, str, str | None]:
        """The envelope status, worker restart count, and release current names."""
        self.calls.clear()
        status, _ = self.deployer().deploy()
        current = self.root / "current"
        restarts = sum(line == f"systemctl restart {self.worker}" for line in self.calls)
        return status, str(restarts), current.resolve().name if current.exists() else None

    def published(self) -> list[str]:
        statuses: list[str] = []
        _ = deploy.main(self.config, publish=lambda status, _: statuses.append(status), deployer=self.deployer())
        return statuses

    def held(self, release: str) -> bool:
        return (self.root / "held" / release).exists()

    def record(self) -> "deploy.Activation | None":
        return deploy.Activation.read(self.root)

    def restarts(self) -> int:
        """Worker restarts in the last run."""
        return sum(line == f"systemctl restart {self.worker}" for line in self.calls)

    def unpublished(self) -> None:
        _ = deploy.main(self.config, publish=Mock(side_effect=OSError), deployer=self.deployer())


def test_an_error_that_could_not_be_published_is_published_by_the_next_run(tmp_path: Path) -> None:
    host = Host(tmp_path)
    host.fail_once = {" fetch "}
    with pytest.raises(OSError):
        host.unpublished()
    assert host.published() == ["error"]
    assert host.published() == ["ok"]


def test_an_unchanged_head_with_a_stopped_or_stalled_worker_reports_failure_not_ok(tmp_path: Path) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    assert any(line.endswith("/current/config/config.yaml health --ready") for line in host.calls)
    host.stopped = True
    assert host.published() == ["error"]
    host.stopped, host.unhealthy = False, True  # active and live, but its slot's worker is gone
    assert host.published() == ["error"]


def test_a_fresh_host_with_no_completed_pass_deploys_while_progress_health_still_fails(tmp_path: Path) -> None:
    """Deploy waits for readiness, not progress: a first install has no completed pass, and gating it
    on one would roll back every first install; the heartbeat alarm owns progress."""
    fresh = Host(tmp_path)
    assert fresh.deploy() == ("ok", "1", fresh.commit)
    assert fresh.health(ready=True)["healthy"]
    progress = fresh.health()
    assert (progress["healthy"], progress["passed"]) == (False, False)


def test_of_two_concurrent_deploys_exactly_one_activates_and_the_other_exits_busy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two runs that both swapped `current` and restarted the worker could each roll back the
    other's release; the host lock lets one through and turns the other away with `BUSY`."""
    fake = Host(tmp_path)
    inside, release = threading.Event(), threading.Event()
    first = fake.deployer()

    def window(_: float) -> None:  # the first run waits in its health window, holding the lock
        inside.set()
        _ = release.wait(10)

    first.sleep = window
    published: list[str] = []
    results: list[int] = []
    runner = threading.Thread(
        target=lambda: results.append(
            deploy.main(fake.config, publish=lambda status, _: published.append(status), deployer=first)
        )
    )
    runner.start()
    assert inside.wait(10)
    calls = len(fake.calls)
    second = deploy.main(
        fake.config, publish=lambda status, _: published.append(status), deployer=fake.deployer(), lock_wait=0
    )
    assert len(fake.calls) == calls  # the second run touched nothing
    release.set()
    runner.join(10)
    assert (second, results, published) == (deploy.BUSY, [0], ["ok"])
    assert sum(line == f"systemctl restart {WORKER}" for line in fake.calls) == 1
    busy = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"busy"' in line]
    assert [(entry["step"], entry["exit"]) for entry in busy] == [("lock", deploy.BUSY)]


#: Every durable write of an activation, in order; a stop just after each must not lose the
#: predecessor (the review finding: `current` moved before `previous` recorded the release it left).
#: The last three are written only when an activation fails or is superseded.
BOUNDARIES = (
    "record written",
    "previous swapped",
    "current swapped",
    "restart",
    "record cleared",
    "phase written",
    "attempts incremented",
    "superseding record written",
)


@pytest.mark.parametrize("first_install", [False, True], ids=["upgrade", "first install"])
@pytest.mark.parametrize("boundary", BOUNDARIES)
def test_an_activation_stopped_at_any_write_never_loses_its_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str, first_install: bool
) -> None:
    """A stop after any durable write interrupts the run before it can recover. It
    is resolved by the next run from the activation record: `current` the new release, running
    and proven, or the origin again when the new release failed; `previous` the release it
    replaced, and that release never pruned; a third run changes nothing."""
    fake = Host(tmp_path)
    origin = None if first_install else fake.commit
    if not first_install:
        _ = fake.deploy()
        fake.commit = "b" * 40
    failing = boundary in ("phase written", "attempts incremented")
    if failing:
        fake.bad = {fake.commit}
    elif boundary == "superseding record written":  # an open record whose rollback does not finish
        fake.bad = {fake.commit, *([origin] if origin else [])}
        fake.fail = {"systemctl stop"} if first_install else set()
        assert fake.deploy()[0] == "error" and fake.record() is not None
        fake.commit = "c" * 40
    record, close, point = deploy.Activation.write, deploy.Activation.close, deploy.point

    def stop(hit: bool) -> None:
        if hit:
            raise SystemExit(boundary)

    def write(self: deploy.Activation, root: Path) -> None:
        record(self, root)
        rolling_back = self.phase == "rolling_back"
        stop(
            boundary == "record written"
            or (boundary == "phase written" and rolling_back and self.attempts == 0)
            or (boundary == "attempts incremented" and rolling_back and self.attempts > 0)
            or (boundary == "superseding record written" and self.superseded is not None)
        )

    def closed(root: Path) -> None:
        close(root)
        stop(boundary == "record cleared")

    def link(path: Path, target: Path | None) -> None:
        point(path, target)
        stop(f"{path.name} swapped" == boundary)

    def run(argv: Sequence[str]) -> str:
        out = Host.run(fake, argv)
        stop(boundary == "restart" and " ".join(argv) == f"systemctl restart {WORKER}")
        return out

    monkeypatch.setattr(deploy.Activation, "write", write)
    monkeypatch.setattr(deploy.Activation, "close", staticmethod(closed))
    monkeypatch.setattr(deploy, "point", link)
    monkeypatch.setattr(fake, "run", run)
    with pytest.raises(SystemExit):
        _ = fake.deploy()
    monkeypatch.undo()
    if not failing:
        fake.bad, fake.fail = set(), set()
    status, _, current = fake.deploy()
    previous = fake.root / "previous"
    assert not deploy.Activation.path(fake.root).exists()
    if failing:
        assert (status, current, fake.held(fake.commit)) == ("error", origin, True)
        assert not previous.is_symlink()
        assert fake.deploy() == ("error", "0", origin)
        return
    assert (status, current) == ("ok", fake.commit)
    assert fake.running == os.path.realpath(fake.root / "releases" / fake.commit / "config/config.yaml")
    assert (previous.resolve().name if previous.is_symlink() else None) == origin
    if origin:
        assert (fake.root / "releases" / origin / "systemd").is_dir()
    assert fake.deploy() == ("ok", "0", fake.commit)


@pytest.mark.parametrize("healthy", [True, False], ids=["newer head healthy", "newer head unhealthy"])
def test_a_run_that_recovers_an_open_activation_still_deploys_the_newer_desired_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, healthy: bool
) -> None:
    """The review finding: a run that found an open record for release A after the source moved to
    B reported A's recovery as the run's success. Recovery only settles A; the run then activates B
    and reports success only for B live, or an error with A restored when B fails its health."""
    fake = Host(tmp_path)
    first = fake.commit

    def run(argv: Sequence[str]) -> str:
        out = Host.run(fake, argv)
        if " ".join(argv) == f"systemctl restart {WORKER}":
            raise SystemExit("stopped with the activation record open")
        return out

    monkeypatch.setattr(fake, "run", run)
    with pytest.raises(SystemExit):
        _ = fake.deploy()
    monkeypatch.undo()
    assert deploy.Activation.read(fake.root) is not None
    fake.commit = "b" * 40
    if not healthy:  # A's recovery and its restore prove healthy; B restarts inside its window
        fake.pids = iter([MAIN, MAIN, MAIN, OTHER, *[MAIN] * 100])
    status, summary = fake.deployer().deploy()
    current = (fake.root / "current").resolve().name
    assert not deploy.Activation.path(fake.root).exists()
    if healthy:
        assert (status, current, summary) == ("ok", fake.commit, f"{fake.commit[:12]} running")
        assert fake.running == os.path.realpath(fake.root / "releases" / fake.commit / "config/config.yaml")
        assert (fake.root / "previous").resolve().name == first
    else:
        assert (status, current) == ("error", first) and first[:12] not in summary
        assert fake.held(fake.commit)
        fake.pids = iter([MAIN] * 100)
        assert fake.published() == ["error"]


def test_a_rollback_stopped_midway_is_finished_by_the_next_run_from_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record stays open through a rollback, so a stop inside it restores the true origin and
    its `previous`, not whatever the half-restored links name."""
    fake = Host(tmp_path)
    for commit in ("a" * 40, "b" * 40):
        fake.commit = commit
        _ = fake.deploy()
    fake.commit = "c" * 40
    fake.bad = {fake.commit}
    swap = deploy.swap

    def link(path: Path, target: Path) -> None:
        swap(path, target)
        if path.name == "current" and target.name == "b" * 40:
            raise SystemExit("stopped in the rollback")

    monkeypatch.setattr(deploy, "swap", link)
    with pytest.raises(SystemExit):
        _ = fake.deploy()
    monkeypatch.undo()
    assert fake.deploy() == ("error", "1", "b" * 40)
    assert (fake.root / "previous").resolve().name == "a" * 40
    assert fake.held("c" * 40)
    assert not deploy.Activation.path(fake.root).exists()
    assert fake.deploy() == ("error", "0", "b" * 40)


def test_a_new_lock_builds_its_own_venv_and_prunes_to_current_and_previous(tmp_path: Path) -> None:
    host = Host(tmp_path)
    first = host.commit
    for number, commit in enumerate(("b" * 40, "c" * 40), start=2):
        host.commit, host.lock = commit, f"lock-{number}".encode()
        assert host.deploy() == ("ok", "1", commit)
    assert {p.name for p in (host.root / "releases").iterdir()} == {"b" * 40, "c" * 40}
    assert len(list((host.root / "venvs").iterdir())) == 2
    assert (host.root / "previous").resolve().name == "b" * 40 and first not in str(host.calls)


def test_a_lock_that_does_not_match_its_pinned_digest_is_never_installed(tmp_path: Path) -> None:
    host = Host(tmp_path)
    host.served = b"tampered"
    assert host.published() == ["error"]
    assert not any("pip" in line for line in host.calls) and not (host.root / "current").exists()


def test_a_release_that_fails_qualification_never_replaces_the_running_one(tmp_path: Path) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    first, host.commit = host.commit, "b" * 40
    host.fail = {" qualify"}
    with pytest.raises(CommandFailed):
        _ = host.deploy()
    assert (host.root / "current").resolve().name == first
    assert not any("restart" in line for line in host.calls)


@pytest.mark.parametrize(
    "failure",
    [
        "restarted",
        "stopped",
        "no progress",
        "probe exits",
        "earlier generation",
        "unit link",
        "systemctl restart",
        "daemon-reload",
    ],
)
def test_any_failure_after_the_swap_restores_the_previous_release_and_holds_the_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    host = Host(tmp_path)
    first = host.commit
    _ = host.deploy()
    host.commit = "b" * 40
    deployer = host.deployer()

    def on_restart(change: Any) -> None:
        """Apply `change` once the new release's worker is restarted, after the origin was observed."""

        def run(argv: Sequence[str]) -> str:
            out = Host.run(host, argv)
            if " ".join(argv) == f"systemctl restart {WORKER}" and change not in armed:
                armed.append(change)
                change()
            return out

        armed: list[Any] = []
        deployer.run = run

    if failure == "restarted":  # a new main PID within the window; the restored one stays put
        host.pids = iter([MAIN, MAIN, OTHER, *[MAIN] * 100])
    elif failure == "stopped":  # the first look at the new worker finds it inactive
        pid = iter([True])
        on_restart(
            lambda: monkeypatch.setattr(
                host.systemd, "states", Mock(get=lambda unit, state: "failed" if next(pid, None) else state)
            )
        )
    elif failure == "no progress":
        host.bad = {host.commit}
    elif failure == "probe exits":

        def probe(current: Path, run: deploy.Run) -> deploy.HealthObservation:
            if current.resolve().name == host.commit:
                raise SystemExit("probe exited")
            return host.probe(current, run)

        deployer.spec = replace(deployer.spec, health_probe=probe)
    elif failure == "earlier generation":  # healthy records, but not written by this activation
        on_restart(lambda: setattr(host, "stale", 1))
    elif failure == "unit link":  # a filesystem error while linking the units, raised once
        swap, failed = deploy.swap, list[Path]()

        def link(path: Path, target: Path) -> None:
            if path.parent == host.units_dir and not failed:
                failed.append(path)
                raise PermissionError(path)
            swap(path, target)

        monkeypatch.setattr(deploy, "swap", link)
    else:
        host.fail_once = {failure}  # the rollback's own activation succeeds
    status, summary = deployer.deploy()
    assert (status, (host.root / "current").resolve().name) == ("error", first)
    assert "rollback incomplete" not in summary  # the restored release proved healthy
    assert host.held(host.commit)
    host.pids = iter([MAIN] * 100)
    assert host.deploy() == ("error", "0", first)


def test_malformed_health_report_rolls_back_the_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from nousergon_lib import fleet_check_result

    host = Host(tmp_path)
    assert host.deploy() == ("ok", "1", host.commit)
    releases = host.root / "releases"
    previous = releases / host.commit
    host.commit = "b" * 40
    rejected = releases / host.commit
    host.unit_content[WORKER] += "PrivateTmp=yes\n"
    host.report_once = {host.commit: "{malformed"}
    emit, boto3 = Mock(), Mock()
    monkeypatch.setattr(fleet_check_result, "emit", emit)
    monkeypatch.setattr(deploy.importlib, "import_module", lambda _: boto3)

    assert deploy.main(host.config, deployer=host.deployer()) == 1

    assert (host.root / "current").resolve() == previous
    assert host.running == str(previous.resolve() / "config" / host.config_path.name)
    for unit in (previous / "systemd").iterdir():
        assert (host.units_dir / unit.name).resolve() == unit.resolve()
    assert host.held(rejected.name)
    assert not deploy.Activation.path(host.root).exists()
    emit.assert_called_once()
    assert emit.call_args.args[0]["status"] == "error"
    log = capsys.readouterr().out
    assert "health probe failed: JSONDecodeError" in log
    assert "{malformed" not in log
    boto3.client.return_value.put_metric_data.assert_called_once_with(
        Namespace=host.config.metric_namespace,
        MetricData=[{"MetricName": f"{PRODUCT}_deploy_ok", "Value": 0, "Unit": "Count"}],
    )


@pytest.mark.parametrize("failure", ["daemon-reload", " health"])
def test_a_rollback_whose_restore_fails_still_holds_the_commit_and_reports_it(tmp_path: Path, failure: str) -> None:
    """A restore step that fails, or a restored release that is not proven healthy: the record waits
    with its attempt counted, and once it is spent the commit is held for good."""
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit, host.fail = "b" * 40, {failure}
    status, summary = host.deployer().deploy()
    assert status == "error" and "rollback incomplete" in summary
    assert (record := host.record()) is not None and (record.phase, record.attempts) == ("rolling_back", 1)
    for _ in range(LIMIT - 1):
        _ = host.deploy()
    assert (record := host.record()) is not None and (record.phase, record.attempts) == ("stuck", LIMIT)
    assert host.held(host.commit)


def test_a_failed_first_install_leaves_no_release_running(tmp_path: Path) -> None:
    host = Host(tmp_path)
    host.pids = iter([MAIN, OTHER] * 50)
    status, _, current = host.deploy()
    assert (status, current) == ("error", None)
    assert host.systemd.active == set()
    assert not any(path.is_symlink() for path in host.units_dir.rglob("*"))
    assert not deploy.Activation.path(host.root).exists()


def test_git_fetch_uses_the_configured_source_and_credential_helper(tmp_path: Path) -> None:
    host = Host(tmp_path)
    deployer = host.deployer()
    deployer.spec = replace(deployer.spec, source_branch="stable")
    assert deployer.fetch() == host.commit
    (fetch,) = [call for call in host.calls if " fetch " in call]
    assert "credential.helper= -c" in fetch
    assert "credential.useHttpPath=true" in fetch
    assert "credential.helper=!" in fetch and "--mode deploy" in fetch
    assert fetch.endswith("fetch --quiet example/host-config stable")


def test_the_contract_names_exactly_what_a_run_publishes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A registry row or alarm checked against `--contract` watches what the run really sends."""
    from nousergon_lib import fleet_check_result

    host, sent = Host(tmp_path), list[dict[str, Any]]()

    class CloudWatch:
        def put_metric_data(self, **request: Any) -> None:
            sent.append(request)

    class Boto3:
        def client(self, *_: object, **__: object) -> CloudWatch:
            return CloudWatch()

    def emit(envelope: dict[str, Any], **_: object) -> None:
        sent.append(envelope)

    def import_module(name: str) -> Boto3:
        assert name == "boto3"
        return Boto3()

    monkeypatch.setattr(deploy.importlib, "import_module", import_module)
    monkeypatch.setattr(fleet_check_result, "emit", emit)
    deploy.publisher(host.config)("ok", "deployed")
    envelope, metric = sent
    declared = deploy.contract(host.product, host.config.metric_namespace)
    bucket, key = fleet_check_result.RESEARCH_BUCKET, fleet_check_result.key_for(envelope["check_id"])
    assert declared["envelope"] == f"s3://{bucket}/{key}"
    assert envelope["check_id"] == declared["component_id"]
    assert envelope["cadence_minutes"] == declared["interval_minutes"]
    named = {"namespace": metric["Namespace"], "name": metric["MetricData"][0]["MetricName"]}
    assert declared["metric"] == named
    assert metric["MetricData"] == [{"MetricName": f"{PRODUCT}_deploy_ok", "Value": 1, "Unit": "Count"}]
    sent.clear()
    deploy.publisher(host.config)("error", "unready")
    failure, metric = sent
    assert (failure["status"], failure["summary"]) == ("error", "unready")
    assert metric["MetricData"] == [{"MetricName": f"{PRODUCT}_deploy_ok", "Value": 0, "Unit": "Count"}]


#: A missing-data alarm on the deploy metric, as an operator's alarm definition states it.
ALARM = {
    "MetricName": f"{PRODUCT}_deploy_ok",
    "Namespace": "Example/Infra",
    "Period": 3600,
    "EvaluationPeriods": 2,
    "TreatMissingData": "breaching",
    "Statistic": "Sum",
    "ComparisonOperator": "LessThanThreshold",
    "Threshold": 1,
    "ActionsEnabled": True,
    "AlarmActions": ["example-alerts-topic"],
    "OKActions": [],
}


@pytest.mark.parametrize(
    ("change", "mismatch"),
    [
        ({}, None),
        ({"Namespace": "Other/Infra"}, "Namespace"),
        ({"TreatMissingData": "notBreaching"}, "TreatMissingData"),
        ({"Period": 60, "EvaluationPeriods": 1}, "window"),
        ({"Period": None}, "Period x EvaluationPeriods"),
        ({"ActionsEnabled": False}, "ActionsEnabled"),
        ({"AlarmActions": []}, "AlarmActions"),
        ({"AlarmActions": [None]}, "AlarmActions"),
        ({"Threshold": 0}, "condition"),
        ({"Threshold": 2}, "condition"),
        ({"ComparisonOperator": "GreaterThanThreshold"}, "condition"),
        ({"ComparisonOperator": None}, "condition"),
        ({"ComparisonOperator": ["LessThanThreshold"]}, "condition"),
        ({"Statistic": "SampleCount"}, "condition"),
    ],
)
def test_an_alarm_that_does_not_page_on_the_contract_metric_going_missing_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], change: dict[str, Any], mismatch: str | None
) -> None:
    """An alarm that watches another metric, treats missing data as fine, never breaches on failed
    runs, or fires inside one healthy interval never pages for a stopped deploy, or pages for a
    healthy one."""
    alarm = tmp_path / "alarm.json"
    stated = {key: value for key, value in {**ALARM, **change}.items() if value is not None}
    _ = alarm.write_text(json.dumps(stated))
    code = deploy.describe(PRODUCT, "Example/Infra", alarm)
    report = json.loads(capsys.readouterr().out)
    assert (code, report["ok"]) == ((0, True) if mismatch is None else (1, False))
    assert [line.split(":")[0] for line in report["mismatches"]] == ([mismatch] if mismatch else [])


def test_a_second_product_keeps_its_commands_assets_and_signals_separate(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = Host(tmp_path, product="alternate")
    sent: list[dict[str, object]] = []

    class CloudWatch:
        def put_metric_data(self, **request: object) -> None:
            sent.append(request)

    class Boto3:
        def client(self, service: str, *, region_name: str) -> CloudWatch:
            assert (service, region_name) == ("cloudwatch", "other-region")
            return CloudWatch()

    def emit(**envelope: object) -> None:
        sent.append(envelope)

    monkeypatch.setattr(deploy, "emit_result", emit)
    monkeypatch.setattr(deploy.importlib, "import_module", lambda _: Boto3())
    worker = host.deployer()
    worker.spec = replace(
        host.config,
        metric_namespace="Other/Deploy",
        metric_region="other-region",
    )
    assert deploy.main(worker.spec, deployer=worker) == 0
    assert host.urls == ["https://releases.invalid/alternate-wheel/v1.0/alternate-host.lock"]
    assert "systemctl restart alternate.service" in host.calls
    assert any("/bin/alternate " in call and call.endswith(" qualify") for call in host.calls)
    assert any("--require-hashes" in call and call.endswith("/alternate-host.lock") for call in host.calls)
    assert (host.root / "current/config/config.yaml").is_file()
    assert sent[0]["check_id"] == "alternate_deploy"
    assert sent[1] == {
        "Namespace": "Other/Deploy",
        "MetricData": [{"MetricName": "alternate_deploy_ok", "Value": 1, "Unit": "Count"}],
    }
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert {entry["component"] for entry in logs} == {"alternate_deploy"}
    assert all(entry["run_id"].startswith("alternate-deploy:") for entry in logs)


SLOT_TIMER, SLOT, HEALTH_TIMER = "example-slot@.timer", "example-slot@agent.timer", "example-health.timer"


class WorkerlessHost(Host):
    """A product with no worker, its lock committed in the config checkout, and its units declared
    by its own configuration."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.staged = False
        self.failing: str | None = None
        self.workers: list[str] = []
        self.enable = [SLOT]
        #: Whether the product renders an enableable unit it does not declare.
        self.ships_undeclared = False
        self.unit_content = {
            SLOT_TIMER: f"[Timer]\nOnCalendar=hourly\n{INSTALL}",
            "example-swap@.service": "[Service]\nType=oneshot\n",
            HEALTH_TIMER: f"[Timer]\nOnCalendar=hourly\n{INSTALL}",
            "example-health.service": "[Service]\nType=oneshot\n",
        }

    def shipped(self) -> dict[str, str]:
        declared = {deploy.template(unit) for unit in [*self.workers, *self.enable]}
        return {
            name: text
            for name, text in self.unit_content.items()
            if self.ships_undeclared or name in declared or "[Install]" not in text
        }

    def load_pin(self, path: Path) -> deploy.ReleasePin:
        pin = json.loads(path.read_text())
        units = deploy.Units(tuple(pin.pop("workers")), tuple(pin.pop("enable")))
        return deploy.ReleasePin(**pin, units=units)

    def run(self, argv: Sequence[str]) -> str:
        out = super().run(argv)
        if "checkout" in argv and "FETCH_HEAD" in argv:
            path = self.checkout / self.config_path
            stated = {"staged": self.staged, "workers": self.workers, "enable": self.enable}
            _ = path.write_text(json.dumps({**json.loads(path.read_text()), **stated}))
            _ = (path.parent / "host.lock").write_bytes(self.served or self.lock)
        return out

    def probe(self, current: Path, run: deploy.Run) -> deploy.HealthObservation:
        if self.unhealthy or current.resolve().name == self.failing:
            raise CommandFailed(self.product, 1, "unready")
        return deploy.HealthObservation(None, os.path.realpath(current / "config/config.yaml"))

    @property
    def config(self) -> deploy.ReleaseSpec:
        return replace(
            super().config,
            package="",
            lock_asset="",
            release_url_template="",
            lock_path=self.config_path.parent / "host.lock",
        )

    def systemctl(self) -> list[str]:
        """The calls that change something."""
        return [line for line in self.calls if line.startswith("systemctl") and "systemctl show" not in line]

    def state(self) -> dict[str, object]:
        """Everything a deploy leaves on the host, apart from where the test put it."""

        current, previous = (deploy.linked(self.root / name) for name in ("current", "previous"))
        units = self.systemd.tree()
        return {
            "units": {name: text.replace(str(self.root.parent), "") for name, text in units.items()},
            "loaded": self.systemd.loaded == units,
            "active": self.systemd.active,
            "current": current and current.name,
            "previous": previous and previous.name,
            "open": deploy.Activation.path(self.root).exists() or (self.root / "displaced").exists(),
        }


def test_without_a_worker_a_commit_that_enables_a_unit_restarts_nothing(tmp_path: Path) -> None:
    """A product whose long-running process another unit promotes must not be bounced on every
    config commit, and the units to enable are the activated release's, not the running deployer's."""
    host = WorkerlessHost(tmp_path)
    assert host.deploy() == ("ok", "0", host.commit)
    assert host.urls == [] and any(call.endswith("/host.lock") and "--require-hashes" in call for call in host.calls)
    reload = "systemctl daemon-reload"
    assert host.systemctl() == [reload, f"systemctl enable {SLOT}", f"systemctl start --no-block {SLOT}"]
    listen, both = "example-listen.socket", f"{SLOT} {HEALTH_TIMER}"
    host.unit_content[listen] = "[Socket]\n[Install]\nWantedBy=sockets.target\n"
    host.commit, host.enable = "b" * 40, [SLOT, HEALTH_TIMER, listen]
    assert host.deploy() == ("ok", "0", host.commit)
    starts = [f"systemctl start --no-block {units}" for units in (both, listen)]
    assert host.systemctl() == [reload, f"systemctl enable {both} {listen}", *starts]


@pytest.mark.parametrize("enable", ["example-slot@.timer", "example-absent.timer"])
def test_a_declared_unit_that_cannot_be_enabled_is_refused_before_activation(tmp_path: Path, enable: str) -> None:
    host = WorkerlessHost(tmp_path)
    host.enable = [enable]
    assert host.published() == ["error"]
    assert not (host.root / "current").exists() and list(host.units_dir.iterdir()) == []


@pytest.mark.parametrize("install", ["", "[Install]\nAlso=example-health.timer\n", f"{INSTALL}WantedBy=\n"])
def test_a_declared_unit_that_systemctl_enables_by_no_link_fails_its_activation(tmp_path: Path, install: str) -> None:
    """`systemctl enable` exits 0 for it, so the unit would silently never start at boot."""
    host = WorkerlessHost(tmp_path)
    host.unit_content["example-boot.timer"] = f"[Timer]\n{install}"
    host.enable = ["example-boot.timer"]
    assert host.deploy() == ("error", "0", None)
    assert host.systemd.tree() == {} and host.systemd.active == set() and not host.state()["open"]


def test_a_staged_release_leaves_units_owned_by_another_deployer_until_a_commit_clears_staged(
    tmp_path: Path,
) -> None:
    host = WorkerlessHost(tmp_path)
    host.enable = [SLOT, HEALTH_TIMER]
    owned = host.units_dir / HEALTH_TIMER
    _ = owned.write_text("owned elsewhere")
    host.staged = True
    assert host.deploy() == ("ok", "0", host.commit)
    assert host.systemctl() == [] and list(host.units_dir.iterdir()) == [owned]
    assert (host.root / "current/systemd" / SLOT_TIMER).is_file()
    host.commit, host.staged = "b" * 40, False
    assert host.deploy() == ("ok", "0", host.commit)
    assert owned.resolve() == host.root / "releases" / host.commit / "systemd" / HEALTH_TIMER
    assert host.systemd.active == {SLOT, HEALTH_TIMER}


def test_a_committed_lock_that_does_not_match_its_pinned_digest_is_never_installed(tmp_path: Path) -> None:
    host = WorkerlessHost(tmp_path)
    host.served = b"tampered"
    assert host.published() == ["error"]
    assert not any("pip" in line for line in host.calls) and not (host.root / "current").exists()


@pytest.mark.parametrize("change", ["unit dropped", "staged"])
def test_what_a_release_no_longer_declares_is_stopped_and_disabled(tmp_path: Path, change: str) -> None:
    host = WorkerlessHost(tmp_path)
    host.enable = [SLOT, HEALTH_TIMER]
    _ = host.deploy()
    host.commit, host.enable, host.staged = "b" * 40, [SLOT], change == "staged"
    assert host.deploy() == ("ok", "0", host.commit)
    assert host.systemd.active == (set() if change == "staged" else {SLOT})
    assert not any(HEALTH_TIMER in name for name in host.systemd.tree())
    assert all(link.exists() for link in host.units_dir.rglob("*"))


def test_the_virtualenv_the_running_deployer_imports_from_is_not_pruned(tmp_path: Path) -> None:
    host = WorkerlessHost(tmp_path)
    deployer = host.deployer()
    deployer.bin = host.root / "venvs" / "older" / "bin"
    deployer.bin.mkdir(parents=True)
    assert deployer.deploy()[0] == "ok"
    assert deployer.bin.is_dir()


def test_a_unit_another_owner_took_over_is_neither_stopped_nor_removed_when_the_release_drops_it(
    tmp_path: Path,
) -> None:
    host = WorkerlessHost(tmp_path)
    host.enable = [SLOT, HEALTH_TIMER]
    _ = host.deploy()
    taken = host.units_dir / HEALTH_TIMER
    taken.unlink()
    _ = taken.write_text("[Timer]\nowner=other\n")
    host.commit, host.enable = "b" * 40, [SLOT]
    del host.unit_content[HEALTH_TIMER]
    assert host.deploy() == ("ok", "0", host.commit)
    assert HEALTH_TIMER in host.systemd.active and "owner=other" in taken.read_text()


def test_a_deploy_does_not_stop_the_service_it_runs_in_when_the_release_drops_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run ended before the renamed deploy timer was started, and nothing deployed again."""
    host = WorkerlessHost(tmp_path)
    host.unit_content |= {"old-deploy.timer": f"[Timer]\n{INSTALL}", "old-deploy.service": "[Service]\n"}
    host.enable = ["old-deploy.timer"]
    _ = host.deploy()
    host.systemd.start("old-deploy.service")
    monkeypatch.setenv("INVOCATION_ID", host.systemd.invocations["old-deploy.service"])
    for kind in ("timer", "service"):
        host.unit_content[f"new-deploy.{kind}"] = host.unit_content.pop(f"old-deploy.{kind}")
    host.commit, host.enable = "b" * 40, ["new-deploy.timer"]
    run, timer_active = host.run, list[bool]()

    def watched(argv: Sequence[str]) -> str:
        if argv[1] == "stop":  # killed here, a host without a timer would not deploy until a reboot
            timer_active.append("new-deploy.timer" in host.systemd.active)
        return run(argv)

    monkeypatch.setattr(host, "run", watched)
    assert host.deploy() == ("ok", "0", host.commit)
    assert host.systemd.active == {"old-deploy.service", "new-deploy.timer"}
    assert not (host.units_dir / "old-deploy.service").is_symlink()
    assert timer_active == [True]


class Source:
    """A real configuration repository shared by several products, so the ids are Git's own."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        _ = self.git("init", "--quiet", "--initial-branch=main")

    def git(self, *argv: str) -> str:
        identity = ("-c", "user.name=example", "-c", "user.email=example@example.invalid")
        return deploy.run_command(["git", "-C", str(self.path), *identity, *argv])

    def commit(self, name: str, text: str) -> str:
        path = self.path / name
        path.parent.mkdir(exist_ok=True)
        _ = path.write_text(text)
        _ = self.git("add", "--all")
        commit = self.git("commit-tree", "-m", name, self.git("write-tree"))
        _ = self.git("update-ref", "refs/heads/main", commit)
        return commit


class SourcedHost(Host):
    """A host whose configuration comes from `Source` through real Git commands."""

    def __init__(self, tmp_path: Path, source: Source, *, product: str = PRODUCT) -> None:
        tmp_path.mkdir(exist_ok=True)
        super().__init__(tmp_path, product=product)
        self.source = source

    @property
    def config(self) -> deploy.ReleaseSpec:
        return replace(super().config, source_repo=str(self.source.path), credential_helper=None)

    def run(self, argv: Sequence[str]) -> str:
        if argv[0] != "git":
            return super().run(argv)
        self.calls.append(" ".join(argv))
        return deploy.run_command(argv)

    def pin(self, version: str = "1.0") -> str:
        return json.dumps({"version": version, "lock_sha256": hashlib.sha256(self.lock).hexdigest()})


def test_a_commit_that_changes_only_another_product_neither_rebuilds_nor_restarts_this_one(tmp_path: Path) -> None:
    source = Source(tmp_path / "source")
    host = SourcedHost(tmp_path, source)
    _ = source.commit("example/config.yaml", host.pin())
    status, restarts, first = host.deploy()
    assert (status, restarts) == ("ok", "1")
    _ = source.commit("other/config.yaml", "unrelated")
    assert host.deploy() == ("ok", "0", first)
    assert not any("--render" in call for call in host.calls)
    _ = source.commit("example/config.yaml", host.pin("1.1"))
    status, restarts, second = host.deploy()
    assert (status, restarts) == ("ok", "1") and second != first


def test_a_link_out_of_the_products_folder_is_refused_because_its_content_would_change_unseen(tmp_path: Path) -> None:
    source = Source(tmp_path / "source")
    host = SourcedHost(tmp_path, source)
    _ = source.commit("shared/limits.conf", "one")
    (source.path / "example").mkdir()
    (source.path / "example/limits.conf").symlink_to("../shared/limits.conf")
    _ = source.commit("example/config.yaml", host.pin())
    with pytest.raises(ValueError, match="limits.conf links outside"):
        _ = host.deploy()
    assert not (host.root / "current").exists()


def test_another_products_fetch_between_this_ones_fetch_and_build_does_not_change_what_is_built(
    tmp_path: Path,
) -> None:
    source = Source(tmp_path / "source")
    host = SourcedHost(tmp_path / "first", source)
    other = SourcedHost(tmp_path / "second", source, product="other")
    _ = source.commit("other/config.yaml", other.pin())
    _ = source.commit("example/config.yaml", host.pin())
    deployer = host.deployer()
    release = host.root / "releases" / deployer.fetch()
    _ = source.commit("example/config.yaml", host.pin("2.0"))
    _ = other.deployer().fetch()
    deployer.build(release)
    assert json.loads((release / "config/config.yaml").read_text())["version"] == "1.0"


def test_a_symlinked_product_folder_is_refused_because_its_content_is_not_what_its_id_names(tmp_path: Path) -> None:
    source = Source(tmp_path / "source")
    host = SourcedHost(tmp_path, source)
    _ = source.commit("shared/config.yaml", host.pin())
    (source.path / "example").symlink_to("shared")
    _ = source.commit("other/config.yaml", "")
    with pytest.raises(ValueError, match="through a symlink"):
        _ = host.deploy()


def test_only_the_committed_bytes_of_the_product_folder_are_built(tmp_path: Path) -> None:
    source = Source(tmp_path / "source")
    host = SourcedHost(tmp_path, source)
    _ = source.commit("example/notes.txt", "$Id$\n")
    _ = source.commit("example/config.yaml", host.pin())
    _ = (source.path / ".gitattributes").write_text("*.txt text eol=crlf ident\n")
    _ = source.commit("other/config.yaml", "")
    assert host.deploy()[0] == "ok"
    assert (host.root / "current/config/notes.txt").read_bytes() == b"$Id$\n"
    _ = (host.checkout / "example/leftover.txt").write_text("in no commit")
    _ = source.commit("example/config.yaml", host.pin("1.1"))
    assert host.deploy()[0] == "ok"
    assert not (host.root / "current/config/leftover.txt").exists()


DRIFTS = (
    "overwritten",
    "removed",
    "masked",
    "timer stopped",
    "enablement removed",
    "alias removed",
    "proof unreadable",
    "not reloaded",
)


def drift(host: WorkerlessHost, change: str) -> None:
    link = host.units_dir / HEALTH_TIMER
    if change == "timer stopped":
        del host.systemd.invocations[HEALTH_TIMER]
        return
    if change == "not reloaded":
        host.systemd.loaded = {}
        return
    if change == "proof unreadable":
        _ = deploy.Proof.path(host.root).write_text("{")
        return
    if change == "enablement removed":
        link = host.units_dir / "timers.target.wants" / SLOT  # is-enabled still says yes
    elif change == "alias removed":
        link = host.units_dir / "example-alias.timer"
    link.unlink()
    if change == "overwritten":
        _ = link.write_text("[Timer]\nowner=other\n")
    elif change == "masked":
        link.symlink_to("/dev/null")


def drifting(tmp_path: Path) -> WorkerlessHost:
    host = WorkerlessHost(tmp_path)
    host.unit_content[HEALTH_TIMER] += "Alias=example-alias.timer\n"
    host.enable = [SLOT, HEALTH_TIMER]
    assert host.deploy()[0] == "ok"
    return host


@pytest.mark.parametrize("change", DRIFTS)
@pytest.mark.parametrize("held", [False, True])
def test_a_unit_no_longer_installed_as_proven_turns_the_run_red_and_is_reinstalled(
    tmp_path: Path, change: str, held: bool
) -> None:
    """The release proved healthy while systemd ran someone else's file, or would not start it at
    the next boot. The other timer stays healthy throughout."""
    host = drifting(tmp_path)
    installed = host.state()
    if held:
        host.commit = "b" * 40
        (host.root / "releases" / host.commit).mkdir()
        (host.root / "releases" / host.commit / ".held").touch()
    drift(host, change)
    with pytest.raises(OSError):  # the repair is done, and nobody was told
        host.unpublished()
    assert host.state() == installed
    host.calls.clear()
    assert host.published() == ["error"]
    assert host.published() == ["error" if held else "ok"]
    assert host.systemctl() == []


def test_a_worker_that_restarts_between_runs_turns_each_of_those_runs_red(tmp_path: Path) -> None:
    """Each look finds a worker in a restart loop active, with a consistent process."""
    host = Host(tmp_path)
    _ = host.deploy()
    for _ in range(2):
        host.systemd.start(WORKER)
        assert host.published() == ["error"]
    assert host.published() == ["ok"]  # recovered: an old crash does not stay red
    host.systemd.start(WORKER)
    with pytest.raises(OSError):
        host.unpublished()
    assert host.published() == ["error"]
    assert host.published() == ["ok"]
    boot = tmp_path / "boot"
    _ = boot.write_text("another boot")
    host.systemd.start(WORKER)
    deployer = host.deployer()
    deployer.boot_id = boot
    assert deployer.deploy()[0] == "ok"


OWNED = {
    SLOT_TIMER: f"[Timer]\nowner=other\n{INSTALL}",
    HEALTH_TIMER: f"[Timer]\nowner=other\n{INSTALL}",
    "example-health.service": "[Service]\nowner=other\n",
}


def taking_over(tmp_path: Path) -> WorkerlessHost:
    """A host on which another owner's units run under names the product is about to install."""
    host = WorkerlessHost(tmp_path)
    for name, text in OWNED.items():
        _ = (host.units_dir / name).write_text(text)
    _ = host.systemd("enable", SLOT)
    _ = host.systemd("start", SLOT, HEALTH_TIMER)
    host.enable = [SLOT, HEALTH_TIMER]
    return host


@pytest.mark.parametrize("staged_first", [False, True])
def test_a_failed_activation_gives_back_the_unit_files_it_took_from_another_owner(
    tmp_path: Path, staged_first: bool
) -> None:
    """The rollback disabled and removed them, so a job this product only meant to take over
    stopped running with nothing red."""
    host = taking_over(tmp_path)
    if staged_first:
        host.staged = True
        assert host.deploy()[0] == "ok"
        host.commit, host.staged = "b" * 40, False
    before = host.state()
    host.failing = host.commit
    assert host.deploy()[0] == "error"
    assert host.state() == before


def test_a_unit_another_owner_enabled_is_not_taken_over_by_a_release_that_does_not_enable_it(tmp_path: Path) -> None:
    """The file was given back but not the link that enabled it, so the job was gone after a reboot."""
    host = WorkerlessHost(tmp_path)
    _ = (host.units_dir / HEALTH_TIMER).write_text(OWNED[HEALTH_TIMER])
    _ = host.systemd("enable", HEALTH_TIMER)
    host.unit_content[HEALTH_TIMER] = "[Timer]\n"
    before = host.systemd.tree()
    assert host.published() == ["error"]
    assert host.systemd.tree() == before and host.systemctl() == [] and not host.state()["open"]


def upgrading(tmp_path: Path) -> WorkerlessHost:
    host = drifting(tmp_path)
    host.commit, host.enable, host.workers = "b" * 40, ["example-next.timer", SLOT], ["example-next.service"]
    host.unit_content |= {
        "example-next.timer": f"[Timer]\n{INSTALL}Alias=example-alias.timer\n",
        "example-next.service": "[Service]\n[Install]\nWantedBy=multi-user.target\n",
    }
    del host.unit_content[HEALTH_TIMER]
    return host


def repairing(tmp_path: Path) -> WorkerlessHost:
    host = drifting(tmp_path)
    drift(host, "overwritten")
    return host


def rolling_back(tmp_path: Path) -> WorkerlessHost:
    host = taking_over(tmp_path)
    host.failing = host.commit
    return host


@pytest.mark.parametrize("failure", [SystemExit("killed"), CommandFailed("example", 1, "refused"), ValueError("bad")])
@pytest.mark.parametrize("start", [taking_over, upgrading, repairing, rolling_back])
def test_a_run_that_stops_or_fails_at_any_step_is_completed_by_the_next_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start: Any, failure: BaseException
) -> None:
    """Every command and every change to a link or unit file, in turn. A killed run ends as if it had
    not been; a failed step ends there or, rolled back, where the host began. No record stays open."""
    steps, stop_at = 0, 0

    def step(done: Any) -> Any:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            nonlocal steps
            steps += 1
            if steps == stop_at:
                raise failure
            return done(*args, **kwargs)

        return wrapped

    def prepared(name: str) -> WorkerlessHost:
        (tmp_path / name).mkdir()
        return start(tmp_path / name)

    host = prepared("uninterrupted")
    before = {**host.state(), "open": False}
    with monkeypatch.context() as patch:
        patch.setattr(host, "run", step(host.run))
        for name in ("swap", "copy", "point", "write_record"):
            patch.setattr(deploy, name, step(getattr(deploy, name)))
        _ = host.deploy()
    last, ended = steps, [host.state()]
    if not isinstance(failure, SystemExit):
        ended.append(before)
    assert last > 10
    for stop_at in range(1, last + 1):
        steps, host = 0, prepared(str(stop_at))
        with monkeypatch.context() as patch:
            patch.setattr(host, "run", step(host.run))
            for name in ("swap", "copy", "point", "write_record"):
                patch.setattr(deploy, name, step(getattr(deploy, name)))
            try:
                _ = host.deploy()
            except (SystemExit, CommandFailed, ValueError):
                pass
        _ = host.deploy()
        _ = host.deploy()
        assert host.state() in ended, (stop_at, host.calls)
        assert start is not repairing or host.deployer().problem.exists(), stop_at


def test_a_release_that_can_no_longer_be_restored_does_not_block_the_next_one(tmp_path: Path) -> None:
    """What to retire was planned from the configuration of the release being left. When that failed
    to read, neither the rollback nor any later release could finish."""
    host = WorkerlessHost(tmp_path)
    host.enable = [SLOT, HEALTH_TIMER]
    _ = host.deploy()
    _ = (host.root / "current/config/config.yaml").write_text("{")
    taken = host.units_dir / "example-other.timer"
    _ = taken.write_text(f"[Timer]\nowner=other\n{INSTALL}")
    _ = host.systemd("enable", taken.name)
    host.systemd.start(taken.name)
    host.unit_content[taken.name] = f"[Timer]\n{INSTALL}"
    host.enable.append(taken.name)
    for host.commit in ("b" * 40, "c" * 40):  # each fails, and a cannot be restored
        host.failing = host.commit
        assert host.deploy()[0] == "error"
        assert (record := host.record()) is not None and (record.target.name, record.phase) == (
            host.commit,
            "rolling_back",
        )  # held once its record closes or is stuck
        assert host.state()["open"] and taken.is_symlink()
    host.commit, host.enable = "d" * 40, [SLOT]
    host.unit_content[taken.name] = "[Timer]\n"
    assert host.published() == ["error"]  # its owner's enablement link could not be given back
    del host.unit_content[taken.name]
    host.commit = "e" * 40
    assert host.deploy() == ("ok", "0", host.commit)
    assert host.systemd.active == {SLOT, taken.name} and not host.state()["open"]
    assert "owner=other" in taken.read_text()
    assert host.systemd.tree()[f"timers.target.wants/{taken.name}"] == str(taken)


def test_a_release_whose_configuration_stops_reading_during_activation_is_rolled_back(tmp_path: Path) -> None:
    """Only two kinds of error were caught, so this one left the activation record open for ever."""
    host = WorkerlessHost(tmp_path)
    _ = host.deploy()
    before, host.commit = host.state(), "b" * 40
    load, deployer = host.load_pin, host.deployer()

    def load_pin(path: Path) -> deploy.ReleasePin:
        if "releases/b" in str(path) and deploy.Activation.path(host.root).exists():
            raise ValueError("a bad pin")
        return load(path)

    deployer.spec = replace(deployer.spec, load_pin=load_pin)
    assert deployer.deploy()[0] == "error"
    assert host.state() == before


@pytest.mark.parametrize("text", [b"", b"{", b"\xff", b"[]", b"{}", b'{"to": 1}', b'{"to": "x", "displaced": 1}'])
def test_an_unreadable_activation_record_changes_nothing_and_publishes_the_action_to_take(
    tmp_path: Path, text: bytes
) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    before = deploy.linked(host.root / "current")
    record = deploy.Activation.path(host.root)
    _ = record.write_bytes(text)
    sent: list[tuple[str, str]] = []
    deployer = host.deployer()
    assert (
        deploy.main(host.config, publish=lambda status, summary: sent.append((status, summary)), deployer=deployer) == 1
    )
    assert sent == [("error", f"deploy failed: {deploy.UnreadableRecord.ACTION}")]
    assert record.read_bytes() == text and deploy.linked(host.root / "current") == before
    record.unlink()
    assert host.deploy()[0] == "ok"


@pytest.mark.parametrize("enable", [[], [SLOT], [HEALTH_TIMER]])
def test_a_shipped_enableable_unit_that_is_not_declared_is_refused_unless_staged(
    tmp_path: Path, enable: list[str]
) -> None:
    """It would be installed, or stopped by an upgrade, never started, and the run would report ok."""
    host = WorkerlessHost(tmp_path)
    host.ships_undeclared, host.enable = True, enable
    assert host.published() == ["error"] and not (host.root / "current").exists()
    host.commit, host.staged = "b" * 40, True
    assert host.published() == ["ok"]


def test_an_activation_record_written_before_displaced_files_were_recorded_is_still_recovered(tmp_path: Path) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    target = host.root / "releases" / host.commit
    record = {"from": None, "to": str(target), "previous": None, "started_at": "earlier"}
    _ = deploy.Activation.path(host.root).write_text(json.dumps(record))
    assert host.deploy()[0] == "ok"
    assert not deploy.Activation.path(host.root).exists()


A, B, C = "a" * 40, "b" * 40, "c" * 40


def spent(host: Host, how: str) -> None:
    """Deploy A, then fail B and its rollback until the record is spent. `stuck`: a link step keeps
    failing. `host_fault`: once B's worker starts, every release fails readiness, A included."""
    _ = host.deploy()
    host.commit = B
    if how == "stuck":
        host.fail = {"daemon-reload"}
    else:
        run = host.run

        def short_of_memory(argv: Sequence[str]) -> str:
            out = run(argv)
            if " ".join(argv) == f"systemctl restart {WORKER}":
                host.unhealthy = True
            return out

        host.run = short_of_memory  # type: ignore[method-assign]
    for _ in range(LIMIT):
        _ = host.deploy()
    assert (record := host.record()) is not None and (record.phase, record.attempts) == (how, LIMIT)


def test_a_failed_rollback_stops_restarting_the_worker_after_the_limit(tmp_path: Path) -> None:
    """The 12-21 incident: a rollback whose origin also failed restarted the worker on every run."""
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit, host.systemd.states[WORKER] = B, "failed"  # no worker starts, whichever release
    counts = []
    for _ in range(LIMIT + 5):
        status, restarts, current = host.deploy()
        assert (status, current) == ("error", A)
        assert not any(line.startswith(("systemctl stop", "systemctl disable")) for line in host.calls)
        counts.append(int(restarts))
    assert counts == [2, 1, 1, 0, 0, 0, 0, 0]  # B's own restart, then one per counted attempt
    assert (record := host.record()) is not None and record.phase == "stuck" and host.held(B)


def test_a_crash_after_the_restart_count_is_written_keeps_the_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit, host.systemd.states[WORKER] = B, "failed"
    write = deploy.Activation.write

    def killed(self: deploy.Activation, root: Path) -> None:
        write(self, root)
        if self.phase == "rolling_back" and self.attempts:
            raise SystemExit("killed after the count was written")

    monkeypatch.setattr(deploy.Activation, "write", killed)
    counts = []
    for _ in range(LIMIT):
        with pytest.raises(SystemExit):
            _ = host.deploy()
        counts.append(host.restarts())
    assert counts == [1, 0, 0]
    assert host.deploy()[:2] == ("error", "0")
    assert (record := host.record()) is not None and (record.phase, record.attempts) == ("stuck", LIMIT)


def test_an_origin_that_recovers_by_itself_closes_the_record_without_a_restart(tmp_path: Path) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit, host.systemd.states[WORKER] = B, "failed"
    for _ in range(LIMIT):
        _ = host.deploy()
    del host.systemd.states[WORKER]  # systemd's own Restart= brought the origin back
    assert host.deploy() == ("error", "0", A)
    assert host.record() is None and host.held(B)


def test_a_previously_live_origin_failing_the_same_health_is_a_host_fault_and_the_target_is_not_held(
    tmp_path: Path,
) -> None:
    """12-21: the slice held all but one slot's memory, so the known-good origin failed readiness too."""
    host = Host(tmp_path)
    spent(host, "host_fault")
    assert not host.held(B) and (host.root / "current").resolve().name == A
    status, restarts, _ = host.deploy()
    assert (status, restarts) == ("error", "0")


def test_an_active_origin_failing_readiness_is_never_restarted(tmp_path: Path) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit, host.bad = B, {A, B}
    counts = []
    for _ in range(LIMIT + 2):
        _ = host.deploy()
        counts.append(host.restarts())
        assert not any(line.startswith("systemctl stop") for line in host.calls)
    assert counts == [2, 0, 0, 0, 0]  # B's restart, and the one that moved B's worker onto A


def test_a_rollback_after_a_readiness_failure_restarts_the_target_worker_onto_the_origin(tmp_path: Path) -> None:
    """The worker was active on the target, so a restart skipped for "active" left it there."""
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit, host.bad = B, {B}
    assert host.deploy() == ("error", "2", A)
    assert host.running == os.path.realpath(host.root / "releases" / A / "config/config.yaml")
    assert host.record() is None and host.held(B)


@pytest.mark.parametrize("link", ["daemon-reload", "unit link", "previous link"])
def test_a_link_step_that_keeps_failing_reaches_stuck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link: str
) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit = B
    swap, point = deploy.swap, deploy.point
    if link == "daemon-reload":
        host.fail = {link}
    elif link == "unit link":

        def refused(path: Path, target: Path) -> None:
            if path.parent == host.units_dir:
                raise PermissionError(path)
            swap(path, target)

        monkeypatch.setattr(deploy, "swap", refused)
    else:

        def unwritable(path: Path, target: Path | None) -> None:
            if path.name == "previous":
                raise PermissionError(path)
            point(path, target)

        monkeypatch.setattr(deploy, "point", unwritable)
    for _ in range(LIMIT + 2):
        _ = host.deploy()
    assert (record := host.record()) is not None and (record.phase, record.attempts) == ("stuck", LIMIT)
    assert host.held(B)


def test_a_failed_link_step_is_stuck_not_host_fault(tmp_path: Path) -> None:
    """The origin was live before and fails health after, but a link step failed too: the host is
    not shown at fault, so the target is held."""
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit, host.fail = B, {"daemon-reload"}
    _ = host.deploy()
    host.bad = {A}
    for _ in range(LIMIT):
        _ = host.deploy()
    assert (record := host.record()) is not None and record.origin_live_before is True
    assert record.phase == "stuck" and host.held(B)


def test_a_live_origin_with_a_failed_link_step_does_not_close(tmp_path: Path) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit, host.fail = B, {"daemon-reload"}
    for attempts in range(1, LIMIT + 1):
        _ = host.deploy()
        assert any(line.endswith("health --ready") for line in host.calls)  # A was probed live
        assert (record := host.record()) is not None and record.attempts == attempts


def test_a_first_install_whose_removal_keeps_failing_reaches_stuck(tmp_path: Path) -> None:
    host = Host(tmp_path)
    host.pids, host.fail = iter([MAIN, OTHER] * 50), {"systemctl stop"}
    for _ in range(LIMIT + 1):
        assert host.deploy()[0] == "error"
    assert (record := host.record()) is not None and (record.origin, record.phase) == (None, "stuck")
    assert host.held(A) and record.origin_live_before is False


def test_a_reinstall_that_keeps_failing_stops_restarting_after_the_limit(tmp_path: Path) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    link = host.units_dir / WORKER
    link.unlink()
    _ = link.write_text("[Service]\nowner=other\n")
    host.systemd.states[WORKER] = "failed"
    counts = []
    for _ in range(LIMIT + 3):
        assert host.deploy()[0] == "error"
        counts.append(host.restarts())
    assert counts == [1, 1, 1, 0, 0, 0]
    assert (record := host.record()) is not None and (record.target, record.origin) == (record.origin, record.target)
    assert record.phase == "stuck" and not host.held(A)


def test_a_newer_head_supersedes_a_stuck_record_keeping_its_origin(tmp_path: Path) -> None:
    host = Host(tmp_path)
    spent(host, "stuck")
    host.fail, host.bad, host.commit = set(), {A}, C  # the origin still fails, so the record stays open
    assert host.deploy() == ("ok", "1", C)
    assert (host.root / "previous").resolve().name == A and host.record() is None


def test_a_newer_head_that_fails_qualify_leaves_the_stuck_record_untouched(tmp_path: Path) -> None:
    host = Host(tmp_path)
    spent(host, "stuck")
    record = deploy.Activation.path(host.root).read_bytes()
    host.fail, host.commit = {"daemon-reload", " qualify"}, C
    with pytest.raises(CommandFailed):
        _ = host.deploy()
    assert deploy.Activation.path(host.root).read_bytes() == record and host.restarts() == 0


def test_a_head_superseding_a_host_fault_that_fails_is_host_fault_not_held(tmp_path: Path) -> None:
    """Re-observed on the faulty host, the origin would read as never live and the new head be held."""
    host = Host(tmp_path)
    spent(host, "host_fault")
    host.commit = C
    for _ in range(LIMIT):
        _ = host.deploy()
    assert (record := host.record()) is not None and (record.target.name, record.superseded) == (
        C,
        host.root / "releases" / B,
    )
    assert record.phase == "host_fault" and not host.held(B) and not host.held(C)


def test_a_head_equal_to_the_origin_closes_the_record_with_no_restart(tmp_path: Path) -> None:
    host = Host(tmp_path)
    spent(host, "stuck")
    host.fail, host.commit = set(), A  # the commit is reverted
    assert host.deploy() == ("ok", "0", A)
    assert host.record() is None


@pytest.mark.parametrize("held", [True, False])
def test_a_record_without_phase_is_read_from_its_held_marker(tmp_path: Path, held: bool) -> None:
    """A record written before phases existed: its target's `.held` meant its rollback had begun."""
    host = Host(tmp_path)
    _ = host.deploy()
    target = host.root / "releases" / B
    target.mkdir()
    if held:
        (target / ".held").touch()
    current = str(host.root / "releases" / A)
    record = {"from": current, "to": str(target), "previous": None, "started_at": "earlier"}
    _ = deploy.Activation.path(host.root).write_text(json.dumps(record))
    read = host.record()
    assert read is not None
    assert (read.phase, read.attempts, read.origin_live_before) == (
        "rolling_back" if held else "activating",
        0,
        None,
    )
    if held:
        assert host.deploy()[0] == "ok" and host.record() is None
        assert host.held(B)  # the legacy marker is carried to <root>/held, which pruning keeps


@pytest.mark.parametrize(
    "change",
    [{"phase": "paused"}, {"phase": None}, {"attempts": -1}, {"attempts": True}, {"origin_live_before": "yes"}],
    ids=str,
)
def test_an_unknown_phase_raises(tmp_path: Path, change: dict[str, object]) -> None:
    host = Host(tmp_path)
    record = {"from": None, "to": str(host.root / "releases" / A), "previous": None, "started_at": "t"}
    host.root.mkdir()
    _ = deploy.Activation.path(host.root).write_text(json.dumps({**record, "phase": "stuck", **change}))
    with pytest.raises(ValueError):
        _ = host.record()


def published(host: Host, monkeypatch: pytest.MonkeyPatch, alert: Any = None) -> dict[str, Any]:
    """One run through `main` with the real publisher; the envelope it sent."""
    from nousergon_lib import fleet_check_result

    emit = Mock()
    monkeypatch.setattr(fleet_check_result, "emit", emit)
    monkeypatch.setattr(deploy.importlib, "import_module", lambda _: Mock())
    host.calls.clear()
    _ = deploy.main(host.config, deployer=host.deployer(), alert=alert)
    return emit.call_args.args[0]


@pytest.mark.parametrize(("how", "code"), [("stuck", "rollback_stuck"), ("host_fault", "host_fault")])
def test_stuck_and_host_fault_publish_typed_findings_and_a_deduplicated_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str, code: str
) -> None:
    host = Host(tmp_path)
    spent(host, how)
    alerts: list[tuple[str, str, str, bool]] = []
    for _ in range(2):
        envelope = published(host, monkeypatch, lambda *sent: alerts.append(sent))
        (finding,) = envelope["findings"]
        assert (finding["code"], finding["target"], finding["origin"], finding["attempts"]) == (code, B, A, LIMIT)
        assert envelope["status"] == "error"
    key = f"{PRODUCT}-deploy:{code}:{B}"
    assert [(sent[0], sent[1], sent[3]) for sent in alerts] == [(code, key, False)] * 2  # one identity: deduplicated
    assert alerts[0][2].endswith("not the release" if how == "host_fault" else "run deploy --set-aside")
    alerts.clear()
    if how == "host_fault":
        del host.run  # the host is fixed: the origin closes the record, and B, never held, is retried
    host.fail, host.unhealthy = set(), False
    envelope = published(host, monkeypatch, lambda *sent: alerts.append(sent))
    assert alerts[0] == (code, key, "resolved", True) and envelope["status"] == "error"
    codes = [finding["code"] for finding in envelope["findings"]]
    assert codes == (["deferred_after_host_fault"] if how == "host_fault" else [])  # B waits for a newer head
    deferred = ("deferred_after_host_fault", f"{PRODUCT}-deploy:deferred_after_host_fault:{B}", False)
    assert [(sent[0], sent[1], sent[3]) for sent in alerts[1:]] == ([deferred] if how == "host_fault" else [])


def test_an_alert_hook_that_raises_is_a_finding_and_never_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    host = Host(tmp_path)
    spent(host, "stuck")

    def broken(*_: object) -> None:
        raise ConnectionError("token=hunter2")

    envelope = published(host, monkeypatch, broken)
    assert [finding["code"] for finding in envelope["findings"]] == ["rollback_stuck", "alert_failed"]
    assert "hunter2" not in capsys.readouterr().out + json.dumps(envelope)


def test_a_held_release_pruned_from_releases_is_still_refused(tmp_path: Path) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit, host.bad = B, {B}
    _ = host.deploy()
    shutil.rmtree(host.root / "releases" / B)
    assert host.deploy() == ("error", "0", A)
    assert not any("--render" in line for line in host.calls) and not (host.root / "releases" / B).exists()


def test_a_failed_readiness_probe_logs_which_field_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The probe's report was dropped, so the log said only that health failed."""
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit, host.bad = B, {A, B}
    probe = host.probe

    def leaky(current: Path, run: deploy.Run) -> deploy.HealthObservation:
        try:
            return probe(current, run)
        except deploy.ProbeFailed as failure:
            detail = {**failure.detail, "reason": "slot-2 refused: token=hunter2", "extra": {"nested": 1}}
            raise deploy.ProbeFailed(detail, failure.config) from failure

    monkeypatch.setattr(host, "probe", leaky)
    _ = capsys.readouterr()
    envelope = published(host, monkeypatch)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    (failed,) = [line for line in lines if (line["step"], line["outcome"]) == ("activate", "failed")]
    expected = {
        "live": 1,
        "started": 1,
        "unstarted": ["slot-2", "slot-3"],
        "reason": "slot-2 refused: token=[REDACTED]",
        "extra": "unsupported dict",
    }
    assert failed["probe"] == expected and failed["reason"] == "health probe reported not ready"
    (finding,) = envelope["findings"]
    assert (finding["code"], finding["probe"]) == ("rollback_open", expected)


def preflight(host: Host, argv: list[str], timeout: int = 5) -> None:
    host.pin_extra = {"preflight": {"argv": argv, "timeout_seconds": timeout}}


@pytest.mark.parametrize(
    ("argv", "timeout", "reason"),
    [
        ([sys.executable, "-c", "print('caps exceed the slice; token=hunter2'); raise SystemExit(3)"], 5, "exited 3"),
        ([sys.executable, "-c", "import time; print('waiting', flush=True); time.sleep(10)"], 1, "timed out after 1s"),
        (["/nonexistent/admission-check"], 5, "could not start: FileNotFoundError"),
    ],
    ids=["exits non-zero", "times out", "cannot start"],
)
def test_a_refusing_preflight_writes_no_record_and_restarts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str], timeout: int, reason: str
) -> None:
    """Memory admission refused after the swap would already have stopped the running release."""
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit = B
    preflight(host, argv, timeout)
    envelope = published(host, monkeypatch)
    assert envelope["status"] == "error" and "refused by its preflight" in envelope["summary"]
    (finding,) = envelope["findings"]
    assert (finding["code"], finding["detail"], finding["target"]) == ("preflight_refused", reason, B)
    assert "hunter2" not in finding["tail"] and ("[REDACTED]" in finding["tail"]) == (reason == "exited 3")
    assert host.record() is None and not (host.root / "displaced").exists()
    assert (host.root / "current").resolve().name == A and host.restarts() == 0
    assert host.deploy() == ("error", "0", A)  # retried by the next run, and refused again


def test_a_preflight_timeout_refuses() -> None:
    check = deploy.Preflight(
        (sys.executable, "-c", "import time; print('token=hunter2', flush=True); time.sleep(10)"), 1
    )
    refusal, tail = deploy.admission(check)
    assert refusal == "timed out after 1s" and "hunter2" not in tail
    with pytest.raises(ValueError, match="between 1 and 600"):
        _ = deploy.Preflight(("true",), 0)


def test_a_preflight_that_cannot_start_refuses(tmp_path: Path) -> None:
    unexecutable = tmp_path / "check"
    _ = unexecutable.write_text("#!/bin/sh\nexit 0\n")
    for argv in ((str(tmp_path / "absent"),), (str(unexecutable),)):
        refusal, _ = deploy.admission(deploy.Preflight(argv, 5))
        assert refusal is not None and refusal.startswith("could not start: ")
    assert deploy.admission(deploy.Preflight((sys.executable, "-c", "pass"), 5))[0] is None


def test_set_aside_holds_the_lock_and_clears_the_alert(tmp_path: Path) -> None:
    host = Host(tmp_path)
    spent(host, "stuck")
    alerts: list[tuple[str, str, str, bool]] = []
    record = deploy.Activation.path(host.root)

    def alert(*sent: Any) -> None:
        alerts.append(sent)

    with host.deployer().locked():
        assert deploy.set_aside(host.config, deployer=host.deployer(), lock_wait=0, alert=alert) == deploy.BUSY
    assert record.exists() and alerts == []
    assert deploy.set_aside(host.config, deployer=host.deployer(), alert=alert) == 0
    assert not record.exists() and len(list(host.root.glob("activation.json.aside-*"))) == 1
    assert alerts == [("rollback_stuck", f"{PRODUCT}-deploy:rollback_stuck:{B}", "resolved", True)]
    host.fail = set()
    assert host.deploy() == ("error", "0", A)  # B stays held; the next run reconciles from `current`
    assert host.record() is None


def test_set_aside_keeps_the_displaced_unit_files_of_other_owners(tmp_path: Path) -> None:
    host = taking_over(tmp_path)
    host.failing, host.fail = host.commit, {"daemon-reload"}
    assert host.deploy()[0] == "error" and (host.root / "displaced").is_dir()
    assert deploy.set_aside(host.config, deployer=host.deployer()) == 0
    host.fail = set()
    _ = host.deploy()
    (aside,) = host.root.glob("displaced.aside-*")
    assert {path.name: path.read_text() for path in aside.iterdir()} == OWNED


def test_a_probe_that_reports_the_current_config_without_observing_a_process_restarts_the_worker(
    tmp_path: Path,
) -> None:
    """A probe with no report names the configuration `current` points at, not what runs: trusting it
    left the target's worker running under the origin's link."""
    host = Host(tmp_path)
    failed: list[str] = []

    def probe(current: Path, run: deploy.Run) -> deploy.HealthObservation:
        release = current.resolve()
        if release.name == B and not failed:
            failed.append(B)
            raise CommandFailed("curl", 7, "")
        return deploy.HealthObservation(None, str(release / "config/config.yaml"))

    host.probe = probe  # type: ignore[method-assign]
    _ = host.deploy()
    host.commit = B
    assert host.deploy() == ("error", "2", A)
    assert host.running == os.path.realpath(host.root / "releases" / A / "config/config.yaml")


def test_a_restart_that_fails_under_a_host_fault_is_still_a_host_fault(tmp_path: Path) -> None:
    """The origin's worker could not start for want of memory: that is the host, not a link."""
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit, host.bad = B, {B}
    run = host.run

    def short_of_memory(argv: Sequence[str]) -> str:
        if " ".join(argv) == f"systemctl restart {WORKER}" and (host.root / "current").resolve().name == A:
            host.calls.append(" ".join(argv))
            raise CommandFailed("systemctl", 1, "start failed")
        return run(argv)

    host.run = short_of_memory  # type: ignore[method-assign]
    for _ in range(LIMIT + 1):
        _ = host.deploy()
    assert (record := host.record()) is not None and record.phase == "host_fault" and not host.held(B)


def test_a_host_fault_that_closes_defers_its_target_until_a_newer_head_or_a_set_aside(tmp_path: Path) -> None:
    """Closed by the origin recovering, the unheld target was activated again in the same run, failed
    on the same host and cycled for ever."""
    host = Host(tmp_path)
    spent(host, "host_fault")
    host.unhealthy = False  # the origin recovers by itself
    for _ in range(LIMIT + 2):
        status, restarts, current = host.deploy()
        assert (status, restarts, current) == ("error", "0", A) and host.record() is None
    assert not host.held(B) and (host.root / "deferred" / B).exists()
    cleared: list[tuple[str, str, str, bool]] = []
    assert deploy.set_aside(host.config, deployer=host.deployer(), alert=lambda *sent: cleared.append(sent)) == 0
    assert cleared == [
        ("deferred_after_host_fault", f"{PRODUCT}-deploy:deferred_after_host_fault:{B}", "resolved", True)
    ]
    del host.run  # the host is fixed
    assert host.deploy() == ("ok", "1", B) and not (host.root / "deferred").exists()


def test_an_activation_killed_in_every_health_window_restarts_at_most_once_per_counted_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deploy OOM-killed while proving redid the activation, and its restart, on every run."""
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit = B

    def killed(_: deploy.Deployer, release: Path) -> None:
        raise SystemExit("killed while proving")

    monkeypatch.setattr(deploy.Deployer, "prove", killed)
    total = 0
    for _ in range(4 * LIMIT):
        with contextlib.suppress(SystemExit):
            _ = host.deploy()
        total += host.restarts()
    assert total <= 1 + LIMIT


def test_an_activation_killed_in_every_health_window_still_restarts_the_worker_onto_the_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forward redos spent the whole budget, so the rollback never restarted: the target's worker kept
    running while `current` named the origin, and the record read as a host fault."""
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit = B
    prove = deploy.Deployer.prove

    def killed(deployer: deploy.Deployer, release: Path) -> None:
        if release.name == B:
            raise SystemExit("killed while proving B")
        prove(deployer, release)

    monkeypatch.setattr(deploy.Deployer, "prove", killed)
    total = 0
    for _ in range(2 * LIMIT):
        with contextlib.suppress(SystemExit):
            _ = host.deploy()
        total += host.restarts()
    assert total <= 1 + LIMIT and host.record() is None and host.held(B)
    assert host.running == os.path.realpath(host.root / "releases" / A / "config/config.yaml")


def test_a_deferred_head_does_not_supersede_an_open_reinstall(tmp_path: Path) -> None:
    host = Host(tmp_path)
    spent(host, "host_fault")
    host.unhealthy = False
    assert host.deploy()[0] == "error" and (host.root / "deferred" / B).exists() and host.record() is None
    host.unhealthy = True
    (host.units_dir / host.timer).unlink()  # drift while the host flaps
    _ = host.deploy()
    for _ in range(LIMIT + 1):
        status, _, current = host.deploy()
        assert (status, current) == ("error", A)
        assert (record := host.record()) is not None and record.target.name == A  # never superseded by B
