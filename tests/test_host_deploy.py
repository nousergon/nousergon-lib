"""A product deploys from its `deploy:` section and static units, with no product code."""

import hashlib
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

from nousergon_lib import host_deploy, host_release
from tests.test_host_release import Aws, Systemd, aws  # noqa: F401 -- a fixture.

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
            WORKER: f"[Service]\nExecStart=/usr/bin/sleep infinity\n{INSTALL}",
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
            raise host_release.CommandFailed(1)
        if "FETCH_HEAD" in argv:
            _ = self.write(self.root / "source/example")
        elif "rev-parse" in argv:
            return self.tree
        elif argv[1:3] == ["-m", "venv"]:
            (Path(argv[3]) / "bin").mkdir(parents=True)
        elif argv[0] == "systemctl":
            return self.systemd(*argv[1:])
        elif argv[0] == "systemd-analyze":
            return self.systemd.unit_paths()
        elif "report" in argv:
            return json.dumps({"pid": 100, "release": os.path.realpath(self.root / "current/config/config.yaml")})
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
    host.block["prepare"] = [["{venv}/bin/example", "prepare"]]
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
    venv = (host.root / "current/venv").resolve()
    assert f"timeout --kill-after=10 600 {venv}/bin/example prepare" in host.calls


@pytest.mark.parametrize("section", [None, "release", "source", "health", "metric"])
def test_a_misspelled_deploy_key_is_refused_not_ignored(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str], section: str | None
) -> None:
    (host.block if section is None else host.block[section])["stagd"] = True
    assert "unknown key at position " in refused(host.write(tmp_path / "product"), capsys)


def test_a_line_that_is_not_yaml_is_never_quoted_in_the_failure(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = host.write(tmp_path / "product")
    _ = config.write_text("deploy: {\ntoken: hunter2: x\n")
    assert refused(config, capsys) == "the configuration is not valid YAML at line 2"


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


GIT_ERROR = "fatal: unable to access 'https://user@private-git.invalid/private-text'"


@pytest.mark.parametrize(
    ("change", "clue"),
    [
        ({"health": {"seconds": 1, "commands": [["true"], ["private-probe", "private-text"]]}}, "commands[1] exited 1"),
        ({"health": {"seconds": 1, "report": ["private-probe", "private-text"]}}, "report exited 1"),
        ({"qualify": [["private-probe", "private-text"]]}, "qualification command 1 exited 1"),
        ({"prepare": [["true"], ["private-probe", "private-text"]]}, "prepare[1] exited 1"),
        ({"python": "/private-text/python"}, "CommandFailed at "),
        ({"unit": "private-text.timer"}, "units: entry 3 by name has [Install]"),
        ({"unit": "private-text.d"}, "units: entry 3 by name is not a unit file"),
        ({"enable": [TIMER, "private-text.timer"]}, "enable[1] is not shipped"),
        ({"private-text": 1}, "deploy: Value error, unknown key at position "),
        ({"health": {"private-text": 1}}, "deploy.health: Value error, unknown key at position 0"),
        ({"release": {"version": "1", "lock_sha256": "private-text"}}, "deploy.release.lock_sha256: "),
        ({"git": GIT_ERROR}, "CommandFailed at host_release.py:"),
        ({"alarm": "private-text"}, "MetricName: not "),
    ],
    ids=lambda value: str(value)[:40],
)
def test_a_failure_is_reported_by_its_place_and_never_by_what_the_configuration_or_a_command_says(
    host: Host,
    aws: Aws,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    change: dict[str, Any],
    clue: str,
) -> None:
    """Through the command, the real `run_command` and the real publisher: the record, stdout and
    stderr hold a section, a position and an exit status."""
    host.block |= {"workers": [], "enable": [TIMER], "health": {"seconds": 1}}
    host.unit_content[WORKER] = "[Service]\n"
    host.failing = "private-"
    running = host.write(tmp_path / "bootstrap")
    git, alarm = change.pop("git", None), change.pop("alarm", None)
    if unit := change.pop("unit", None):
        host.unit_content[unit] = f"[Timer]\n{INSTALL}"
    host.block |= change

    def run(argv: Sequence[str]) -> str:
        if "fetch" in argv and git:
            return host_release.run_command(["sh", "-c", 'echo "$0"; echo "$0" >&2; exit 128', git])
        if argv[-1] == "check":  # the release's own, as it runs there
            return host_release.run_command([sys.executable, "-m", "nousergon_lib.host_deploy", *argv[-3:]])
        return host.run(argv)

    real = host_release.Deployer
    monkeypatch.setattr(
        host_release, "Deployer", lambda spec: real(spec, run=run, units_dir=host.units, sleep=lambda _: None)
    )
    if alarm:
        _ = (tmp_path / "alarm.json").write_text(json.dumps({"MetricName": alarm, "AlarmActions": [alarm, None]}))
        assert host_deploy.main(["--config", str(running), "contract", "--alarm", str(tmp_path / "alarm.json")]) == 1
    else:
        assert host_deploy.main(["--config", str(running), "deploy"]) == 1
        assert (aws.stored, aws.metric) == (["error"], [0])
        changed = host.write(tmp_path / "changed")
        _ = host_deploy.main(["--config", str(changed), "check"])
    output = "".join([*capfd.readouterr(), *aws.bodies])
    assert clue in output and ("exited 128" in output) == bool(git)
    assert "private" not in output and "https://" not in output and "/python" not in output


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
        ({"root": "/opt/an example"}, "deploy.root: "),
        ({"product": "example%n"}, "deploy.product: "),
        ({"enable": ["example-slot@%x.timer"], "template": f"[Timer]\n{INSTALL}"}, "enable[0] is not a name"),
        ({"lock_path": "../host.lock"}, "lock_path must"),
        ({"lock_path": None}, "one lock source"),
        ({"source": {"repository": "example/host-config", "config": "../example/config.yaml"}}, "own folder"),
        ({"source": {"repository": "example/host-config", "config": "config.yaml"}}, "own folder"),
    ],
)
def test_a_section_that_would_fail_during_activation_is_refused_by_check(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str], change: dict[str, Any], reason: str
) -> None:
    if template := change.pop("template", None):
        host.unit_content["example-slot@.timer"] = template
    host.block |= change
    assert reason in refused(host.write(tmp_path / "product"), capsys)


@pytest.mark.parametrize(
    ("stated", "fetched_from"),
    [
        ({}, host_release.GITHUB_RELEASE_URL_TEMPLATE),
        ({"release_url_template": "https://releases.invalid/{asset}"}, "https://releases.invalid/{asset}"),
    ],
)
def test_a_release_asset_section_passes_check_with_or_without_a_url_template_and_its_pin_keeps_the_address(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str], stated: dict[str, str], fetched_from: str
) -> None:
    """Host configurations that still name `release_url_template` keep deploying, and one that
    leaves it out fetches from where the release channel publishes."""
    host.block |= {"lock_path": None, "package": "example", "lock_asset": "example-host.lock", **stated}
    config = host.write(tmp_path / "product")
    assert host_deploy.main(["--config", str(config), "check"]) == 0, capsys.readouterr().err
    assert host_deploy.spec(host_deploy.load(config)).load_pin(config).release_url_template == fetched_from


@pytest.mark.parametrize(
    "setting",
    ["Alias=%p-alias.timer", "Alias \\\n# note\n = other.timer", "Also=other.timer"],
)
def test_a_unit_that_would_install_or_enable_other_names_is_refused_however_it_is_written(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str], setting: str
) -> None:
    """`Alias=%p-alias.timer` was looked up as written, and systemd installed what it expands to."""
    host.unit_content[TIMER] = f"[Timer]\n# Alias=\n{INSTALL}{setting}\n"
    key = "Also" if "Also" in setting else "Alias"
    assert f"has {key}= on line 5" in refused(host.write(tmp_path / "product"), capsys)


def test_a_shipped_explicit_instance_is_refused(host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """It takes an instance away from another owner's template, whose name is not looked up."""
    host.unit_content["example-slot@main.service"] = "[Service]\n"
    assert "is an explicit instance" in refused(host.write(tmp_path / "product"), capsys)


@pytest.mark.parametrize("name", ["example.service.d", "notes.txt"])
def test_a_units_folder_with_anything_but_unit_files_is_refused_by_check(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    config = host.write(tmp_path / "product")
    assert host_deploy.main(["--config", str(config), "check"]) == 0
    _ = capsys.readouterr()
    (config.parent / "units" / name).mkdir()
    assert "is not a unit file" in refused(config, capsys)
