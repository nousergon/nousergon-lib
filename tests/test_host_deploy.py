"""A product deploys from its `deploy:` section and static units, with no product code."""

import hashlib
import json
import os
import re
import shutil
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
            host_deploy.spec(running),
            run=self.run,
            units_dir=self.units,
            sleep=self.slept.append,
            clock=lambda: sum(self.slept),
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


@pytest.mark.parametrize("limit", [12.5, 20])
def test_a_slow_start_within_its_limit_is_not_rolled_back(
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    limit: float,
) -> None:
    """Three probes fail, then the release is ready well inside its limit: it must not be rolled back."""
    host.block["health"] = {"seconds": limit, "soak_seconds": 2, "report": ["report"]}
    running = host_deploy.load(host.write(tmp_path / "bootstrap"))
    run, attempts = host.run, []

    def slow(argv: Sequence[str]) -> str:
        if "report" in argv:
            attempts.append(sum(host.slept))
            if len(attempts) <= 3:
                raise host_release.CommandFailed(1)
        return run(argv)

    monkeypatch.setattr(host, "run", slow)
    assert host.deploy(running) == "ok"
    ready = min(15, limit)
    assert host.slept == [5, 5, ready - 10, 2]
    # Reconciliation observes the live release once more after the soak.
    assert attempts == [0, 5, 10, ready, ready + 2, ready + 2]
    assert (host.root / "current").resolve().name == host.tree
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    activated = next(record for record in records if record["step"] == "activate")
    assert activated["outcome"] == "ok"
    assert activated["ready_after_seconds"] == round(ready, 1)
    assert activated["ready_limit_seconds"] == limit


def test_a_release_that_is_never_ready_is_rolled_back_at_its_limit(
    host: Host, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The last probe is at the deadline itself, and not a moment later; the old release is live again."""
    running = host_deploy.load(host.write(tmp_path / "bootstrap"))
    assert host.deploy(running) == "ok"
    old = (host.root / "current").resolve()
    host.slept.clear()
    _ = capsys.readouterr()
    host.tree = "b" * 40
    host.block["health"] = {"seconds": 12, "soak_seconds": 2, "report": ["report"]}
    run, attempts = host.run, []

    def never(argv: Sequence[str]) -> str:
        if "report" in argv and (host.root / "current").resolve().name == host.tree:
            attempts.append(sum(host.slept))
            raise host_release.CommandFailed(1)
        return run(argv)

    monkeypatch.setattr(host, "run", never)
    assert host.deploy(running) == "error"
    assert attempts == [0, 5, 10, 12]
    assert host.slept == [5, 5, 2, 1]  # 2 to the deadline; the old release keeps its own soak of 1
    assert (host.root / "current").resolve() == old
    assert host.systemd.active == {WORKER, TIMER}
    assert (host.root / "releases" / host.tree / ".held").exists()
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    failed = next(record for record in records if record["step"] == "activate")
    assert failed["outcome"] == "failed" and failed["reason"] == "health: report exited 1"


def test_a_worker_that_restarts_while_soaking_is_rolled_back(
    host: Host, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    running = host_deploy.load(host.write(tmp_path / "bootstrap"))
    assert host.deploy(running) == "ok"
    old = (host.root / "current").resolve()
    host.tree = "b" * 40
    run, attempts = host.run, []

    def restarted(argv: Sequence[str]) -> str:
        if "report" in argv and (host.root / "current").resolve().name == host.tree:
            attempts.append(1)
            if len(attempts) == 1:
                host.systemd.start(WORKER)  # same program, a new invocation after the first observation
        return run(argv)

    monkeypatch.setattr(host, "run", restarted)
    assert host.deploy(running) == "error"
    assert (host.root / "current").resolve() == old
    assert host.systemd.active == {WORKER, TIMER}
    assert (host.root / "releases" / host.tree / ".held").exists()
    assert "a worker restarted or a link changed during the health window" in capsys.readouterr().out


def test_a_configuration_without_soak_seconds_keeps_its_window(host: Host, tmp_path: Path) -> None:
    running = host_deploy.load(host.write(tmp_path / "bootstrap"))
    assert running.health.soak_seconds is None
    assert host.deploy(running) == "ok"
    assert host.slept == [running.health.seconds]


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
    assert host.slept == [1, 2]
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


def test_a_release_whose_credential_helper_cannot_sign_is_refused_by_check(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host lock without `nousergon-lib[github-app]` failed every fetch of a private source
    with `mint_failed` (console v0.1.0.post9): check now runs the helper's signing step."""
    host.block["credentials"] = {"ssm_prefix": "/example/app/", "region": "example-region"}
    config = host.write(tmp_path / "product")
    assert host_deploy.main(["--config", str(config), "check"]) == 0, capsys.readouterr().err
    _ = capsys.readouterr()
    monkeypatch.setitem(sys.modules, "jwt", None)  # what `import jwt` meets in that release
    assert "nousergon-lib[github-app]" in refused(config, capsys)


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
        host_release,
        "Deployer",
        lambda spec: real(
            spec, run=run, units_dir=host.units, sleep=host.slept.append, clock=lambda: sum(host.slept)
        ),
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
        ({"qualify_changes": 1}, "qualify_changes counts"),
        ({"workers": [], "enable": [TIMER], "health": {"seconds": -5}}, "greater than 0"),
        ({"workers": [], "enable": [TIMER], "health": {"seconds": 0}}, "greater than 0"),
        ({"workers": [], "enable": [TIMER], "health": {"seconds": float("nan")}}, "health.seconds"),
        ({"workers": [], "enable": [TIMER], "health": {"soak_seconds": 0}}, "greater than 0"),
        ({"workers": [], "enable": [TIMER], "health": {"soak_seconds": -1}}, "greater than 0"),
        ({"workers": [], "enable": [TIMER], "health": {"soak_seconds": 901}}, "less than or equal to 900"),
        (
            {"workers": [], "enable": [TIMER], "health": {"soak_seconds": float("nan")}},
            "health.soak_seconds",
        ),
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


@pytest.fixture
def on_host(host: Host, monkeypatch: pytest.MonkeyPatch) -> Host:
    """The command line of `host_deploy` acts on the fake host."""
    real = host_release.Deployer

    def deployer(spec: host_release.ReleaseSpec) -> host_release.Deployer:
        return real(spec, run=host.run, units_dir=host.units, sleep=host.slept.append, clock=lambda: sum(host.slept))

    monkeypatch.setattr(host_release, "Deployer", deployer)
    monkeypatch.setattr(host_deploy, "Deployer", deployer)
    return host


def deploy_missing(host: Host, tmp_path: Path, *arguments: str) -> int:
    """One run over a list that also names a product whose file is missing, first."""
    host.calls.clear()
    _ = host.write(tmp_path / "checkout/example")
    listed = tmp_path / "products.yaml"
    _ = listed.write_text(yaml.safe_dump({"products": ["absent/config.yaml", "example/config.yaml"]}))
    argv = ["--config", str(listed), "deploy-missing", "--repository", str(tmp_path / "checkout"), *arguments]
    return host_deploy.main(argv)


def test_a_missing_product_is_installed_once_and_a_failed_one_neither_stops_the_others_nor_passes(
    on_host: Host,
    tmp_path: Path,
    aws: Aws,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert deploy_missing(on_host, tmp_path) == 1
    assert on_host.systemd.active == {WORKER, TIMER} and aws.stored == ["ok"]
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {"ok": False, "failed": ["absent/config.yaml"]}
    on_host.block["key_of_a_newer_version"] = 1
    assert (deploy_missing(on_host, tmp_path), on_host.calls) == (1, [])  # its own timer deploys it from here
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["failed"] == ["absent/config.yaml"]


def test_a_first_install_that_failed_is_tried_again_and_a_held_upgrade_is_not(
    on_host: Host,
    tmp_path: Path,
    aws: Aws,  # noqa: F811
) -> None:
    on_host.failing = "/config/probe"
    _ = deploy_missing(on_host, tmp_path)
    assert aws.stored == ["error"] and not on_host.systemd.active
    on_host.failing = ""
    _ = deploy_missing(on_host, tmp_path)
    assert aws.stored[-1] == "ok" and on_host.systemd.active == {WORKER, TIMER}
    held = on_host.root / "releases" / ("b" * 40) / ".held"
    held.parent.mkdir()
    held.touch()
    _ = deploy_missing(on_host, tmp_path)
    assert held.exists()


def test_a_staged_product_and_a_stopped_first_install_are_deployed_again(
    on_host: Host,
    tmp_path: Path,
    aws: Aws,  # noqa: F811
) -> None:
    """Neither has a timer of its own that would."""
    on_host.block["release"]["staged"] = True
    _ = deploy_missing(on_host, tmp_path)
    assert (on_host.root / "current").is_symlink() and not on_host.systemd.active
    on_host.block["release"]["staged"], on_host.tree = False, "b" * 40
    _ = deploy_missing(on_host, tmp_path)
    assert on_host.systemd.active == {WORKER, TIMER}
    current = (on_host.root / "current").resolve()
    host_release.Activation(current, None, None, "").write(on_host.root)
    _ = deploy_missing(on_host, tmp_path)
    assert on_host.calls and not host_release.Activation.path(on_host.root).exists()
    assert aws.stored == ["ok"] * 3


@pytest.mark.parametrize("machine", ["the candidate", "", None], ids=["same id", "empty id", "unreadable id"])
def test_a_candidate_never_acts_as_the_real_host_until_its_disk_is_on_another_machine(
    on_host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    aws: Aws,  # noqa: F811
    machine: str | None,
) -> None:
    """Two hosts running one product's jobs, a migration of the live database, or a metric that says the
    real host deployed, are each harm that a rebuild test must not do."""
    marker, machine_id = tmp_path / "candidate", tmp_path / "instance-id"
    _ = marker.write_text("the candidate\n")
    monkeypatch.setattr(host_deploy, "MACHINE_ID", machine_id)
    if machine is not None:
        _ = machine_id.write_text(machine)
    on_host.block |= {"qualify": [["looks"], ["migrates"]], "qualify_changes": 1}
    assert deploy_missing(on_host, tmp_path, "--candidate", str(marker)) == 1
    calls = "\n".join(on_host.calls)
    assert "looks" in calls and "migrates" not in calls and "systemctl" not in calls
    assert not list(on_host.units.iterdir()) and not (on_host.root / "current").exists()
    assert (aws.stored, aws.metric) == ([], [])
    changes = {key: on_host.block.pop(key) for key in ("qualify", "qualify_changes")}
    config = on_host.write(tmp_path / "bootstrap")  # what runs says nothing of a migration; the release it fetches does
    on_host.block |= changes
    assert host_deploy.main(["--config", str(config), "deploy", "--candidate", str(marker)]) == 1
    assert not on_host.systemd.active and not any("migrates" in call for call in on_host.calls)
    del on_host.block["qualify_changes"], on_host.block["qualify"]
    on_host.tree = "c" * 40
    config = on_host.write(tmp_path / "bootstrap")
    assert host_deploy.main(["--config", str(config), "deploy", "--candidate", str(marker)]) == 0
    assert on_host.systemd.active == {WORKER, TIMER} and (aws.stored, aws.metric) == ([], [])

    on_host.block |= {"qualify": [["looks"], ["migrates"]], "qualify_changes": 1}
    config = on_host.write(tmp_path / "bootstrap")
    _ = machine_id.write_text("the real host")
    on_host.tree = "b" * 40
    assert host_deploy.main(["--config", str(config), "deploy", "--candidate", str(marker)]) == 0
    assert any("migrates" in call for call in on_host.calls) and aws.stored == ["ok"]


def test_a_failed_rehearsal_fails_the_run(on_host: Host, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "candidate"
    _ = marker.write_text("the candidate")
    monkeypatch.setattr(host_deploy, "MACHINE_ID", marker)
    _ = on_host.write(tmp_path / "checkout/example")
    listed = tmp_path / "products.yaml"
    _ = listed.write_text("products: [example/config.yaml]")
    argv = ["--config", str(listed), "deploy-missing", "--repository", str(tmp_path / "checkout")]
    assert host_deploy.main([*argv, "--candidate", str(marker)]) == 0
    on_host.failing = "setpriv"
    assert host_deploy.main([*argv, "--candidate", str(marker)]) == 1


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


@pytest.mark.parametrize("name", ["example.service.d", "notes.txt", "example.slice", "example.mount"])
def test_a_units_folder_with_anything_but_supported_unit_files_is_refused_by_check(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    config = host.write(tmp_path / "product")
    assert host_deploy.main(["--config", str(config), "check"]) == 0
    _ = capsys.readouterr()
    (config.parent / "units" / name).mkdir()
    assert "is not a unit file" in refused(config, capsys)


OWN_DEPLOY = {"release": {"version": "2.0", "lock_sha256": hashlib.sha256(LOCK).hexdigest()}, "unknown_here": 1}
OWN_CHECK = {
    "own_deployer": {
        "package": "own",
        "lock_path": "own/host.lock",
        "render": ["{release}/venv/bin/own", "render", "{units}"],
    },
    "commands": [["{release}/venv/bin/own", "check", "{config}", "{repository}/own/config.yaml"]],
    "expected_units": True,
}

ALARM = {
    "MetricName": "example_deploy_ok",
    "Namespace": "Example/Infra",
    "Period": 7200,
    "EvaluationPeriods": 1,
    "TreatMissingData": "breaching",
    "Statistic": "Minimum",
    "ComparisonOperator": "LessThanThreshold",
    "Threshold": 1,
    "ActionsEnabled": True,
    "AlarmActions": ["example-alerts-topic"],
}
STAGED_PLACEHOLDER = {"release": {"version": "0.0.0", "lock_sha256": "0" * 64, "staged": True}}


SITE = """\
server {
    listen 443 ssl;
    listen [::]:80;
    listen 8443;
    access_log /var/log/nginx/site.log vhost;
    ssl_certificate     /etc/ssl/certs/origin.pem;
    ssl_certificate_key /etc/ssl/private/origin.key;
    location / { proxy_pass https://127.0.0.1; proxy_ssl_trusted_certificate /etc/pki/bundle.crt return 301 https://$host/x; }
}
"""


class Repository:
    """A Git repository with a product of this module's, one that deploys itself and one that waits for a release."""

    def __init__(self, host: Host, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.host, self.root = host, tmp_path / "repository"
        self.calls: list[str] = []
        self.unit_line: str = ""
        host.block["package"] = "example"
        self.put(
            "repository.yaml",
            {
                "allowed_files": ["*.yaml", "*.lock", "*.json", "*.service", "*.timer"],
                "refusal": "configuration only",
                "warn_file_lines": 40,
            },
        )
        _ = host.write(self.root / "example")
        self.put("own/config.yaml", {"deploy": OWN_DEPLOY})
        self.put("own/check.yaml", OWN_CHECK)
        self.put("own/host.lock", LOCK.decode())
        self.put("own/expected-units/own.service", "# written by hand\n[Service]\n")
        waiting = host.block | {
            "release": {"version": "0.0.0", "lock_sha256": "0" * 64, "staged": True},
            "source": {"repository": "example/host-config", "config": "waiting/config.yaml"},
            "render": ["render"],
        }
        self.put("waiting/config.yaml", {"deploy": waiting})
        self.put("waiting/check.yaml", {"first_release": True})
        self.put("example/deploy-alarm.json", json.dumps(ALARM))
        signals = {name: {"status": "emitted"} for name in ("execution", "cost", "resource", "data", "outcome")}
        text = ("authority_tier", "log_location", "alert_channel", "severity_source", "console_surface", "retention")
        self.put(
            "example/observability.d/example.yaml",
            {
                "component_id": "example",
                "owning_repo": "example",
                "substrate": "shared-box",
                "origin": "systemd:example",
                "owner": "example",
                "lifecycle": "in-service",
                "signals": signals,
                **dict.fromkeys(text, "stated"),
            },
        )
        monkeypatch.setattr(host_deploy, "run_command", self.run)

    def put(self, name: str, body: object) -> None:
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        _ = (self.root / name).write_text(body if isinstance(body, str) else yaml.safe_dump(body))

    def run(self, argv: Sequence[str], *, show_failure: bool = False) -> str:
        """Fakes only what a release's virtualenv would do; the module runs its own commands itself."""
        self.calls.append(" ".join(argv))
        if argv[0] == "git":
            return host_release.run_command(argv)
        if "nousergon_lib.host_deploy" in argv:
            return host_release.run_command([sys.executable, *argv[1:]], show_failure=show_failure)
        if argv[1:3] == ["-m", "venv"]:
            (Path(argv[3]) / "bin").mkdir(parents=True)
        elif "render" in argv:
            Path(argv[-1]).mkdir()
            _ = (Path(argv[-1]) / "own.service").write_text("# rendered\n[Service]\n" + self.unit_line)
        elif "-c" in argv:
            return {"example": "1.0", "own": "2.0"}[argv[-1]]
        elif self.host.failing and self.host.failing in argv:
            raise host_release.CommandFailed(3)
        return ""

    def check(self) -> int:
        for argv in (["init", "--quiet"], ["add", "--all"]):
            _ = host_release.run_command(["git", "-C", str(self.root), *argv])
        return host_deploy.main(["--config", str(self.root / "repository.yaml"), "check-repository"])


@pytest.fixture
def repository(host: Host, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repository:
    return Repository(host, tmp_path, monkeypatch)


def _write_deploy_service(repository: Repository, home: str, protect: str) -> None:
    host = repository.host
    host.block["home"] = home
    config = host.root / "current/config/config.yaml"
    host.unit_content["example-deploy.service"] = (
        "[Service]\nType=oneshot\n"
        f"ExecStart=/usr/bin/python3 -I -m nousergon_lib.host_deploy --config {config} deploy\n{protect}"
    )
    _ = host.write(repository.root / "example")


@pytest.mark.parametrize("home, value", [("/home/x", "yes"), ("/root", "true"), ("/run/user/1", "tmpfs"),
                                         ("/home", "on"), ("/root/x", "1")])
def test_a_home_that_the_deploy_unit_hides_is_refused(
    repository: Repository, capsys: pytest.CaptureFixture[str], home: str, value: str,
) -> None:
    _write_deploy_service(repository, home, f"ProtectHome={value}\n")
    assert repository.check() == 1
    output = capsys.readouterr().err
    assert home in output and "the deploy unit hides this home from its own commands" in output


@pytest.mark.parametrize("home, protect", [("/", "ProtectHome=yes\n"), ("/opt/x", "ProtectHome=yes\n"),
                                           ("/home/x", ""), ("/home-sibling", "ProtectHome=yes\n")])
def test_a_home_that_the_deploy_unit_can_see_passes(repository: Repository, home: str, protect: str) -> None:
    _write_deploy_service(repository, home, protect)
    assert repository.check() == 0


def test_a_long_file_is_named_but_never_blocks_a_merge(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.put("example/long.yaml", "# line\n" * 41)
    repository.put("example/other.lock", "# line\n" * 41)
    assert repository.check() == 0
    out = capsys.readouterr().out
    assert [line for line in out.splitlines() if "::warning::" in line] == [
        "::warning::example/long.yaml has 41 lines, over 40"
    ]
    assert json.loads(out.splitlines()[-1]) == {"ok": True, "products": 2, "registries": 1}


@pytest.mark.parametrize(
    ("files", "block", "reason"),
    [
        ({"tools/run.py": "x = 1\n"}, {}, "tools/run.py: configuration only"),
        ({"own/config.yaml": None}, {}, "own: FileNotFoundError at "),
        ({"example/config.yaml": "deplyo: {}\n"}, {}, "example: the configuration has no deploy section"),
        ({}, {"release": {"version": "1.0", "lock_sha256": "0" * 64}}, "example: the lock does not match"),
        ({}, {"release": {"version": "0.0.0", "lock_sha256": "0" * 64}}, "example: deploy.release is 0.0.0"),
        ({}, {"release": {"version": "1.1", "lock_sha256": hashlib.sha256(LOCK).hexdigest()}}, "another version"),
        ({}, {"package": ""}, "example: deploy.package is missing"),
        ({}, {"source": {"repository": "example/host-config", "config": "own/config.yaml"}}, "names another file"),
        ({}, {"key_of_no_version": 1}, "example: host_deploy check exited 1"),
        ({"example/deploy-alarm.json": "{}"}, {}, "example: deploy-alarm.json exited 1"),
        ({"example/deploy-alarm.json": None}, {}, "example: deploy-alarm.json exited 1"),
        ({}, STAGED_PLACEHOLDER, "example: deploy.release is 0.0.0 exactly while"),
        ({"example/check.yaml": {"first_release": True}}, {}, "example: deploy.release is 0.0.0 exactly while"),
        ({"own/expected-units/own.service": None}, {}, "own: expected-units/ exists exactly when"),
        ({"example/expected-units/a.service": "[Service]\n"}, {}, "example: expected-units/ exists exactly when"),
        ({"own/check.yaml": {**OWN_CHECK, "comands": []}}, {}, "own: check.yaml: Value error, unknown key"),
        ({"own/expected-units/own.service": "[Service]\nNice=1\n"}, {}, "own: the rendered units differ"),
        ({"example/observability.d/example.yaml": "component_id: example\n"}, {}, "observability.d/example.yaml: "),
        ({"example/observability.d/example.yaml": None}, {}, "no component was checked"),
        (
            dict.fromkeys(("example/config.yaml", "example/deploy-alarm.json", "own/config.yaml", "own/check.yaml")),
            {},
            "no product was checked",
        ),
    ],
    ids=lambda value: str(value)[:50],
)
def test_a_fault_in_one_product_or_nothing_to_check_fails_and_the_others_are_still_checked(
    repository: Repository,
    capsys: pytest.CaptureFixture[str],
    files: dict[str, object],
    block: dict[str, object],
    reason: str,
) -> None:
    repository.host.block |= block
    _ = repository.host.write(repository.root / "example")
    for name, body in files.items():
        (repository.root / name).unlink(missing_ok=True)
        if body is not None:
            repository.put(name, body)
    assert repository.check() == 1
    out, err = capsys.readouterr()
    assert reason in err
    assert json.loads(out.splitlines()[-1])["ok"] is False and '"product": "waiting", "ok": true' in out


def test_a_broken_site_or_first_boot_file_fails_before_it_can_merge(
    repository: Repository, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings: dict[str, list[str]] = yaml.safe_load((repository.root / "repository.yaml").read_text())
    settings["allowed_files"].append("*.conf")
    repository.put(
        "repository.yaml", {**settings, "nginx_sites": ["*/first.conf", "*/site.conf"], "first_boot": ["*/boot.yaml"]}
    )
    repository.put("example/first.conf", "log_format vhost '$host';\ninclude /opt/other/site.conf;\n")
    repository.put("example/site.conf", SITE)
    repository.put("example/boot.yaml", 'write_files: [{path: /a, content: "${base64encode(config)}"}]\n')
    given: dict[str, str] = {}

    def run(argv: Sequence[str], *, show_failure: bool = False) -> str:
        if argv[0] == "openssl":
            key = Path(argv[argv.index("-keyout") + 1])
            _ = key.write_text("key\n"), Path(f"{key}.crt").write_text("certificate\n")
        elif argv[0] in ("nginx", "cloud-init"):
            main = Path(argv[-1])
            given[argv[0]] = main.read_text() + "".join(p.read_text() for p in sorted(main.parent.glob("*+*.conf")))
            if argv[0] in failing:
                raise host_release.CommandFailed(1)
            return "Valid schema"
        else:
            return repository.run(argv, show_failure=show_failure)
        return ""

    def find(name: str) -> str | None:
        return name if name in installed else None

    failing: list[str] = []
    installed = ["nginx", "cloud-init"]
    monkeypatch.setattr(host_deploy, "run_command", run)
    monkeypatch.setattr(shutil, "which", find)
    monkeypatch.setenv("CI", "true")
    assert repository.check() == 0
    nginx = given["nginx"]
    assert nginx.index("first.conf") < nginx.index("site.conf")
    # What only the host has is replaced: no path of its own, and no port that needs root.
    assert not [path for path in ("/etc/", "/var/log/", "/opt/") if path in nginx.replace(str(repository.root), "")]
    assert "listen 20443 ssl;" in nginx and "listen [::]:20080;" in nginx and "listen 8443;" in nginx
    # The missing semicolon in SITE is still missing, so nginx refuses it.
    assert re.search(r"certificate\.pem return 301 https://\$host/x;", nginx)
    assert "include /dev/null;" in nginx
    assert 'content: "x"' in given["cloud-init"]

    for program, setting in (("nginx", "nginx_sites"), ("cloud-init", "first_boot")):
        failing[:] = [program]
        assert repository.check() == 1
        err = capsys.readouterr().err
        assert err.startswith(f"{setting}: ") and "exited 1" in err
    failing.clear()
    installed.clear()
    assert repository.check() == 1  # CI never passes files that nothing looked at
    assert "nginx_sites: nginx is not installed" in capsys.readouterr().err
    monkeypatch.delenv("CI")
    assert repository.check() == 0
    assert "::warning::nginx is not installed here" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("files", "retired_uses", "reason"),
    [
        (
            {"example/settings.yaml": "a: 1\npath: /srv/old-home/x\n"},
            {},
            "example/settings.yaml:2: uses old-home, which is retired",
        ),
        ({"example/settings.yaml": "# /srv/old-home/x\na: 1  # was old-home\n"}, {}, None),
        (
            {
                "example/settings.yaml": (
                    "a: old-home-I12\nb: old-home-PR12\nc: old-home#12\n"
                    "d: https://github.com/example/old-home/issues/12\n"
                )
            },
            {},
            None,
        ),
        ({"example/settings.yaml": "a: old-home-2\nb: my-old-home\n"}, {}, None),
        (
            {
                "example/observability.d/example.yaml": {
                    "component_id": "example",
                    "owning_repo": "example",
                    "substrate": "shared-box",
                    "origin": "systemd:example",
                    "owner": "example",
                    "lifecycle": "in-service",
                    "signals": {
                        name: {"status": "emitted"} for name in ("execution", "cost", "resource", "data", "outcome")
                    },
                    **dict.fromkeys(
                        (
                            "authority_tier",
                            "log_location",
                            "alert_channel",
                            "severity_source",
                            "console_surface",
                            "retention",
                        ),
                        "stated",
                    ),
                    "log_location": "/srv/old-home/x",
                }
            },
            {},
            None,
        ),
        ({"example/settings.yaml": "path: /srv/old-home/x\n"}, {"example/settings.yaml": "until it moves"}, None),
        ({"example/settings.yaml": "path: /srv/old-home/x\n"}, {"example": "until it moves"}, None),
        (
            {},
            {"example/settings.yaml": "until it moves"},
            "retired_uses: example/settings.yaml allowed nothing; remove it",
        ),
    ],
    ids=[
        "retired-path-is-not-accepted",
        "comments-are-not-uses",
        "references-are-not-uses",
        "longer-names-are-not-uses",
        "registry-rows-are-not-scanned",
        "file-allowance-is-not-refused",
        "folder-allowance-is-not-refused",
        "stale-allowance-is-not-accepted",
    ],
)
def test_a_tracked_file_that_still_names_a_retired_repository_is_refused(
    repository: Repository,
    capsys: pytest.CaptureFixture[str],
    files: dict[str, object],
    retired_uses: dict[str, str],
    reason: str | None,
) -> None:
    repository.put(
        "repository.yaml",
        {
            "allowed_files": ["*.yaml", "*.lock", "*.json", "*.service", "*.timer"],
            "refusal": "configuration only",
            "warn_file_lines": 40,
            "retired_repositories": ["old-home"],
            "retired_uses": retired_uses,
        },
    )
    for name, body in files.items():
        repository.put(name, body)
    code = repository.check()
    err = capsys.readouterr().err
    if reason is None:
        assert code == 0, err
    else:
        assert code == 1
        assert reason in err


@pytest.mark.parametrize(
    ("files", "unit_line", "retired_uses", "reason"),
    [
        ({}, "Environment=DATA=/srv/old-home/x\n", {}, "own: own.service: uses old-home, which is retired"),
        (
            {"own/check.yaml": {**OWN_CHECK, "expected_units": False}, "own/expected-units/own.service": None},
            "Environment=DATA=/srv/old-home/x\n",
            {"own": "until it moves"},
            None,
        ),
        ({}, "", {"own": "until it moves"}, "retired_uses: own allowed nothing; remove it"),
        ({}, "# was /srv/old-home/x\n", {}, None),
    ],
    ids=[
        "rendered-retired-use-is-not-hidden-by-expected-units-mismatch",
        "rendered-use-allowance-is-not-stale",
        "unused-product-allowance-is-not-accepted",
        "rendered-comments-are-not-uses",
    ],
)
def test_a_rendered_unit_that_names_a_retired_repository_is_refused(
    repository: Repository,
    capsys: pytest.CaptureFixture[str],
    files: dict[str, object],
    unit_line: str,
    retired_uses: dict[str, str],
    reason: str | None,
) -> None:
    repository.put(
        "repository.yaml",
        {
            "allowed_files": ["*.yaml", "*.lock", "*.json", "*.service", "*.timer"],
            "refusal": "configuration only",
            "warn_file_lines": 40,
            "retired_repositories": ["old-home"],
            "retired_uses": retired_uses,
        },
    )
    repository.unit_line = unit_line
    for name, body in files.items():
        (repository.root / name).unlink(missing_ok=True)
        if body is not None:
            repository.put(name, body)
    code = repository.check()
    err = capsys.readouterr().err
    if reason is None:
        assert code == 0, err
    else:
        assert code == 1
        assert reason in err


def test_a_products_own_failed_check_is_reported_and_not_passed_over(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.host.failing = "check"
    assert repository.check() == 1
    assert "own: check.yaml: commands[0] exited 3" in capsys.readouterr().err


def test_a_live_product_is_not_taken_off_by_a_staged_pin(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    """A staged release installs no unit, so `staged: true` copied into a live product's config would
    remove its units at the next deploy: a live product keeps its alarm, a staged one has none."""
    repository.host.block["release"]["staged"] = True
    _ = repository.host.write(repository.root / "example")
    assert repository.check() == 1
    assert (
        "example: a staged product has no deploy-alarm.json: delete it, or set staged to false"
        in capsys.readouterr().err
    )
    (repository.root / "example/deploy-alarm.json").unlink()
    _ = capsys.readouterr()
    assert repository.check() == 0


def test_a_lock_that_is_not_the_pinned_one_is_never_installed(repository: Repository) -> None:
    repository.put("own/host.lock", "other")
    _ = (repository.root / "example/host.lock").write_text("other")
    assert repository.check() == 1
    assert not [call for call in repository.calls if " -m venv " in call or " install " in call]
