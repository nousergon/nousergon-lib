"""A deploy run with nothing to do ends at once, and any doubt means a full run."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from nousergon_lib import deploy_idle, host_deploy, host_release
from tests.test_host_deploy import Host
from tests.test_host_release import Aws, aws  # noqa: F401 # pyright: ignore[reportUnusedImport] -- a fixture.

TREE, BOOT = "a" * 40, "boot-1"
RELEASE = f"{TREE}-1.2.post3"  # of a product whose host chose the version
WORKER, TIMER = "example-apply.service", "example-deploy.timer"
FOLDER = "example/host-config/git/trees/main%3Aproducts%2Fexample"


class Answer(io.BytesIO):
    status = 200


class GitHub:
    """`http.client.HTTPSConnection` to an API that knows one folder and one token."""

    status, tree = 200, TREE

    def __init__(self, host: str, timeout: float) -> None:
        assert host == "api.github.com" and timeout

    def request(self, method: str, path: str, headers: dict[str, str]) -> None:
        assert (method, path, headers["Authorization"]) == ("GET", f"/repos/{FOLDER}", "Bearer read-token")

    def getresponse(self) -> Answer:
        answer = Answer(json.dumps({"sha": self.tree}).encode())
        answer.status = self.status
        return answer

    def close(self) -> None: ...


@pytest.fixture
def settled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A product's root after a full run that ended ok, with its worker still in the proven invocation."""
    root, units = tmp_path / "example", tmp_path / "units"
    (root / "releases" / RELEASE / "config").mkdir(parents=True)
    _ = (root / "releases" / RELEASE / "config/config.yaml").write_text("deploy: {}")
    _ = (root / "github-app.yaml").write_text("app: 1")
    (root / "current").symlink_to(root / "releases" / RELEASE)
    units.mkdir()
    (units / WORKER).symlink_to(root / "current/systemd" / WORKER)
    links = {WORKER: str(root / "current/systemd" / WORKER)}
    proof = {"release": RELEASE, "links": links, "boot": BOOT, "invocations": {WORKER: "i-1"}}
    _ = (root / "installed.json").write_text(json.dumps(proof))
    _ = (tmp_path / "report").write_text('{"pid": 100, "release": "the-config"}')
    deploy_idle.remember(root, {
        "component": "example_deploy", "started": time.time(), "folder": FOLDER, "token": "read-token",
        "files": deploy_idle.files(root), "units": [WORKER, TIMER], "health": [["test", "!", "-e", str(tmp_path / "hung")]],
        "report": ["cat", str(tmp_path / "report")], "config": "the-config"})
    _ = (tmp_path / "boot").write_text(f"{BOOT}\n")
    monkeypatch.setattr(deploy_idle, "BOOT_ID", tmp_path / "boot")
    monkeypatch.setattr(deploy_idle, "UNITS", units)
    show(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"), prepend=":")
    monkeypatch.setattr("http.client.HTTPSConnection", GitHub)
    return root


def show(tmp_path: Path, worker: str = "active", timer: str = "active", invocation: str = "i-1",
         pid: int = 100) -> None:
    """`systemctl show` as systemd 255 answers: a blank line between units, and no MainPID for a timer."""
    shown = (f"MainPID={pid}\nId={WORKER}\nActiveState={worker}\nInvocationID={invocation}\n\n"
             f"Id={TIMER}\nActiveState={timer}\nInvocationID=i-2\n")
    _ = (tmp_path / "shown").write_text(shown)
    program = tmp_path / "bin/systemctl"
    program.parent.mkdir(exist_ok=True)
    _ = program.write_text(f"#!/bin/sh\ncat {tmp_path}/shown\n")
    program.chmod(0o755)


def unchanged(root: Path) -> bool:
    return deploy_idle.unchanged(["--config", f"{root}/current/config/config.yaml", "deploy"])


def test_an_unchanged_host_still_pays_for_a_full_run(settled: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert unchanged(settled)
    line = capsys.readouterr().out
    assert json.loads(line)["outcome"] == "unchanged" and "read-token" not in line
    assert (settled / "idle.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(("change", "found"), [
    ("new configuration", "configuration"), ("refused token", "configuration"), ("rebooted", "unproven"),
    ("another release proven", "unproven"), ("resync due", "resync"), ("clock set back", "resync"),
    ("worker down", "units"), ("worker restarted", "units"), ("timer stopped", "units"), ("worker process lost", "units"),
    ("unit link replaced", "links"), ("unit link removed", "FileNotFoundError"),
    ("configuration removed", "files"), ("configuration edited in place", "files"), ("file added", "files"),
    ("credential settings removed", "FileNotFoundError"),
    ("open activation", "unfinished"), ("unpublished problem", "unfinished"),
    ("problems that cannot be listed", "NotADirectoryError"),
    ("worker hangs", "CalledProcessError"), ("another process answers", "health"),
    ("another release answers", "health")])
def test_a_run_with_work_to_do_is_skipped(settled: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                          capsys: pytest.CaptureFixture[str], change: str, found: str) -> None:
    now, link = time.time(), tmp_path / "units" / WORKER
    if change == "new configuration":
        monkeypatch.setattr(GitHub, "tree", "b" * 40)
    elif change == "refused token":
        monkeypatch.setattr(GitHub, "status", 401)
    elif change == "rebooted":
        _ = (tmp_path / "boot").write_text("boot-2")
    elif change == "another release proven":
        _ = (settled / "installed.json").write_text((settled / "installed.json").read_text().replace(RELEASE, "c" * 40))
    elif change == "resync due":
        monkeypatch.setattr(time, "time", lambda: now + deploy_idle.RESYNC_SECONDS + 1)
    elif change == "clock set back":
        monkeypatch.setattr(time, "time", lambda: now - 60)
    elif change == "worker down":
        show(tmp_path, worker="failed")
    elif change == "worker restarted":
        show(tmp_path, invocation="i-3")
    elif change == "timer stopped":
        show(tmp_path, timer="inactive")
    elif change == "worker process lost":
        show(tmp_path, pid=0)
        _ = (tmp_path / "report").write_text('{"pid": 0, "release": "the-config"}')
    elif change.startswith("unit link"):
        link.unlink()
        if change.endswith("replaced"):
            link.symlink_to("/dev/null")
    elif change == "configuration removed":
        (settled / "current/config/config.yaml").unlink()
    elif change == "configuration edited in place":
        with (settled / "current/config/config.yaml").open("r+") as file:
            _ = file.write("deplox")
    elif change == "file added":
        (settled / "current/config/more.yaml").touch()
    elif change == "credential settings removed":
        (settled / "github-app.yaml").unlink()
    elif change == "open activation":
        _ = (settled / "activation.json").write_text("{}")
    elif change == "unpublished problem":
        (settled / "problems").mkdir()
        _ = (settled / "problems/1.txt").write_text("a worker restarted")
    elif change == "problems that cannot be listed":
        _ = (settled / "problems").write_text("")
    elif change == "worker hangs":
        (tmp_path / "hung").touch()
    elif change == "another process answers":
        _ = (tmp_path / "report").write_text('{"pid": 101, "release": "the-config"}')
    else:
        _ = (tmp_path / "report").write_text('{"pid": 100, "release": "an-older-config"}')
    assert not unchanged(settled)
    line = json.loads(capsys.readouterr().out)
    assert (line["outcome"], line["reason"]) == ("full_run", found)


def test_a_record_cut_short_stops_every_later_deploy(settled: Path) -> None:
    record = settled / "idle.json"
    _ = record.write_text(record.read_text()[:20])
    assert not unchanged(settled)


@pytest.mark.parametrize(
    "argv", [["check"], ["deploy-missing", "--repository", "x"], ["check-repository"], ["deploy", "--set-aside"]]
)
def test_another_command_of_the_deployer_ends_without_doing_its_work(settled: Path, argv: list[str]) -> None:
    assert not deploy_idle.unchanged(["--config", f"{settled}/current/config/config.yaml", *argv])


def test_a_failed_deploy_is_not_tried_again_because_an_earlier_one_was_ok(
        tmp_path: Path, aws: Aws, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    host = Host(tmp_path)
    host.block["credentials"] = {"ssm_prefix": "/example/", "region": "example-region"}
    real, minted = host_release.Deployer, list[list[str]]()

    def deployer(spec: host_release.ReleaseSpec) -> host_release.Deployer:
        return real(spec, run=host.run, units_dir=host.units, sleep=lambda _: None)

    monkeypatch.setattr(host_release, "Deployer", deployer)

    def mint(argv: list[str]) -> str:
        minted.append(argv[1:])
        return "read-token"

    monkeypatch.setattr(host_deploy, "run_command", mint)
    config = str(host.write(tmp_path / "bootstrap"))
    assert host_deploy.main(["--config", config, "deploy"]) == 0
    kept = json.loads((host.root / "idle.json").read_text())
    assert (kept["folder"], kept["token"]) == ("example/host-config/git/trees/main%3Aexample", "read-token")
    config_file = str((host.root / "current/config/config.yaml").resolve())
    assert kept["health"] == [[config_file.replace("config.yaml", "probe"), "--ready"]]
    assert (kept["units"], kept["report"], kept["config"]) == ([WORKER, TIMER], ["report"], config_file)
    assert minted == [["--config", str(host.root / "github-app.yaml"), "--mode", "deploy", "token", "host-config"]]
    assert "read-token" not in capsys.readouterr().out + "".join(aws.bodies)
    host.failing = "fetch"
    assert host_deploy.main(["--config", config, "deploy"]) == 1
    assert not (host.root / "idle.json").exists()


def test_the_short_run_loads_what_makes_a_full_one_expensive() -> None:
    code = "import sys, nousergon_lib.deploy_idle; print({'pydantic', 'yaml', 'krepis', 'boto3'} & set(sys.modules))"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout == "set()\n"
