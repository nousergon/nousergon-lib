# Adapted from nousergon/praxis (tests/test_deploy.py).
# Modified to support multiple products. See NOTICE and LICENSE-praxis.
"""A host release must be hash-locked, qualified, and observed live before success."""

import hashlib
import json
import os
import shlex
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
PRODUCT = "example"
WORKER = f"{PRODUCT}.service"
DEPLOY = f"{PRODUCT}-deploy.service"
TIMER = f"{PRODUCT}-deploy.timer"
BEAT = f"{PRODUCT}-beat.service"
BEAT_TIMER = f"{PRODUCT}-beat.timer"


class Systemd:
    """What systemctl does to the unit directory, as observed on systemd 255 for unit files linked
    from outside it: enable links an instance and each WantedBy= to the resolved file, disable
    removes every link of the unit, its own included, and both refuse a missing unit."""

    active: set[str]
    restarts: tuple[int, int]  # systemd's own restarts of a unit, and the monotonic second of its last start

    def __init__(self, units_dir: Path) -> None:
        self.units_dir, self.active, self.restarts = units_dir, set(), (0, 1)

    def __call__(self, verb: str, *argv: str) -> str:
        units = [word for word in argv if not word.startswith("-")]
        wants = self.units_dir / "timers.target.wants"
        if verb in {"is-enabled", "is-active"}:  # yes when any one of the units is
            if any((wants / unit).is_symlink() if verb == "is-enabled" else unit in self.active for unit in units):
                return ""
            raise CommandFailed("systemctl", 3, "")
        if verb == "show":
            count, started = self.restarts
            properties = {
                "UnitFileState": "enabled" if (wants / units[0]).is_symlink() else "disabled",
                "ActiveState": "active" if units[0] in self.active else "inactive",
                "NRestarts": str(count),
                "ExecMainStartTimestampMonotonic": str(started * 1_000_000),
            }
            asked = [word.removeprefix("--property=") for word in argv if word.startswith("--property=")]
            return "\n".join(f"{name}={properties[name]}" for name in asked)
        for unit in units if verb in {"enable", "disable", "start", "restart"} else ():
            file = self.units_dir / unit
            if not file.exists():
                file = self.units_dir / f"{unit.partition('@')[0]}@{Path(unit).suffix}"
            if not file.exists():
                raise CommandFailed("systemctl", 1, f"unit {unit} does not exist")
            if verb == "enable" and "WantedBy=" in file.read_text():
                if file.is_symlink() and not (self.units_dir / unit).is_symlink():
                    (self.units_dir / unit).symlink_to(file.resolve())
                wants.mkdir(exist_ok=True)
                (wants / unit).unlink(missing_ok=True)
                (wants / unit).symlink_to(file.resolve())
            elif verb == "disable":
                for link in (self.units_dir / unit, wants / unit):
                    if link.is_symlink():
                        link.unlink()
                if wants.is_dir() and not list(wants.iterdir()):
                    wants.rmdir()
        if verb in {"start", "restart"}:
            self.active |= set(units)
        elif verb == "stop" or "--now" in argv:
            self.active -= set(units)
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
        self.health_stdout_once: str | None = None
        self.passed_at: float | None = None
        self.pids = iter([MAIN] * 100)
        self.stale = 0
        self.running: str | None = None
        self.generation: str | None = None
        self.calls: list[str] = []
        self.unit_content = {
            self.worker: "[Service]\nUser=worker\nGroup=worker\nProtectSystem=strict\nNoNewPrivileges=yes\n",
            self.deploy_unit: "[Service]\n",
            self.timer: "[Timer]\n",
            self.beat: "[Service]\n",
            self.beat_timer: "[Timer]\n",
        }

    def load_pin(self, path: Path) -> deploy.ReleasePin:
        return deploy.ReleasePin(**json.loads(path.read_text()))

    def command(self, release: Path) -> list[str]:
        return [str(release / "venv/bin" / self.product), "--config", str(release / "config/config.yaml")]

    def render(self, release: Path, out: Path, run: deploy.Run) -> None:
        _ = run([*self.command(release), "deploy", "--render", str(out)])

    def qualify(self, release: Path) -> list[list[str]]:
        argv = self.command(release)
        return [[*argv, "config", "check"], [*argv, "qualify"]]

    def probe(self, current: Path, run: deploy.Run) -> deploy.HealthObservation:
        report = run([*self.command(current), "health", "--ready"])
        state = json.loads(report)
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
            worker_unit=self.worker,
            timer_units=(self.timer, self.beat_timer),
            rollback_stop_units=(self.beat_timer,),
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
        if any(word in line for word in self.fail) or (self.stopped and "is-active" in line):
            raise CommandFailed(Path(argv[0]).name, 1, "refused")
        answer = ""
        if argv[0] == "systemctl":
            answer = self.systemd(*argv[1:])
        if argv[:2] == ["git", "init"]:
            (Path(argv[3]) / ".git").mkdir(parents=True)
        elif "checkout" in argv and "FETCH_HEAD" in argv:
            path = self.checkout / self.config_path
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text(json.dumps({"version": "1.0", "lock_sha256": hashlib.sha256(self.lock).hexdigest()}))
        elif "rev-parse" in argv:
            return self.commit
        elif argv[1:3] == ["-m", "venv"]:
            (Path(argv[3]) / "bin").mkdir(parents=True)
        elif "--render" in argv:
            deploy.write_units(Path(argv[-1]), self.unit_content)
        elif line == f"systemctl restart {self.worker}":
            self.running = os.path.realpath(self.root / "current/config/config.yaml")
        elif "MainPID" in argv:
            main = next(self.pids)
            self.generation = OTHER if self.stale else main
            self.stale = max(self.stale - 1, 0)
            return main
        elif "health" in argv:
            if self.health_stdout_once is not None:
                report, self.health_stdout_once = self.health_stdout_once, None
                return report
            state = self.health(ready="--ready" in argv)
            if not state["healthy"]:
                raise CommandFailed(self.product, 1, json.dumps(state))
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


def test_first_install_then_an_unchanged_head_restarts_nothing(tmp_path: Path) -> None:
    host = Host(tmp_path)
    assert host.deploy() == ("ok", "1", host.commit)
    release = host.root / "releases" / host.commit
    assert (host.units_dir / WORKER).resolve() == release / "systemd" / WORKER
    assert any(line.startswith("setpriv --reuid=worker") and line.endswith(" qualify") for line in host.calls)
    assert host.deploy() == ("ok", "0", host.commit)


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
BOUNDARIES = ("record written", "previous swapped", "current swapped", "restart", "record cleared")


@pytest.mark.parametrize("first_install", [False, True], ids=["upgrade", "first install"])
@pytest.mark.parametrize("boundary", BOUNDARIES)
def test_an_activation_stopped_at_any_write_never_loses_its_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str, first_install: bool
) -> None:
    """A stop after any durable write interrupts the run before it can recover. It
    is resolved by the next run from the activation record: `current` the new release, running
    and proven, `previous` the release it replaced, and that release never pruned; a third run
    changes nothing."""
    fake = Host(tmp_path)
    origin = None if first_install else fake.commit
    if not first_install:
        _ = fake.deploy()
        fake.commit = "b" * 40
    record, close, point = deploy.Activation.write, deploy.Activation.close, deploy.point

    def stop(hit: bool) -> None:
        if hit:
            raise SystemExit(boundary)

    def write(self: deploy.Activation, root: Path) -> None:
        record(self, root)
        stop(boundary == "record written")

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
    status, _, current = fake.deploy()
    assert (status, current) == ("ok", fake.commit)
    assert fake.running == os.path.realpath(fake.root / "releases" / fake.commit / "config/config.yaml")
    previous = fake.root / "previous"
    assert (previous.resolve().name if previous.is_symlink() else None) == origin
    if origin:
        assert (fake.root / "releases" / origin / "systemd").is_dir()
    assert not deploy.Activation.path(fake.root).exists()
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
        assert (fake.root / "releases" / fake.commit / ".held").exists()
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
    fake.commit, fake.fail_once = "c" * 40, {" health"}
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
    assert (fake.root / "releases" / ("c" * 40) / ".held").exists()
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
        "no progress",
        "probe exits",
        "earlier generation",
        "unit link",
        "systemctl restart",
        f"is-active --quiet {WORKER}",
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
    if failure == "restarted":  # a new main PID within the window; the restored one stays put
        host.pids = iter([MAIN, OTHER, *[MAIN] * 100])
    elif failure == "no progress":
        host.fail_once = {" health"}
    elif failure == "probe exits":

        def probe(current: Path, run: deploy.Run) -> deploy.HealthObservation:
            if current.resolve().name == host.commit:
                raise SystemExit("probe exited")
            return host.probe(current, run)

        deployer.spec = replace(deployer.spec, health_probe=probe)
    elif failure == "earlier generation":  # healthy records, but not written by this activation
        host.stale = 1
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
    assert (host.root / "releases" / host.commit / ".held").exists()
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
    host.health_stdout_once = "{malformed"
    emit, boto3 = Mock(), Mock()
    monkeypatch.setattr(fleet_check_result, "emit", emit)
    monkeypatch.setattr(deploy.importlib, "import_module", lambda _: boto3)

    assert deploy.main(host.config, deployer=host.deployer()) == 1

    assert (host.root / "current").resolve() == previous
    assert host.running == str(previous.resolve() / "config" / host.config_path.name)
    for unit in (previous / "systemd").iterdir():
        assert (host.units_dir / unit.name).resolve() == unit.resolve()
    assert (rejected / ".held").is_file()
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
    """A restore step that fails, or a restored release that is not proven healthy."""
    host = Host(tmp_path)
    _ = host.deploy()
    host.commit, host.fail = "b" * 40, {failure}
    status, summary = host.deployer().deploy()
    assert status == "error" and "rollback incomplete" in summary
    assert (host.root / "releases" / host.commit / ".held").exists()


def test_a_failed_first_install_leaves_no_release_running(tmp_path: Path) -> None:
    host = Host(tmp_path)
    host.pids = iter([MAIN, OTHER] * 50)
    status, _, current = host.deploy()
    assert (status, current) == ("error", None)
    assert f"systemctl disable --now {WORKER} {BEAT_TIMER}" in host.calls
    assert list(host.units_dir.iterdir()) == []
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
    ],
)
def test_an_alarm_that_does_not_page_on_the_contract_metric_going_missing_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], change: dict[str, Any], mismatch: str | None
) -> None:
    """An alarm that watches another metric, treats missing data as fine, or fires inside one healthy
    interval never pages for a stopped deploy, or pages for a healthy one."""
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
        timer_units=(),
        rollback_stop_units=(),
    )
    assert deploy.main(worker.spec, deployer=worker) == 0
    assert host.urls == ["https://releases.invalid/alternate-wheel/v1.0/alternate-host.lock"]
    assert "systemctl restart alternate.service" in host.calls
    assert not any(call.startswith("systemctl start") for call in host.calls)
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


SLOT_TIMER, HEALTH_TIMER = "example-slot@.timer", "example-health.timer"
INSTALL = "[Install]\nWantedBy=timers.target\n"


class WorkerlessHost(Host):
    """A product with no long-running worker, its lock committed in the config checkout, and its
    enabled units declared by their own [Install] sections."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.staged = False
        self.failing: str | None = None
        self.unit_content = {
            SLOT_TIMER: f"[Timer]\nOnCalendar=hourly\n{INSTALL}DefaultInstance=agent\n",
            "example-swap@.service": "[Service]\nType=oneshot\n",
            HEALTH_TIMER: "[Timer]\nOnCalendar=hourly\n",
            "example-health.service": "[Service]\nType=oneshot\n",
        }

    def run(self, argv: Sequence[str]) -> str:
        out = super().run(argv)
        if "checkout" in argv and "FETCH_HEAD" in argv:
            path = self.checkout / self.config_path
            pin = json.loads(path.read_text())
            _ = path.write_text(json.dumps({**pin, "staged": self.staged}))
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
            worker_unit=None,
            timer_units=None,
            rollback_stop_units=(),
        )

    def systemctl(self) -> list[str]:
        """The calls that change something."""
        queries = ("systemctl is-", "systemctl show")
        return [line for line in self.calls if line.startswith("systemctl") and not line.startswith(queries)]


def test_without_a_worker_a_commit_that_installs_a_unit_enables_it_and_restarts_nothing(tmp_path: Path) -> None:
    """A product whose long-running process another unit promotes must not be bounced on every
    config commit, and a unit the new release installs must be enabled from that release, not
    from the running deployer's list."""
    host = WorkerlessHost(tmp_path)
    assert host.deploy() == ("ok", "0", host.commit)
    assert host.urls == [] and any(call.endswith("/host.lock") and "--require-hashes" in call for call in host.calls)
    slot = "example-slot@agent.timer"
    assert host.systemctl() == ["systemctl daemon-reload", f"systemctl enable {slot}", f"systemctl start {slot}"]
    host.commit = "b" * 40
    host.unit_content[HEALTH_TIMER] += INSTALL
    assert host.deploy() == ("ok", "0", host.commit)
    both = f"{HEALTH_TIMER} {slot}"
    assert host.systemctl() == ["systemctl daemon-reload", f"systemctl enable {both}", f"systemctl start {both}"]


def test_a_template_installed_without_a_default_instance_is_refused_before_activation(tmp_path: Path) -> None:
    """systemctl skips such a template with only a warning, so the unit would silently never run."""
    host = WorkerlessHost(tmp_path)
    host.unit_content[SLOT_TIMER] = f"[Timer]\nOnCalendar=hourly\n{INSTALL}"
    assert host.published() == ["error"]
    assert not (host.root / "current").exists() and list(host.units_dir.iterdir()) == []


def test_a_staged_release_leaves_units_owned_by_another_deployer_until_a_commit_clears_staged(
    tmp_path: Path,
) -> None:
    host = WorkerlessHost(tmp_path)
    owned = host.units_dir / HEALTH_TIMER
    _ = owned.write_text("owned elsewhere")
    host.staged = True
    assert host.deploy() == ("ok", "0", host.commit)
    assert host.systemctl() == [] and list(host.units_dir.iterdir()) == [owned]
    assert (host.root / "current/systemd" / SLOT_TIMER).is_file()
    host.commit, host.staged = "b" * 40, False
    assert host.deploy() == ("ok", "0", host.commit)
    assert owned.resolve() == host.root / "releases" / host.commit / "systemd" / HEALTH_TIMER
    assert "systemctl enable example-slot@agent.timer" in host.calls


def test_a_failed_first_install_without_a_worker_disables_its_units_and_leaves_none_linked(tmp_path: Path) -> None:
    host = WorkerlessHost(tmp_path)
    host.unhealthy = True
    assert host.deploy() == ("error", "0", None)
    assert "systemctl disable --now example-slot@agent.timer" in host.calls
    assert list(host.units_dir.iterdir()) == []
    assert not deploy.Activation.path(host.root).exists()


def test_a_committed_lock_that_does_not_match_its_pinned_digest_is_never_installed(tmp_path: Path) -> None:
    host = WorkerlessHost(tmp_path)
    host.served = b"tampered"
    assert host.published() == ["error"]
    assert not any("pip" in line for line in host.calls) and not (host.root / "current").exists()


@pytest.mark.parametrize("change", ["rollback to a staged release", "a later release drops a unit"])
def test_units_a_release_installed_are_disabled_stopped_and_unlinked_when_the_next_release_lacks_them(
    tmp_path: Path, change: str
) -> None:
    """Rolling back a failed cutover to a staged release, or deploying a release that drops a unit,
    left the departed release's units linked, enabled and running beside the units' new owner."""
    host = WorkerlessHost(tmp_path)
    host.unit_content[HEALTH_TIMER] += INSTALL
    first = host.commit
    host.staged = change == "rollback to a staged release"
    _ = host.deploy()
    host.commit, host.staged = "b" * 40, False
    if change == "rollback to a staged release":
        host.failing = host.commit
        assert host.deploy() == ("error", "0", first)
        assert (host.root / "releases" / host.commit / ".held").exists()
        departed = ["example-health.timer", "example-slot@agent.timer"]
    else:
        del host.unit_content[HEALTH_TIMER], host.unit_content["example-health.service"]
        assert host.deploy() == ("ok", "0", host.commit)
        departed = [HEALTH_TIMER]
    assert f"systemctl disable --now {' '.join(departed)}" in host.calls
    linked = {link.name for link in host.units_dir.iterdir()}
    assert not linked & {HEALTH_TIMER, "example-health.service"}
    assert all((host.units_dir / name).exists() for name in linked)  # no dangling link left behind
    assert not deploy.Activation.path(host.root).exists()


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


@pytest.mark.parametrize("unit", [WORKER, BEAT_TIMER])
@pytest.mark.parametrize("change", ["overwritten", "removed", "masked"])
def test_a_unit_link_something_else_replaced_turns_the_deploy_red_and_is_repaired(
    tmp_path: Path, unit: str, change: str
) -> None:
    """The release proved healthy while systemd ran someone else's file. Only the worker's own
    unit may restart the worker."""
    host = Host(tmp_path)
    _ = host.deploy()
    link = host.units_dir / unit
    link.unlink()
    if change == "overwritten":
        _ = link.write_text("[Service]\nExecStart=/other\n")
    elif change == "masked":
        link.symlink_to("/dev/null")
    with pytest.raises(CommandFailed, match=rf"drifted: {unit}"):
        _ = host.deployer().live(host.root / "releases" / host.commit)
    assert host.deploy() == ("error", "1" if unit == WORKER else "0", host.commit)
    assert "systemctl daemon-reload" in host.calls
    assert link.resolve() == host.root / "releases" / host.commit / "systemd" / unit
    assert host.deploy() == ("ok", "0", host.commit)


def test_a_replaced_unit_link_is_repaired_while_the_head_is_held(tmp_path: Path) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    first, host.commit = host.commit, "b" * 40
    (host.root / "releases" / host.commit).mkdir()
    (host.root / "releases" / host.commit / ".held").touch()
    (host.units_dir / BEAT_TIMER).unlink()
    assert host.deploy() == ("error", "0", first)
    assert (host.units_dir / BEAT_TIMER).exists()


def test_an_enabled_template_instance_follows_current_instead_of_the_release_that_first_enabled_it(
    tmp_path: Path,
) -> None:
    """`systemctl enable` links the instance to the release it resolved. The instance kept running
    that release's file, and once it was pruned every later activation failed."""
    host = WorkerlessHost(tmp_path)
    for host.commit in ("a" * 40, "b" * 40, "c" * 40, "d" * 40):
        assert host.deploy() == ("ok", "0", host.commit)
        instance = host.units_dir / "example-slot@agent.timer"
        assert instance.resolve() == host.root / "releases" / host.commit / "systemd" / SLOT_TIMER


@pytest.mark.parametrize("worker", [True, False], ids=["worker", "workerless"])
def test_a_first_install_rollback_that_failed_partway_is_completed_by_the_next_run(
    tmp_path: Path, worker: bool
) -> None:
    """The first attempt had already unlinked the units, and systemctl refuses to disable a missing
    unit, so the activation record could never close."""
    host = Host(tmp_path) if worker else WorkerlessHost(tmp_path)
    host.fail = {"daemon-reload"}
    assert host.deploy()[0] == "error" and deploy.Activation.path(host.root).exists()
    host.fail = set()
    assert host.deploy()[0] == "error"
    assert not deploy.Activation.path(host.root).exists()
    assert list(host.units_dir.iterdir()) == []


@pytest.mark.parametrize("change", ["file dropped", "no longer enabled"])
@pytest.mark.parametrize("stopped_after", ["disable", "daemon-reload"])
def test_an_activation_stopped_while_retiring_units_is_completed_by_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, stopped_after: str
) -> None:
    host = WorkerlessHost(tmp_path)
    host.unit_content[HEALTH_TIMER] += INSTALL
    _ = host.deploy()
    host.commit = "b" * 40
    if change == "file dropped":
        del host.unit_content[HEALTH_TIMER], host.unit_content["example-health.service"]
    else:
        host.unit_content[HEALTH_TIMER] = "[Timer]\nOnCalendar=hourly\n"

    def run(argv: Sequence[str]) -> str:
        out = WorkerlessHost.run(host, argv)
        if argv[:2] == ["systemctl", stopped_after]:
            raise SystemExit("stopped")
        return out

    monkeypatch.setattr(host, "run", run)
    with pytest.raises(SystemExit):
        _ = host.deploy()
    monkeypatch.undo()
    assert host.deploy() == ("ok", "0", host.commit)
    assert (host.units_dir / HEALTH_TIMER).exists() == (change != "file dropped")
    assert not (host.units_dir / "timers.target.wants" / HEALTH_TIMER).is_symlink()
    assert all(link.exists() for link in host.units_dir.iterdir())


@pytest.mark.parametrize("case", ["first install", "cutover from a staged release", "stopped before the restart ends"])
def test_a_failed_activation_gives_back_the_unit_files_it_took_from_another_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """The rollback disabled and removed them, so a job this product only meant to take over
    stopped running with nothing red."""
    host = WorkerlessHost(tmp_path)
    instance = "example-slot@agent.timer"
    owned = {
        SLOT_TIMER: f"[Timer]\nOnCalendar=daily\n{INSTALL}",
        HEALTH_TIMER: f"[Timer]\nOnCalendar=daily\n{INSTALL}",
        "example-health.service": "[Service]\nExecStart=/other\n",
    }
    for name, text in owned.items():
        _ = (host.units_dir / name).write_text(text)
    _ = host.systemd("enable", instance)
    _ = host.systemd("start", instance, HEALTH_TIMER)
    if case == "cutover from a staged release":
        host.staged = True
        assert host.deploy()[0] == "ok"
        host.commit, host.staged = "b" * 40, False
    host.failing = host.commit
    host.unit_content[HEALTH_TIMER] += INSTALL
    if case == "stopped before the restart ends":
        start = Mock(side_effect=SystemExit("stopped with another owner's units replaced"))
        monkeypatch.setattr(deploy.Deployer, "health", start)
        with pytest.raises(SystemExit):
            _ = host.deploy()
        monkeypatch.undo()
        assert (host.units_dir / HEALTH_TIMER).is_symlink()
    assert host.deploy()[0] == "error"
    assert not deploy.Activation.path(host.root).exists() and not (host.root / "displaced").exists()
    files = {path.name: path.read_text() for path in host.units_dir.iterdir() if path.is_file()}
    assert files == owned and not any(path.is_symlink() for path in host.units_dir.iterdir())
    assert {link.name for link in (host.units_dir / "timers.target.wants").iterdir()} == {instance}
    assert host.systemd.active == {instance, HEALTH_TIMER}


def test_an_activation_record_written_before_displaced_files_were_recorded_is_still_recovered(tmp_path: Path) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    target = host.root / "releases" / host.commit
    record = {"from": None, "to": str(target), "previous": None, "started_at": "earlier"}
    _ = deploy.Activation.path(host.root).write_text(json.dumps(record))
    assert host.deploy()[0] == "ok"
    assert not deploy.Activation.path(host.root).exists()


@pytest.mark.parametrize("change", ["stopped", "enablement removed"])
def test_one_timer_that_stopped_or_lost_its_enablement_turns_the_deploy_red_and_is_repaired(
    tmp_path: Path, change: str
) -> None:
    """The other timer is healthy, which is enough for systemctl to say yes when asked about both."""
    host = WorkerlessHost(tmp_path)
    host.unit_content[HEALTH_TIMER] += INSTALL
    _ = host.deploy()
    wants = host.units_dir / "timers.target.wants" / HEALTH_TIMER
    if change == "stopped":
        host.systemd.active.remove(HEALTH_TIMER)
    else:
        wants.unlink()
    with pytest.raises(CommandFailed, match=rf"drifted: {HEALTH_TIMER}"):
        _ = host.deployer().live(host.root / "releases" / host.commit)
    assert host.deploy() == ("error", "0", host.commit)
    assert HEALTH_TIMER in host.systemd.active and wants.is_symlink()
    assert host.deploy() == ("ok", "0", host.commit)


def test_a_worker_in_a_restart_loop_turns_the_deploy_red_though_each_look_finds_it_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = Host(tmp_path)
    _ = host.deploy()
    now = 100_000
    monkeypatch.setattr(deploy.time, "clock_gettime", lambda _: float(now))
    host.systemd.restarts = (3, now - 240)  # up for four minutes, between two crashes
    assert host.published() == ["error"]
    host.systemd.restarts = (3, now - deploy.INTERVAL_MINUTES * 60 - 60)
    assert host.published() == ["ok"]  # recovered: an old crash does not stay red
