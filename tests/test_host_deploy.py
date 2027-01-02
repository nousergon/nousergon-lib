"""A product deploys from its `deploy:` section and static units, with no product code."""

import hashlib
import json
import os
import re
import shutil
import sys
from collections.abc import Sequence
from datetime import datetime, timezone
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
        #: The readiness report exits 1, printing what is not ready.
        self.not_ready = False
        self.tree = "a" * 40
        #: The version that the lock installs; empty: the one that the configuration names.
        self.installs = ""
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
        block = {key: value for key, value in self.block.items() if key != "release"}
        line = f"  release: {json.dumps(self.block['release'])}\n"  # one JSON object, as `choose` needs it
        _ = config.write_text(yaml.safe_dump({"product_settings": {"any": 1}, "deploy": block}, sort_keys=False) + line)
        return config

    def run(self, argv: Sequence[str]) -> str:
        self.calls.append(" ".join(argv))
        if self.failing and self.failing in " ".join(argv):
            raise host_release.CommandFailed(1)
        if "FETCH_HEAD" in argv:
            _ = self.write(self.root / "source/example")
        elif "rev-parse" in argv:
            return self.tree
        elif "-c" in argv and "importlib.metadata" in argv[-2]:  # what the lock has installed
            lock = (Path(argv[0]).parents[1] / "host.lock").read_bytes()
            return self.installs or (self.block["release"]["version"] if lock == LOCK else lock.decode().removeprefix("v"))
        elif "venv" in argv:  # a host builds with `-m venv`, the check with uv
            (Path(argv[-1]) / "bin").mkdir(parents=True, exist_ok=True)
        elif argv[0] == "systemctl":
            return self.systemd(*argv[1:])
        elif argv[0] == "systemd-analyze":
            return self.systemd.unit_paths()
        elif argv[0] == "timeout" and self.block.get("preflight"):  # the admission check, run for real
            return host_release.run_command(argv)
        elif "report" in argv:
            state = {"pid": 100, "release": os.path.realpath(self.root / "current/config/config.yaml")}
            if self.not_ready:
                raise host_release.CommandFailed(1, stdout=json.dumps({**state, "unstarted": ["token=hunter2"]}))
            return json.dumps(state)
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


def test_a_lock_that_installs_another_version_is_published_as_the_one_the_file_names(host: Host, tmp_path: Path) -> None:
    host.block["package"] = "example"
    running = host_deploy.load(host.write(tmp_path / "bootstrap"))
    host.installs = "0.9"
    with pytest.raises(host_release.Refused, match="installs another version"):
        _ = host.deploy(running)
    assert not (host.root / "current").exists()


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


def test_missing_unit_sources_refusal_names_deploy_unit_as_an_option(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = host.write(tmp_path / "product")
    shutil.rmtree(config.parent / "units")
    assert "provide units/, render, deploy_unit, check_unit, or timers" in refused(config, capsys)


def test_conflicting_unit_sources_refusal_says_to_remove_units_or_render(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    host.block["render"] = ["{release}/venv/bin/example", "--render", "{units}"]
    reason = refused(host.write(tmp_path / "product"), capsys)
    assert "units/ and render cannot be combined" in reason
    assert "remove one" in reason
    assert "deploy_unit, check_unit and timers are optional and can accompany either" in reason


def test_deploy_unit_writes_units_that_keep_deploying_the_product(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    host.block |= {"deploy_unit": {"memory_max": "1G"}}
    host.unit_content = {WORKER: host.unit_content[WORKER]}
    config = host.write(tmp_path / "bootstrap")
    assert host.deploy(host_deploy.load(config)) == "ok"
    assert TIMER in host.systemd.active
    service = (host.units / "example-deploy.service").read_text().splitlines()
    live = host.root / "current"
    assert (f"ExecStart={live}/venv/bin/python -I -m nousergon_lib.host_deploy"
            f" --config {live}/config/config.yaml deploy") in service
    assert {f"ReadWritePaths={host.root} /etc/systemd/system", "SuccessExitStatus=75", "MemoryMax=1G", "ProtectHome=no"} <= {*service}  # its home is /root

    _ = capsys.readouterr()
    host.unit_content[TIMER] = "[Timer]\nOnBootSec=1\n[Install]\nWantedBy=timers.target\n"
    assert "which the product also brings" in refused(host.write(config.parent), capsys)


def test_a_products_checks_run_from_the_unit_and_the_timers_that_the_section_states(host: Host, tmp_path: Path) -> None:
    host.block |= {"check_unit": {"name": "monitor", "groups": ["systemd-journal"], "notify": "ping"},
                   "credentials": {"ssm_prefix": "/example/", "region": "example-region"},
                   "timers": {"unit": "monitor@{name}.service", "at": [{"name": "cost", "when": "*-*-* 05:00:00 Europe/Paris"}, {"name": "asks", "when": "*:0/5"}]}}
    host.unit_content = {WORKER: host.unit_content[WORKER]}
    host.block["enable"] = []
    assert host.deploy(host_deploy.load(host.write(tmp_path / "bootstrap"))) == "ok"
    assert {"cost.timer", "asks.timer"} <= set(host.systemd.active)
    timer = (host.units / "cost.timer").read_text().splitlines()
    assert {"OnCalendar=*-*-* 05:00:00 Europe/Paris", "Unit=monitor@cost.service"} <= {*timer}
    unit = (host.units / "monitor@.service").read_text().splitlines()
    live = host.root / "current"
    assert {"SuccessExitStatus=3 4", "OnFailure=ping-fail@%i.service", "SupplementaryGroups=systemd-journal",
            "Environment=AWS_DEFAULT_REGION=example-region", f"EnvironmentFile={live}/config/%i.conf", "MemoryMax=320M",
            f"ExecStart={live}/venv/bin/python -I -m nousergon_lib.${{MODULE}} --publish $ARGS $DAYS"} <= {*unit}


@pytest.mark.parametrize(("section", "why"), [
    ({"check_unit": {"name": "own"}}, "deploy.check_unit writes unit 0, which the product also brings"),
    ({"timers": {"unit": "own@{name}.service", "at": [{"name": "cost", "when": "daily"}, {"name": "own", "when": "hourly"}]}}, "deploy.timers writes unit 1, which the product also brings"),
    ({"timers": {"unit": "own@{name}.service", "at": [{"name": "cost", "when": "daily"}, {"name": "cost", "when": "hourly"}]}}, "timers writes unit 1 a second time"),
    ({"deploy_unit": {}, "enable": [], "timers": {"unit": "own@{name}.service", "at": [{"name": "example-deploy", "when": "hourly"}]}},
     "timers writes unit 0 a second time"),
    ({"timers": {"unit": "own@{name}.service", "at": [{"name": "example-deploy", "when": "hourly"}]}}, "enable[0] is a timer that timers writes"),
    ({"timers": {"unit": "own@{name}.service", "at": []}}, "timers.at"),
    ({"timers": {"unit": "own@.service", "at": [{"name": "cost", "when": "hourly"}]}}, "timers.unit"),
    ({"timers": {"unit": "own@{name}.service", "at": [{"name": "cost", "when": "hourly\nUnit=other.service"}]}}, "timers.at"),
    ({"timers": {"unit": "own@{name}.service", "at": [{"name": "a/b", "when": "hourly"}]}}, "timers.at.0.name"),
    ({"check_unit": {}}, "check_unit.name"),
])
def test_a_written_unit_that_has_two_homes_or_no_sense_is_refused(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str], section: dict[str, object], why: str
) -> None:
    host.block |= section
    host.unit_content |= {"own@.service": "[Service]\nType=oneshot\n", "own.timer": f"[Timer]\nOnCalendar=hourly\n{INSTALL}"}
    assert why in refused(host.write(tmp_path / "product"), capsys)


def test_a_name_written_twice_is_refused_before_a_product_that_renders_its_units_is_built(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    host.block |= {"render": ["render", "{units}"],
                   "timers": {"unit": "a@{name}.service", "at": [{"name": "cost", "when": "daily"}] * 2}}
    config = host.write(tmp_path / "product")
    shutil.rmtree(config.parent / "units")
    assert "timers writes unit 1 a second time" in refused(config, capsys)


def test_failed_qualification_diagnostics_leak_into_the_published_failure(
    host: Host, aws: Aws, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    record = {"step": "config", "outcome": "failed", "key": "missing_key"}
    sentinel = "free-text-sentinel"
    running = host.write(tmp_path / "bootstrap")
    script = "import sys; print(sys.argv[1]); print(sys.argv[2], file=sys.stderr); sys.exit(3)"

    def run(argv: Sequence[str]) -> str:
        if argv[0] == "setpriv" and argv[-1] == "check":
            return host_release.run_command([sys.executable, "-c", script, json.dumps(record), sentinel])
        return host.run(argv)

    real = host_release.Deployer
    slept: list[float] = []
    monkeypatch.setattr(
        host_release,
        "Deployer",
        lambda spec: real(
            spec, run=run, units_dir=host.units, sleep=slept.append, clock=lambda: sum(slept)
        ),
    )
    assert host_deploy.main(["--config", str(running), "deploy"]) == 1
    out, err = capsys.readouterr()
    lines = [json.loads(line) for line in out.splitlines()]
    (reported,) = [line for line in lines if line["step"] == "qualify" and line["outcome"] == "reported"]
    assert reported == {
        "component": "example_deploy", "run_id": reported["run_id"], "step": "qualify",
        "outcome": "reported", "command": 0, "line": record,
    }
    assert reported["run_id"].startswith("example-deploy:")
    assert all("missing_key" not in json.dumps(line) for line in lines if line is not reported)
    assert sentinel not in out + err + "".join(aws.bodies)
    assert (aws.stored, aws.metric) == (["error"], [0])
    (published,) = map(json.loads, aws.bodies)
    assert published["summary"] == "deploy failed: qualification command 0 exited 3"
    assert published["findings"] == []
    assert not {"line", "structured_lines", "command", "step", "outcome", "key"} & published.keys()
    assert "missing_key" not in aws.bodies[0]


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
        ({"timers": {"unit": "a@{name}.service", "at": [{"name": "private-text/", "when": "daily"}]}}, "deploy.timers.at.0.name: "),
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
    slept: list[float] = []
    monkeypatch.setattr(
        host_release,
        "Deployer",
        lambda spec: real(
            spec, run=run, units_dir=host.units, sleep=slept.append, clock=lambda: sum(slept)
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
        ({"preflight": ["admit"]}, "set together"),
        ({"preflight_timeout_seconds": 30}, "set together"),
        ({"preflight": [], "preflight_timeout_seconds": 30}, "deploy.preflight: "),
        ({"preflight": ["admit"], "preflight_timeout_seconds": 0}, "deploy.preflight_timeout_seconds: "),
        ({"preflight": ["admit"], "preflight_timeout_seconds": 601}, "deploy.preflight_timeout_seconds: "),
        ({"reload": {"check": [], "seconds": 30}}, "deploy.reload.check: "),
        ({"reload": {"check": ["may"], "seconds": 3601}}, "deploy.reload.seconds: "),
        ({"reload": {"check": ["may"], "seconds": 29}}, "deploy.reload.seconds: "),
        (
            {"reload": {"check": ["may"]}, "workers": [], "enable": [TIMER], "health": {"seconds": 1}},
            "reload requires health.report",
        ),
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
        return real(
            spec, run=host.run, units_dir=host.units, sleep=host.slept.append, clock=lambda: sum(host.slept)
        )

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


def test_an_unchanged_deploy_keeps_the_activation_time_and_a_rollback_dates_the_return(
    on_host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    aws: Aws,  # noqa: F811
) -> None:
    point = host_release.point
    current = on_host.root / "current"

    def timed_point(link: Path, target: Path | None) -> None:
        point(link, target)
        if link == current and target:
            os.utime(link, (now.timestamp(), now.timestamp()), follow_symlinks=False)

    monkeypatch.setattr(host_release, "point", timed_point)
    on_host.block["package"] = "example-wheel"
    on_host.block["release"]["version"] = "4"
    config = on_host.write(tmp_path / "bootstrap")
    argv = ["--config", str(config), "deploy"]
    now = datetime(2026, 1, 1, 11, 0, tzinfo=timezone.utc)
    assert host_deploy.main(argv) == 0

    on_host.tree = "b" * 40
    on_host.block["release"]["version"] = "5"
    on_host.block["health"]["watch_seconds"] = 3600
    now = now.replace(hour=12)
    assert host_deploy.main(argv) == 0
    live = json.loads(aws.bodies[-1])
    assert live["release"] == {"package": "example-wheel", "version": "5", "lock_sha256": hashlib.sha256(LOCK).hexdigest()}
    assert live["live_since"] == now.isoformat()

    now = now.replace(minute=20)
    assert host_deploy.main(argv) == 0
    unchanged = json.loads(aws.bodies[-1])
    assert unchanged["release"] == live["release"] and unchanged["live_since"] == live["live_since"]

    now = now.replace(minute=30)
    on_host.failing = f"{on_host.tree}/config/probe"
    for _ in range(host_release.WATCH_LIMIT - 1):
        assert host_deploy.main(argv) == 1
        assert not {"release", "live_since"} & json.loads(aws.bodies[-1]).keys()
    assert host_deploy.main(argv) == 1
    restored = json.loads(aws.bodies[-1])
    assert restored["release"] == {"package": "example-wheel", "version": "4", "lock_sha256": hashlib.sha256(LOCK).hexdigest()}
    assert restored["live_since"] == now.isoformat()


def test_a_current_link_without_its_own_proof_does_not_claim_a_live_release(
    host: Host,
    tmp_path: Path,
    aws: Aws,  # noqa: F811
) -> None:
    host.block["package"] = "example-wheel"
    release = host.root / "releases" / host.tree
    spec = host_deploy.spec(host_deploy.load(host.write(release / "config")))
    host_release.point(host.root / "current", release)
    host_release.Proof("b" * 40, {}, "boot", {}).write(host.root)
    host_release.publisher(spec)("error", "interrupted")
    assert not {"release", "live_since"} & json.loads(aws.bodies[-1]).keys()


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
    on_host.block["package"] = "example-wheel"
    on_host.failing = "/config/probe"
    _ = deploy_missing(on_host, tmp_path)
    assert aws.stored == ["error"] and not on_host.systemd.active
    assert not {"release", "live_since"} & json.loads(aws.bodies[-1]).keys()
    on_host.failing = ""
    _ = deploy_missing(on_host, tmp_path)
    assert aws.stored[-1] == "ok" and on_host.systemd.active == {WORKER, TIMER}
    installed = json.loads(aws.bodies[-1])
    assert installed["release"] == {"package": "example-wheel", "version": "1.0", "lock_sha256": hashlib.sha256(LOCK).hexdigest()}
    assert installed["live_since"]
    held = on_host.root / "held" / ("b" * 40)
    held.parent.mkdir(exist_ok=True)  # the first install's failure held its release there
    held.touch()
    _ = deploy_missing(on_host, tmp_path)
    assert held.exists()


def test_a_staged_product_and_a_stopped_first_install_are_deployed_again(
    on_host: Host,
    tmp_path: Path,
    aws: Aws,  # noqa: F811
) -> None:
    """Neither has a timer of its own that would."""
    on_host.block["package"] = "example-wheel"
    on_host.block["release"]["staged"] = True
    _ = deploy_missing(on_host, tmp_path)
    staged = json.loads(aws.bodies[-1])
    assert staged["release"] == {"package": "example-wheel", "version": "1.0", "lock_sha256": hashlib.sha256(LOCK).hexdigest()}
    assert staged["live_since"]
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


OWN_CHECK = {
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
    """A Git repository with a product that installs units/, a staged one that renders its units and one that waits
    for a release."""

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
            },
        )
        _ = host.write(self.root / "example")
        own = host.block | {
            "product": "own",
            "package": "own",
            "release": {"version": "2.0", "lock_sha256": hashlib.sha256(LOCK).hexdigest(), "staged": True},
            "source": {"repository": "example/host-config", "config": "own/config.yaml"},
            "lock_path": "own/host.lock",
            "render": ["{release}/venv/bin/own", "render", "{units}"],
        }
        self.put("own/config.yaml", {"deploy": own})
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
        self.put(
            "example/observability.d/example.yaml",
            {
                "component_id": "example",
                "owning_repo": "example",
                "substrate": "shared-box",
                "origin": "systemd:example-deploy.timer",
                "lifecycle": "in-service",
            },
        )
        self.put(
            "example/observability.d/example-apply.yaml",
            {
                "component_id": "example-apply",
                "owning_repo": "example",
                "substrate": "shared-box",
                "origin": "systemd:example-apply.service",
                "lifecycle": "in-service",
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
        if "venv" in argv:  # the check builds each environment with uv; its own `host_deploy check` uses pip
            (Path(argv[-1]) / "bin").mkdir(parents=True, exist_ok=True)
        elif "render" in argv:
            Path(argv[-1]).mkdir()
            _ = (Path(argv[-1]) / "own.service").write_text("# rendered\n[Service]\n" + self.unit_line)
        elif "-c" in argv:
            return {"example": "1.0", "own": "2.0"}[argv[-1]]
        elif self.host.failing and self.host.failing in argv:
            raise host_release.CommandFailed(3)
        return ""

    def git(self, *argv: str) -> str:
        return host_release.run_command(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@t", *argv])

    def check(self, *arguments: str) -> int:
        for argv in (["init", "--quiet"], ["add", "--all"]):
            _ = self.git(*argv)
        return host_deploy.main(["--config", str(self.root / "repository.yaml"), "check-repository", *arguments])


@pytest.fixture
def repository(host: Host, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repository:
    return Repository(host, tmp_path, monkeypatch)


def _same_values(
    repository: Repository,
    *,
    first: str = "review_label",
    files: tuple[str, ...] = ("example/reviewer.conf", "own/ledger.yaml"),
) -> None:
    repository.put(
        "repository.yaml",
        {
            "allowed_files": ["*"],
            "refusal": "configuration only",
            "same_values": [
                {
                    "why": "the ledger counts reviews",
                    "first": {"file": files[0], "key": first},
                    "others": [{"file": name, "key": "reviews.label"} for name in files[1:]],
                }
            ],
        },
    )


@pytest.mark.parametrize("changed", ["example/reviewer.conf", "own/ledger.yaml"])
def test_a_review_label_changed_on_either_side_is_refused_without_printing_values(
    repository: Repository, capsys: pytest.CaptureFixture[str], changed: str
) -> None:
    _same_values(repository)
    repository.put("example/reviewer.conf", 'review_label = "original-value"')
    repository.put("own/ledger.yaml", {"reviews": {"label": "original-value"}})
    assert repository.check() == 0
    repository.put(
        changed, 'review_label = "changed-value"' if changed.endswith(".conf") else "reviews:\n  label: changed-value\n"
    )
    assert repository.check() == 1
    err = capsys.readouterr().err
    assert "example/reviewer.conf:review_label differs from own/ledger.yaml:reviews.label" in err
    assert "the ledger counts reviews" in err
    assert "original-value" not in err and "changed-value" not in err


@pytest.mark.parametrize(("toml", "other"), [("3", "3"), ("true", 1), ("[true]", [1])])
def test_equal_looking_values_of_different_types_are_refused(repository: Repository, toml: str, other: object) -> None:
    _same_values(repository)
    repository.put("example/reviewer.conf", f"review_label = {toml}")
    repository.put("own/ledger.yaml", {"reviews": {"label": other}})
    assert repository.check() == 1


@pytest.mark.parametrize("toml", [None, 'other_label = "review"', "review_label = [", "review_label = []"])
def test_an_unreadable_or_unmeasurable_value_is_not_counted_as_equal(
    repository: Repository, capsys: pytest.CaptureFixture[str], toml: str | None
) -> None:
    _same_values(repository, first="review_label.0")
    if toml is not None:
        repository.put("example/reviewer.conf", toml)
    repository.put("own/ledger.yaml", {"reviews": {"label": "review"}})
    assert repository.check() == 1
    assert "same_values: example/reviewer.conf:review_label.0:" in capsys.readouterr().err


def test_an_untracked_value_file_is_not_compared(repository: Repository, capsys: pytest.CaptureFixture[str]) -> None:
    _same_values(repository)
    repository.put(".gitignore", "example/reviewer.conf\n")
    repository.put("example/reviewer.conf", 'review_label = "review"')
    repository.put("own/ledger.yaml", {"reviews": {"label": "review"}})
    assert repository.check() == 1
    assert "example/reviewer.conf:review_label: not a tracked regular file" in capsys.readouterr().err


def test_a_repeated_json_key_cannot_hide_a_different_value(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    _same_values(repository, files=("example/reviewer.conf", "own/ledger.json"))
    repository.put("example/reviewer.conf", 'review_label = "review"')
    repository.put("own/ledger.json", '{"reviews": {"label": "hidden-value", "label": "review"}}')
    assert repository.check() == 1
    err = capsys.readouterr().err
    assert "own/ledger.json:reviews.label: ValueError" in err
    assert "hidden-value" not in err


def test_since_does_not_skip_a_comparison_when_only_one_value_file_changes(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    # The changed file belongs to no product, and the first comparison still matches.
    _same_values(
        repository, first="review_label.0", files=("reviewer/reviewer.conf", "own/ledger.yaml", "ledger/reviews.json")
    )
    repository.put("reviewer/reviewer.conf", 'review_label = ["review"]')
    repository.put("own/ledger.yaml", {"reviews": {"label": "review"}})
    repository.put("ledger/reviews.json", json.dumps({"reviews": {"label": "review"}}, indent="\t"))
    assert repository.check() == 0
    _ = repository.git("commit", "-qm", "matching values")
    repository.put("ledger/reviews.json", json.dumps({"reviews": {"label": "other"}}))
    assert repository.check("--since", "HEAD") == 1
    result = capsys.readouterr()
    assert "reviewer/reviewer.conf:review_label.0 differs from ledger/reviews.json:reviews.label" in result.err
    assert json.loads(result.out.splitlines()[-1])["products"] == 0


def test_value_files_are_not_compared_without_the_setting(repository: Repository) -> None:
    repository.put("example/reviewer.yaml", {"review_label": "review"})
    repository.put("own/ledger.yaml", {"reviews": {"label": "other"}})
    assert repository.check() == 0


def _log_agent(
    repository: Repository, entries: list[dict[str, list[str]]], *, config: str = "agent.json", **settings: object
) -> None:
    repository.put(
        "repository.yaml",
        {"allowed_files": ["*"], "refusal": "configuration only", "log_agent": {"config": config, **settings}},
    )
    repository.put(config, json.dumps({"logs": {"logs_collected": {"journald": {"collect_list": entries}}}}))


@pytest.mark.parametrize(
    ("settings", "reason"),
    [
        ({"left_off": {}}, "unknown key"),
        ({"left_out": {"own.service": ""}}, "left_out"),
        ({"left_out": {"own.service": "  "}}, "left_out"),
    ],
)
def test_log_agent_refuses_unknown_keys_and_exceptions_without_reasons(
    repository: Repository, capsys: pytest.CaptureFixture[str], settings: dict[str, object], reason: str
) -> None:
    _log_agent(repository, [{"units": ["*"]}], **settings)
    assert repository.check() == 1
    assert reason in capsys.readouterr().err


@pytest.mark.parametrize("missing", [True, False])
def test_a_missing_or_untracked_agent_file_does_not_pass(
    repository: Repository, capsys: pytest.CaptureFixture[str], missing: bool
) -> None:
    _log_agent(repository, [{"units": ["*"]}])
    if missing:
        (repository.root / "agent.json").unlink()
    else:
        repository.put(".gitignore", "agent.json\n")
    assert repository.check() == 1
    assert "log_agent.config: agent.json" in capsys.readouterr().err


def test_tab_indented_agent_json_is_not_refused_as_yaml(repository: Repository) -> None:
    _log_agent(repository, [{"units": ["*.service"]}])
    agent = repository.root / "agent.json"
    repository.put("agent.json", json.dumps(json.loads(agent.read_text()), indent="\t"))
    assert repository.check() == 0


def test_invalid_agent_json_names_the_file_and_line(repository: Repository, capsys: pytest.CaptureFixture[str]) -> None:
    _log_agent(repository, [])
    repository.put("agent.json", "logs: {}")
    assert repository.check() == 1
    assert "agent.json is not valid JSON at line 1" in capsys.readouterr().err


def test_since_does_not_discard_exceptions_for_generated_services(repository: Repository) -> None:
    repository.host.block |= {"deploy_unit": {}, "check_unit": {"name": "monitor"}}
    repository.put("example/config.yaml", {"deploy": repository.host.block})
    for name in ("example-deploy.service", TIMER):
        (repository.root / "example/units" / name).unlink()
    _log_agent(repository, [{"units": [WORKER]}],
               left_out={"own.service": "logs elsewhere", "example-deploy.service": "logs elsewhere",
                         "monitor@.service": "logs elsewhere"})
    assert repository.check() == 0
    _ = repository.git("commit", "--quiet", "-m", "base")
    repository.put("notes/change.yaml", "x: 1")
    assert repository.check("--since", "HEAD") == 0


def test_since_catches_a_rendered_service_dropped_from_a_nested_agent_file(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    _log_agent(repository, [{"units": ["*.service"]}], config="logs/agent.json")
    assert repository.check() == 0
    _ = repository.git("commit", "--quiet", "-m", "base")
    repository.put("logs/agent.json", "{}")
    assert repository.check("--since", "HEAD") == 1
    assert "own: own.service has no log coverage" in capsys.readouterr().err


def test_an_uncovered_service_names_the_product_and_both_remedies(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    _log_agent(repository, [{"units": [WORKER, "own.service"]}])
    assert repository.check() == 1
    err = capsys.readouterr().err
    assert "example: example-deploy.service" in err
    assert "journald.collect_list[].units in agent.json" in err
    assert "log_agent.left_out" in err


def test_matches_without_units_do_not_cover_a_rendered_service(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    _log_agent(repository, [{"units": ["example-*"]}, {"matches": ["_SYSTEMD_UNIT=own.service"]}])
    assert repository.check() == 1
    assert "own: own.service" in capsys.readouterr().err


def test_a_template_service_cannot_escape_log_coverage(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.put("example/units/example-slot@.service", "[Service]\n")
    _log_agent(repository, [{"units": [WORKER, "example-deploy.service", "own.service"]}])
    assert repository.check() == 1
    assert "example: example-slot@.service" in capsys.readouterr().err


def test_a_timer_does_not_need_log_coverage_when_service_patterns_cover_the_product(repository: Repository) -> None:
    _log_agent(repository, [{"units": ["own.*"]}, {"units": ["example-a*.service"]}],
               left_out={"example-d*.service": "writes its own log"})
    assert repository.check() == 0


def test_a_left_out_pattern_matching_only_a_timer_is_stale(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    _log_agent(repository, [{"units": ["*.service"]}], left_out={"*.timer": "no output"})
    assert repository.check() == 1
    assert "log_agent.left_out: *.timer allowed nothing; remove it" in capsys.readouterr().err


def test_a_waiting_product_cannot_pass_a_full_run_with_a_service_that_a_later_run_refuses(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    config = yaml.safe_load((repository.root / "waiting/config.yaml").read_text())
    for key in ("render", "workers", "enable"):
        config["deploy"].pop(key, None)
    repository.put("waiting/config.yaml", config)
    repository.put("waiting/units/waiting-api.service", "[Service]\n")
    _log_agent(repository, [{"units": [WORKER, "example-deploy.service", "own.service"]}])
    assert repository.check() == 1
    assert "waiting: waiting-api.service has no log coverage" in capsys.readouterr().err
    _ = repository.git("commit", "--quiet", "-m", "base")
    repository.put("notes/change.yaml", "x: 1")
    assert repository.check("--since", "HEAD") == 1
    assert "waiting: waiting-api.service has no log coverage" in capsys.readouterr().err


def test_a_failed_product_does_not_make_its_exception_look_unused(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    _log_agent(repository, [{"units": [WORKER, "example-deploy.service"]}], left_out={"own.service": "elsewhere"})
    repository.put("own/check.yaml", "unknown: 1\n")
    assert repository.check() == 1
    err = capsys.readouterr().err
    assert "own: check.yaml" in err
    assert "allowed nothing" not in err


@pytest.mark.parametrize("config", [None, "deploy: {}\n"])
def test_an_unreached_broken_folder_does_not_abort_the_check_of_the_others(
    repository: Repository, capsys: pytest.CaptureFixture[str], config: str | None
) -> None:
    repository.put("broken/check.yaml", "{}\n")
    if config:
        repository.put("broken/config.yaml", config)
    _log_agent(repository, [{"units": ["*.service"]}])
    assert repository.check() == 1
    _ = repository.git("commit", "--quiet", "-m", "base")
    repository.put("example/new.yaml", "x: 1")
    _ = capsys.readouterr()
    assert repository.check("--since", "HEAD") == 1
    out, err = capsys.readouterr()
    assert "broken: " in err
    assert '"product": "example"' in out


def test_an_agent_file_does_not_require_coverage_without_log_agent_settings(repository: Repository) -> None:
    repository.put("agent.json", "{}")
    assert repository.check() == 0


@pytest.mark.parametrize("case", ["missing", "misspelled-key", "valid"])
def test_a_missing_or_bad_artifact_registry_fails_check_repository(
    repository: Repository,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    repository.put(
        "repository.yaml",
        {
            "allowed_files": ["*.yaml", "*.lock", "*.json", "*.service", "*.timer"],
            "refusal": "configuration only",
            "artifact_registry": "registry.yaml",
            "artifact_registry_extra_keys": [],
        },
    )
    row: dict[str, object] = {
        "artifact_id": "a",
        "s3_bucket": "example-bucket",
        "s3_key_template": "x/{date}.json",
        "cadence": "weekday_sf",
        "sla_minutes_after_cron": 30,
        "severity": "warning",
        "owner_repo": "example",
        "created_at": "2026-01-01",
    }
    if case == "misspelled-key":
        row["sla_minutes_after_crom"] = 30
    if case != "missing":
        repository.put("registry.yaml", {"artifacts": [row]})
    assert repository.check() == (0 if case == "valid" else 1)
    err = capsys.readouterr().err
    if case == "missing":
        assert "registry.yaml: the artifact registry is missing" in err
    elif case == "misspelled-key":
        assert "registry.yaml:" in err and "sla_minutes_after_crom" in err


def test_a_unit_that_an_unchanged_product_has_written_for_it_cannot_be_brought_by_another(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    waiting = yaml.safe_load((repository.root / "waiting/config.yaml").read_text())
    waiting["deploy"]["timers"] = {"unit": "a@{name}.service", "at": [{"name": "cost", "when": "hourly"}]}
    repository.put("waiting/config.yaml", waiting)
    assert repository.check() == 0
    _ = repository.git("commit", "--quiet", "-m", "base")
    repository.put("example/units/cost.timer", "[Timer]\nOnCalendar=hourly\n")
    assert repository.check("--since", "HEAD") == 1
    assert "waiting: cost.timer is also a unit of example" in capsys.readouterr().err


def test_two_products_that_bring_the_same_unit_are_refused(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    assert repository.check() == 0
    _ = repository.git("commit", "--quiet", "-m", "base")
    repository.put("example/units/own.service", "[Service]\nExecStart=/usr/bin/true\n")
    assert repository.check() == 1
    assert "own: own.service is also a unit of example" in capsys.readouterr().err
    _ = repository.git("commit", "--quiet", "-m", "the change that a pull request without own's build would miss")
    repository.put("own/extra.yaml", "x: 1\n")
    assert repository.check("--since", "HEAD") == 1
    assert "own: own.service is also a unit of example" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("changed", "added", "built"),
    [
        ("notes/a.yaml", "y: 1\n", []),
        ("own/extra.yaml", "y: 1\n", ["own"]),
        ("own-sibling/a.yaml", "y: 1\n", []),
        ("example/config.yaml", "y: 1\n", ["example", "own"]),  # own's check.yaml names {repository}/example/config.yaml
        ("example/new.yaml", "y: 1\n", ["example"]),
        ("root.yaml", "y: 1\n", ["example", "own", "waiting"]),
        ("shared/new.yaml", "y: 1\n", ["example", "own", "waiting"]),
        ("shared/pin.yaml", "y: 1\n", []),  # the release it pins stays the same
        ("shared/pin.yaml", "    lock_sha256: b\n", ["example", "own", "waiting"]),
    ],
)
def test_since_builds_every_product_that_the_change_reaches_and_no_other(
    repository: Repository, capsys: pytest.CaptureFixture[str], changed: str, added: str, built: list[str]
) -> None:
    settings = {"allowed_files": ["*"], "refusal": "configuration only", "reaches_every_product": ["shared/*"],
                "retired_repositories": ["old-home"], "retired_uses": {"example": "its unit names it"}}
    repository.put("repository.yaml", settings)
    repository.put("shared/pin.yaml", "deploy:\n  release:\n    version: a\n")
    command = ["{release}/venv/bin/own", "check", "{repository}/example/config.yaml"]
    repository.put("own/check.yaml", {**OWN_CHECK, "commands": [command]})
    repository.put("example/config.yaml", (repository.root / "example/config.yaml").read_text() + "x: old-home\n")
    assert repository.check() == 0
    _ = repository.git("commit", "--quiet", "-m", "base")
    before = (repository.root / changed).read_text() if (repository.root / changed).exists() else ""
    repository.put(changed, before + added)
    _ = capsys.readouterr()
    assert repository.check("--since", "HEAD") == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [row["product"] for row in rows if "product" in row] == built
    assert rows[-1]["unreached"] == [name for name in ("example", "own", "waiting") if name not in built]


def test_a_file_longer_than_the_first_limit_that_matches_it_is_refused(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    limits = 'allowed_files: ["*"]\nrefusal: configuration only\nmax_words: {"old/*.md": 4, "*.md": 2}\n'
    repository.put("repository.yaml", limits)
    for name, text in (("old/README.md", "one two three"), ("own/README.md", "one\ntwo"), ("own/three.txt", "one two three")):
        repository.put(name, text)
    assert repository.check() == 0
    repository.put("own/README.md", "one two\nthree")
    assert repository.check() == 1
    assert "own/README.md: 3 words, at most 2 here" in capsys.readouterr().err


def test_since_an_unknown_commit_fails(repository: Repository) -> None:
    assert repository.check("--since", "0" * 40) == 1


def _write_deploy_service(repository: Repository, home: str, protect: str, *, product_entry: bool = False) -> None:
    host = repository.host
    host.block["home"] = home
    config = host.root / "current/config/config.yaml"
    program = f"{host.root}/current/venv/bin/example" if product_entry else "/usr/bin/python3 -I -m nousergon_lib.host_deploy"
    host.unit_content["example-deploy.service"] = (
        f"[Service]\nType=oneshot\nExecStart={program} --config {config} deploy\n{protect}"
    )
    _ = host.write(repository.root / "example")


@pytest.mark.parametrize(
    "home, value", [("/home/x", "yes"), ("/root", "true"), ("/run/user/1", "tmpfs"), ("/home", "on"), ("/root/x", "1")]
)
def test_a_home_that_the_deploy_unit_hides_is_refused(
    repository: Repository,
    capsys: pytest.CaptureFixture[str],
    home: str,
    value: str,
) -> None:
    for product_entry in (False, True):  # the product's own entry was not seen as the deployer
        _write_deploy_service(repository, home, f"ProtectHome={value}\n", product_entry=product_entry)
        assert repository.check() == 1
    output = capsys.readouterr().err
    assert home in output and "the deploy unit hides this home from its own commands" in output


@pytest.mark.parametrize(
    "home, protect",
    [
        ("/", "ProtectHome=yes\n"),
        ("/opt/x", "ProtectHome=yes\n"),
        ("/home/x", ""),
        ("/home-sibling", "ProtectHome=yes\n"),
    ],
)
def test_a_home_that_the_deploy_unit_can_see_passes(repository: Repository, home: str, protect: str) -> None:
    _write_deploy_service(repository, home, protect)
    assert repository.check() == 0


@pytest.mark.parametrize(
    ("service", "command", "conf"),
    [
        ("DynamicUser=yes\n", "aws sts get-caller-identity", ""),
        ("DynamicUser=true\n", "/bin/sh -ec 'aws s3 ls'", ""),
        ("DynamicUser=on\n", "/bin/sh -c 'echo $(aws s3 ls)'", ""),
        ("DynamicUser=1\n", "/bin/sh -c 'true | aws s3 ls'", ""),
        ("DynamicUser=yes\n", "/bin/sh -c 'true; aws s3 ls'", ""),
        ("DynamicUser=yes\n", "/bin/sh -c 'true && aws s3 ls'", ""),
        ("DynamicUser=yes\n", "/bin/sh -c '! aws s3 ls'", ""),
        ("DynamicUser=yes\n", "/bin/sh -c '(aws s3 ls)'", ""),
        ("DynamicUser=yes\n", "/bin/sh -c 'if aws s3 ls; then true; fi'", ""),
        ("DynamicUser=yes\n", "/bin/sh -c 'exec aws s3 ls'", ""),
        ("DynamicUser=yes\n# Environment=HOME=/tmp\n", "", "aws s3 ls\n"),
        ("DynamicUser=yes\nEnvironment=OTHER=HOME=/tmp\n", "", "exec aws s3 ls\n"),
        ("DynamicUser=yes\nEnvironment=HOME=/tmp\nEnvironment=\n", "aws s3 ls", ""),
        ("DynamicUser=yes\n[Unit]\nEnvironment=HOME=/tmp\n", "aws s3 ls", ""),
    ],
)
def test_a_dynamic_user_that_runs_aws_needs_a_home(
    repository: Repository, capsys: pytest.CaptureFixture[str], service: str, command: str, conf: str
) -> None:
    repository.put("repository.yaml", {"allowed_files": ["*"], "refusal": "configuration only"})
    if conf:
        repository.put("example/scripts/job.conf", conf)
        command = f"/bin/sh {repository.host.root}/current/config/scripts/job.conf"
    repository.put(f"example/units/{WORKER}", f"[Service]\nExecStart={command}\n{service}{INSTALL}")

    assert repository.check() == 1
    assert (
        f"{WORKER}: runs as a dynamic user and sets no HOME; the aws command does not start without one"
        in capsys.readouterr().err
    )


def test_aws_in_one_unit_requires_a_home_in_every_dynamic_service(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.put(f"example/units/{WORKER}", f"[Service]\nDynamicUser=yes\nExecStart=/bin/true\n{INSTALL}")
    repository.put("example/units/example-deploy.service", "[Service]\nType=oneshot\nExecStart=aws s3 ls\n")

    assert repository.check() == 1
    assert f"{WORKER}: runs as a dynamic user and sets no HOME" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("service", "commands", "conf"),
    [
        ("DynamicUser=yes\nEnvironment=HOME=/tmp\n", "ExecStart=aws s3 ls\n", ""),
        ("DynamicUser=yes\nEnvironment=A=b HOME=%C/%N\n", "ExecStart=aws s3 ls\n", ""),
        ('DynamicUser=yes\nEnvironment="HOME=/some folder"\n', "ExecStart=aws s3 ls\n", ""),
        ("", "ExecStart=aws s3 ls\n", ""),
        ("DynamicUser=no\n", "ExecStart=aws s3 ls\n", ""),
        ("DynamicUser=yes\n", "# ExecStart=aws s3 ls\n; ExecStart=aws s3 ls\nExecStart=/bin/true\n", ""),
        ("DynamicUser=yes\n", "ExecStart=/bin/true\n", "  # aws s3 ls\n  ; aws s3 ls\n"),
        ("DynamicUser=yes\n", "ExecStart=curl https://example.org/aws path\n", ""),
    ],
)
def test_a_home_or_no_aws_passes(repository: Repository, service: str, commands: str, conf: str) -> None:
    if conf:
        repository.put("repository.yaml", {"allowed_files": ["*"], "refusal": "configuration only"})
        repository.put("example/job.conf", conf)
    repository.put(f"example/units/{WORKER}", f"[Service]\n{commands}{service}{INSTALL}")

    assert repository.check() == 0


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
        (
            {"example/observability.d/example.yaml": None, "example/observability.d/example-apply.yaml": None},
            {},
            "no component was checked",
        ),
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


@pytest.mark.parametrize("case", ["uncovered", "staged", "suffix"])
def test_an_enabled_unit_without_a_component_row_is_refused_once_the_product_is_live(
    repository: Repository, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    if case == "suffix":
        name, origin = "example/observability.d/example-apply.yaml", "systemd:example-apply.timer"
    else:
        name, origin = "example/observability.d/example.yaml", "systemd:unrelated.timer"
    row: dict[str, str] = yaml.safe_load((repository.root / name).read_text())
    row["origin"] = origin
    repository.put(name, row)
    if case == "staged":
        repository.host.block["release"]["staged"] = True
        _ = repository.host.write(repository.root / "example")
        (repository.root / "example/deploy-alarm.json").unlink()
    if case == "uncovered":
        assert repository.check() == 1
        assert capsys.readouterr().err == f"example: {TIMER} has no component row: add one with origin systemd:{TIMER}\n"
    else:
        assert repository.check() == 0
        assert capsys.readouterr().err == ""


def test_a_timer_that_the_section_states_needs_a_component_row_too(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.host.block["timers"] = {"unit": "own@{name}.service", "at": [{"name": "cost", "when": "hourly"}]}
    _ = repository.host.write(repository.root / "example")
    assert repository.check() == 1
    assert "example: cost.timer has no component row" in capsys.readouterr().err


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
                    "origin": "systemd:example-deploy.timer",
                    "lifecycle": "in-service",
                    "produces": ["/srv/old-home/x"],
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


def test_a_product_without_an_alarm_of_its_own_is_checked_against_the_shared_one(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    """A shared alarm that watches no product's metric would page for nobody."""
    (repository.root / "example/deploy-alarm.json").unlink()
    settings = yaml.safe_load((repository.root / "repository.yaml").read_text())
    repository.put("repository.yaml", settings | {"deploy_alarm": "alarms/deploy.json"})
    repository.put("alarms/deploy.json", json.dumps(ALARM).replace("example_deploy", "{product}_deploy"))
    assert repository.check() == 0
    repository.put("alarms/deploy.json", json.dumps(ALARM).replace("example_deploy", "other_deploy"))
    _ = capsys.readouterr()
    assert repository.check() == 1
    assert "example: deploy-alarm.json exited 1" in capsys.readouterr().err


def test_a_lock_that_is_not_the_pinned_one_is_never_installed(repository: Repository) -> None:
    repository.put("own/host.lock", "other")
    _ = (repository.root / "example/host.lock").write_text("other")
    assert repository.check() == 1
    assert not [call for call in repository.calls if " -m venv " in call or " install " in call]


def test_the_repository_check_installs_with_uv_and_a_host_with_pip(
    repository: Repository, host: Host, tmp_path: Path
) -> None:
    """`check-repository` spent nearly all of its time in `python -m venv` and pip. It installs with
    uv, which is where it runs, while a host keeps both, because uv is not installed there."""
    repository.calls.clear()
    assert repository.check() == 0
    checked = "\n".join(repository.calls)
    assert "--no-deps --require-hashes" in checked
    assert "uv --no-config venv -q --allow-existing --python " in checked
    assert "uv --no-config pip install -q --python " in checked
    assert not [line for line in repository.calls if "bin/pip" in line]
    assert not [line for line in repository.calls if " -m venv " in line]

    running = host_deploy.load(host.write(tmp_path / "bootstrap"))
    assert host.deploy(running) == "ok"
    deployed = "\n".join(host.calls)
    assert " -m venv " in deployed and "bin/pip install --no-cache-dir --no-deps --require-hashes" in deployed
    assert "uv " not in deployed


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


def test_a_failed_readiness_report_is_named_by_its_place_and_read_only_for_the_release_it_runs(
    host: Host, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A report that exits 1 still says which release runs; what else it printed is never shown."""
    running = host_deploy.load(host.write(tmp_path / "bootstrap"))
    assert host.deploy(running) == "ok"
    host.tree, host.not_ready = "b" * 40, True
    _ = capsys.readouterr()
    assert host.deploy(running) == "error"
    out = capsys.readouterr().out
    lines = [json.loads(line) for line in out.splitlines()]
    (failed,) = [line for line in lines if (line["step"], line["outcome"]) == ("activate", "failed")]
    assert failed["reason"] == "health: report exited 1" and "hunter2" not in out
    assert host_deploy.reported_release('{"release": "/a/config.yaml"}') == "/a/config.yaml"
    assert [host_deploy.reported_release(text) for text in ("", "[]", '{"release": 1}')] == [None] * 3


def test_deploy_set_aside_moves_an_unreadable_record_aside_under_the_lock(host: Host, tmp_path: Path) -> None:
    """The action an unreadable record publishes has to be a command that exists."""
    config = host.write(tmp_path / "product")
    host.root.mkdir()
    record = host_release.Activation.path(host.root)
    _ = record.write_text("{")
    assert host_deploy.main(["--config", str(config), "deploy", "--set-aside"]) == 0
    assert not record.exists() and [path.read_text() for path in host.root.glob("activation.json.aside-*")] == ["{"]


def test_a_declared_reload_reaches_the_deployer_with_the_release_filled_and_the_origin_left_for_it(
    host: Host, tmp_path: Path
) -> None:
    host.block["reload"] = {
        "check": ["{release}/venv/bin/example", "may-reload", "{origin}"],
        "in_use": ["{release}/venv/bin/example", "in-use"],
    }
    pin = host_deploy.spec(host_deploy.load(host.write(tmp_path / "bootstrap"))).load_pin(
        host.write(tmp_path / "release" / "config")
    )
    release = tmp_path / "release"
    assert pin.reload == host_release.Reload(
        (f"{release}/venv/bin/example", "may-reload", "{origin}"), 300, (f"{release}/venv/bin/example", "in-use")
    )


@pytest.mark.parametrize("soak", [None, 3])
def test_a_configuration_without_soak_seconds_keeps_its_window(
    host: Host, tmp_path: Path, soak: int | None
) -> None:
    if soak is not None:
        host.block["health"]["soak_seconds"] = soak
    running = host_deploy.load(host.write(tmp_path / "bootstrap"))
    assert host.deploy(running) == "ok"
    assert host.slept == [host.block["health"]["seconds"] if soak is None else soak]


INSTALLER_LOCK = b"installer-lock"


def _installer(repository: Repository, folder: str = "box") -> None:
    """A staged installer product whose release builds an environment of its own."""
    block = repository.host.block | {
        "product": folder,
        "workers": [],
        "enable": [],
        "health": {"seconds": 1},
        "release": {
            "version": "1.0",
            "lock_sha256": hashlib.sha256(INSTALLER_LOCK).hexdigest(),
            "staged": True,
        },
        "source": {"repository": "example/host-config", "config": f"{folder}/config.yaml"},
        "lock_path": f"{folder}/host.lock",
    }
    repository.put(f"{folder}/config.yaml", {"deploy": block})
    repository.put(f"{folder}/host.lock", INSTALLER_LOCK.decode())
    repository.put(f"{folder}/units/{folder}.service", "[Service]\n")


def _product_lists(repository: Repository, lists: dict[str, str]) -> None:
    settings = yaml.safe_load((repository.root / "repository.yaml").read_text())
    repository.put("repository.yaml", settings | {"product_lists": lists})


def _old_installer(
    repository: Repository, monkeypatch: pytest.MonkeyPatch, *, folder: str = "box", product: str = "example"
) -> None:
    """Make the installer's Python refuse `deploy.reload`, as a release before 0.124.463 did."""
    original = repository.run

    def run(argv: Sequence[str], *, show_failure: bool = False) -> str:
        if (
            str(argv[0]).endswith(f"/releases/{folder}/venv/bin/python")
            and "--config" in argv
            and Path(argv[argv.index("--config") + 1]).parent.name == product
        ):
            config = Path(argv[argv.index("--config") + 1])
            deploy = yaml.safe_load(config.read_text())["deploy"]
            if "reload" in deploy:
                position = list(deploy).index("reload")
                print(
                    json.dumps(
                        {"ok": False, "reason": f"deploy: Value error, unknown key at position {position}"}
                    ),
                    file=sys.stderr,
                )
                raise host_release.CommandFailed(1)
        return original(argv, show_failure=show_failure)

    monkeypatch.setattr(host_deploy, "run_command", run)


def test_a_listed_product_key_unknown_to_the_installer_fails_naming_it(
    repository: Repository, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _installer(repository)
    repository.host.block["reload"] = {"check": ["{release}/venv/bin/example", "may-reload"]}
    _ = repository.host.write(repository.root / "example")
    repository.put("box/products.yaml", {"products": ["example/config.yaml"]})
    _product_lists(repository, {"box/products.yaml": "box"})
    _old_installer(repository, monkeypatch)
    assert repository.check() == 1
    err = capsys.readouterr().err
    assert "box/products.yaml: example/config.yaml: installer box: deploy: Value error, unknown key at position " in err


def test_a_listed_staged_product_is_not_a_new_failure(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    _installer(repository)
    repository.put("box/products.yaml", {"products": ["own/config.yaml", "waiting/config.yaml"]})
    _product_lists(repository, {"box/products.yaml": "box"})
    assert repository.check() == 0
    assert capsys.readouterr().err == ""


def test_a_list_that_names_a_missing_product_fails_naming_it(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    _installer(repository)
    repository.put("box/products.yaml", {"products": ["absent/config.yaml", "example/config.yaml"]})
    _product_lists(repository, {"box/products.yaml": "box"})
    assert repository.check() == 1
    err = capsys.readouterr().err
    assert "box/products.yaml: absent/config.yaml: installer box: the file is missing" in err


def test_a_product_lists_setting_that_names_a_missing_list_fails_naming_it(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    _product_lists(repository, {"box/products.yaml": "box"})
    assert repository.check() == 1
    assert "product_lists: box/products.yaml: the product list is missing" in capsys.readouterr().err


def test_an_installer_folder_without_a_deploy_section_fails_naming_it(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.put("box/products.yaml", {"products": ["example/config.yaml"]})
    repository.put("box/config.yaml", {"product_settings": {}})
    _product_lists(repository, {"box/products.yaml": "box"})
    assert repository.check() == 1
    err = capsys.readouterr().err
    assert "box: the configuration has no deploy section" in err


def test_since_checks_a_changed_listed_product_even_when_the_installer_is_skipped(
    repository: Repository, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _installer(repository)
    repository.put("box/products.yaml", {"products": ["example/config.yaml", "own/config.yaml"]})
    _product_lists(repository, {"box/products.yaml": "box"})
    assert repository.check() == 0
    _ = capsys.readouterr()
    _ = repository.git("commit", "--quiet", "-m", "base")
    repository.host.block["reload"] = {"check": ["{release}/venv/bin/example", "may-reload"]}
    _ = repository.host.write(repository.root / "example")
    _old_installer(repository, monkeypatch)
    repository.calls.clear()
    assert repository.check("--since", "HEAD") == 1
    out, err = capsys.readouterr()
    assert "box/products.yaml: example/config.yaml: installer box: deploy: Value error, unknown key at position " in err
    assert '"product": "box", "ok": true' in out
    assert not [
        call
        for call in repository.calls
        if "/releases/box/venv/bin/python" in call and "own/config.yaml" in call
    ]


def test_since_does_not_build_the_installer_for_an_unrelated_change(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    _installer(repository)
    repository.put("box/products.yaml", {"products": ["example/config.yaml"]})
    _product_lists(repository, {"box/products.yaml": "box"})
    assert repository.check() == 0
    _ = capsys.readouterr()
    _ = repository.git("commit", "--quiet", "-m", "base")
    repository.put("notes/change.yaml", "x: 1\n")
    repository.calls.clear()
    assert repository.check("--since", "HEAD") == 0
    out, err = capsys.readouterr()
    assert err == ""
    assert '"product": "box"' not in out
    assert not [call for call in repository.calls if "/releases/box/" in call]


def test_without_product_lists_a_product_list_builds_no_installer_environment(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.put("box/products.yaml", {"products": ["example/config.yaml"]})
    repository.calls.clear()
    assert repository.check() == 0
    assert capsys.readouterr().err == ""
    assert not [call for call in repository.calls if "box" in call]
    assert len([call for call in repository.calls if "uv --no-config venv" in call]) == 1


def test_two_spellings_of_a_list_do_not_hide_an_incompatible_installer(
    repository: Repository, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _installer(repository)
    repository.host.block["reload"] = {"check": ["{release}/venv/bin/example", "may-reload"]}
    _ = repository.host.write(repository.root / "example")
    repository.put("box/products.yaml", {"products": ["example/config.yaml"]})
    _product_lists(repository, {"./box/products.yaml": "box", "box/products.yaml": "own"})
    _old_installer(repository, monkeypatch)
    assert repository.check() == 1
    assert "example/config.yaml: installer box: deploy: Value error, unknown key at position " in capsys.readouterr().err


def test_since_checks_a_new_installer_when_only_the_list_mapping_changes(
    repository: Repository, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _installer(repository)
    repository.host.block["reload"] = {"check": ["{release}/venv/bin/example", "may-reload"]}
    _ = repository.host.write(repository.root / "example")
    repository.put("box/products.yaml", {"products": ["example/config.yaml"]})
    _product_lists(repository, {"box/products.yaml": "own"})
    _old_installer(repository, monkeypatch)
    assert repository.check() == 0
    _ = capsys.readouterr()
    _ = repository.git("commit", "--quiet", "-m", "base")
    _product_lists(repository, {"box/products.yaml": "box"})
    assert repository.check("--since", "HEAD") == 1
    assert "example/config.yaml: installer box: deploy: Value error, unknown key at position " in capsys.readouterr().err


def test_an_installer_waiting_for_a_release_cannot_use_another_products_build(
    repository: Repository, capsys: pytest.CaptureFixture[str]
) -> None:
    _installer(repository, "a+b")
    released = yaml.safe_load((repository.root / "a+b/config.yaml").read_text())
    released["deploy"]["product"] = "released"
    repository.put("a+b/config.yaml", released)
    waiting = yaml.safe_load((repository.root / "waiting/config.yaml").read_text())
    waiting["deploy"]["source"]["config"] = "a/b/config.yaml"
    repository.put("a/b/config.yaml", waiting)
    repository.put("a/b/check.yaml", {"first_release": True})
    repository.put("products.yaml", {"products": ["example/config.yaml"]})
    _product_lists(repository, {"products.yaml": "a/b"})
    assert repository.check() == 1
    assert capsys.readouterr().err.strip() == "products.yaml: installer a/b: no release was built for it"


class Releases:
    """GitHub's releases of `nousergon/example`. A lock is its version's name."""

    def __init__(self, host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = datetime(2030, 3, 1, 13, tzinfo=timezone.utc)
        self.listed: list[dict[str, Any]] = []
        host.block |= {
            "lock_path": None, "package": "example", "lock_asset": "example.lock", "workers": [], "enable": [TIMER],
            "health": {"seconds": 1}, "credentials": {"ssm_prefix": "/example/", "region": "example-region"},
            "release": {"versions": "1.*"},
        }
        host.unit_content[WORKER] = "[Service]\n"
        monkeypatch.setattr(host_deploy, "api_json", self.answer)
        monkeypatch.setattr(host_deploy.time, "time", lambda: self.now.timestamp())
        monkeypatch.setattr(host_release, "download", lambda url: url.split("/")[-2].encode())

    def answer(self, _method: str, path: str, _token: str) -> tuple[object, str]:
        assert path.startswith("/repos/nousergon/example/releases?")
        return (self.listed if path.endswith("&page=1") else []), ""

    def publish(self, version: str, hour: int, **changes: object) -> dict[str, Any]:
        digest = hashlib.sha256(f"v{version}".encode()).hexdigest()
        self.listed.insert(0, {
            "tag_name": f"v{version}", "published_at": f"2030-03-01T{hour:02}:00:00Z", "draft": False, "prerelease": False,
            "immutable": True, "assets": [{"name": "example.lock", "digest": f"sha256:{digest}"}], **changes})
        return self.listed[0]


@pytest.fixture
def releases(host: Host, monkeypatch: pytest.MonkeyPatch) -> Releases:
    return Releases(host, monkeypatch)


def running_version(host: Host) -> str:
    return host_deploy.load(host.root / "current/config/config.yaml").release.version


def deploy_once(host: Host, tmp_path: Path) -> str:
    """One run of the deployer: `ok`, or why not."""
    running = host_deploy.load(host.write(tmp_path / "bootstrap"))
    deployer = host_release.Deployer(host_deploy.spec(running), run=host.run, units_dir=host.units, sleep=host.slept.append,
                                     clock=lambda: sum(host.slept), fetch_url=lambda url: url.split("/")[-2].encode())
    with deployer.locked():
        try:
            status, summary = deployer.deploy()
        except host_release.Refused as failure:
            return str(failure)
    return status if status == "ok" else summary


def test_a_host_takes_the_newest_release_of_the_last_period_and_never_goes_back_by_itself(
    host: Host, releases: Releases, tmp_path: Path
) -> None:
    for version, hour in (("1.9", 1), ("1.10", 11), ("2.0", 11), ("1.11", 12), ("1.12", 13)):
        _ = releases.publish(version, hour)
    assert deploy_once(host, tmp_path) == "ok" and running_version(host) == "1.11"  # 2.0 is another line of versions
    current = (host.root / "current").resolve()
    assert current.name == f"{host.tree}-1.11"
    assert deploy_once(host, tmp_path) == "ok" and (host.root / "current").resolve() == current
    releases.now = releases.now.replace(hour=18)
    assert deploy_once(host, tmp_path) == "ok" and running_version(host) == "1.12"
    del releases.listed[0]
    assert deploy_once(host, tmp_path) == "deploy.release: running_release_not_published_and_none_newer" and running_version(host) == "1.12"
    lock = hashlib.sha256(b"v1.9").hexdigest()
    host.block["release"], host.tree = {"version": "1.9", "lock_sha256": lock}, "b" * 40  # a person's way back
    assert deploy_once(host, tmp_path) == "ok" and running_version(host) == "1.9"
    host.block["release"], host.tree = {"versions": "1.*"}, "c" * 40
    assert deploy_once(host, tmp_path) == "ok" and running_version(host) == "1.11"


def test_an_activation_that_was_cut_short_is_finished_while_github_names_no_release(
    host: Host, releases: Releases, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ = releases.publish("1.1", 1)
    assert deploy_once(host, tmp_path) == "ok"
    _ = releases.publish("1.2", 2)

    def cut_short(*_: object) -> float:
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(host_release.Deployer, "prove", cut_short)
        with pytest.raises(KeyboardInterrupt):
            _ = deploy_once(host, tmp_path)
    assert host_release.Activation.read(host.root) is not None
    releases.listed.clear()
    assert deploy_once(host, tmp_path) == "deploy.release: no_published_release"
    assert host_release.Activation.read(host.root) is None and running_version(host) == "1.2"


def test_a_failed_version_is_not_started_again_until_there_is_a_newer_one(
    host: Host, releases: Releases, tmp_path: Path
) -> None:
    _ = releases.publish("1.1", 1)
    assert deploy_once(host, tmp_path) == "ok"
    _ = releases.publish("1.2", 2)
    host.block["health"] = {"seconds": 1, "commands": [["{release}/probe"]]}
    host.tree = "b" * 40
    host.failing = f"{host.tree}-1.2/probe"
    assert "failed activation and is held" in deploy_once(host, tmp_path) and running_version(host) == "1.1"
    host.failing = ""
    assert deploy_once(host, tmp_path) == f"{'b' * 12} (1.2) held after a failed activation"
    assert running_version(host) == "1.1"
    _ = releases.publish("1.3", 3)
    assert deploy_once(host, tmp_path) == "ok" and running_version(host) == "1.3"


def test_a_newer_release_that_does_not_install_keeps_the_running_one_from_being_repaired(
    host: Host, releases: Releases, tmp_path: Path
) -> None:
    _ = releases.publish("1.1", 1)
    assert deploy_once(host, tmp_path) == "ok"
    (host.units / TIMER).unlink()
    _ = releases.publish("1.2", 2, assets=[{"name": "example.lock", "digest": f"sha256:{'0' * 64}"}])
    assert deploy_once(host, tmp_path) == "the lock does not match the pinned lock_sha256"
    assert (host.units / TIMER).is_symlink() and running_version(host) == "1.1"


@pytest.mark.parametrize(("change", "refusal"), [
    ({"immutable": False}, "release_can_be_altered"),
    ({"assets": [{"name": "example.lock", "digest": f"sha256:{'0' * 64}"}]}, "the lock does not match the pinned lock_sha256"),
])
def test_a_release_that_could_be_another_one_tomorrow_is_not_installed(
    host: Host, releases: Releases, tmp_path: Path, change: dict[str, Any], refusal: str
) -> None:
    _ = releases.publish("1.1", 1, **change)
    assert deploy_once(host, tmp_path).endswith(refusal)
    assert not (host.root / "current").exists()


@pytest.mark.parametrize(("release", "clue"), [
    ({"versions": "1.*", "version": "1.1", "lock_sha256": "0" * 64}, "names a version and versions"),
    ({"version": "1.1"}, "set together"),
    ({"staged": False}, "names a version with its lock_sha256, or versions"),
    ({"versions": "1.*", "every_hours": 0}, "every_hours"),
])
def test_a_release_line_that_says_two_things_or_nothing_is_refused(
    host: Host, releases: Releases, tmp_path: Path, release: dict[str, Any], clue: str
) -> None:
    _ = releases.publish("1.1", 1)
    host.block["release"] = release
    with pytest.raises(host_release.Refused, match=clue):
        host_deploy.choose(host.write(tmp_path / "product"), None, lambda: "read-token")


def test_a_host_that_chooses_a_version_cannot_compare_it_without_the_packages_name(
    host: Host, releases: Releases, tmp_path: Path
) -> None:
    _ = releases.publish("1.1", 1)
    host.block |= {"package": "", "release_url_template": "https://github.com/nousergon/example/releases/download/v{version}/{asset}"}
    with pytest.raises(host_release.Refused, match="needs package, lock_asset and credentials"):
        host_deploy.choose(host.write(tmp_path / "product"), None, lambda: "read-token")


def test_a_configuration_repository_is_checked_with_the_release_that_its_host_would_take(
    repository: Repository, releases: Releases, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _ = releases.publish("1.0", 1)
    _ = repository.host.write(repository.root / "example")
    monkeypatch.setattr(host_deploy, "app_signing_works", lambda: None)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert repository.check() == 1
    assert "GITHUB_TOKEN is not set" in capsys.readouterr().err
    monkeypatch.setenv("GITHUB_TOKEN", "read-token")
    assert repository.check() == 0, capsys.readouterr().err
    assert '"version"' not in (repository.root / "example/config.yaml").read_text()  # only its copy is changed


def test_a_product_s_own_command_is_given_the_token_that_lists_releases(
    repository: Repository, releases: Releases, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _ = releases.publish("1.0", 1)
    _ = repository.host.write(repository.root / "example")
    inherited: list[str | None] = []

    def run(argv: Sequence[str], *, show_failure: bool = False) -> str:
        inherited.append(os.environ.get("GITHUB_" + "TOKEN"))
        return repository.run(argv, show_failure=show_failure)

    monkeypatch.setattr(host_deploy, "run_command", run)
    monkeypatch.setattr(host_deploy, "app_signing_works", lambda: None)
    monkeypatch.setenv("GITHUB_TOKEN", "read-token")
    assert repository.check() == 0, capsys.readouterr().err
    assert inherited and set(inherited) == {None}


def test_a_product_that_moves_from_a_version_to_a_pattern_is_checked_with_an_older_release_than_its_host_keeps(
    repository: Repository, releases: Releases, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(host_deploy, "app_signing_works", lambda: None)
    monkeypatch.setenv("GITHUB_TOKEN", "read-token")
    _, _ = releases.publish("0.9", 1), releases.publish("1.0", 13)  # the next period's
    repository.host.block["release"] = {"version": "1.0", "lock_sha256": hashlib.sha256(b"v1.0").hexdigest()}
    _ = repository.host.write(repository.root / "example")
    assert repository.check() == 0, capsys.readouterr().err
    _ = repository.git("commit", "--quiet", "-m", "base")
    repository.host.block["release"] = {"versions": "*"}
    _ = repository.host.write(repository.root / "example")
    monkeypatch.setenv("GITHUB_TOKEN", "read-token")
    built: list[str] = []
    monkeypatch.setattr(host_release, "download", lambda url: built.append(url) or url.split("/")[-2].encode())
    assert repository.check("--since", "HEAD") == 0, capsys.readouterr().err
    assert {url.split("/")[-2] for url in built} == {"v1.0"}
    del releases.listed[0]
    monkeypatch.setenv("GITHUB_TOKEN", "read-token")
    assert repository.check("--since", "HEAD") == 1
    assert "running_release_not_published_and_none_newer" in capsys.readouterr().err
