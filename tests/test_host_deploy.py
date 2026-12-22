"""A product deploys from its `deploy:` section and static units, with no product code."""

import hashlib
import json
import os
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
        self.tree = "a" * 40
        self.calls: list[str] = []
        self.slept: list[float] = []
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
            "health": {"seconds": 1, "commands": [["{release}/config/probe", "--ready"]], "report": ["report"]},
            "metric": {"namespace": "Example/Infra", "region": "example-region"},
        }

    def write(self, folder: Path) -> Path:
        (folder / "units").mkdir(parents=True, exist_ok=True)
        for name, text in self.unit_content.items():
            _ = (folder / "units" / name).write_text(text)
        _ = (folder / Path(self.block["lock_path"] or "host.lock").name).write_bytes(LOCK)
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
            return json.dumps({"pid": 0, "release": os.path.realpath(self.root / "current/config/config.yaml")})
        return ""

    def deploy(self, running: host_deploy.Deploy) -> str:
        self.calls.clear()
        deployer = host_release.Deployer(
            host_deploy.spec(running), run=self.run, units_dir=self.units, sleep=self.slept.append
        )
        with deployer.locked():
            return deployer.deploy()[0]


def refused(config: Path, capsys: pytest.CaptureFixture[str]) -> str:
    """Why `check` refuses the file; it raises nothing, whose text would leave unformatted."""
    assert host_deploy.main(["--config", str(config), "check"]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    return json.loads(err)["reason"]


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
    """Reading the new release strictly, or taking the worker or the lock's place from the running
    section, left the host unable to ever leave the old release."""
    running = host_deploy.load(host.write(tmp_path / "bootstrap"))
    assert host.deploy(running) == "ok"
    host.tree = "b" * 40
    host.block |= {"workers": ["example-next.service"], "key_of_a_newer_version": 1}
    host.block |= {"python": "/usr/bin/python3.99", "user": "other", "lock_path": "example/renamed.lock"}
    host.block["health"] = {"seconds": 2, "report": ["report"]}
    host.unit_content["example-next.service"] = host.unit_content.pop(WORKER)
    for stale in (host.root / "source/example/units").iterdir():
        stale.unlink()
    (host.root / "source/example/host.lock").unlink()
    assert host.deploy(running) == "ok"
    assert "systemctl restart example-next.service" in host.calls
    assert host.systemd.active == {"example-next.service", TIMER}
    assert any(call.startswith("/usr/bin/python3.99 -m venv ") for call in host.calls)
    assert any(call.startswith("setpriv --reuid=other ") for call in host.calls)
    assert host.slept == [1, 1, 2, 2]


@pytest.mark.parametrize("section", [None, "release", "source", "health", "metric"])
def test_a_misspelled_deploy_key_is_refused_not_ignored(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str], section: str | None
) -> None:
    (host.block if section is None else host.block[section])["stagd"] = True
    assert "unknown keys: stagd" in refused(host.write(tmp_path / "product"), capsys)


def test_a_line_that_is_not_yaml_is_never_quoted_in_the_failure(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = host.write(tmp_path / "product")
    _ = config.write_text("deploy: {\ntoken: hunter2: x\n")
    assert refused(config, capsys) == "config.yaml is not valid YAML"


def test_a_private_source_is_read_with_a_grant_the_credential_helper_accepts(host: Host, tmp_path: Path) -> None:
    from nousergon_lib.github_app import CredentialConfig

    host.block["credentials"] = {"ssm_prefix": "/example/app/", "region": "example-region"}
    assert host.deploy(host_deploy.load(host.write(tmp_path / "bootstrap"))) == "ok"
    grant = CredentialConfig.load(str(host.root / "github-app.yaml")).modes["deploy"]
    assert (grant.permissions, grant.repositories) == ({"contents": "read"}, ["host-config"])
    assert any("credential.helper=!" in call and "--mode deploy" in call for call in host.calls if " fetch " in call)


def test_a_product_with_both_or_neither_unit_source_is_refused(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    host.block["render"] = ["{release}/venv/bin/example", "--render", "{units}"]
    assert "exactly one unit source" in refused(host.write(tmp_path / "product"), capsys)


def test_a_failed_health_command_is_named_in_the_log_with_its_secrets_masked_and_no_output(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two commands of one program were indistinguishable: the log said only CommandFailed."""
    host.block["health"]["commands"] = [["test", "/first"], ["test", "/second", "token=hunter2"]]
    host.failing = "test /second"
    assert host.deploy(host_deploy.load(host.write(tmp_path / "bootstrap"))) == "error"
    log = capsys.readouterr().out
    assert "health-probe: test /second token=[REDACTED] exited 1" in log
    assert "hunter2" not in log and "output of the command" not in log


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"enable": ["example-absent.timer"]}, "not shipped"),
        ({"workers": [], "enable": [WORKER]}, "enable takes"),
        ({"enable": ["example-deploy.service"]}, "enable takes"),
        ({"workers": [TIMER], "enable": []}, "workers takes"),
        ({"workers": [], "enable": [TIMER], "health": {"seconds": -5}}, "greater than 0"),
        ({"workers": [], "enable": [TIMER], "health": {"seconds": 0}}, "greater than 0"),
        ({"workers": [], "enable": [TIMER], "health": {"seconds": float("nan")}}, "health.seconds"),
        (
            {"health": {"seconds": 1, "commands": [["probe"]]}},
            "health.report",
        ),  # no report of which release the worker runs
        (
            {
                "lock_asset": "../host.lock",
                "release_url_template": "https://example.invalid/{asset}",
                "lock_path": None,
            },
            "lock_asset",
        ),
        ({"lock_path": "../host.lock"}, "lock_path must"),
        ({"lock_path": None}, "one lock source"),
        ({"source": {"repository": "example/host-config", "config": "../example/config.yaml"}}, "own folder"),
        ({"source": {"repository": "example/host-config", "config": "config.yaml"}}, "own folder"),
    ],
)
def test_a_section_that_would_fail_during_activation_is_refused_by_check(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str], change: dict[str, Any], reason: str
) -> None:
    host.block |= change
    assert reason in refused(host.write(tmp_path / "product"), capsys)


@pytest.mark.parametrize("name", ["example.service.d", "notes.txt"])
def test_a_units_folder_with_anything_but_unit_files_is_refused_by_check(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    config = host.write(tmp_path / "product")
    assert host_deploy.main(["--config", str(config), "check"]) == 0
    _ = capsys.readouterr()
    (config.parent / "units" / name).mkdir()
    assert "not unit files" in refused(config, capsys)
