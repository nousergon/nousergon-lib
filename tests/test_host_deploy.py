"""A product deploys from its `deploy:` section and static units, with no product code."""

import hashlib
import json
import os
import sys
import traceback
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

from nousergon_lib import host_deploy, host_release
from tests.test_host_release import Systemd

LOCK = b"example-lock"
WORKER, TIMER = "example-apply.service", "example-deploy.timer"
INSTALL = "[Install]\nWantedBy=multi-user.target\n"


class Host:
    """A fake host whose configuration repository holds one product folder."""

    def __init__(self, tmp_path: Path) -> None:
        self.root, self.units = tmp_path / "example", tmp_path / "units"
        self.units.mkdir()
        self.systemd = Systemd(self.units)
        self.failing = ""
        #: The readiness report exits 1, printing what is not ready.
        self.not_ready = False
        self.tree = "a" * 40
        self.calls: list[str] = []
        self.unit_content = {
            WORKER: f"[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/usr/bin/true\n{INSTALL}",
            "example-deploy.service": "[Service]\nType=oneshot\n",
            TIMER: f"[Timer]\nOnCalendar=hourly\n{INSTALL}",
        }
        self.block: dict[str, Any] = {
            "product": "example",
            "user": "root",
            "group": "root",
            "home": "/root",
            "root": str(self.root),
            "python": "/usr/bin/python3",
            "release": {"version": "1.0", "lock_sha256": hashlib.sha256(LOCK).hexdigest()},
            "source": {"repository": "example/host-config", "config": "example/config.yaml"},
            "lock_path": "example/host.lock",
            "workers": [WORKER],
            "enable": [TIMER],
            "health": {"seconds": 1, "commands": [["{release}/config/probe", "--ready"]]},
            "metric": {"namespace": "Example/Infra", "region": "example-region"},
        }

    def write(self, folder: Path) -> Path:
        (folder / "units").mkdir(parents=True, exist_ok=True)
        for name, text in self.unit_content.items():
            _ = (folder / "units" / name).write_text(text)
        _ = (folder / "host.lock").write_bytes(LOCK)
        config = folder / "config.yaml"
        _ = config.write_text(yaml.safe_dump({"product_settings": {"any": 1}, "deploy": self.block}))
        return config

    def run(self, argv: Sequence[str]) -> str:
        self.calls.append(" ".join(argv))
        if self.failing and self.failing in " ".join(argv):
            raise host_release.CommandFailed(Path(argv[0]).name, 1, "output of the command")
        if "FETCH_HEAD" in argv:
            _ = self.write(self.root / "source/example")
        elif "rev-parse" in argv:
            return self.tree
        elif argv[1:3] == ["-m", "venv"]:
            (Path(argv[3]) / "bin").mkdir(parents=True)
        elif argv[0] == "systemctl":
            return self.systemd(*argv[1:])
        elif "report" in argv:
            state = {"pid": 0, "release": os.path.realpath(self.root / "current/config/config.yaml")}
            if self.not_ready:
                state |= {"started": 1, "unstarted": ["slot-2"]}
                raise host_release.CommandFailed("report", 1, "", stdout=json.dumps(state))
            return json.dumps(state)
        return ""

    def deploy(self, running: host_deploy.Deploy) -> str:
        self.calls.clear()
        deployer = host_release.Deployer(
            host_deploy.spec(running), run=self.run, units_dir=self.units, sleep=lambda _: None
        )
        with deployer.locked():
            return deployer.deploy()[0]


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


def test_a_product_deploys_from_its_section_and_static_units_alone(host: Host, tmp_path: Path) -> None:
    running = host_deploy.load(host.write(tmp_path / "bootstrap"))
    assert host.deploy(running) == "ok"
    release = host.root / "releases" / host.tree
    assert (host.units / WORKER).resolve() == release / "systemd" / WORKER
    assert f"systemctl enable {WORKER} {TIMER}" in host.calls
    assert f"systemctl restart {WORKER}" in host.calls and host.systemd.active == {WORKER, TIMER}
    assert f"{release}/config/probe --ready" in host.calls
    own_check = f"{release}/venv/bin/python -I -m nousergon_lib.host_deploy --config {release}/config/config.yaml check"
    assert any(call.startswith("setpriv ") and call.endswith(own_check) for call in host.calls)


def test_a_running_deployer_moves_to_a_release_whose_worker_and_keys_it_does_not_know(
    host: Host, tmp_path: Path
) -> None:
    """Reading the new release strictly, or taking the worker from the running section, left the
    host unable to ever leave the old release."""
    running = host_deploy.load(host.write(tmp_path / "bootstrap"))
    assert host.deploy(running) == "ok"
    host.tree = "b" * 40
    host.block |= {"workers": ["example-next.service"], "key_of_a_newer_version": 1}
    host.block["health"] = {"seconds": 1, "report": ["report"]}
    host.unit_content["example-next.service"] = host.unit_content.pop(WORKER)
    for stale in (host.root / "source/example/units").iterdir():
        stale.unlink()
    assert host.deploy(running) == "ok"
    assert "systemctl restart example-next.service" in host.calls
    assert host.systemd.active == {"example-next.service", TIMER}


@pytest.mark.parametrize("section", [None, "release", "source", "health", "metric"])
def test_a_misspelled_deploy_key_is_refused_not_ignored(host: Host, tmp_path: Path, section: str | None) -> None:
    (host.block if section is None else host.block[section])["stagd"] = True
    config = host.write(tmp_path / "product")
    with pytest.raises(ValueError, match="unknown keys: stagd"):
        _ = host_deploy.main(["--config", str(config), "check"])


def test_a_line_that_is_not_yaml_is_never_quoted_in_the_failure(host: Host, tmp_path: Path) -> None:
    config = host.write(tmp_path / "product")
    _ = config.write_text("deploy: {\ntoken: hunter2: x\n")
    with pytest.raises(ValueError) as refused:
        _ = host_deploy.main(["--config", str(config), "check"])
    assert "hunter2" not in "".join(traceback.format_exception(refused.value))


def test_a_private_source_is_read_with_a_grant_the_credential_helper_accepts(host: Host, tmp_path: Path) -> None:
    from nousergon_lib.github_app import CredentialConfig

    host.block["credentials"] = {"ssm_prefix": "/example/app/", "region": "example-region"}
    assert host.deploy(host_deploy.load(host.write(tmp_path / "bootstrap"))) == "ok"
    grant = CredentialConfig.load(str(host.root / "github-app.yaml")).modes["deploy"]
    assert (grant.permissions, grant.repositories) == ({"contents": "read"}, ["host-config"])
    assert any("credential.helper=!" in call and "--mode deploy" in call for call in host.calls if " fetch " in call)


def test_a_product_with_both_or_neither_unit_source_is_refused(host: Host, tmp_path: Path) -> None:
    host.block["render"] = ["{release}/venv/bin/example", "--render", "{units}"]
    config = host.write(tmp_path / "product")
    with pytest.raises(ValueError, match="exactly one unit source"):
        _ = host_deploy.main(["--config", str(config), "check"])


def test_a_failed_health_command_is_named_in_the_log_with_its_secrets_masked_and_no_output(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two commands of one program were indistinguishable: the log said only CommandFailed."""
    host.block["health"]["commands"] = [["test", "/first"], ["test", "/second", "token=hunter2"]]
    host.failing = "test /second"
    assert host.deploy(host_deploy.load(host.write(tmp_path / "bootstrap"))) == "error"
    log = capsys.readouterr().out
    assert "health probe failed: test /second token=[REDACTED] exited 1" in log
    assert "hunter2" not in log and "output of the command" not in log


@pytest.mark.parametrize(
    "change",
    [
        {"enable": ["example-absent.timer"]},
        {"enable": [WORKER]},
        {"enable": ["example-deploy.service"]},
        {"workers": [TIMER], "enable": []},
        {"health": {"seconds": -5}},
        {"health": {"seconds": 0}},
        {"health": {"seconds": float("nan")}},
        {"source": {"repository": "example/host-config", "config": "../example/config.yaml"}},
        {"source": {"repository": "example/host-config", "config": "config.yaml"}},
        {"preflight": ["admit"]},
        {"preflight_timeout_seconds": 30},
        {"preflight": [], "preflight_timeout_seconds": 30},
        {"preflight": ["admit"], "preflight_timeout_seconds": 0},
        {"preflight": ["admit"], "preflight_timeout_seconds": 601},
    ],
    ids=str,
)
def test_a_section_that_would_fail_during_activation_is_refused_by_check(
    host: Host, tmp_path: Path, change: dict[str, Any]
) -> None:
    host.block |= change
    with pytest.raises(ValueError):
        _ = host_deploy.main(["--config", str(host.write(tmp_path / "product")), "check"])


@pytest.mark.parametrize("name", ["example.service.d", "notes.txt"])
def test_a_units_folder_with_anything_but_unit_files_is_refused_by_check(host: Host, tmp_path: Path, name: str) -> None:
    config = host.write(tmp_path / "product")
    assert host_deploy.main(["--config", str(config), "check"]) == 0
    (config.parent / "units" / name).mkdir()
    with pytest.raises(ValueError, match="not unit files"):
        _ = host_deploy.main(["--config", str(config), "check"])


@pytest.mark.parametrize(("code", "status"), [("raise SystemExit(2)", "error"), ("pass", "ok")])
def test_a_declared_preflight_admits_the_candidate_release_by_its_exit_status_alone(
    host: Host, tmp_path: Path, code: str, status: str
) -> None:
    """Admission ran after the swap would refuse a release only once it had replaced the running one."""
    check = f"import pathlib, sys; assert pathlib.Path(sys.argv[1]).is_file(); {code}"
    host.block |= {"preflight": [sys.executable, "-c", check, "{release}/config/config.yaml"]}
    host.block |= {"preflight_timeout_seconds": 30}
    assert host.deploy(host_deploy.load(host.write(tmp_path / "bootstrap"))) == status
    assert (host.root / "current").exists() == (status == "ok")
    assert not host_release.Activation.path(host.root).exists()


def test_a_failed_readiness_report_names_what_is_not_ready(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    host.block["health"] = {"seconds": 1, "report": ["report"]}
    host.not_ready = True
    assert host.deploy(host_deploy.load(host.write(tmp_path / "bootstrap"))) == "error"
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    (failed,) = [line for line in lines if (line["step"], line["outcome"]) == ("activate", "failed")]
    assert failed["probe"] == {"pid": 0, "started": 1, "unstarted": ["slot-2"]}


def test_deploy_set_aside_moves_an_unreadable_record_aside_under_the_lock(host: Host, tmp_path: Path) -> None:
    """The action an unreadable record publishes has to be a command that exists."""
    config = host.write(tmp_path / "product")
    host.root.mkdir()
    record = host_release.Activation.path(host.root)
    _ = record.write_text("{")
    assert host_deploy.main(["--config", str(config), "deploy", "--set-aside"]) == 0
    assert not record.exists() and [path.read_text() for path in host.root.glob("activation.json.aside-*")] == ["{"]
