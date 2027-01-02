# Adapted from nousergon/praxis (tests/test_deploy.py).
# Modified to support multiple products. See NOTICE and LICENSE-praxis.
"""A host release must be hash-locked, qualified, and observed live before success."""

import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import threading
from collections.abc import Callable, Sequence
from contextlib import nullcontext, suppress
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest
from botocore.exceptions import ReadTimeoutError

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
    real one of the CI runner. `enable` links to the resolved file, replaces an enablement link of
    another release but exits 1 on an instance link of one, keeps an enablement link that already
    leads to the file, and exits 0 having done nothing for a unit without install settings. Starting or
    stopping an unknown unit exits 5; `show` answers for any name."""

    def __init__(self, units_dir: Path) -> None:
        self.units_dir = units_dir
        self.invocations: dict[str, str] = {}  # of the active units
        self.states: dict[str, str] = {}  # of units in any state but active or inactive
        self.nrestarts: dict[str, int] = {}
        self.count = 0
        self.exited: set[str] = set()  # active units without a main process, as RemainAfterExit= leaves them
        self.jobs: dict[str, str] = {}  # each unit's queued or running job, by id
        #: What `systemd-analyze unit-paths` prints, first to last; a test makes the directories it uses.
        self.load_path = [
            *(units_dir.parent / name for name in ("control", "transient")),
            units_dir,
            *(units_dir.parent / name for name in ("run", "generator", "vendor")),
        ]
        self.loaded = self.tree()  # what systemd read at its last reload

    def unit_paths(self) -> str:
        return "\n".join(map(str, self.load_path))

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
        names = (unit, deploy.template(unit))
        return next((f / name for name in names for f in self.load_path if (f / name).exists()), None)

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
        if outside and unit != file.name:
            link = self.units_dir / unit
            if not os.path.lexists(link):
                link.symlink_to(target)
            done = link.is_symlink() and os.readlink(link) == str(target)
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

    def crash(self, unit: str) -> None:
        self.start(unit)
        self.nrestarts[unit] += 1  # Restart=, without an explicit start or restart

    def __call__(self, verb: str, *argv: str) -> str:
        units = [word for word in argv if not word.startswith("-")]
        if verb == "enable" and False in list(map(self.enable, units)):
            raise CommandFailed(1)
        if verb in {"enable", "daemon-reload"}:
            self.loaded = self.tree()
        if verb == "show":
            known = {
                "ActiveState": self.states.get(units[0], "active" if units[0] in self.invocations else "inactive"),
                "NRestarts": str(self.nrestarts.get(units[0], 0)),
                "InvocationID": self.invocations.get(units[0], ""),
                "FragmentPath": str(self.file(units[0]) or ""),
                "Job": self.jobs.get(units[0], ""),
                **({"MainPID": "0" if units[0] in self.exited else MAIN} if units[0].endswith(".service") else {}),
            }
            asked = [word.removeprefix("--property=") for word in argv if word.startswith("--property=")]
            if "--value" in argv:
                return "\n".join(str(known[name]) for name in asked if name in known)
            return "\n".join(f"{name}={known[name]}" for name in asked if name in known)
        if verb == "cancel":
            self.jobs = {unit: job for unit, job in self.jobs.items() if job not in units}
            return ""
        if verb == "reset-failed" and units[0] not in self.invocations:
            raise CommandFailed(1)  # not loaded
        for unit in units if verb in {"start", "restart", "stop"} else ():
            if self.file(unit) is None and (verb != "stop" or unit not in self.invocations):
                raise CommandFailed(5)
            if self.jobs.get(unit) and verb == "restart":
                raise CommandFailed(1)  # a restart behind a hung reload job waits for it: never in time
            if verb == "stop":
                self.invocations.pop(unit, None)
            elif verb == "restart" or unit not in self.invocations:
                self.start(unit)
                self.nrestarts[unit] = 0
        return ""


#: What a failure's text holds, and no log or published summary may.
PRIVATE = "private-text"


class Killed(BaseException):
    """Ends a run as SIGKILL would: nothing in it handles this."""


class Aws:
    """boto3 as the real publisher uses it. Each service in `failing` raises `error`, which has no
    `response`: a publisher that read one raised AttributeError out of `emit`."""

    error: Exception = ReadTimeoutError(endpoint_url=f"https://{PRIVATE}.invalid", error=PRIVATE)

    def __init__(self) -> None:
        self.failing: set[str] = set()
        self.stored: list[str] = []
        self.bodies: list[str] = []
        self.metric: list[int] = []

    def client(self, service: str, **_: object) -> Any:
        if service in self.failing:
            raise self.error
        return self

    def put_object(self, *, Body: bytes, **_: object) -> None:
        self.bodies.append(Body.decode())
        self.stored.append(json.loads(Body)["status"])

    def put_metric_data(self, *, MetricData: list[dict[str, Any]], **_: object) -> None:
        self.metric.append(MetricData[0]["Value"])


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> Aws:
    fake = Aws()
    monkeypatch.setitem(sys.modules, "boto3", cast(Any, fake))
    monkeypatch.setenv("FLEET_CHECK_RESULT_ALLOW_TEST_WRITES", "1")
    return fake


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
        #: The worker ignores `systemctl reload`: its health report keeps naming the release it started on.
        self.deaf = False
        #: The worker's `ExecReload` hangs: its reload job stays; `took` whether it read the release first.
        self.hung: bool = False
        self.took = False
        #: The worker's `ExecReload` is slow: it takes the release at once, and its job ends after this
        #: many job queries, each of which takes `job_seconds` of the deployer's clock.
        self.slow, self.job_seconds = 0, 0.0
        #: Releases whose health report exits 1 printing nothing, so it names no release.
        self.silent: set[str] = set()
        #: The deployer's sleeps, and its monotonic clock, advanced by them and by each probe's `probe_seconds`.
        self.slept: list[float] = []
        self.now, self.probe_seconds = 0.0, 0.0
        #: Called at each health report, before it answers.
        self.probing: Callable[[], object] = lambda: None
        #: What the product's `in_use` command prints: release directories a reloaded worker still reads.
        self.using: list[str] = []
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
        self.installs = deploy.ReleasePin(
            version="",
            lock_sha256="",
            units=deploy.Units(),
            python="/usr/bin/python3",
            user="worker",
            group="worker",
            home=tmp_path / "home",
            health_seconds=0,
            package=f"{product}-wheel",
            lock_asset=f"{product}-host.lock",
            release_url_template="https://releases.invalid/{package}/v{version}/{asset}",
        )
        self.unit_content = {
            self.worker: "[Service]\nUser=worker\n[Install]\nWantedBy=multi-user.target\n",
            self.deploy_unit: "[Service]\n",
            self.timer: f"[Timer]\n{INSTALL}",
            self.beat: "[Service]\n",
            self.beat_timer: f"[Timer]\n{INSTALL}",
        }

    def load_pin(self, path: Path) -> deploy.ReleasePin:
        pin = json.loads(path.read_text())
        if reload := pin.pop("reload", None):
            in_use = tuple(reload["in_use"]) if "in_use" in reload else None
            pin["reload"] = deploy.Reload(tuple(reload["check"]), reload["seconds"], in_use)
        if preflight := pin.pop("preflight", None):
            pin["preflight"] = deploy.Preflight(tuple(preflight["argv"]), preflight["timeout_seconds"])
        units = deploy.Units((self.worker,), (self.timer, self.beat_timer))
        return replace(self.installs, **pin, units=units)

    def command(self, release: Path) -> list[str]:
        return [str(release / "venv/bin" / self.product), "--config", str(release / "config/config.yaml")]

    def render(self, release: Path, out: Path, run: deploy.Run) -> None:
        _ = run([*self.command(release), "deploy", "--render", str(out)])

    def qualify(self, release: Path, _rehearsal: bool = False) -> list[list[str]]:
        argv = self.command(release)
        return [[*argv, "config", "check"], [*argv, "qualify"]]

    def probe(self, current: Path, run: deploy.Run) -> deploy.HealthObservation:
        """A product's probe: its report is printed on stdout whether or not it is ready."""
        try:
            report = run([*self.command(current), "health", "--ready"])
        except CommandFailed as failure:
            if not failure.stdout:
                raise
            raise deploy.ProbeFailed("health exited 1", json.loads(failure.stdout)["release"]) from failure
        state = json.loads(report)
        if current.resolve().name in self.bad:
            raise deploy.ProbeFailed("health: slots unstarted", state["release"])
        return deploy.HealthObservation(str(state["pid"]), state["release"])

    def helper(self, bin_dir: Path) -> str:
        return "!" + shlex.join([str(bin_dir / "git-credential-github-app"), "--mode", "deploy"])

    @property
    def config(self) -> deploy.ReleaseSpec:
        return deploy.ReleaseSpec(
            product=self.product,
            root=self.root,
            source_repo="example/host-config",
            config_path=self.config_path,
            load_pin=self.load_pin,
            render_units=self.render,
            qualify_argv=self.qualify,
            health_probe=self.probe,
            metric_namespace="Example/Infra",
            metric_region="example-region",
            credential_helper=self.helper,
        )

    def run(self, argv: Sequence[str]) -> str:
        line = " ".join(argv)
        self.calls.append(line)
        if once := {word for word in self.fail_once if word in line}:
            self.fail_once -= once
            raise CommandFailed(1)
        if any(word in line for word in self.fail):
            raise CommandFailed(1)
        answer = ""
        if argv[:2] == ["timeout", "--kill-after=10"] and (
            argv[3] in ("systemctl", "reload-check", "in-use") or "health" in argv
        ):
            return self.run(argv[3:])  # a reload's command, bounded by its deadline
        if argv[0] == "systemctl":
            answer = self.systemd(*argv[1:])
        if argv[0] == "systemd-analyze":
            answer = self.systemd.unit_paths()
        if argv[:2] == ["git", "init"]:
            (Path(argv[3]) / ".git").mkdir(parents=True)
        elif "checkout" in argv and "FETCH_HEAD" in argv:
            path = self.checkout / self.config_path
            path.parent.mkdir(parents=True, exist_ok=True)
            pin = {"version": "1.0", "lock_sha256": hashlib.sha256(self.lock).hexdigest(), **self.pin_extra}
            _ = path.write_text(json.dumps(pin))
        elif "rev-parse" in argv:
            return self.commit
        elif "-c" in argv and "importlib.metadata" in argv[-2]:  # what the lock has installed
            return str(json.loads((self.checkout / self.config_path).read_text())["version"])
        elif argv[1:3] == ["-m", "venv"]:
            (Path(argv[3]) / "bin").mkdir(parents=True)
        elif argv[0] == "timeout" and "preflight" in self.pin_extra:  # an admission check, run for real
            return deploy.run_command(argv)
        elif argv[0] == "timeout":  # a prepare command: it does not finish an environment it left half done
            prepared = Path(argv[-1]) / "prepared"
            if prepared.exists():
                raise CommandFailed(1)
            _ = prepared.write_text("half")
            deploy.write_record(prepared, "done")
        elif "--render" in argv:
            deploy.write_units(Path(argv[-1]), self.shipped())
        elif argv[0] == "in-use":
            return "".join(f"{path}\n" for path in self.using)
        elif line == f"systemctl reload --no-block {self.worker}" and self.slow:
            self.systemd.jobs[self.worker] = "7"  # running; the client has returned
            self.running = os.path.realpath(self.root / "current/config/config.yaml")
        elif "--property=Job" in argv and argv[2] == self.worker and self.worker in self.systemd.jobs:
            self.now += self.job_seconds
            self.slow = max(self.slow - 1, 0)
            if not self.slow and not self.hung:
                del self.systemd.jobs[self.worker]
        elif line == f"systemctl reload --no-block {self.worker}" and self.hung:
            self.systemd.jobs[self.worker] = "7"  # queued; the client has returned
            if self.took:
                self.running = os.path.realpath(self.root / "current/config/config.yaml")
        elif line == f"systemctl reload --no-block {self.worker}" and not self.deaf:
            self.running = os.path.realpath(self.root / "current/config/config.yaml")
        elif line == f"systemctl restart {self.worker}":
            self.running = os.path.realpath(self.root / "current/config/config.yaml")
        elif self.stopped and "--property=ActiveState" in argv and argv[2] == self.worker:
            return answer.replace("=active", "=inactive")
        elif "--property=MainPID" in argv and argv[2] == self.worker:
            main = next(self.pids)
            self.generation = OTHER if self.stale else main
            self.stale = max(self.stale - 1, 0)
            answer = answer.replace(f"MainPID={MAIN}", f"MainPID={main}").replace(
                "InvocationID=", f"InvocationID={main}-"
            )
        elif "health" in argv:
            self.now += self.probe_seconds
            self.probing()
            asked = Path(os.path.realpath(argv[argv.index("--config") + 1])).parent.parent.name
            if asked in self.silent:
                raise CommandFailed(1)
            if (report := self.report_once.pop(asked, None)) is not None:
                return report
            state = self.health(ready="--ready" in argv)
            if not state["healthy"]:
                raise CommandFailed(1, stdout=json.dumps(state))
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
            self.config,
            run=self.run,
            units_dir=self.units_dir,
            sleep=self.advance,
            fetch_url=self.fetch_url,
            clock=lambda: self.now,
        )

    def advance(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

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

    def main(self) -> int:
        """One run with the real publisher; `Aws` answers it."""
        return deploy.main(self.config, deployer=self.deployer())

    def held(self, release: str) -> bool:
        return (self.root / "held" / release).exists()

    def record(self) -> "deploy.Activation | None":
        return deploy.Activation.read(self.root)

    def restarts(self) -> int:
        """Worker restarts in the last run."""
        return sum(line == f"systemctl restart {self.worker}" for line in self.calls)


@pytest.mark.parametrize("service", ["s3", "cloudwatch"])
def test_an_error_that_could_not_be_stored_is_kept_and_stored_by_the_next_run(
    tmp_path: Path, aws: Aws, service: str, capfd: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    """`emit_result` answers None for a refused write, which lost the alert; the refusal of the
    metric left `main` with its whole text."""
    host = Host(tmp_path)
    host.fail_once, aws.failing = {" fetch "}, {service}
    assert host.main() == 1
    assert host.deployer().pending()
    out, err = capfd.readouterr()
    assert PRIVATE not in out + err + caplog.text
    assert "ReadTimeoutError at test_host_release.py:" in out + caplog.text
    aws.failing, aws.stored = set(), []
    assert (host.main(), host.main()) == (1, 0)
    assert aws.stored == ["error", "ok"] and aws.metric[-2:] == [0, 1]


def test_a_good_run_whose_record_was_not_stored_reports_no_success(tmp_path: Path, aws: Aws) -> None:
    host = Host(tmp_path)
    aws.failing = {"s3"}
    assert (host.main(), aws.metric) == (1, [0])


@pytest.mark.parametrize("error", [RuntimeError(PRIVATE), SystemExit(PRIVATE)])
def test_no_failure_of_a_run_leaves_main_with_its_text(
    tmp_path: Path, aws: Aws, capfd: pytest.CaptureFixture[str], error: BaseException
) -> None:
    host = Host(tmp_path)
    sent: list[str] = []
    deployer = host.deployer()
    deployer.spec = replace(deployer.spec, render_units=Mock(side_effect=error))
    assert deploy.main(host.config, publish=lambda _, summary: sent.append(summary), deployer=deployer) == 1
    out, err = capfd.readouterr()
    logged = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    assert [line["reason"] for line in logged if line["step"] == "deploy"] == sent
    host.root.rename(tmp_path / "moved")
    host.root.touch()  # not a directory: the lock cannot be taken
    assert host.main() == 1
    log = "".join([*sent, out, err, *capfd.readouterr()])
    assert f"deploy failed: {type(error).__name__} at mock.py:" in log and "FileExistsError at " in log
    assert PRIVATE not in log


def test_an_unchanged_head_with_a_stopped_or_stalled_worker_reports_failure_not_ok(tmp_path: Path) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    assert any(line.endswith("/current/config/config.yaml health --ready") for line in host.calls)
    host.stopped = True
    assert host.published() == ["error"]
    host.stopped, host.unhealthy = False, True  # active and live, but its slot's worker is gone
    assert host.published() == ["error"]


@pytest.mark.parametrize("state", ["inactive", "failed"])
def test_a_worker_a_dependency_stop_left_down_is_started_on_an_unchanged_release(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    """A `Requires=` dependency's stop or restart stops the worker, and `Restart=` never undoes a stop
    job. With nothing to activate, the run that finds it down starts it, says so, and reports the repair;
    the next run is ok. Before, the stopped worker was only Unproven and every run failed without
    starting it."""
    host = Host(tmp_path)
    assert host.deploy()[0] == "ok"
    _ = host.systemd("stop", host.worker)
    if state == "failed":
        host.systemd.states[host.worker] = "failed"
        start = host.systemd.start

        def started(unit: str) -> None:  # a start leaves the failed state, as systemd's does
            host.systemd.states.pop(unit, None)
            start(unit)

        host.systemd.start = started
    _ = capsys.readouterr()
    host.calls.clear()
    assert host.published() == ["error"]  # the repair is reported once
    assert f"systemctl restart {host.worker}" in host.calls
    logged = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    said = next(line for line in logged if line.get("step") == "worker")
    assert (said["outcome"], said["action"], said["reason"]) == ("stopped", "starting it", f"workers[0] is {state}")
    assert host.published() == ["ok"]
    assert host.record() is None


def test_a_fresh_host_with_no_completed_pass_deploys_while_progress_health_still_fails(tmp_path: Path) -> None:
    """Deploy waits for readiness, not progress: a first install has no completed pass, and gating it
    on one would roll back every first install; the heartbeat alarm owns progress."""
    fresh = Host(tmp_path)
    assert fresh.deploy() == ("ok", "1", fresh.commit)
    assert fresh.health(ready=True)["healthy"]
    progress = fresh.health()
    assert (progress["healthy"], progress["passed"]) == (False, False)


def _upgraded(tmp_path: Path, watch_seconds: float) -> Host:
    host = Host(tmp_path)
    host.installs = replace(host.installs, watch_seconds=watch_seconds)
    assert host.published() == ["ok"]
    host.commit = "b" * 40
    assert host.published() == ["ok"]
    host.bad = {host.commit}
    return host


def test_a_release_that_goes_bad_in_two_runs_in_a_row_is_replaced_by_the_one_before_it_and_held(tmp_path: Path) -> None:
    host = _upgraded(tmp_path, 3600)
    assert host.published() == ["error"]
    assert (host.root / "current").resolve().name == host.commit  # one red run can be the host's
    host.bad = set()
    assert host.published() == ["ok"]
    host.bad = {host.commit}
    assert host.published() == ["error"]  # not in a row
    assert (host.root / "current").resolve().name == host.commit
    assert host.published() == ["error"]
    assert (host.root / "current").resolve().name == "a" * 40
    assert host.running == str(host.root / "releases" / ("a" * 40) / "config/config.yaml")
    assert host.held(host.commit)
    host.bad = set()
    assert host.published() == ["error"]  # held until a newer head
    host.commit = "c" * 40
    assert host.published() == ["ok"]


@pytest.mark.parametrize(("watch_seconds", "later"), [(0, 0), (3600, 3601)], ids=["not watched", "after the watch"])
def test_a_release_without_an_open_watch_is_never_rolled_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, watch_seconds: float, later: float
) -> None:
    host = _upgraded(tmp_path, watch_seconds)
    now = deploy.time.time()
    monkeypatch.setattr(deploy.time, "time", lambda: now + later)
    assert [host.published() for _ in range(3)] == [["error"]] * 3
    assert (host.root / "current").resolve().name == host.commit


def test_a_fix_is_never_rolled_back_to_the_broken_release_it_replaced(tmp_path: Path) -> None:
    host = Host(tmp_path)
    host.installs = replace(host.installs, watch_seconds=3600)
    assert host.published() == ["ok"]
    host.bad = {host.commit}
    assert host.published() == ["error"]
    host.commit = "b" * 40
    assert host.published() == ["ok"]
    host.bad = {"a" * 40, "b" * 40}  # what both need is away
    assert [host.published() for _ in range(3)] == [["error"]] * 3
    host.bad = {"a" * 40}
    assert host.published() == ["ok"]
    assert (host.root / "current").resolve().name == host.commit


def test_a_release_is_never_rolled_back_to_a_staged_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = Host(tmp_path)
    load = host.load_pin
    monkeypatch.setattr(
        host, "load_pin", lambda path: replace(load(path), watch_seconds=3600, staged="a" * 40 in str(path) or host.commit == "a" * 40)
    )
    probe = host.probe
    monkeypatch.setattr(
        host,
        "probe",
        lambda current, run: (
            deploy.HealthObservation(None, str(current.resolve() / "config/config.yaml"))
            if current.resolve().name == "a" * 40
            else probe(current, run)
        ),
    )
    assert host.published() == ["ok"]
    host.commit = "b" * 40
    assert host.published() == ["ok"]
    host.bad = {host.commit}
    assert [host.published() for _ in range(3)] == [["error"]] * 3
    assert (host.root / "current").resolve().name == host.commit


def test_a_held_newer_head_does_not_change_what_the_watch_counts(tmp_path: Path) -> None:
    host = _upgraded(tmp_path, 3600)
    assert host.published() == ["error"]
    host.commit, host.bad = "c" * 40, {"c" * 40}
    assert [host.published() for _ in range(2)] == [["error"]] * 2  # c fails and is held; b is healthy
    host.bad = {"b" * 40, "c" * 40}
    assert host.published() == ["error"]
    assert (host.root / "current").resolve().name == "b" * 40
    assert host.published() == ["error"]
    assert (host.root / "current").resolve().name == "a" * 40


@pytest.mark.parametrize("stopped_at", ["fetch", "qualify", "admitted"])
def test_a_run_that_ends_before_the_installed_release_is_proven_still_watches_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopped_at: str
) -> None:
    host = _upgraded(tmp_path, 3600)
    host.commit = "c" * 40

    def stop(*_: object, **__: object) -> bool:
        raise deploy.Refused(stopped_at)

    monkeypatch.setattr(deploy.Deployer, stopped_at, stop)
    assert [host.published() for _ in range(2)] == [["error"]] * 2
    assert (host.root / "current").resolve().name == "a" * 40


def test_a_newer_head_replaces_a_red_release_before_its_rollback(tmp_path: Path) -> None:
    host = _upgraded(tmp_path, 3600)
    assert host.published() == ["error"]
    host.commit = "c" * 40
    assert host.published() == ["ok"]
    assert (host.root / "current").resolve().name == "c" * 40
    assert not host.held("b" * 40)


@pytest.mark.parametrize("offline", [False, True])
def test_a_release_whose_worker_something_else_keeps_stopping_is_never_rolled_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offline: bool
) -> None:
    host = _upgraded(tmp_path, 3600)
    host.bad = set()
    if offline:  # the run ends before it comes to the worker
        monkeypatch.setattr(deploy.Deployer, "fetch", Mock(side_effect=deploy.Refused("offline")))
    for _ in range(4):
        _ = host.systemd("stop", host.worker)
        assert host.published() == ["error"]  # it was started again, and that is reported
        assert host.worker in host.systemd.invocations
    assert (host.root / "current").resolve().name == host.commit


def test_a_release_whose_worker_no_longer_starts_is_rolled_back_although_its_repair_is_open(tmp_path: Path) -> None:
    host = _upgraded(tmp_path, 3600)
    host.bad = set()
    run = host.run

    def crashes(*args: Any, **more: Any) -> Any:
        host.stopped = (host.root / "current").resolve().name == "b" * 40
        return run(*args, **more)

    host.run = crashes  # type: ignore[method-assign]
    assert host.published() == ["error"]
    record = host.record()
    assert record and record.target == record.origin
    assert host.published() == ["error"]
    assert (host.root / "current").resolve().name == "a" * 40
    assert host.held("b" * 40)
    assert host.record() is None


def test_a_rollback_never_replaces_a_foreign_unit_of_the_older_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _upgraded(tmp_path, 3600)
    refuse = deploy.Deployer.refuse_foreign

    def foreign(self: deploy.Deployer, *releases: Path | None) -> None:
        if any(release and release.name == "a" * 40 for release in releases):
            raise deploy.Refused("a unit of another owner")
        refuse(self, *releases)

    monkeypatch.setattr(deploy.Deployer, "refuse_foreign", foreign)
    assert [host.published() for _ in range(3)] == [["error"]] * 3
    assert (host.root / "current").resolve().name == host.commit
    host.bad = set()
    assert host.published() == ["ok"]


def test_a_repair_that_failed_once_is_tried_again_while_the_source_is_out_of_reach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _upgraded(tmp_path, 3600)
    host.bad = set()
    _ = host.systemd("stop", host.worker)
    host.fail_once = {f"systemctl restart {host.worker}"}
    assert host.published() == ["error"]
    assert host.record()
    monkeypatch.setattr(deploy.Deployer, "fetch", Mock(side_effect=deploy.Refused("offline")))
    assert host.published() == ["error"]
    assert host.worker in host.systemd.invocations
    assert (host.root / "current").resolve().name == host.commit


@pytest.mark.parametrize("phase", ["activating", "rolling_back", "stuck", "host_fault"])
@pytest.mark.parametrize("target", ["b", "c"])
@pytest.mark.parametrize("offline", [False, True])
def test_no_open_record_makes_a_stopped_worker_a_fault_of_its_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: Any, target: str, offline: bool
) -> None:
    host = _upgraded(tmp_path, 3600)
    host.bad = {"c" * 40}
    release = host.root / "releases" / host.commit
    host.commit = target * 40
    if offline:
        monkeypatch.setattr(deploy.Deployer, "fetch", Mock(side_effect=deploy.Refused("offline")))
    elif target == "c":
        host.deployer().build(host.root / "releases" / host.commit)
    for _ in range(4):
        deploy.Activation(
            host.root / "releases" / host.commit, release, None, "2026-01-01T00:00:00Z", phase, attempts=LIMIT
        ).write(host.root)
        _ = host.systemd("stop", host.worker)
        assert host.published() == ["error"]
        assert (host.root / "current").resolve() == release
        assert host.worker in host.systemd.invocations


def test_a_stopped_timer_never_counts_also_beside_a_stopped_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host = _upgraded(tmp_path, 3600)
    host.bad = set()
    monkeypatch.setattr(deploy.Deployer, "fetch", Mock(side_effect=deploy.Refused("offline")))
    for _ in range(3):
        _ = host.systemd("stop", host.worker)
        host.systemd.states[host.beat_timer] = "failed"
        assert host.published() == ["error"]
    assert (host.root / "current").resolve().name == host.commit


def test_a_worker_that_no_longer_starts_is_rolled_back_while_the_source_is_out_of_reach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _upgraded(tmp_path, 3600)
    host.bad = set()
    run = host.run

    def crashes(*args: Any, **more: Any) -> Any:
        host.stopped = (host.root / "current").resolve().name == "b" * 40
        return run(*args, **more)

    host.run = crashes  # type: ignore[method-assign]
    monkeypatch.setattr(deploy.Deployer, "fetch", Mock(side_effect=deploy.Refused("offline")))
    assert [host.published() for _ in range(2)] == [["error"]] * 2
    assert (host.root / "current").resolve().name == "a" * 40


def test_a_run_that_counts_a_red_release_is_published_as_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host = _upgraded(tmp_path, 3600)
    host.bad = set()
    watch = deploy.Deployer.watch

    def late(self: deploy.Deployer) -> str | None:
        host.bad = {host.commit}
        return watch(self)

    monkeypatch.setattr(deploy.Deployer, "watch", late)
    assert host.published() == ["error"]


def test_a_bad_fix_does_not_end_the_watch_on_the_release_that_it_replaced(tmp_path: Path) -> None:
    host = _upgraded(tmp_path, 3600)
    assert host.published() == ["error"]
    host.commit, host.bad = "c" * 40, {"b" * 40, "c" * 40}
    assert host.published() == ["error"]
    assert (host.root / "current").resolve().name == "a" * 40
    assert host.record() is None


def test_an_older_release_that_no_longer_reads_does_not_fail_a_proven_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(tmp_path)
    host.installs = replace(host.installs, watch_seconds=3600)
    assert host.published() == ["ok"]
    host.commit = "b" * 40
    units = deploy.Deployer.units

    def unread(self: deploy.Deployer, release: Path) -> Any:
        if release.name == "a" * 40 and (host.root / "current").resolve().name == host.commit:
            raise deploy.Refused("a configuration of an older kind")
        return units(self, release)

    monkeypatch.setattr(deploy.Deployer, "units", unread)
    assert host.published() == ["ok"]


@pytest.mark.parametrize("marked", ["held", "deferred"])
def test_a_rollback_never_starts_a_release_that_waits_for_a_newer_head_or_a_person(tmp_path: Path, marked: str) -> None:
    host = _upgraded(tmp_path, 3600)
    marker = host.root / marked / ("a" * 40)
    marker.parent.mkdir(exist_ok=True)
    marker.touch()
    assert [host.published() for _ in range(3)] == [["error"]] * 3
    assert (host.root / "current").resolve().name == host.commit


def test_a_watched_release_is_not_held_when_the_older_one_fails_too(tmp_path: Path) -> None:
    host = _upgraded(tmp_path, 3600)
    host.bad = {"a" * 40, "b" * 40}
    for _ in range(LIMIT + 2):
        assert host.published() == ["error"]
    record = deploy.Activation.read(host.root)
    assert record and record.phase == "host_fault"
    assert not host.held(host.commit)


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


def test_a_job_that_holds_a_shared_lock_keeps_its_release_in_place(tmp_path: Path) -> None:
    host = Host(tmp_path)
    assert host.published() == ["ok"]
    first, host.commit = host.commit, "b" * 40
    with deploy.deploy_lock(host.root, wait=0) as job, deploy.deploy_lock(host.root, wait=0) as other:
        assert job and other
        assert deploy.main(host.config, deployer=host.deployer(), lock_wait=0) == deploy.BUSY
        assert (host.root / "current").resolve().name == first and not (host.root / "releases" / host.commit).exists()
    with host.deployer().locked(0) as deployer, deploy.deploy_lock(host.root, wait=0) as job:
        assert deployer and not job
    assert host.published() == ["ok"]


def test_a_worker_without_a_running_process_is_not_healthy(tmp_path: Path) -> None:
    """With RemainAfterExit= systemd says active, and a report of pid 0 matched its MainPID."""
    host = WorkerlessHost(tmp_path)
    host.workers, host.unit_content[WORKER] = [WORKER], f"[Service]\n{INSTALL}"
    host.systemd.exited = {WORKER}
    assert host.deploy() == ("error", "1", None)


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


class ReplacedDeployer:
    """Praxis's own deployer before host_deploy (nousergon/praxis ed435b0, src/praxis/deploy.py:
    `Activation`, `deploy`, `settle`, `restore`, `activate`, `live`, `health`), as far as the cutover
    and a record it finds open go: its steps, in its order, on its own release's units and
    virtualenv, and its proof: the worker active, the report naming its main process and the
    release, and the same main process across the health window."""

    def __init__(self, host: Host, legacy: Path, target: Path) -> None:
        self.host, self.legacy, self.target = host, legacy, target

    def cutover(self) -> None:
        """Its `deploy` of a new pin: the write-ahead record, then `settle`."""
        record = {
            "from": str(self.legacy),
            "to": str(self.target),
            "previous": None,
            "started_at": "2026-12-31T00:00:00Z",
        }
        _ = deploy.Activation.path(self.host.root).write_text(json.dumps(record))
        self.settle()

    def settle(self) -> None:
        root = self.host.root
        data = json.loads(deploy.Activation.path(root).read_text())
        target, origin = Path(data["to"]), Path(data["from"])
        prior = None if data["previous"] is None else Path(data["previous"])
        if not (target / ".held").exists():
            try:
                deploy.point(root / "previous", origin)
                deploy.point(root / "current", target)
                self.activate(target)
                self.health(target)
            except (CommandFailed, deploy.Refused, OSError):
                pass
            else:
                deploy.Activation.close(root)
                return
        errors = 0
        for step in (
            lambda: (target / ".held").touch(),
            lambda: deploy.point(root / "previous", prior),
            lambda: deploy.point(root / "current", origin),
            lambda: self.activate(origin),
            lambda: self.health(origin),
        ):
            try:
                step()
            except (CommandFailed, deploy.Refused, OSError):
                errors += 1
        if not errors:
            deploy.Activation.close(root)

    def activate(self, release: Path) -> None:
        host = self.host
        for unit in sorted(p.name for p in (release / "systemd").iterdir()):
            deploy.point(host.units_dir / unit, host.root / "current" / "systemd" / unit)
        _ = host.run(["systemctl", "daemon-reload"])
        _ = host.run(["systemctl", "enable", host.worker, host.timer, host.beat_timer])
        _ = host.run(["systemctl", "restart", host.worker])
        _ = host.run(["systemctl", "start", host.timer, host.beat_timer])

    def live(self, release: Path) -> str:
        host = self.host
        shown = host.run(["systemctl", "show", host.worker, "--property=ActiveState", "--property=MainPID"])
        state = dict(line.split("=", 1) for line in shown.splitlines())
        if state.get("ActiveState") != "active":
            raise CommandFailed(3)
        observed = host.probe(host.root / "current", host.run)
        if observed.pid != state.get("MainPID"):
            raise CommandFailed(1)  # health is for another generation
        if observed.config != str(release.resolve() / "config" / "config.yaml"):
            raise CommandFailed(1)  # StaleRelease
        return state["MainPID"]

    def health(self, release: Path) -> None:
        first = self.live(release)  # the window's sleeps are the fake host's, which take no time
        if self.live(release) != first:
            raise CommandFailed(1)


def cutover_stopped_at(place: Path, stop_at: int, *, target_proves: bool, reboot: bool) -> bool:
    """One cutover stopped at its `stop_at`-th write, then the next scheduled runs; whether it stopped.
    A run is the deploy unit systemd has loaded (at its last daemon reload or `enable`, or at the
    `reboot`), started as systemd would: its program through `current` as it is now, in that unit's
    sandbox. Both units run the one command Praxis's own deployer's unit ran, and on the target that
    command's `deploy` entry runs this deployer. The replaced deployer fails in a sandbox that does
    not let it write its checkout; this release's unit lets it (`-` path) and reloads systemd after
    every run, whatever its end (`ExecStopPost`), so its own definition never outlives a handover."""
    point, close, touch = deploy.point, deploy.Activation.close, Path.touch
    place.mkdir()
    host = Host(place)
    command = f"{host.root}/current/venv/bin/{host.product} --config {host.root}/current/config/config.yaml deploy"
    checkout = place / "config-checkout"  # where the replaced deployer fetched
    host.unit_content[host.deploy_unit] = (
        f"[Service]\nExecStart={command}\nExecStopPost=-/usr/bin/systemctl daemon-reload\n"
        f"ReadWritePaths={host.root} -{checkout}\n"
    )
    _ = host.deploy()  # the cutover release this deployer would build: its section, its units
    target = host.root / "releases" / host.commit
    legacy = host.root / "releases" / ("d" * 64)  # content-addressed by the replaced deployer
    (legacy / "config").mkdir(parents=True)
    _ = (legacy / "config/config.yaml").write_text("deploy: {release: {version: '0.9'}}\n")  # not a pin here
    (legacy / "systemd").mkdir()
    for name, text in host.unit_content.items():
        _ = (legacy / "systemd" / name).write_text(text.replace("[Service]\n", "[Service]\n# legacy\n"))
    legacy_unit = f"[Service]\n# legacy\nExecStart={command}\nReadWritePaths={host.root} {checkout}\n"
    _ = (legacy / "systemd" / host.deploy_unit).write_text(legacy_unit)
    (legacy / "venv/bin").mkdir(parents=True)
    deploy.point(host.root / "current", legacy)
    deploy.point(host.root / "previous", None)
    _ = host.run(["systemctl", "restart", host.worker])  # the legacy release is what runs
    if not target_proves:
        host.bad = {host.commit}
    old = ReplacedDeployer(host, legacy, target)

    def on_disk() -> str:
        """The deploy unit a daemon reload would load now: the file the link leads to."""
        return (host.units_dir / host.deploy_unit).read_text()

    def setting(unit: str, name: str) -> str:
        return next((line.split("=", 1)[1] for line in unit.splitlines() if line.startswith(f"{name}=")), "")

    def started(unit: str) -> Path | None:
        """The release whose deployer a run of the loaded unit starts."""
        loaded = setting(unit, "ExecStart")
        program = Path(loaded.split()[0])
        if program.is_relative_to(host.root / "current"):
            release = deploy.linked(host.root / "current")
            # The legacy virtualenv has no `nousergon_lib.host_deploy`: run there, it starts nothing.
            return None if "nousergon_lib.host_deploy" in loaded and release == legacy.resolve() else release
        return program.parents[2]

    loaded = [on_disk()]
    writes, fired = [0], [False]

    def write() -> None:
        if not fired[0]:
            writes[0] += 1
            if writes[0] > stop_at:
                fired[0] = True
                raise Killed

    def counted_point(link: Path, to: Path | None) -> None:
        point(link, to)
        write()

    def counted_close(root: Path) -> None:
        close(root)
        write()

    def counted_touch(path: Path, *args: Any, **kwargs: Any) -> None:
        touch(path, *args, **kwargs)
        if path.name == ".held":
            write()

    plain_run = host.run

    def counted_run(argv: Sequence[str]) -> str:
        out = plain_run(argv)
        if argv[:2] in (["systemctl", "daemon-reload"], ["systemctl", "enable"]):  # enable reloads too
            loaded[0] = on_disk()
        if argv[0] == "systemctl" and argv[1] in {"restart", "daemon-reload", "enable", "start", "reload"}:
            write()
        return out

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(deploy, "point", counted_point)
        patch.setattr(deploy.Activation, "close", staticmethod(counted_close))
        patch.setattr(Path, "touch", counted_touch)
        patch.setattr(host, "run", counted_run)
        with suppress(Killed):
            old.cutover()
        if reboot:
            loaded[0] = on_disk()
        for _ in range(6):
            path = deploy.Activation.path(host.root)
            if not path.exists():
                break
            assert set(json.loads(path.read_text())) == deploy.PRAXIS_RECORD
            unit = loaded[0]  # the unit systemd has loaded, not what `current` selects
            release = started(unit)
            writable = {path.lstrip("-") for path in setting(unit, "ReadWritePaths").split()}
            with suppress(Killed):
                if release == legacy.resolve() and str(checkout) in writable:
                    old.settle()
                elif release == target.resolve():
                    _ = host.deploy()  # the target's `deploy` entry is this deployer
                elif release != legacy.resolve():
                    pytest.fail(f"stranded at {stop_at}: the loaded command starts {release}")
            if setting(unit, "ExecStopPost") == "-/usr/bin/systemctl daemon-reload":
                loaded[0] = on_disk()
    assert not deploy.Activation.path(host.root).exists(), stop_at
    ends_on = target if target_proves else legacy
    assert deploy.linked(host.root / "current") == ends_on.resolve(), stop_at
    assert host.running == str(ends_on.resolve() / "config/config.yaml"), stop_at
    assert (target / ".held").exists() is not target_proves, stop_at
    return fired[0]


@pytest.mark.parametrize("reboot", [False, True], ids=["systemd stays up", "host reboots"])
@pytest.mark.parametrize("target_proves", [True, False], ids=["cutover release proves", "cutover release fails"])
def test_a_cutover_stopped_after_any_write_is_finished_by_the_deploy_command_systemd_runs_next(
    tmp_path: Path, target_proves: bool, reboot: bool
) -> None:
    """Praxis's own deployer installs the release whose units run this one. This one once rewrote
    that deployer's record in its own format and then moved `current` back, and systemd, still up,
    could keep either deploy unit loaded after `current` moved. Stopped after each write of the
    cutover, of the forward finish and of the handover, the next scheduled runs, each the command
    systemd has loaded (or, after a reboot, the one the links lead to), finish it: the record never
    leaves the replaced deployer's format, this deployer never reads the legacy release's
    configuration, and the host ends on the proven target or on the legacy release restarted and
    the target held."""
    stop_at = 0
    while cutover_stopped_at(tmp_path / str(stop_at), stop_at, target_proves=target_proves, reboot=reboot):
        stop_at += 1
    assert stop_at > 8  # every write of the cutover and of its finish was a stop point


@pytest.mark.parametrize("interrupted", [False, True])
def test_an_elapsed_deploy_timer_with_a_new_date_is_restarted_even_after_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted: bool
) -> None:
    host = Host(tmp_path)
    host.unit_content[TIMER] = f"[Timer]\nOnCalendar=2000-01-01 00:00:00\n{INSTALL}"
    assert host.deploy()[0] == "ok"
    elapsed = host.systemd.invocations[TIMER]
    unchanged = host.systemd.invocations[BEAT_TIMER]
    host.commit = "b" * 40
    host.unit_content[TIMER] = host.unit_content[TIMER].replace("2000", "2099")
    if interrupted:
        run = host.run

        def stop(argv: Sequence[str]) -> str:
            result = run(argv)
            if argv[:2] == ["systemctl", "enable"]:
                raise SystemExit
            return result

        with monkeypatch.context() as patch:
            patch.setattr(host, "run", stop)
            with pytest.raises(SystemExit):
                _ = host.deploy()
        assert host.systemd.invocations[TIMER] == elapsed

    assert host.deploy()[0] == "ok"
    assert f"systemctl restart --no-block {TIMER}" in host.calls
    assert host.systemd.invocations[TIMER] != elapsed
    assert f"systemctl start --no-block {BEAT_TIMER}" in host.calls
    assert host.systemd.invocations[BEAT_TIMER] == unchanged


def test_a_rollback_restarts_the_timer_with_its_old_file(tmp_path: Path) -> None:
    host = Host(tmp_path)
    assert host.deploy()[0] == "ok"
    origin = host.commit
    host.commit = "b" * 40
    host.unit_content[TIMER] += "# changed\n"
    host.bad = {host.commit}
    assert host.deploy() == ("error", "2", origin)
    assert host.calls.count(f"systemctl restart --no-block {TIMER}") == 2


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
    point = deploy.point

    def pointing(path: Path, target: Path) -> None:
        point(path, target)
        if path.name == "current" and target.name == "b" * 40:
            raise SystemExit("stopped in the rollback")

    monkeypatch.setattr(deploy, "point", pointing)
    with pytest.raises(SystemExit):
        _ = fake.deploy()
    monkeypatch.undo()
    assert fake.deploy() == ("error", "1", "b" * 40)
    assert (fake.root / "previous").resolve().name == "a" * 40
    assert fake.held("c" * 40)
    assert not deploy.Activation.path(fake.root).exists()
    assert fake.deploy() == ("error", "0", "b" * 40)


def reload_pin(**extra: object) -> dict[str, object]:
    """A release pin's `reload`, as `Host.load_pin` reads it."""
    return {"reload": {"check": ["reload-check", "--running", "{origin}"], "seconds": 30, **extra}}


RELOAD = reload_pin()


def reloads(host: Host) -> int:
    """Worker reloads in the last run."""
    return sum(line == f"systemctl reload --no-block {host.worker}" for line in host.calls)


def test_a_release_the_workers_can_take_in_place_is_reloaded_and_confirmed_not_restarted(tmp_path: Path) -> None:
    host = Host(tmp_path)
    host.pin_extra = RELOAD
    _ = host.deploy()  # a first install has nothing running to reload
    host.commit = "b" * 40
    assert host.deploy() == ("ok", "0", "b" * 40)
    assert reloads(host) == 1
    assert f"reload-check --running {tmp_path}/{host.product}/releases/{'a' * 40}/config/config.yaml" in host.calls
    assert host.record() is None and host.running == host.deployer().config(host.root / "current")


def test_a_reload_a_worker_took_but_never_confirmed_is_rolled_back_by_restarting_that_worker(
    tmp_path: Path,
) -> None:
    """The worker takes the candidate, but its report names no release until the deadline: the
    rollback must restart it onto the origin, not leave it running the held candidate."""
    host = Host(tmp_path)
    host.pin_extra = RELOAD
    _ = host.deploy()
    origin = host.deployer().config(host.root / "current")
    host.commit, host.silent = "b" * 40, {"b" * 40}
    status, restarts, current = host.deploy()
    assert (status, current, host.held("b" * 40), reloads(host)) == ("error", "a" * 40, True, 1)
    assert restarts == "1" and host.running == origin and host.record() is None


def test_a_reload_gives_up_at_its_deadline_in_elapsed_time_and_bounds_each_command_by_it(tmp_path: Path) -> None:
    """The bound counted five-second sleeps, so a probe that took 20 s each stretched a 30 s
    reload to minutes, and a hung reload or report command had no bound at all. Each command's
    `timeout` is the time left, truncated, less the kill grace, so even a killed one ends by it."""
    host = Host(tmp_path)
    host.pin_extra = RELOAD
    _ = host.deploy()
    host.commit, host.deaf, host.probe_seconds = "b" * 40, True, 20.0
    status, _, current = host.deploy()
    assert (status, current) == ("error", "a" * 40)
    asked = [line for line in host.calls if line.startswith("timeout --kill-after=10 ") and "reload-check" not in line]
    assert asked[0] == f"timeout --kill-after=10 20 systemctl reload --no-block {host.worker}"
    assert len([line for line in asked if "health" in line]) == 1  # 20 s, then 5 s left: under the grace


def test_a_confirmation_that_arrives_after_the_deadline_is_rolled_back(tmp_path: Path) -> None:
    """A report naming the release was accepted however late the probe that read it returned."""
    host = Host(tmp_path)
    host.pin_extra = RELOAD
    _ = host.deploy()
    host.commit, host.probe_seconds = "b" * 40, 31.0
    status, _, current = host.deploy()
    assert (status, current, host.held("b" * 40), reloads(host)) == ("error", "a" * 40, True, 1)
    assert host.running == host.deployer().config(host.root / "current")


@pytest.mark.parametrize("took", [False, True], ids=["never took it", "took it, then hung"])
def test_a_reload_job_that_outlives_its_client_is_rolled_back_by_a_real_restart(tmp_path: Path, took: bool) -> None:
    """`timeout` bounded only the `systemctl` client: a hung `ExecReload` left its job queued while
    the worker stayed active and healthy on the origin, so the rollback's `if_down` restarted
    nothing, every later reload merged into that job, and a worker that took the release before it
    hung was confirmed and closed with the job still running."""
    host = Host(tmp_path)
    host.pin_extra = RELOAD
    _ = host.deploy()
    origin = host.deployer().config(host.root / "current")
    host.commit, host.hung, host.took = "b" * 40, True, took
    status, restarts, current = host.deploy()
    assert (status, current, host.held("b" * 40), restarts) == ("error", "a" * 40, True, "1")
    assert "systemctl cancel 7" in host.calls and host.worker not in host.systemd.jobs
    assert host.running == origin and host.record() is None
    host.commit, host.hung = "c" * 40, False  # the next reload-only release runs a fresh ExecReload
    assert (*host.deploy(), reloads(host)) == ("ok", "0", "c" * 40, 1)


def test_a_reload_job_still_running_when_the_report_names_the_candidate_is_polled_until_it_finishes(
    tmp_path: Path,
) -> None:
    """`systemctl reload --no-block` returns before its job ends, so a slow but healthy `ExecReload`
    still held a job when the report first named the candidate, and the release was rolled back and
    held instead of being polled until the job ended inside the deadline."""
    host = Host(tmp_path)
    host.pin_extra = RELOAD
    _ = host.deploy()
    host.commit, host.slow, start = "b" * 40, 3, host.now
    assert (*host.deploy(), reloads(host)) == ("ok", "0", "b" * 40, 1)
    assert not host.held("b" * 40) and host.worker not in host.systemd.jobs and host.record() is None
    assert host.now - start == 3 * deploy.RELOAD_POLL_SECONDS  # polled while the job ran, then confirmed


def test_the_reload_job_query_is_bounded_by_the_deadline(tmp_path: Path) -> None:
    """The job query ran unbounded after the deadline check, so a slow `systemctl show` could pass
    the deadline and still confirm the reload. It is killed at the deadline like every other
    command of the wait, and an answer that arrives after it confirms nothing."""
    host = Host(tmp_path)
    host.pin_extra = RELOAD
    _ = host.deploy()
    host.commit, host.slow, host.job_seconds = "b" * 40, 1, 31.0
    status, _, current = host.deploy()
    assert (status, current, host.held("b" * 40), reloads(host)) == ("error", "a" * 40, True, 1)
    job = f"systemctl show {host.worker} --property=Job --value"
    assert f"timeout --kill-after=10 20 {job}" in host.calls


def test_the_reload_check_and_the_in_use_command_are_bounded(tmp_path: Path) -> None:
    """A product command that hung stalled the run outside the reload window."""
    host = Host(tmp_path)
    host.pin_extra = reload_pin(in_use=["in-use"])
    _ = host.deploy()
    host.commit = "b" * 40
    assert host.deploy()[0] == "ok"
    assert any(line.startswith("timeout --kill-after=10 20 reload-check --running ") for line in host.calls)
    assert "timeout --kill-after=10 20 in-use" in host.calls


def test_a_release_whose_reload_check_refuses_the_running_configuration_is_restarted(tmp_path: Path) -> None:
    host = Host(tmp_path)
    host.pin_extra = RELOAD
    _ = host.deploy()
    host.commit = "b" * 40
    host.fail_once = {"reload-check"}
    assert (*host.deploy(), reloads(host)) == ("ok", "1", "b" * 40, 0)


@pytest.mark.parametrize("change", ["virtualenv", "units", "no reload declared"])
def test_a_release_the_workers_cannot_take_in_place_is_restarted_not_reloaded(tmp_path: Path, change: str) -> None:
    host = Host(tmp_path)
    host.pin_extra = RELOAD
    _ = host.deploy()
    host.commit = "b" * 40
    if change == "virtualenv":
        host.lock = b"lock-2"
    elif change == "units":
        host.unit_content = {**host.unit_content, host.worker: host.unit_content[host.worker] + "# changed\n"}
    else:
        host.pin_extra = {}
    assert (*host.deploy(), reloads(host)) == ("ok", "1", "b" * 40, 0)
    assert not any("reload-check" in line for line in host.calls) or change == "units"


def test_a_changed_side_job_does_not_restart_the_workers(tmp_path: Path) -> None:
    host = Host(tmp_path)
    host.pin_extra = RELOAD
    _ = host.deploy()
    host.commit = "b" * 40
    for unit in host.beat, host.beat_timer, host.deploy_unit:
        host.unit_content[unit] += "# changed\n"
    worker = host.systemd.invocations[host.worker]
    assert (*host.deploy(), reloads(host)) == ("ok", "0", "b" * 40, 1)
    assert host.systemd.invocations[host.worker] == worker
    assert f"systemctl restart --no-block {host.beat_timer}" in host.calls  # the side job itself runs from its new file


@pytest.mark.parametrize("change", ["the template", "a new drop-in", "the drop-in", "a drop-in of the template"])
def test_a_worker_whose_unit_changed_is_never_left_running_from_the_old_one(tmp_path: Path, change: str) -> None:
    host = Host(tmp_path)
    template, host.worker = f"{host.product}@.service", f"{host.product}@1.service"
    host.unit_content[template] = host.unit_content.pop(f"{host.product}.service")
    host.pin_extra = RELOAD
    _ = host.deploy()
    host.commit = "b" * 40
    _ = host.deploy()
    assert reloads(host) == 1
    origin, release = (host.root / "releases" / (commit * 40) for commit in "ab")
    drop = {"a drop-in of the template": template}.get(change, host.worker) + ".d"
    for side, text in (origin, "old"), (release, "new"):
        if change == "the template":
            (side / "systemd" / template).chmod(0o644)
            _ = (side / "systemd" / template).write_text(text)
        elif side is release or change != "a new drop-in":
            (side / "systemd" / drop).mkdir()
            _ = (side / "systemd" / drop / "limits.conf").write_text(text)
    assert not host.deployer().reloadable(origin, release)


def test_prune_keeps_a_release_a_reloaded_worker_still_reads_and_every_release_when_it_cannot_tell(
    tmp_path: Path,
) -> None:
    host = Host(tmp_path)
    host.pin_extra = reload_pin(in_use=["in-use"])
    _ = host.deploy()
    first = host.root / "releases" / ("a" * 40)
    host.using = [str(first), "/elsewhere/releases/x"]  # a path outside the releases is never a release
    for commit in ("b", "c"):
        host.commit = commit * 40
        assert host.deploy()[0] == "ok"
    assert first.exists()
    host.using, host.fail_once = [], {"in-use"}
    host.commit = "d" * 40
    assert host.deploy()[0] == "ok"
    assert first.exists() and (host.root / "releases" / ("b" * 40)).exists()
    host.commit = "e" * 40
    assert host.deploy()[0] == "ok"
    assert sorted(p.name for p in (host.root / "releases").iterdir()) == ["d" * 40, "e" * 40]


def test_a_new_lock_builds_its_own_venv_and_prunes_to_current_and_previous(tmp_path: Path) -> None:
    host = Host(tmp_path)
    first = host.commit
    for number, commit in enumerate(("b" * 40, "c" * 40), start=2):
        host.commit, host.lock = commit, f"lock-{number}".encode()
        assert host.deploy() == ("ok", "1", commit)
    assert {p.name for p in (host.root / "releases").iterdir()} == {"b" * 40, "c" * 40}
    assert len(list((host.root / "venvs").iterdir())) == 2
    assert (host.root / "previous").resolve().name == "b" * 40 and first not in str(host.calls)


def test_a_release_is_installed_from_its_own_configuration_not_the_running_one(tmp_path: Path) -> None:
    """The running deployer was installed by an earlier commit. It kept the virtualenv of the old
    Python and said ok, and looked for a renamed lock under its old name on every run."""
    host = WorkerlessHost(tmp_path)
    assert host.deploy()[0] == "ok"
    first = (host.root / "current/venv").resolve()
    host.commit, host.installs = "b" * 40, replace(host.installs, python="/usr/bin/python3.99", user="other")
    assert host.deploy()[0] == "ok"
    assert (host.root / "current/venv").resolve() != first
    assert any(call.startswith("/usr/bin/python3.99 -m venv") for call in host.calls)
    assert any(call.startswith("setpriv --reuid=other ") for call in host.calls)
    host.commit, host.lock = "c" * 40, b"lock-2"
    host.lock_name = "renamed.lock"
    assert host.deploy()[0] == "ok"


def test_a_release_whose_environment_cannot_be_prepared_leaves_the_current_one_running(tmp_path: Path) -> None:
    host = Host(tmp_path)
    assert host.deploy()[0] == "ok"
    before = host.systemd.tree(), host.systemd.invocations.copy(), (host.root / "current").resolve()
    host.commit = "b" * 40
    host.installs = replace(host.installs, prepare=(("example-prepare", "{venv}"), ("example-late", "{venv}")))
    for _ in range(2):  # the second command always finds the work of the first, and is refused
        with pytest.raises(ValueError, match=r"prepare\[1\] exited 1"):
            _ = host.deploy()
        assert (host.systemd.tree(), host.systemd.invocations, (host.root / "current").resolve()) == before
    host.commit, host.installs = "c" * 40, replace(host.installs, prepare=(("example-prepare", "{venv}"),))
    assert host.deploy() == ("ok", "1", host.commit)  # the same lock and Python, another environment
    assert (host.root / "current/venv/prepared").read_text() == "done"


def test_a_root_that_is_a_symlink_is_the_directory_it_leads_to(tmp_path: Path) -> None:
    """Prune compared resolved releases with unresolved ones, deleted the live one and said ok."""
    host = Host(tmp_path)
    (tmp_path / "elsewhere").mkdir()
    host.root.symlink_to(tmp_path / "elsewhere")
    for host.commit in ("a" * 40, "b" * 40):
        assert host.deploy() == ("ok", "1", host.commit)
        assert host.deploy() == ("ok", "0", host.commit)
    assert (host.root / "current/systemd").is_dir() and (host.root / "previous/systemd").is_dir()


def test_a_lock_that_does_not_match_its_pinned_digest_is_never_installed(tmp_path: Path) -> None:
    host = Host(tmp_path)
    host.served = b"tampered"
    assert host.published() == ["error"]
    assert not any("pip" in line for line in host.calls) and not (host.root / "current").exists()


@pytest.mark.parametrize("number", [0, 1])
@pytest.mark.parametrize("case", ["mixed", "seven", "unterminated", "invalid", "success"])
def test_failed_qualification_loses_records_or_logs_unaccepted_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], number: int, case: str
) -> None:
    records = [
        {"step": "config", "outcome": "failed", "key": f"missing_{i}", "details": {"items": [i, None]}}
        for i in range(7)
    ]
    rejected = '\n'.join([
        "free-text-sentinel", "{broken", "[]", '"scalar"', "42", "true", "null",
        '{}', '{"step":"config"}', '{"outcome":"failed"}',
        '{"step":1,"outcome":"failed"}', '{"step":"config","outcome":null}',
        '{"step":[],"outcome":false}',
    ])
    accepted = records[:2]
    stdout = rejected + "\n" + json.dumps(records[0]) + "\nfree-text-sentinel\n"
    stderr = rejected + "\n" + json.dumps(records[1]) + "\nfree-text-sentinel\n"
    if case == "seven":
        accepted = records
        stdout = "\n".join(map(json.dumps, records[:4]))
        stderr = "\n".join(map(json.dumps, records[4:]))
    elif case == "unterminated":
        stdout, stderr = map(json.dumps, accepted)
    elif case == "invalid":
        stdout = stderr = rejected
        accepted = []
    code = 0 if case == "success" else 7
    host = Host(tmp_path)
    _ = host.deploy()
    release = host.root / "current"
    commands = host.qualify(release)
    script = "import sys; sys.stdout.write(sys.argv[1]); sys.stderr.write(sys.argv[2]); sys.exit(int(sys.argv[3]))"

    def run(argv: Sequence[str]) -> str:
        if argv[0] == "setpriv" and list(argv[-len(commands[number]):]) == commands[number]:
            return deploy.run_command([sys.executable, "-c", script, stdout, stderr, str(code)])
        return host.run(argv)

    deployer = replace(host.deployer(), run=run)
    _ = capsys.readouterr()
    if code:
        with pytest.raises(deploy.Refused) as caught:
            deployer.qualify(release)
        assert str(caught.value) == f"qualification command {number} exited 7"
    else:
        deployer.qualify(release)
    out, err = capsys.readouterr()
    assert err == ""
    assert "free-text-sentinel" not in out
    assert [json.loads(line) for line in out.splitlines()] == [
        {"component": f"{PRODUCT}_deploy", "run_id": deployer.run_id, "step": "qualify",
         "outcome": "reported", "command": number, "line": record}
        for record in (accepted[-5:] if code else [])
    ]


@pytest.mark.parametrize("show_failure", [False, True])
def test_failed_command_truncation_loses_structured_records_or_changes_raw_output(
    capsys: pytest.CaptureFixture[str], show_failure: bool
) -> None:
    first, second = CommandFailed(3), CommandFailed(4)
    assert (first.returncode, first.stdout, str(first), first.structured_lines) == (3, "", "exited 3", [])
    first.structured_lines.append({"step": "config", "outcome": "failed"})
    assert second.structured_lines == []
    record = {"step": "config", "outcome": "failed", "key": "beyond-prefix"}
    stdout = "x" * (deploy.STDOUT_KEPT_CHARS + 1) + "\n" + json.dumps(record)
    stderr = "free-text-sentinel"
    script = "import sys; sys.stdout.write(sys.argv[1]); sys.stderr.write(sys.argv[2]); sys.exit(9)"
    with pytest.raises(CommandFailed) as caught:
        deploy.run_command([sys.executable, "-c", script, stdout, stderr], show_failure=show_failure)
    failure = caught.value
    assert (failure.returncode, str(failure)) == (9, "exited 9")
    assert failure.stdout == stdout[:deploy.STDOUT_KEPT_CHARS]
    assert failure.structured_lines == [record]
    assert capsys.readouterr() == ("", stdout + stderr + "\n" if show_failure else "")
    assert deploy.run_command([sys.executable, "-c", "print('  retained stdout  ')"]) == "retained stdout"


def test_a_release_that_fails_qualification_never_replaces_the_running_one(tmp_path: Path) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    first, host.commit = host.commit, "b" * 40
    host.fail = {" qualify"}
    with pytest.raises(ValueError, match="qualification command 1 exited 1"):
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
        host.unit_content["example-added.service"] = "[Service]\n"
        link, failed = deployer.link, list[str]()

        def linking(name: str, target: Path) -> None:
            if not failed:
                failed.append(name)
                raise PermissionError(name)
            link(name, target)

        monkeypatch.setattr(deployer, "link", linking)
    else:  # armed once the record is written, after the running release was looked at
        write = deploy.Activation.write

        def arming(record: deploy.Activation, root: Path) -> None:
            write(record, root)
            if record.phase == "activating":
                host.fail_once = {failure}  # the rollback's own activation succeeds

        monkeypatch.setattr(deploy.Activation, "write", arming)
    status, summary = deployer.deploy()
    assert (status, (host.root / "current").resolve().name) == ("error", first)
    assert "rollback incomplete" not in summary  # the restored release proved healthy
    assert host.held(host.commit)
    host.pids = iter([MAIN] * 100)
    assert host.deploy() == ("error", "0", first)


@pytest.mark.parametrize("limit", [15, 20])
def test_a_slow_start_within_its_limit_is_not_rolled_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], limit: int
) -> None:
    """Readiness may take until its deadline without rolling the release back; only the soak follows."""
    host = Host(tmp_path)
    host.installs = replace(host.installs, health_seconds=limit, soak_seconds=2)
    health = host.health
    failed = 0

    def slow(**kwargs: Any) -> dict[str, object]:
        nonlocal failed
        state = health(**kwargs)
        if kwargs.get("ready") and failed < 3:
            failed += 1
            return {**state, "healthy": False}
        return state

    monkeypatch.setattr(host, "health", slow)
    _ = capsys.readouterr()
    assert host.deploy() == ("ok", "1", host.commit)
    assert (host.root / "current").resolve().name == host.commit
    assert host.slept == [5, 5, 5, 2]
    logged = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    ok = next(line for line in logged if (line["step"], line["outcome"]) == ("activate", "ok"))
    assert ok["ready_after_seconds"] == 15.0 and ok["ready_limit_seconds"] == limit


def test_a_release_that_is_never_ready_is_rolled_back_at_its_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    host = Host(tmp_path)
    host.installs = replace(host.installs, health_seconds=12, soak_seconds=2)
    assert host.deploy() == ("ok", "1", host.commit)
    origin = host.commit
    candidate = host.commit = "b" * 40
    host.slept.clear()
    probe = host.probe
    started: float | None = None
    observations: list[float] = []

    def never_ready(current: Path, run: deploy.Run) -> deploy.HealthObservation:
        nonlocal started
        if current.resolve().name == candidate:
            if started is None:
                started = host.now
            observations.append(host.now - started)
            raise deploy.ProbeFailed(f"report exited {len(observations)}", str(current.resolve() / "config/config.yaml"))
        return probe(current, run)

    monkeypatch.setattr(host, "probe", never_ready)
    _ = capsys.readouterr()
    status, _, current = host.deploy()
    assert (status, current) == ("error", origin)
    assert host.held(candidate)
    assert observations == [0, 5, 10, 12]
    # Candidate readiness sleeps 5, 5 and 2; the origin's soak during rollback adds 2.
    assert host.slept == [5, 5, 2, 2]
    logged = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    failed = next(line for line in logged if (line["step"], line["outcome"]) == ("activate", "failed"))
    assert failed["reason"] == "health: report exited 4"


def test_a_worker_that_restarts_while_soaking_is_rolled_back(tmp_path: Path) -> None:
    host = Host(tmp_path)
    assert host.deploy() == ("ok", "1", host.commit)
    origin = host.commit
    candidate = host.commit = "b" * 40
    host.installs = replace(host.installs, health_seconds=5, soak_seconds=2)
    host.pids = iter([MAIN, MAIN, OTHER, *[MAIN] * 100])
    host.slept.clear()
    status, _ = host.deployer().deploy()
    assert status == "error"
    assert (host.root / "current").resolve().name == origin
    assert host.held(candidate)
    assert host.record() is None
    assert host.slept == [2, 2]


def test_an_uninstalled_unit_fails_at_once_and_is_not_waited_for(tmp_path: Path) -> None:
    host = Host(tmp_path)
    host.installs = replace(host.installs, health_seconds=10, soak_seconds=2)
    assert host.deploy() == ("ok", "1", host.commit)
    host.slept.clear()
    (host.units_dir / host.worker).unlink()
    with pytest.raises(deploy.Drift):
        _ = host.deployer().prove(host.root / "current")
    assert host.slept == []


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
    assert "health: JSONDecodeError at decoder.py:" in log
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

    def emit(envelope: dict[str, Any], **_: object) -> str:
        sent.append(envelope)
        return "stored"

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
    "Period": 7200,
    "EvaluationPeriods": 1,
    "TreatMissingData": "breaching",
    "Statistic": "Minimum",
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
        ({"Period": 3600}, "Period"),
        ({"Period": None}, "Period"),
        ({"EvaluationPeriods": 2}, "EvaluationPeriods"),
        ({"ActionsEnabled": False}, "ActionsEnabled"),
        ({"AlarmActions": []}, "AlarmActions"),
        ({"AlarmActions": [None]}, "AlarmActions"),
        ({"Threshold": 0}, "condition"),
        ({"Threshold": 2}, "condition"),
        ({"ComparisonOperator": "GreaterThanThreshold"}, "condition"),
        ({"ComparisonOperator": None}, "condition"),
        ({"ComparisonOperator": ["LessThanThreshold"]}, "condition"),
        ({"Statistic": "Sum"}, "Statistic"),  # a good run in the same period hides the failed one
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
    assert ALARM["AlarmActions"][0] not in json.dumps(report)


@pytest.mark.parametrize(
    ("stated", "url"),
    [
        ({}, "https://github.com/nousergon/example-wheel/releases/download/v1.0/example-host.lock"),
        (
            {"release_url_template": "https://releases.invalid/{package}/v{version}/{asset}"},
            "https://releases.invalid/example-wheel/v1.0/example-host.lock",
        ),
    ],
)
def test_a_lock_is_fetched_from_the_pins_url_template_or_else_from_where_the_release_channel_publishes(
    tmp_path: Path, stated: dict[str, str], url: str
) -> None:
    host = Host(tmp_path)
    pin = replace(
        host.installs,
        version="1.0",
        lock_sha256=hashlib.sha256(host.lock).hexdigest(),
        release_url_template=deploy.GITHUB_RELEASE_URL_TEMPLATE,
    )
    assert host.deployer().lock(replace(pin, **stated)) == host.lock
    assert host.urls == [url]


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

    def emit(envelope: dict[str, object]) -> str:
        sent.append(envelope)
        return "stored"

    monkeypatch.setattr(deploy.fleet_check_result, "emit", emit)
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
    assert any("--require-hashes" in call and call.endswith("/host.lock") for call in host.calls)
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
        self.lock_name = "host.lock"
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
        lock_path = self.config_path.parent / pin.pop("lock")
        return replace(self.installs, **pin, units=units, package="", lock_asset="", lock_path=lock_path)

    def run(self, argv: Sequence[str]) -> str:
        out = super().run(argv)
        if "checkout" in argv and "FETCH_HEAD" in argv:
            path = self.checkout / self.config_path
            stated = {"staged": self.staged, "workers": self.workers, "enable": self.enable, "lock": self.lock_name}
            _ = path.write_text(json.dumps({**json.loads(path.read_text()), **stated}))
            _ = (path.parent / self.lock_name).write_bytes(self.served or self.lock)
        return out

    def probe(self, current: Path, run: deploy.Run) -> deploy.HealthObservation:
        if self.unhealthy or current.resolve().name == self.failing:
            raise CommandFailed(1)
        pid = ("0" if self.systemd.exited else MAIN) if self.workers else None
        return deploy.HealthObservation(pid, os.path.realpath(current / "config/config.yaml"))

    def systemctl(self) -> list[str]:
        """The calls that change something; the reloads after the last of them only precede a look."""
        calls = [line for line in self.calls if line.startswith("systemctl") and "systemctl show" not in line]
        while calls and calls[-1] == "systemctl daemon-reload":
            _ = calls.pop()
        return calls

    def state(self) -> dict[str, object]:
        """Everything a deploy leaves on the host, apart from where the test put it."""

        current, previous = (deploy.linked(self.root / name) for name in ("current", "previous"))
        units = self.systemd.tree()
        prepared = self.root / "current/venv/prepared"
        return {
            "prepared": prepared.read_text() if prepared.exists() else None,
            "units": {name: text.replace(str(self.root.parent), "") for name, text in units.items()},
            "loaded": self.systemd.loaded == units,
            "active": self.systemd.active,
            "current": current and current.name,
            "previous": previous and previous.name,
            "open": deploy.Activation.path(self.root).exists(),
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
    # the first reload is the look at the running release, whose result tells a host fault from a release's
    assert host.systemctl() == [reload, reload, f"systemctl enable {both} {listen}", *starts]


@pytest.mark.parametrize("enable", ["example-slot@.timer", "example-absent.timer"])
def test_a_declared_unit_that_cannot_be_enabled_is_refused_before_activation(tmp_path: Path, enable: str) -> None:
    host = WorkerlessHost(tmp_path)
    host.enable = [enable]
    assert host.published() == ["error"]
    assert not (host.root / "current").exists() and list(host.units_dir.iterdir()) == []


@pytest.mark.parametrize(
    "install",
    ["", "[Install]\n[X-Notes]\nWantedBy=timers.target\n"],
)
def test_a_declared_unit_that_nothing_starts_at_boot_is_refused_before_activation(tmp_path: Path, install: str) -> None:
    """`systemctl enable` exits 0 for it."""
    host = WorkerlessHost(tmp_path)
    host.unit_content["example-boot.timer"] = f"[Timer]\n{install}"
    host.enable = ["example-boot.timer"]
    assert host.published() == ["error"]
    assert host.systemctl() == [] and host.systemd.tree() == {}


def test_a_declared_unit_that_systemctl_enables_by_no_link_fails_its_activation(tmp_path: Path) -> None:
    host = WorkerlessHost(tmp_path)
    host.unit_content["example-boot.timer"] = f"[Timer]\n{INSTALL}WantedBy=\n"  # the empty value resets it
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
    assert host.deployer().deploy() == ("ok", f"{host.commit[:12]} staged: built and qualified, no unit installed")
    assert host.systemctl() == [] and list(host.units_dir.iterdir()) == [owned]
    assert (host.root / "current/systemd" / SLOT_TIMER).is_file()
    host.commit, host.staged = "b" * 40, False
    assert host.published() == ["error"] and owned.read_text() == "owned elsewhere"
    owned.unlink()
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
    with pytest.raises(ValueError, match="entry 1 by path of the product's folder links outside"):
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
    "removed",
    "timer stopped",
    "enablement removed",
    "instance link removed",
    "proof unreadable",
)


def drift(host: WorkerlessHost, change: str) -> None:
    link = host.units_dir / HEALTH_TIMER
    if change == "timer stopped":
        del host.systemd.invocations[HEALTH_TIMER]
        return
    if change == "proof unreadable":
        _ = deploy.Proof.path(host.root).write_text("{")
        return
    if change == "enablement removed":
        link = host.units_dir / "timers.target.wants" / SLOT  # is-enabled still says yes
    elif change == "instance link removed":
        link = host.units_dir / SLOT
    link.unlink()


def drifting(tmp_path: Path) -> WorkerlessHost:
    host = installing(tmp_path)
    assert host.deploy()[0] == "ok"
    return host


@pytest.mark.parametrize("change", DRIFTS)
@pytest.mark.parametrize("held", [False, True])
def test_a_unit_no_longer_installed_as_proven_turns_the_run_red_and_is_reinstalled(
    tmp_path: Path, aws: Aws, change: str, held: bool
) -> None:
    """The release proved healthy while systemd ran someone else's file, or would not start it at
    the next boot. The other timer stays healthy throughout."""
    host = drifting(tmp_path)
    installed = host.state()
    if held:
        host.commit = "b" * 40
        (host.root / "releases" / host.commit).mkdir()
        host.deployer().hold(host.root / "releases" / host.commit)
    drift(host, change)
    aws.failing = {"s3"}
    assert (host.main(), aws.stored) == (1, [])  # the repair is done, and nobody was told
    assert host.state() == installed
    host.calls.clear()
    assert host.published() == ["error"]
    assert host.published() == ["error" if held else "ok"]
    assert host.systemctl() == []


def test_what_systemd_loaded_is_read_after_a_reload_and_must_be_the_release_file(tmp_path: Path) -> None:
    host = drifting(tmp_path)
    host.systemd.loaded = {}  # an edit that was reverted without a reload
    assert host.deploy()[0] == "ok" and host.state()["loaded"]
    control = host.systemd.load_path[0]
    control.mkdir()
    shutil.copy(host.units_dir / HEALTH_TIMER, control)
    _ = host.deployer().tend(host.root / "releases" / host.commit)
    assert "has not loaded this release's unit file" in host.deployer().pending()[-1]


def test_a_worker_that_restarts_between_runs_turns_each_of_those_runs_red(tmp_path: Path, aws: Aws) -> None:
    """Each look finds a worker in a restart loop active, with a consistent process."""
    host = Host(tmp_path)
    _ = host.deploy()
    for _ in range(2):
        host.systemd.crash(WORKER)
        assert host.published() == ["error"]
    assert host.published() == ["ok"]  # recovered: an old crash does not stay red
    host.systemd.crash(WORKER)
    aws.failing = {"s3"}
    assert (host.main(), aws.stored) == (1, [])
    assert host.published() == ["error"]
    assert host.published() == ["ok"]
    boot = tmp_path / "boot"
    _ = boot.write_text("another boot")
    host.systemd.start(WORKER)
    deployer = host.deployer()
    deployer.boot_id = boot
    assert deployer.deploy()[0] == "ok"


def installing(tmp_path: Path) -> WorkerlessHost:
    host = WorkerlessHost(tmp_path)
    host.enable = [SLOT, HEALTH_TIMER]
    return host


def upgrading(tmp_path: Path) -> WorkerlessHost:
    host = drifting(tmp_path)
    host.installs = replace(host.installs, prepare=(("example-prepare", "{venv}"),))
    host.commit, host.enable, host.workers = "b" * 40, ["example-next.timer", SLOT], ["example-next.service"]
    host.unit_content |= {
        "example-next.timer": f"[Timer]\n{INSTALL}",
        "example-next.service": "[Service]\n[Install]\nWantedBy=multi-user.target\n",
    }
    del host.unit_content[HEALTH_TIMER]
    return host


def repairing(tmp_path: Path) -> WorkerlessHost:
    host = drifting(tmp_path)
    drift(host, "removed")
    return host


def rolling_back(tmp_path: Path) -> WorkerlessHost:
    host = upgrading(tmp_path)
    host.failing = host.commit
    return host


def killed(host: WorkerlessHost, step: str) -> WorkerlessHost:
    deployer = host.deployer()
    with pytest.MonkeyPatch.context() as patch, pytest.raises(Killed):
        patch.setattr(*((deploy, step) if step == "point" else (deployer, step)), Mock(side_effect=Killed))
        _ = deployer.deploy()
    assert host.state()["open"]
    return host


def recorded(tmp_path: Path) -> WorkerlessHost:
    """Only the record of the first activation was written; `current` names nothing yet."""
    return killed(installing(tmp_path), "point")


def half_upgraded(tmp_path: Path) -> WorkerlessHost:
    """`current` names the new release already, and what it drops is still installed."""
    return killed(upgrading(tmp_path), "converge")


def unrestorable(tmp_path: Path) -> WorkerlessHost:
    """The rollback stays open: the release it goes back to cannot be proven."""
    host = rolling_back(tmp_path)
    run = host.run

    def failing(argv: Sequence[str]) -> str:
        record = deploy.Activation.read(host.root)
        if argv[:2] == ["systemctl", "daemon-reload"] and record and record.phase != "activating":
            raise CommandFailed(1)
        return run(argv)

    deployer = host.deployer()
    deployer.run = failing
    status, summary = deployer.deploy()
    assert status == "error" and "rollback incomplete: " in summary and host.state()["open"]
    return host


FOREIGN = {
    "file": lambda path: path.write_text(f"[Timer]\nowner=other\n{INSTALL}"),
    "broken link": lambda path: path.symlink_to("/opt/other/example.timer"),
    "mask": lambda path: path.symlink_to("/dev/null"),
}


@pytest.mark.parametrize("unit", [HEALTH_TIMER, SLOT, SLOT_TIMER])
@pytest.mark.parametrize("kind", FOREIGN)
@pytest.mark.parametrize("folder", ["control", "transient", "units", "run", "generator", "vendor"])
def test_a_unit_name_that_is_taken_in_any_directory_of_systemd_is_refused(
    tmp_path: Path, aws: Aws, folder: str, kind: str, unit: str
) -> None:
    """Only the directory that is linked into was looked at, and then what an instance resolves to,
    so a unit of another owner was overridden and restarted as this product's."""
    host = installing(tmp_path)
    path = tmp_path / folder / unit
    path.parent.mkdir(exist_ok=True)
    FOREIGN[kind](path)
    host.systemd.start(SLOT)
    before, running = host.state(), dict(host.systemd.invocations)
    assert host.main() == 1
    assert f"a unit of another owner has a name of this product: {unit}: move it away" in aws.bodies[-1]
    assert host.state() == before and host.systemd.invocations == running and host.systemctl() == []
    assert not [*host.root.glob("held/*")]
    path.unlink()
    assert host.main() == 0


def test_a_drop_in_through_which_enabling_would_install_another_name_is_refused(tmp_path: Path) -> None:
    host = installing(tmp_path)
    drop_in = host.units_dir / f"{SLOT}.d/theirs.conf"
    drop_in.parent.mkdir()
    _ = drop_in.write_bytes(b"# \xff\n[Install]\nAlias=theirs@.timer\n")
    assert host.published() == ["error"] and host.systemctl() == []
    _ = drop_in.write_text("[Timer]\nPersistent=yes\n")
    assert host.published() == ["ok"]


def test_an_explicit_instance_that_the_release_does_not_enable_is_left_to_its_owner(tmp_path: Path) -> None:
    host = installing(tmp_path)
    (tmp_path / "vendor").mkdir()
    theirs = "example-slot@theirs.timer"
    FOREIGN["file"](tmp_path / "vendor" / theirs)
    host.systemd.start(theirs)
    running = host.systemd.invocations[theirs]
    assert host.published() == host.published() == ["ok"] and host.systemd.invocations[theirs] == running


@pytest.mark.parametrize("answer", [None, "", "/usr/lib/systemd/system"])
def test_nothing_changes_when_systemd_does_not_say_where_it_loads_units_from(
    tmp_path: Path, answer: str | None
) -> None:
    host = drifting(tmp_path)
    host.commit = "b" * 40
    before, run, deployer = host.state(), host.run, host.deployer()

    def running(argv: Sequence[str]) -> str:
        if argv[0] != "systemd-analyze":
            return run(argv)
        if answer is None:
            raise CommandFailed(1)
        return answer

    deployer.run = running
    assert deploy.main(host.config, publish=lambda *_: None, deployer=deployer) == 1
    assert host.state() == before and not [*host.root.glob("held/*")]


@pytest.mark.parametrize("folder", ["units", "vendor"])
@pytest.mark.parametrize("start", [installing, upgrading, repairing, recorded, half_upgraded, unrestorable])
def test_a_foreign_unit_is_refused_whatever_state_the_host_is_in_and_the_run_goes_on_after_the_move(
    tmp_path: Path, aws: Aws, start: Any, folder: str
) -> None:
    """The deployer took such files over and gave them back when it failed. That lost the only copy
    in one case and left a rollback that could never finish in another."""
    for name in ("undisturbed", "moved"):
        (tmp_path / name).mkdir()
    undisturbed, host = start(tmp_path / "undisturbed"), start(tmp_path / "moved")
    path, aside = host.units_dir.parent / folder / HEALTH_TIMER, tmp_path / "aside"
    path.parent.mkdir(exist_ok=True)
    path.unlink(missing_ok=True)
    FOREIGN["file"](path)
    before = host.state()
    held = [*host.root.glob("held/*")]
    for _ in range(2):
        host.calls.clear()
        assert host.main() == 1
        assert f"a unit of another owner has a name of this product: {HEALTH_TIMER}: move" in aws.bodies[-1]
        assert host.state() == before and host.systemctl() == []
        assert [*host.root.glob("held/*")] == held
    _ = host.systemd.invocations.pop(HEALTH_TIMER, None)  # stopped and moved, as the module's documentation says
    _ = path.rename(aside)
    for _ in range(3):
        codes = [each.main() for each in (undisturbed, host)]
    assert codes[0] == codes[1] == (start is unrestorable)
    assert host.state() == undisturbed.state() and not host.state()["open"]
    assert os.path.lexists(aside)


@pytest.mark.parametrize("change", ["put", "masked", "replaced"])
def test_a_unit_path_that_turns_foreign_during_a_run_is_never_overwritten_or_removed(
    tmp_path: Path, aws: Aws, change: str
) -> None:
    host = upgrading(tmp_path)
    before = host.state()
    path = host.units_dir / (HEALTH_TIMER if change == "replaced" else "example-next.timer")
    link, run = host.deployer().link, host.run
    deployer = host.deployer()

    def linking(name: str, target: Path) -> None:
        if change == "put" and not path.exists():
            FOREIGN["file"](path)
        link(name, target)

    def running(argv: Sequence[str]) -> str:
        if change == "masked" and argv[0] == "setpriv" and not os.path.lexists(path):
            FOREIGN["mask"](path)
        if change == "replaced" and argv[:2] == ["systemctl", "stop"]:
            path.unlink(missing_ok=True)
            FOREIGN["file"](path)
        return run(argv)

    deployer.link, deployer.run = linking, running
    assert deploy.main(host.config, deployer=deployer) == 1
    assert f"{path.name} was put at a unit path of this product during the run: move it away" in aws.bodies[-1]
    assert ("rollback incomplete: " in aws.bodies[-1]) == (change == "replaced")
    assert os.readlink(path) == "/dev/null" if change == "masked" else "owner=other" in path.read_text()
    path.unlink()
    assert [host.main(), host.main()] == [1, 1]  # the head is held
    assert host.state() == before


FAILURES = (Killed(), CommandFailed(1), ValueError(PRIVATE))


@pytest.mark.parametrize("failure", FAILURES, ids=["killed", "command failed", "error"])
@pytest.mark.parametrize("start", [installing, upgrading, repairing, rolling_back])
def test_a_run_that_stops_or_fails_at_any_step_is_completed_by_the_next_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    aws: Aws,
    capfd: pytest.CaptureFixture[str],
    start: Any,
    failure: BaseException,
) -> None:
    """Every command, every change to a link or unit file and both AWS writes, in turn, through
    `main` and the real publisher. A killed run ends as if it had not been; a failed step ends there
    or, rolled back, where the host began. No record stays open, and no error goes unreported."""
    steps, stop_at = 0, 0

    def step(done: Any) -> Any:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            nonlocal steps
            steps += 1
            if steps == stop_at:
                raise failure
            return done(*args, **kwargs)

        return wrapped

    def interrupted(name: str) -> WorkerlessHost:
        nonlocal steps
        (tmp_path / name).mkdir()
        host = start(tmp_path / name)
        steps = 0
        aws.stored.clear()
        aws.metric.clear()
        with monkeypatch.context() as patch:
            patch.setattr(host, "run", step(host.run))
            for function in ("point", "write_record"):
                patch.setattr(deploy, function, step(getattr(deploy, function)))
            for method in ("link", "unlink"):
                patch.setattr(deploy.Deployer, method, step(getattr(deploy.Deployer, method)))
            for call in ("put_object", "put_metric_data"):
                patch.setattr(aws, call, step(getattr(aws, call)))
            with suppress(Killed):
                _ = host.main()
        return host

    (tmp_path / "before").mkdir()
    before = {**start(tmp_path / "before").state(), "open": False}
    host = interrupted("uninterrupted")
    assert (host.state()["current"] == host.commit) == (start is not rolling_back)
    assert host.state()["prepared"] == ("done" if start is upgrading else None)
    last, ended = steps, [host.state()]
    if not isinstance(failure, Killed):
        ended.append(before)
    assert last > 10 and len(aws.stored) == len(aws.metric) == 1
    for stop_at in range(1, last + 1):
        host = interrupted(str(stop_at))
        kept = bool(host.deployer().pending())
        codes = [host.main(), host.main()]
        assert host.state() in ended, (stop_at, host.calls)
        held = host.held(host.commit)
        assert codes[1] == held and not host.deployer().pending(), stop_at
        assert "error" in aws.stored or not (kept or held or start is repairing), stop_at
        assert 0 in aws.metric or not (kept or held or start is repairing), stop_at
    assert PRIVATE not in "".join(capfd.readouterr())


def test_a_release_that_can_no_longer_be_restored_does_not_block_the_next_one(tmp_path: Path) -> None:
    """What to retire was planned from the configuration of the release being left. When that failed
    to read, neither the rollback nor any later release could finish."""
    host = WorkerlessHost(tmp_path)
    host.enable = [SLOT, HEALTH_TIMER]
    _ = host.deploy()
    _ = (host.root / "current/config/config.yaml").write_text("{")
    for host.commit in ("b" * 40, "c" * 40):  # each fails, and a cannot be restored
        host.failing = host.commit
        status, summary = host.deployer().deploy()
        assert status == "error" and "rollback incomplete: " in summary
        assert (record := host.record()) is not None and (record.target.name, record.phase) == (
            host.commit,
            "rolling_back",
        )  # held once its record closes or is stuck
        assert host.state()["open"]
    host.commit, host.enable = "d" * 40, [SLOT]
    assert host.deploy() == ("ok", "0", host.commit)
    assert host.systemd.active == {SLOT} and not host.state()["open"]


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


@pytest.mark.parametrize("text", [b"", b"{", b"\xff", b"[]", b"{}", b'{"target": "x"}'])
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
    action = "activation.json is unreadable; run deploy --set-aside, then deploy again"
    assert sent == [("error", f"deploy failed: {action}")]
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


@pytest.mark.parametrize("link", ["daemon-reload", "previous link"])
def test_a_link_step_that_keeps_failing_reaches_stuck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link: str
) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit = B
    point = deploy.point
    if link == "daemon-reload":
        host.fail = {link}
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


def test_a_failed_link_step_is_stuck_not_host_fault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The origin was live before and fails health after, but a link step failed too: the host is
    not shown at fault, so the target is held."""
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit, point = B, deploy.point

    def unwritable(path: Path, target: Path | None) -> None:
        if path.name == "previous":
            raise PermissionError(path)
        point(path, target)

    monkeypatch.setattr(deploy, "point", unwritable)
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
    (host.units_dir / host.timer).unlink()  # drift: the next run reinstalls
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
    with pytest.raises(ValueError, match="qualification command 1 exited 1"):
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
    record = {"origin": current, "target": str(target), "prior": None, "started_at": "earlier"}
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
    [
        {"phase": "paused"},
        {"phase": None},
        {"attempts": -1},
        {"attempts": True},
        {"attempts": "1"},
        {"origin_live_before": "yes"},
        {"origin_live_before": 1},
        {"superseded": None, "attempts": 1, "phase": "stuck", "origin_live_before": None, "extra": 1},
    ],
    ids=str,
)
def test_an_unknown_phase_raises(tmp_path: Path, change: dict[str, object]) -> None:
    host = Host(tmp_path)
    record = {"origin": None, "target": str(host.root / "releases" / A), "prior": None, "started_at": "t"}
    bounded = {"phase": "stuck", "attempts": 1, "origin_live_before": None, "superseded": None}
    host.root.mkdir()
    _ = deploy.Activation.path(host.root).write_text(json.dumps({**record, **bounded, **change}))
    with pytest.raises(ValueError, match="deploy --set-aside"):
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


def _told(host: Host) -> str:
    """What one failed run publishes."""
    told: list[str] = []
    assert deploy.main(host.config, publish=lambda status, summary: told.append(f"{status}: {summary}"), deployer=host.deployer()) == 1
    return told[0]


@pytest.mark.parametrize("step", [" fetch ", "pip", "--render", " qualify"])
@pytest.mark.parametrize("watch", [0, 3600])
def test_a_next_release_that_cannot_be_had_leaves_the_running_one_broken_or_hides_what_was_repaired(
    tmp_path: Path, step: str, watch: int
) -> None:
    host = _upgraded(tmp_path, watch_seconds=watch)
    running, host.bad = host.commit, set()
    (host.units_dir / host.timer).unlink()
    host.commit, host.lock, host.fail = "c" * 40, b"lock-3", {step}
    assert re.fullmatch(rf"error: deploy failed: [^;]*exited 1; {running[:12]} had to be reinstalled: [^;]*", _told(host))
    assert (host.units_dir / host.timer).is_symlink() and (host.root / "current").resolve().name == running

    (host.units_dir / host.timer).unlink()
    host.fail |= {"daemon-reload"}
    assert re.match(rf"error: [^;]*exited 1; .*{running[:12]} could not be reinstalled: CommandFailed", _told(host))


def test_a_repair_or_a_fault_is_forgotten_when_it_could_not_be_published_at_once(tmp_path: Path) -> None:
    host = Host(tmp_path)
    _ = host.deploy()

    def refuse(*_: str) -> None:
        raise OSError

    for step in (" fetch ", " qualify"):
        (host.units_dir / host.timer).unlink()
        host.commit, host.fail = B, {step}
        assert deploy.main(host.config, publish=refuse, deployer=host.deployer()) == 1
    host.commit, host.fail = A, set()
    first, *others = _told(host).split("; ")
    assert first == "error: deploy failed: qualification command 1 exited 1" and len(others) == 2
    assert f"{A[:12]} had to be reinstalled: " in " ".join(others) and "deploy failed: CommandFailed" in " ".join(others)
    assert host.published() == ["ok"]


def test_a_note_that_cannot_be_read_is_removed_untold(tmp_path: Path) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    unread = host.root / "problem-1.txt"
    unread.mkdir()
    (host.units_dir / host.timer).unlink()
    assert re.fullmatch(rf"error: {A[:12]} had to be reinstalled: [^;]*; problem-1.txt cannot be read: [^;]*", _told(host))
    unread.rmdir()
    _ = unread.write_text("a worker restarted")
    assert _told(host) == "error: a worker restarted" and host.published() == ["ok"]


@pytest.mark.parametrize("step", [" fetch ", " qualify"])
def test_an_activation_that_was_cut_short_stays_open_or_its_fault_untold_when_the_next_release_cannot_be_had(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit = B

    def cut_short(*_: object) -> float:
        raise KeyboardInterrupt

    def stop_during_activation() -> None:
        with monkeypatch.context() as patched:
            patched.setattr(deploy.Deployer, "prove", cut_short)
            with pytest.raises(KeyboardInterrupt):
                _ = host.deploy()
        assert deploy.Activation.read(host.root) is not None

    stop_during_activation()
    host.commit, host.fail = "c" * 40, {step}
    assert "exited 1" in _told(host)
    assert deploy.Activation.read(host.root) is None and (host.root / "current").resolve().name == B

    host.commit, host.fail = "d" * 40, set()
    stop_during_activation()
    host.commit, host.fail = "e" * 40, {step, "daemon-reload"}
    assert re.search(r"exited 1; .*rollback.*CommandFailed", _told(host))

    host.fail = set()
    _ = host.published()
    host.commit = "f" * 40
    stop_during_activation()
    host.commit, host.bad, host.fail = "0" * 40, {"f" * 40}, {step}
    assert re.search(r"exited 1; the activation of f{12} that was cut short failed and was taken back: ", _told(host))
    assert deploy.Activation.read(host.root) is None and (host.root / "current").resolve().name == "e" * 40


@pytest.mark.parametrize("busy", [3, 99], ids=["answers in time", "never answers"])
def test_a_running_worker_too_busy_to_answer_once_fails_the_deploy_job(tmp_path: Path, busy: int) -> None:
    host = Host(tmp_path)
    host.installs = replace(host.installs, health_seconds=60, soak_seconds=2)
    _ = host.deploy()
    left, began = iter([True] * busy), host.now
    host.probing = lambda: setattr(host, "unhealthy", next(left, False))
    with pytest.raises(deploy.Unproven) if busy == 99 else nullcontext():
        assert host.deploy()[0] == "ok"
    assert host.now - began == (60 if busy == 99 else 15)
    assert not any(" restart " in call for call in host.calls)


def test_a_watched_release_outlasts_its_watch_while_a_run_waits_for_an_answer(tmp_path: Path) -> None:
    host = _upgraded(tmp_path, watch_seconds=3600)
    host.installs = replace(host.installs, health_seconds=60)
    host.unhealthy, began = True, host.now
    with pytest.raises(deploy.Unproven):
        _ = host.deployer().tend(host.root / "releases" / host.commit)
    assert host.now == began


def test_a_failed_readiness_probe_never_logs_or_publishes_what_the_probe_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The report a failed probe printed is read only for the release it names: it can hold anything."""
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit, host.unhealthy = B, True
    health = host.health
    monkeypatch.setattr(host, "health", lambda **kw: {**health(**kw), "reason": "slot-2 refused: token=hunter2"})
    _ = capsys.readouterr()
    envelope = published(host, monkeypatch)
    log = capsys.readouterr().out
    lines = [json.loads(line) for line in log.splitlines()]
    (failed,) = [line for line in lines if (line["step"], line["outcome"]) == ("activate", "failed")]
    assert failed["reason"] == "health: health exited 1"
    assert "hunter2" not in log + json.dumps(envelope)


def preflight(host: Host, argv: list[str], timeout: int = 5) -> None:
    host.pin_extra = {"preflight": {"argv": argv, "timeout_seconds": timeout}}


@pytest.mark.parametrize(
    ("argv", "timeout", "reason"),
    [
        ([sys.executable, "-c", "print('caps exceed the slice; token=hunter2'); raise SystemExit(3)"], 5, "exited 3"),
        ([sys.executable, "-c", "import time; time.sleep(10)"], 1, "exited 124"),
        (["/nonexistent/admission-check"], 5, "exited 127"),
    ],
    ids=["exits non-zero", "times out", "cannot start"],
)
def test_a_refusing_preflight_writes_no_record_and_restarts_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    timeout: int,
    reason: str,
) -> None:
    """Memory admission refused after the swap would already have stopped the running release."""
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit = B
    preflight(host, argv, timeout)
    envelope = published(host, monkeypatch)
    assert envelope["status"] == "error" and "refused by its preflight" in envelope["summary"]
    (finding,) = envelope["findings"]
    assert (finding["code"], finding["detail"], finding["target"]) == ("preflight_refused", f"preflight {reason}", B)
    assert "hunter2" not in capsys.readouterr().out + json.dumps(envelope)
    assert host.record() is None
    assert (host.root / "current").resolve().name == A and host.restarts() == 0
    assert host.deploy() == ("error", "0", A)  # retried by the next run, and refused again
    host.pin_extra = {"preflight": {"argv": [sys.executable, "-c", "pass"], "timeout_seconds": 5}}
    host.commit = C
    assert host.deploy() == ("ok", "1", C)


def test_a_preflight_without_a_bounded_timeout_is_refused() -> None:
    for timeout in (0, deploy.PREFLIGHT_SECONDS_MAX + 1):
        with pytest.raises(ValueError, match="between 1 and 600"):
            _ = deploy.Preflight(("true",), timeout)
    with pytest.raises(ValueError, match="needs a command"):
        _ = deploy.Preflight((), 5)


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


def test_a_restart_that_fails_under_a_host_fault_is_still_a_host_fault(tmp_path: Path) -> None:
    """The origin's worker could not start for want of memory: that is the host, not a link."""
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit, host.bad = B, {B}
    run = host.run

    def short_of_memory(argv: Sequence[str]) -> str:
        if " ".join(argv) == f"systemctl restart {WORKER}" and (host.root / "current").resolve().name == A:
            host.calls.append(" ".join(argv))
            raise CommandFailed(1)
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
        with suppress(SystemExit):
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
        with suppress(SystemExit):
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


def test_a_clear_that_fails_after_the_page_is_retried_on_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A spent record paged, then its origin recovered while the alert transport was down: the clear
    failed, the record closed anyway, and no later run knew the alert's identity to clear it."""
    host = Host(tmp_path)
    spent(host, "host_fault")
    del host.run  # the host is fixed: the origin closes the record
    host.unhealthy = False
    key = f"{PRODUCT}-deploy:host_fault:{B}"

    def clears_down(*sent: Any) -> None:
        if sent[3]:
            raise ConnectionError("alert transport down")

    envelope = published(host, monkeypatch, clears_down)
    assert host.record() is None  # the deployment is not kept open for the alert
    assert "alert_failed" in [finding["code"] for finding in envelope["findings"]]
    assert (host.root / "clears" / "host_fault" / B).exists()
    alerts: list[tuple[str, str, str, bool]] = []
    _ = published(host, monkeypatch, lambda *sent: alerts.append(sent))
    assert alerts[0] == ("host_fault", key, "resolved", True)
    assert not (host.root / "clears" / "host_fault" / B).exists()
    alerts.clear()
    _ = published(host, monkeypatch, lambda *sent: alerts.append(sent))
    assert not [sent for sent in alerts if sent[3]]  # delivered once, never sent again


def test_a_deferred_marker_whose_clear_fails_is_removed_and_its_clear_retried(tmp_path: Path) -> None:
    """The marker was deleted after a clear that failed: the alert it named could never be resolved."""
    host = Host(tmp_path)
    spent(host, "host_fault")
    host.unhealthy = False
    _ = host.deploy()
    assert (host.root / "deferred" / B).exists()

    def clears_down(*sent: Any) -> None:
        if sent[3]:
            raise ConnectionError("alert transport down")

    assert deploy.set_aside(host.config, deployer=host.deployer(), alert=clears_down) == 0
    assert not (host.root / "deferred" / B).exists()  # the head is not kept deferred for the alert
    assert (host.root / "clears" / "deferred_after_host_fault" / B).exists()
    del host.run  # the host is fixed
    alerts: list[tuple[str, str, str, bool]] = []
    deployer = host.deployer()
    deployer.alert = lambda *sent: alerts.append(sent)
    host.calls.clear()
    assert deployer.deploy()[0] == "ok"
    key = f"{PRODUCT}-deploy:deferred_after_host_fault:{B}"
    assert alerts == [("deferred_after_host_fault", key, "resolved", True)]
    assert not (host.root / "clears" / "deferred_after_host_fault" / B).exists()


SECOND = f"{PRODUCT}-second.service"


class TwoWorkerHost(Host):
    """A product with two workers."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.unit_content[SECOND] = "[Service]\nUser=worker\n[Install]\nWantedBy=multi-user.target\n"

    def load_pin(self, path: Path) -> deploy.ReleasePin:
        pin = super().load_pin(path)
        return replace(pin, units=replace(pin.units, workers=(self.worker, SECOND)))


@pytest.mark.parametrize("crashed", [False, True])
def test_a_deliberate_restart_is_left_out_of_the_fault_even_when_another_worker_crashed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], crashed: bool
) -> None:
    host = TwoWorkerHost(tmp_path)
    assert host.published() == ["ok"]
    _ = host.run(["systemctl", "restart", WORKER])
    if crashed:
        host.systemd.crash(SECOND)
    sent: list[tuple[str, str]] = []
    result = deploy.main(
        host.config, publish=lambda status, text: sent.append((status, text)), deployer=host.deployer()
    )
    assert result == int(crashed)
    logged = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    (restart,) = [line for line in logged if line["step"] == "worker"]
    assert restart["deliberate"] == ["workers[0]"]
    assert restart["failed"] == (["workers[1]"] if crashed else [])
    ((status, summary),) = sent
    if crashed:
        assert status == "error" and summary.endswith("restarted since the last run: workers[1]")
        assert [line["reason"] for line in logged if line["step"] == "deploy"] == [summary]
    else:
        assert status == "ok"
    assert host.published() == ["ok"]
    assert '"step": "worker"' not in capsys.readouterr().out


def test_an_unreadable_restart_count_reports_the_worker_once(tmp_path: Path) -> None:
    host = Host(tmp_path)
    assert host.published() == ["ok"]
    host.systemd.start(WORKER)
    host.fail_once = {"--property=NRestarts"}
    assert host.published() == ["error"]
    assert host.published() == ["ok"]


def test_a_rollback_restarts_only_the_worker_that_is_down(tmp_path: Path) -> None:
    """One inactive worker made `if_down` restart every worker, dropping the healthy one's work."""
    host = TwoWorkerHost(tmp_path)
    assert host.deploy() == ("ok", "1", A)
    del host.systemd.invocations[SECOND]  # the second worker stopped; the first runs the current release
    host.calls.clear()
    deployer = host.deployer()
    assert deployer.restart(host.root / "current", "if_down") == ["workers[1]"]
    assert [line for line in host.calls if line.startswith("systemctl restart")] == [f"systemctl restart {SECOND}"]
