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
from pathlib import Path
from typing import Any

import boto3
import pytest
import yaml
from moto import mock_aws

from nousergon_lib import fleet_check_result, host_deploy, host_release

PRODUCT = "livefixture"
ROOT, UNITS, STATE = Path("/opt") / PRODUCT, Path("/etc/systemd/system"), Path("/run") / PRODUCT / "state.json"
WORKER, SLOT, TICK = f"{PRODUCT}.service", f"{PRODUCT}-slot@main.timer", f"{PRODUCT}-tick.timer"
ALIAS = f"{PRODUCT}-alias.timer"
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
            TICK: f"{TIMER}Alias={ALIAS}\n",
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

    def commit(self) -> Path:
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
            "health": {"seconds": 1, "report": ["cat", str(STATE)]},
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
        status = json.loads(body)["status"]
        assert code == (0 if status == "ok" else 1)
        return status

    def killed_before(self, command: str, *, halfway: str = "") -> None:
        """One run that SIGKILL ends just before it would run `command`, or once `command` has
        written the file `halfway` into a virtualenv."""

        def run(argv: Sequence[str]) -> str:
            if " ".join(argv).startswith(command):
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
        for unit, file in {WORKER: WORKER, SLOT: f"{PRODUCT}-slot@.timer", TICK: TICK, ALIAS: TICK}.items():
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
    for name in tree():
        Path(name).unlink()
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


def test_each_release_is_installed_once_with_its_alias_and_instance(host: Host) -> None:
    """`systemctl enable` links both to the release it resolved. It refuses to move the alias, so the
    second release was rolled back; it leaves the instance on the file of a release later pruned."""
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
    assert (held / ".held").exists()
    if failure.startswith("worker crash-loops"):  # else this proved nothing about the limit
        assert "Start request repeated too quickly" in sh("journalctl", f"--unit={WORKER}", f"--since={since}")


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


def test_a_displaced_worker_runs_again_after_a_release_that_used_up_its_start_limit(host: Host) -> None:
    """The limit belongs to the unit's name, so it outlives the file: the start that gave the unit
    back to its owner was refused, and the rollback was reported complete."""
    theirs = host.units[WORKER].replace(f"/usr/bin/python3 {ROOT}/current/config/worker.py", "/usr/bin/sleep infinity")
    _ = (UNITS / WORKER).write_text(theirs)
    _ = sh("systemctl", "enable", "--now", WORKER)
    before = tree()
    host.units[WORKER] = host.units[WORKER].replace("/usr/bin/python3", "/usr/bin/false")
    _, since = host.commit(), f"@{time.time():.0f}"
    assert host.deploy() == "error"
    assert "Start request repeated too quickly" in sh("journalctl", f"--unit={WORKER}", f"--since={since}")
    assert tree() == before and show(WORKER, "ActiveState") == "active" and show(WORKER, "MainPID") != "0"
    assert not (ROOT / "displaced").exists() and not host_release.Activation.path(ROOT).exists()


@pytest.mark.parametrize("command", ["systemctl daemon-reload", "systemctl enable", "systemctl restart"])
@pytest.mark.parametrize("installed", [False, True])
def test_a_deployer_killed_during_an_activation_is_completed_by_the_next_run(
    host: Host, installed: bool, command: str
) -> None:
    release = host.commit()
    if installed:
        assert host.deploy() == "ok"
        release = host.commit()
    host.killed_before(command)
    assert host_release.Activation.path(ROOT).exists()
    assert host.deploy() == "ok"
    host.assert_runs(release)


@pytest.mark.parametrize("owner", ["linked", "aliased"])
def test_a_unit_whose_links_could_not_be_given_back_is_not_taken_over(host: Host, tmp_path: Path, owner: str) -> None:
    """The unit file and its running state were given back but not the link that enabled it, so the
    job was gone after the next reboot."""
    _ = (UNITS / f"{PRODUCT}-tick.service").write_text(ONESHOT)
    theirs = "[Timer]\nOnCalendar=monthly\n[Install]\nWantedBy=timers.target\n"
    if owner == "linked":
        elsewhere = tmp_path / TICK
        _ = elsewhere.write_text(theirs)
        _ = sh("systemctl", "link", str(elsewhere))
    else:
        _ = (UNITS / TICK).write_text(f"{theirs}Alias={ALIAS}\n")
    _ = sh("systemctl", "enable", "--now", TICK)
    release, before = host.commit(), tree()
    assert host.deploy() == "error"
    assert tree() == before and show(TICK, "ActiveState") == "active"
    _ = sh("systemctl", "disable", "--now", TICK)
    assert host.deploy() == "ok"
    host.assert_runs(release)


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
