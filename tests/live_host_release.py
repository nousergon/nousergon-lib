"""`host_release` against a real systemd, on a throwaway machine: what the fake `Systemd` in
`test_host_release.py` assumes is proven here once.

The CI job `host_release on a real systemd` names this file. The suite does not collect it, and
it fails instead of skipping where it may not run, so that job cannot pass without running it.
It installs and removes units in /etc/systemd/system: never run it on a machine you keep.
"""

import grp
import json
import multiprocessing
import os
import pwd
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import boto3
import pytest
import yaml
from moto import mock_aws

from nousergon_lib import deploy_idle, fleet_check_result, host_deploy, host_release, retired_uses

PRODUCT = "livefixture"
ROOT, UNITS, STATE = Path("/opt") / PRODUCT, Path("/etc/systemd/system"), Path("/run") / PRODUCT / "state.json"
WORKER, SLOT, TICK = f"{PRODUCT}.service", f"{PRODUCT}-slot@main.timer", f"{PRODUCT}-tick.timer"
VENDOR, RUNTIME = Path("/usr/lib/systemd/system"), Path("/run/systemd/system")
REGION = "us-east-1"
TIMER = "[Timer]\nOnCalendar=yearly\n[Install]\nWantedBy=timers.target\n"
ONESHOT = "[Service]\nType=oneshot\nExecStart=/usr/bin/true\n"
#: States which release it runs, from the path it was started on.
PROGRAM = """import json, os, pathlib, time
config = pathlib.Path(__file__).resolve().with_name("config.yaml")
pathlib.Path(os.environ["RUNTIME_DIRECTORY"], "state.json").write_text(
    json.dumps({"pid": os.getpid(), "release": str(config)}))
time.sleep(10**6)
"""


def sh(*argv: str) -> str:
    return subprocess.run(argv, check=True, capture_output=True, text=True).stdout.strip()


def show(unit: str, name: str) -> str:
    return sh("systemctl", "show", unit, f"--property={name}", "--value")


def tree() -> dict[str, str]:
    """Every unit file and link of the fixture that systemd reads."""
    paths = [path for path in UNITS.rglob(f"*{PRODUCT}*") if path.is_symlink() or path.is_file()]
    return {str(path): os.readlink(path) if path.is_symlink() else path.read_text() for path in paths}


@pytest.fixture(scope="session")
def lock(tmp_path_factory: pytest.TempPathFactory) -> str:
    """This checkout and its dependencies as a hash lock of local wheels, installed by real pip."""
    if os.environ.get("HOST_RELEASE_LIVE") != "1" or os.geteuid() or not Path("/run/systemd/system").is_dir():
        pytest.fail("needs HOST_RELEASE_LIVE=1, root and a running systemd, on a machine to throw away")
    wheels = tmp_path_factory.mktemp("wheels")
    _ = sh(sys.executable, "-m", "pip", "wheel", "--quiet", "--wheel-dir", str(wheels), str(Path(__file__).parents[1]))
    names = {wheel: wheel.name.split("-")[0] for wheel in sorted(wheels.iterdir())}
    digests = {wheel: sh("sha256sum", str(wheel)).split()[0] for wheel in names}
    return "".join(f"{name} @ {wheel.as_uri()} --hash=sha256:{digests[wheel]}\n" for wheel, name in names.items())


class Host:
    def __init__(self, tmp_path: Path, lock: str, monkeypatch: pytest.MonkeyPatch) -> None:
        self.source, self.lock = tmp_path / "source", lock
        self.units = {
            # Two failed starts use up its start limit, well within one health window.
            WORKER: "[Unit]\nStartLimitIntervalSec=600\nStartLimitBurst=3\n"
            f"[Service]\nRuntimeDirectory={PRODUCT}\nRestart=always\nRestartSec=100ms\n"
            f"ExecStart=/usr/bin/python3 {ROOT}/current/config/worker.py\n[Install]\nWantedBy=multi-user.target\n",
            f"{PRODUCT}-slot@.timer": TIMER,
            f"{PRODUCT}-slot@.service": ONESHOT,
            TICK: TIMER,
            f"{PRODUCT}-tick.service": ONESHOT,
        }
        self.prepare: list[list[str]] = []
        self.version = 0
        _ = sh("git", "init", "--quiet", "--initial-branch=main", str(self.source))
        # The section names a GitHub repository; git reads this one instead.
        for name, value in {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{self.source}.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://github.com/example/host-config.git",
            "FLEET_CHECK_RESULT_ALLOW_TEST_WRITES": "1",  # to moto
            "AWS_ACCESS_KEY_ID": "example",
            "AWS_SECRET_ACCESS_KEY": "example",
            "AWS_DEFAULT_REGION": REGION,
        }.items():
            monkeypatch.setenv(name, value)

    def commit(self, *, watch_seconds: int = 0) -> Path:
        """Commit the product's folder as it stands; the release it will become."""
        self.version += 1
        folder = self.source / PRODUCT
        shutil.rmtree(folder, ignore_errors=True)
        (folder / "units").mkdir(parents=True)
        for name, text in self.units.items():
            _ = (folder / "units" / name).write_text(text)
        _ = (folder / "worker.py").write_text(PROGRAM)
        _ = (folder / "host.lock").write_text(self.lock)
        section: dict[str, Any] = {
            "product": PRODUCT,
            "user": "nobody",
            "group": grp.getgrgid(pwd.getpwnam("nobody").pw_gid).gr_name,
            "home": "/tmp",  # noqa: S108 -- HOME of the qualification commands.
            "root": str(ROOT),
            "python": sys.executable,
            "release": {"version": f"1.{self.version}", "lock_sha256": sh("sha256sum", str(folder / "host.lock"))[:64]},
            "source": {"repository": "example/host-config", "config": f"{PRODUCT}/config.yaml"},
            "lock_path": f"{PRODUCT}/host.lock",
            "prepare": self.prepare,
            "workers": [WORKER],
            "enable": [SLOT, TICK],
            "health": {"seconds": 1, "watch_seconds": watch_seconds, "report": ["cat", str(STATE)]},
            "metric": {"namespace": "Example/Infra", "region": REGION},
        }
        _ = (folder / "config.yaml").write_text(yaml.safe_dump({"deploy": section}))
        git = ("git", "-C", str(self.source), "-c", "user.name=example", "-c", "user.email=example@example.invalid")
        _ = sh(*git, "add", "--all")
        _ = sh(*git, "commit", "--quiet", "--no-gpg-sign", "--message", str(self.version))
        return ROOT / "releases" / sh(*git, "rev-parse", f"HEAD:{PRODUCT}")

    def spec(self) -> host_release.ReleaseSpec:
        return host_deploy.spec(host_deploy.load(self.source / PRODUCT / "config.yaml"))

    @mock_aws
    def deploy(self) -> str:
        """One run of the real command and publisher; the envelope status AWS received."""
        s3 = boto3.client("s3")
        _ = s3.create_bucket(Bucket=fleet_check_result.RESEARCH_BUCKET)

        code = host_deploy.main(["--config", str(self.source / PRODUCT / "config.yaml"), "deploy"])
        key = fleet_check_result.key_for(f"{PRODUCT}_deploy")
        body = s3.get_object(Bucket=fleet_check_result.RESEARCH_BUCKET, Key=key)["Body"].read()
        result = json.loads(body)
        status, self.summary = result["status"], result["summary"]
        assert code == (0 if status == "ok" else 1)
        return status

    def killed_before(self, command: str, *, halfway: str = "") -> None:
        """One run that SIGKILL ends just before its activation would run `command`, or once `command` has
        written the file `halfway` into a virtualenv."""

        def run(argv: Sequence[str]) -> str:
            if " ".join(argv).startswith(command) and (halfway or host_release.Activation.path(ROOT).exists()):
                if halfway:
                    started = subprocess.Popen(argv)
                    while not list(ROOT.glob(f"venvs/*/{halfway}")):
                        time.sleep(0.05)
                    started.terminate()
                    _ = started.wait()
                os.kill(os.getpid(), signal.SIGKILL)
            return host_release.run_command(argv)

        spec = self.spec()
        arguments = {"publish": lambda *_: None, "deployer": host_release.Deployer(spec, run=run)}
        child = multiprocessing.get_context("fork").Process(target=host_release.main, args=(spec,), kwargs=arguments)
        child.start()
        child.join()
        assert child.exitcode == -signal.SIGKILL

    def assert_runs(self, release: Path) -> None:
        """systemd runs exactly `release`: the process, every unit file it loaded and every link."""
        state = json.loads(STATE.read_text())
        assert state == {"pid": int(show(WORKER, "MainPID")), "release": str(release / "config/config.yaml")}
        for unit, file in {WORKER: WORKER, SLOT: f"{PRODUCT}-slot@.timer", TICK: TICK}.items():
            assert (show(unit, "ActiveState"), show(unit, "NeedDaemonReload")) == ("active", "no"), unit
            assert Path(show(unit, "FragmentPath")).resolve() == release / "systemd" / file
        for name in tree():
            assert not Path(name).is_symlink() or Path(name).resolve().parent == release / "systemd", name
        assert {str(UNITS / "timers.target.wants" / unit) for unit in (SLOT, TICK)} <= tree().keys()
        assert not host_release.Activation.path(ROOT).exists()


def clean() -> None:
    """Remove the fixture from the machine, keeping the virtualenv the next test would build again."""
    units = {Path(name).name for name in tree() if "@." not in name}
    if units:
        _ = subprocess.run(["systemctl", "stop", *units], check=False, capture_output=True)  # noqa: S607
    for path in (*map(Path, tree()), *VENDOR.glob(f"{PRODUCT}*"), *RUNTIME.glob(f"{PRODUCT}*")):
        path.unlink(missing_ok=True)
    shutil.rmtree(UNITS / f"{WORKER}.d", ignore_errors=True)
    _ = sh("systemctl", "daemon-reload")
    for path in ROOT.glob("*"):
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.name != "venvs":
            shutil.rmtree(path)


@pytest.fixture
def host(tmp_path: Path, lock: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Host]:
    clean()
    yield Host(tmp_path, lock, monkeypatch)
    clean()


def test_each_release_is_installed_once_with_its_instance(host: Host) -> None:
    """`systemctl enable` leaves the instance on the file of a release later pruned."""
    for _ in range(3):
        release = host.commit()
        assert host.deploy() == "ok"
        host.assert_runs(release)
        before = (tree(), show(WORKER, "InvocationID"))
        assert host.deploy() == "ok"
        assert (tree(), show(WORKER, "InvocationID")) == before


@pytest.mark.parametrize("failure", ["worker crash-loops into its start limit", "restart keeps the old program"])
def test_a_release_whose_worker_does_not_run_it_is_rolled_back(host: Host, failure: str) -> None:
    """systemctl restart exits 0 in both cases. The start limit outlives a daemon-reload, so systemd
    refused to start the restored release."""
    running = host.commit()
    assert host.deploy() == "ok"
    if failure.startswith("worker crash-loops"):
        host.units[WORKER] = host.units[WORKER].replace("/usr/bin/python3", "/usr/bin/false")
    else:  # an operator's drop-in pins the program of the running release
        (UNITS / f"{WORKER}.d").mkdir()
        pinned = f"[Service]\nExecStart=\nExecStart=/usr/bin/python3 {running}/config/worker.py\n"
        _ = (UNITS / f"{WORKER}.d" / "pin.conf").write_text(pinned)
    held, since = host.commit(), f"@{time.time():.0f}"
    for _ in range(2):
        assert host.deploy() == "error"
        host.assert_runs(running)
    assert (ROOT / "held" / held.name).exists()  # kept by prune, unlike the release
    if failure.startswith("worker crash-loops"):  # else this proved nothing about the limit
        assert "Start request repeated too quickly" in sh("journalctl", f"--unit={WORKER}", f"--since={since}")


def test_a_worker_that_fails_during_the_watch_is_rolled_back_and_held(host: Host) -> None:
    running = host.commit()
    assert host.deploy() == "ok"
    ready = ROOT / "ready"
    ready.touch()
    host.units[WORKER] = host.units[WORKER].replace("Restart=always", f"ExecStartPre=/usr/bin/test -f {ready}")
    held = host.commit(watch_seconds=3600)
    assert host.deploy() == "ok"
    host.assert_runs(held)

    ready.unlink()  # Only the newer worker fails, including when the deployer tries to start it again.
    with pytest.raises(subprocess.CalledProcessError):
        _ = sh("systemctl", "restart", WORKER)
    assert show(WORKER, "ActiveState") == "failed"
    for _ in range(2):
        assert host.deploy() == "error"
        if (ROOT / "current").resolve() == running:
            break
    host.assert_runs(running)
    assert f"{held.name[:12]} is unhealthy after its activation" in host.summary
    assert f"{running.name[:12]} is back" in host.summary
    assert (ROOT / "held" / held.name).exists()

    ready.touch()
    assert host.deploy() == "error"
    assert f"{held.name[:12]} held after a failed activation" in host.summary
    host.assert_runs(running)


def test_another_products_unit_changed_without_a_reload_does_not_fail_a_deploy(host: Host) -> None:
    """systemd 255 then answers NeedDaemonReload=yes for every unit of the host, so every deploy was
    rolled back and every later run reinstalled the release."""
    _ = (UNITS / f"other-{PRODUCT}.timer").write_text(TIMER)
    _ = (UNITS / f"other-{PRODUCT}.service").write_text(ONESHOT)
    _ = sh("systemctl", "enable", "--now", f"other-{PRODUCT}.timer")
    for _ in range(2):
        release = host.commit()
        assert host.deploy() == "ok"
        since = show(WORKER, "InvocationID")
        _ = sh("systemctl", "disable", "--no-reload", f"other-{PRODUCT}.timer")
        if sh("systemctl", "--version").startswith("systemd 255 "):  # else this proved nothing there
            assert show(WORKER, "NeedDaemonReload") == "yes"
        assert host.deploy() == "ok"
        assert show(WORKER, "InvocationID") == since
        host.assert_runs(release)
        _ = sh("systemctl", "enable", "--no-reload", f"other-{PRODUCT}.timer")


def test_no_run_is_ever_short_because_systemctl_answers_in_another_form(
    host: Host, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """deploy_idle reads `systemctl show` for several units at once; its other tests write that answer themselves."""
    release = host.commit()
    assert host.deploy() == "ok"
    monkeypatch.setattr(deploy_idle, "_remote_id", lambda *_: release.name)  # no GitHub here
    _ = (ROOT / "github-app.yaml").write_text("")  # host_deploy writes it before it fetches
    deploy_idle.remember(ROOT, {
        "component": PRODUCT, "started": time.time(), "folder": "", "token": "", "files": deploy_idle.files(ROOT),
        "units": [WORKER, SLOT, TICK], "health": [], "report": ["cat", str(STATE)],
        "config": str(release / "config/config.yaml")})
    run = ["--config", f"{ROOT}/current/config/config.yaml", "deploy"]
    assert deploy_idle.unchanged(run), capfd.readouterr().out
    _ = sh("systemctl", "stop", SLOT)
    assert not deploy_idle.unchanged(run)
    _ = sh("systemctl", "start", SLOT)
    assert deploy_idle.unchanged(run), capfd.readouterr().out
    _ = sh("systemctl", "restart", WORKER)
    assert not deploy_idle.unchanged(run)
    assert '"reason": "units"' in capfd.readouterr().out


def test_a_drop_in_that_still_uses_the_old_home_is_found_among_the_units_of_a_real_host(host: Host) -> None:
    """retired_uses reads systemctl's own output here; its other tests write that output themselves."""
    _ = host.commit()
    assert host.deploy() == "ok"
    (UNITS / f"{WORKER}.d").mkdir()
    _ = (UNITS / f"{WORKER}.d" / "old.conf").write_text("[Service]\nEnvironment=DATA=/srv/old-home/x\n")
    _ = sh("systemctl", "daemon-reload")
    config = retired_uses.Config(check_id="retired-uses", bucket="example-bucket", cadence_minutes=1440,
                                 grace_minutes=120, names=["old-home"], releases=["/opt/*/releases/*"])
    moved, others = retired_uses.measure(config, datetime.now(timezone.utc))
    assert moved.state == "attention" and f"{WORKER} (drop-in old.conf: old-home)" in moved.detail
    assert others.state == "ok" and " of 0 units" not in others.detail


SLEEP = "[Service]\nExecStart=/usr/bin/sleep infinity\n"
#: Triggers a service that every systemd ships, once a year.
THEIR_TIMER = "[Timer]\nOnCalendar=yearly\nUnit=systemd-tmpfiles-clean.service\n"


@pytest.mark.parametrize(
    ("folder", "file", "text", "unit"),
    [
        (VENDOR, f"{PRODUCT}-slot@.timer", THEIR_TIMER, f"{PRODUCT}-slot@theirs.timer"),
        (VENDOR, SLOT, THEIR_TIMER, SLOT),
        (RUNTIME, WORKER, SLEEP, WORKER),
        (None, WORKER, "", WORKER),
    ],
    ids=["vendor template", "vendor instance that is enabled", "runtime", "transient"],
)
def test_a_running_unit_of_another_owner_with_a_name_of_the_release_is_refused(
    host: Host, folder: Path | None, file: str, text: str, unit: str
) -> None:
    """Only /etc/systemd/system was looked at, so it was overridden and restarted as this product's."""
    if folder:
        _ = (folder / file).write_text(text)
        _ = sh("systemctl", "daemon-reload")
        _ = sh("systemctl", "start", unit)
    else:
        _ = sh("systemd-run", f"--unit={unit}", "/usr/bin/sleep", "infinity")
    before = [show(unit, name) for name in ("ActiveState", "FragmentPath", "InvocationID")]
    assert before[0] == "active" and not before[1].startswith(f"{UNITS}/")
    release = host.commit()
    assert host.deploy() == "error"
    assert [show(unit, name) for name in ("ActiveState", "FragmentPath", "InvocationID")] == before
    assert tree() == {} and not (ROOT / "held" / release.name).exists()
    _ = sh("systemctl", "stop", unit)
    if folder:
        (folder / file).unlink()
    assert host.deploy() == "ok"
    host.assert_runs(release)


def test_a_vendor_instance_that_the_release_does_not_enable_keeps_running(host: Host) -> None:
    theirs = f"{PRODUCT}-slot@theirs.service"  # of a template that the release ships
    _ = (VENDOR / theirs).write_text(SLEEP)
    _ = sh("systemctl", "daemon-reload")
    _ = sh("systemctl", "start", theirs)
    before = [show(theirs, name) for name in ("ActiveState", "FragmentPath", "InvocationID", "MainPID")]
    for _ in range(2):
        release = host.commit()
        assert host.deploy() == "ok"
        host.assert_runs(release)
    assert before[0] == "active"
    assert [show(theirs, name) for name in ("ActiveState", "FragmentPath", "InvocationID", "MainPID")] == before
    _ = sh("systemctl", "stop", theirs)


@pytest.mark.parametrize("command", ["systemctl daemon-reload", "systemctl enable", "systemctl restart"])
@pytest.mark.parametrize("installed", [False, True])
def test_a_deployer_killed_during_an_activation_is_completed_by_the_next_run(
    host: Host, installed: bool, command: str
) -> None:
    host.units[f"{PRODUCT}-old.service"] = ONESHOT
    release = host.commit()
    if installed:
        assert host.deploy() == "ok"
        del host.units[f"{PRODUCT}-old.service"]  # its link leads nowhere until the next run
        release = host.commit()
    host.killed_before(command)
    assert host_release.Activation.path(ROOT).exists()
    assert host.deploy() == "ok"
    host.assert_runs(release)


def move(units: list[str], source: Path, target: Path) -> None:
    """The two commands of the module's documentation, for each unit that is still there."""
    _ = sh("systemctl", "stop", *units)
    _ = sh("systemctl", "disable", *units)  # with --now it fails: it removes the link, then finds no unit to stop
    for name in units:
        if os.path.lexists(source / name):
            _ = sh("mv", str(source / name), f"{target}/")
    _ = sh("systemctl", "daemon-reload")


@pytest.mark.parametrize("installed", [False, True])
@pytest.mark.parametrize("foreign", ["file", "link", "mask"])
def test_a_foreign_unit_is_left_running_until_it_is_moved_away(
    host: Host, tmp_path: Path, foreign: str, installed: bool
) -> None:
    """The deployer replaced such units and could not give every one of them back."""
    release, theirs = host.commit(), TIMER.replace("yearly", "monthly")
    if installed:
        assert host.deploy() == "ok"
        release = host.commit()
        _ = sh("systemctl", "disable", "--now", TICK)
        (UNITS / TICK).unlink(missing_ok=True)
    else:
        _ = (UNITS / f"{PRODUCT}-tick.service").write_text(ONESHOT)
    moved, elsewhere = tmp_path / "moved", tmp_path / TICK
    moved.mkdir()
    if foreign == "file":
        _ = (UNITS / TICK).write_text(theirs)
    elif foreign == "link":
        _ = elsewhere.write_text(theirs)
        _ = sh("systemctl", "link", str(elsewhere))
    else:
        _ = sh("systemctl", "mask", TICK)
    _ = sh("systemctl", "daemon-reload")
    if foreign != "mask":
        _ = sh("systemctl", "enable", "--now", TICK)
    before, state = tree(), show(TICK, "ActiveState")
    assert host.deploy() == "error"
    assert (tree(), show(TICK, "ActiveState")) == (before, state) and not (ROOT / "held" / release.name).exists()
    old = [TICK] if installed else [TICK, f"{PRODUCT}-tick.service"]
    if foreign == "mask":
        (UNITS / TICK).unlink()
        old.remove(TICK)
    if old:
        move(old, UNITS, moved)
    assert host.deploy() == "ok"
    host.assert_runs(release)
    if foreign == "file" and not installed:  # and back
        mine = [name for name in host.units if (UNITS / name).is_symlink() and "@." not in name]
        ours = tmp_path / "ours"
        ours.mkdir()
        move(mine, UNITS, ours)
        _ = sh("mv", *(str(moved / name) for name in old), f"{UNITS}/")
        _ = sh("systemctl", "daemon-reload")
        _ = sh("systemctl", "enable", "--now", TICK)
        assert show(TICK, "ActiveState") == "active" and "monthly" in (UNITS / TICK).read_text()


def test_a_deployer_killed_while_preparing_an_environment_never_runs_a_release_on_it(host: Host) -> None:
    """The command refuses to run twice in one environment, and the service user reads its output,
    whatever umask the deployer was started with."""
    running = host.commit()
    assert host.deploy() == "ok"
    script = 'cd "$0" && mkdir client && echo half > client/state && sleep 2 && echo done > client/state'
    host.prepare = [["sh", "-c", script, "{venv}"]]
    release, umask = host.commit(), os.umask(0o077)
    try:
        host.killed_before("timeout", halfway="client/state")
        host.assert_runs(running)
        assert host.deploy() == "ok"
    finally:
        _ = os.umask(umask)
    host.assert_runs(release)
    state = str(release / "venv/client/state")
    assert sh("setpriv", "--reuid=nobody", "--clear-groups", "cat", state) == "done"
