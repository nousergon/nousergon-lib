"""Recorded systemd answers: no live host, credentials or version-specific clock APIs."""

from __future__ import annotations

import errno
import json
import os
import stat
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from nousergon_lib import box_units
from nousergon_lib.host_release import CommandFailed
from nousergon_lib.run_check import derive

NOW = datetime.fromtimestamp(1700000100, timezone.utc)
CONFIG = box_units.Config(check_id="example-units", bucket="example-bucket", cadence_minutes=5,
                          grace_minutes=2, unit_paths=["/etc/systemd/", "/opt/"],
                          pointer_keys=["ROUTER_CREDENTIAL_SECRET", "API_TOKEN"])
RUNNING = """Id=example-worker@one.service
LoadState=loaded
ActiveState=active
SubState=running
Result=success
UnitFileState=enabled
InvocationID=0123456789abcdef0123456789abcdef
TriggeredBy=example-worker.timer
ActiveEnterTimestamp=@1700000000
StateChangeTimestamp=@1700000001
ExecMainStartTimestamp=@1700000000
ExecMainExitTimestamp=@0
CPUUsageNSec=20000000000
MemoryCurrent=4096
TasksCurrent=3
NRestarts=0
ControlGroup=/example.slice/worker"""
FINISHED = """Id=example-job.service
LoadState=loaded
ActiveState=inactive
SubState=dead
Result=success
UnitFileState=static
InvocationID=
TriggeredBy=example-job.timer
ActiveEnterTimestamp=
StateChangeTimestamp=@1700000005
ExecMainStartTimestamp=@1700000000
ExecMainExitTimestamp=@1700000005
CPUUsageNSec=1000000000
MemoryCurrent=[not set]
TasksCurrent=18446744073709551615
NRestarts=0
ControlGroup="""

# What systemd 252 prints: microseconds, and null for a timer that never started its unit.
TIMERS = """[{"next":null,"left":null,"last":1700000000500000,"passed":1,"unit":"example-clock.timer","activates":"example-clock.service"},
{"next":1700000200000000,"left":1,"last":null,"passed":null,"unit":"example-new.timer","activates":"example-new.service"}]"""


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(box_units, "CGROUP_ROOT", tmp_path / "cgroup")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 8192 kB\nMemAvailable: 2048 kB\n", encoding="utf-8")
    monkeypatch.setattr(box_units, "MEMINFO", meminfo)
    monkeypatch.setattr(box_units.os, "cpu_count", lambda: 4)
    monkeypatch.setattr(box_units.os, "getloadavg", lambda: (0.5, 1.0, 2.0))
    monkeypatch.setenv("INVOCATION_ID", "example-run")
    peak = box_units.CGROUP_ROOT / "example.slice/worker/memory.peak"
    peak.parent.mkdir(parents=True)
    peak.write_text("8192\n", encoding="utf-8")


def recorded(monkeypatch: pytest.MonkeyPatch, loaded: str, installed: str, shown: str) -> list[list[str]]:
    """``example-alias.service`` is another name of ``example-job.service``; only ``example-`` units are the operator's."""
    calls: list[list[str]] = []

    def run(argv: Sequence[str]) -> str:
        calls.append(list(argv))
        if argv[2] == "--property=Id,FragmentPath":
            names = [name.replace("-alias", "-job") for name in argv[4:]]
            return "\n\n".join(f"Id={name}\nFragmentPath={'/etc' if name.startswith('example-') else '/usr/lib'}/systemd/system/{name}"
                               for name in names)
        return {"list-units": loaded, "list-unit-files": installed, "show": shown, "list-timers": TIMERS}[argv[1]]

    monkeypatch.setattr(box_units, "run_command", run)
    return calls


def test_a_missing_value_is_null_and_never_zero(host: None, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = recorded(monkeypatch, "example-worker@one.service loaded active running\nexample-job.service loaded inactive dead",
                     "example-job.service static", RUNNING + "\n\n" + FINISHED)
    document, measured, _ = box_units.read_units(CONFIG, NOW)
    assert measured.state == "ok"
    assert measured.detail == "2 units read"
    assert document.model_dump() == {
        "generated_utc": "2023-11-14T22:15:00+00:00",
        "host": {"vcpus": 4, "load_1m": 0.5, "mem_available_bytes": 2097152},
        "rows": [
            {"unit": "example-job.service", "kind": "service", "template": None,
             "active_state": "inactive", "sub_state": "dead", "result": "success", "enabled_state": "static",
             "started_by": ["example-job.timer"], "invocation_id": None, "since": None,
             "changed": "2023-11-14T22:13:25+00:00", "last_trigger": None, "cpu_seconds": 1.0,
             "avg_cpu_share_pct": None, "last_run_seconds": 5.0, "memory_current_bytes": None,
             "memory_peak_bytes": None, "tasks": None, "restarts": 0},
            {"unit": "example-worker@one.service", "kind": "service", "template": "example-worker@.service",
             "active_state": "active", "sub_state": "running", "result": "success", "enabled_state": "enabled",
             "started_by": ["example-worker.timer"], "invocation_id": "0123456789abcdef0123456789abcdef",
             "since": "2023-11-14T22:13:20+00:00", "changed": "2023-11-14T22:13:21+00:00", "last_trigger": None,
             "cpu_seconds": 20.0, "avg_cpu_share_pct": 5.0, "last_run_seconds": None,
             "memory_current_bytes": 4096, "memory_peak_bytes": 8192, "tasks": 3, "restarts": 0},
        ],
    }
    assert calls == [
        ["systemctl", "list-units", "--all", "--plain", "--no-legend", "--full", "--type=service,timer,slice"],
        ["systemctl", "list-unit-files", "--plain", "--no-legend", "--full", "--type=service,timer,slice"],
        ["systemctl", "show", "--property=Id,FragmentPath", "--", "example-job.service", "example-worker@one.service"],
        ["systemctl", "show", "--timestamp=unix", "--property=" + ",".join(box_units.PROPERTIES), "--",
         "example-job.service", "example-worker@one.service"],
    ]
    with pytest.raises(ValidationError):
        document.rows[0].tasks = 0


@pytest.mark.parametrize("loaded,shown", [
    ("example-worker@one.service\nexample-job.service", RUNNING),
    ("", ""),
    ("example-worker@one.service\nexample-job.service", RUNNING + "\n\nActiveState=inactive"),
    ("example-worker@one.service\nexample-job.service", RUNNING + "\n\n" + RUNNING),
])
def test_a_unit_that_gave_no_answer_makes_the_record_unknown(
    host: None, monkeypatch: pytest.MonkeyPatch, loaded: str, shown: str
) -> None:
    calls = recorded(monkeypatch, loaded, "", shown)
    _, measured, _ = box_units.read_units(CONFIG, NOW)
    assert measured.state == "unknown"
    status, _, findings = derive([measured], ("systemd-read",), NOW, NOW)
    assert status == "error"  # run_check represents an unknown measurement as an error record
    assert findings[0]["key"] == "systemd-read"
    assert len(calls) == (4 if loaded else 2)


@pytest.mark.parametrize("shown", [
    "Id=example-job.service\nFragmentPath=/etc/systemd/system/example-job.service",
    "Id=example-job.service\nFragmentPath=/etc/systemd/system/example-job.service\n\n"
    "FragmentPath=/etc/systemd/system/example-worker@one.service",
])
def test_a_unit_whose_place_systemd_does_not_say_makes_the_record_unknown(
    host: None, monkeypatch: pytest.MonkeyPatch, shown: str
) -> None:
    """A ``show`` block without an ``Id`` used to raise ``KeyError`` out of ``read_units`` and record nothing."""
    def run(argv: Sequence[str]) -> str:
        if argv[1] == "list-units":
            return "example-worker@one.service\nexample-job.service"
        if argv[1] == "list-unit-files":
            return ""
        if argv[1] == "show" and argv[2] == "--property=Id,FragmentPath":
            return shown
        raise AssertionError(f"unexpected systemctl call: {argv}")

    monkeypatch.setattr(box_units, "run_command", run)
    document, measured, _ = box_units.read_units(CONFIG, NOW)
    assert measured.state == "unknown"
    assert document.rows == []


def test_the_operators_units_are_read_by_where_their_file_is_also_when_systemd_unloaded_them(
    host: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = recorded(monkeypatch, "other-worker.service loaded active running\nexample-worker@.service loaded inactive dead",
                     "example-job.service static\nexample-alias.service alias\nexample-worker@.service disabled\nexample-worker@.timer disabled\n"
                     "other-job.service enabled", FINISHED)
    document, measured, _ = box_units.read_units(CONFIG, NOW)
    assert [row.unit for row in document.rows] == ["example-job.service"]
    assert measured.state == "ok"
    assert calls[-1][-2:] == ["--", "example-job.service"]


@pytest.mark.parametrize("kind,active", [("timer", "active"), ("slice", "active"), ("service", "failed")])
def test_component_failure_is_not_a_collector_finding_and_only_active_services_have_cpu_share(
    host: None, monkeypatch: pytest.MonkeyPatch, kind: str, active: str
) -> None:
    name = f"example-clock.{kind}"
    shown = RUNNING.replace("example-worker@one.service", name).replace("ActiveState=active", f"ActiveState={active}")
    shown = shown.replace("Result=success", "Result=exit-code").replace("ControlGroup=/example.slice/worker", "ControlGroup=/gone")
    recorded(monkeypatch, name, "", shown)
    document, measured, _ = box_units.read_units(CONFIG, NOW)
    row = document.rows[0]
    assert measured.state == "ok"
    assert row.kind == kind
    assert row.avg_cpu_share_pct is None
    assert row.last_trigger == ("2023-11-14T22:13:20.500000+00:00" if kind == "timer" else None)
    assert row.memory_peak_bytes is None
    assert row.result == "exit-code"


def test_a_timer_that_never_started_its_unit_has_no_last_trigger(host: None, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded(monkeypatch, "example-new.timer", "", RUNNING.replace("example-worker@one.service", "example-new.timer"))
    document, measured, _ = box_units.read_units(CONFIG, NOW)
    assert measured.state == "ok"
    assert document.rows[0].last_trigger is None


@pytest.mark.parametrize("missing", ["", "[not set]", "infinity", "18446744073709551615"])
def test_unavailable_counters_do_not_become_zero(
    host: None, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    shown = RUNNING.replace("CPUUsageNSec=20000000000", f"CPUUsageNSec={missing}")
    shown = shown.replace("NRestarts=0", f"NRestarts={missing}").replace("TasksCurrent=3", f"TasksCurrent={missing}")
    recorded(monkeypatch, "example-worker@one.service", "", shown)
    document, _, _ = box_units.read_units(CONFIG, NOW)
    row = document.rows[0]
    assert (row.cpu_seconds, row.avg_cpu_share_pct, row.restarts, row.tasks) == (None, None, None, None)


def test_unavailable_host_values_are_null(host: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(box_units, "MEMINFO", tmp_path / "missing")
    monkeypatch.setattr(box_units.os, "cpu_count", lambda: None)

    def unavailable() -> tuple[float, float, float]:
        raise OSError("private error text")

    monkeypatch.setattr(box_units.os, "getloadavg", unavailable)
    recorded(monkeypatch, "example-worker@one.service", "", RUNNING)
    document, _, _ = box_units.read_units(CONFIG, NOW)
    assert document.host.model_dump() == {"vcpus": None, "load_1m": None, "mem_available_bytes": None}
    assert document.rows[0].avg_cpu_share_pct is None


def test_command_failure_is_unknown_without_command_output(
    host: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def failed(_argv: Sequence[str]) -> str:
        raise CommandFailed(1)

    monkeypatch.setattr(box_units, "run_command", failed)
    measured = box_units.measure(CONFIG, NOW, False)
    assert measured[0].state == "unknown"
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert lines[0] == {"component": "box-units", "step": "read", "run_id": "example-run", "state": "unknown", "units": 0,
                        "unit_secrets": "unknown"}
    assert lines[1]["rows"] == []


@pytest.mark.parametrize("text", [
    "unit_paths: []", "unit_paths: ['']", "unit_paths: [7]", "unit_paths: [/opt]", "unit_paths: [opt/]",
    "cadence_minutes: '5'", "cadence_minutes: true", "cadence_minutes: 0", "grace_minutes: 0",
    "check_id: bad/id", "bucket: ''", "unexpected: secret", "bucket: first\nbucket: secret",
])
def test_bad_config_prints_one_safe_json_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    settings = CONFIG.model_dump()
    # Replace the tested key rather than introduce an unintended duplicate.
    key = text.partition(":")[0]
    settings.pop(key, None)
    import yaml

    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(settings) + text + "\n", encoding="utf-8")
    assert box_units.main(["--config", str(config)]) == 1
    output = capsys.readouterr().out
    assert len(output.splitlines()) == 1
    assert json.loads(output)["step"] == "config"
    assert "secret" not in output


def test_cli_prints_record_and_publish_uses_rehearsal_namespace(
    host: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import yaml

    from nousergon_lib import run_check as checks

    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(CONFIG.model_dump()), encoding="utf-8")
    recorded(monkeypatch, "example-job.service", "", FINISHED)
    stored: list[dict[str, object]] = []

    class S3:
        def put_object(self, **fields: object) -> None:
            stored.append(fields)

    class Boto:
        @staticmethod
        def client(service: str) -> S3:
            assert service == "s3"
            return S3()

    # Patch only this module's dynamic import; changing importlib globally would
    # break unrelated imports in the complete Python-version test matrix.
    class Imports:
        @staticmethod
        def import_module(name: str) -> type[Boto]:
            assert name == "boto3"
            return Boto

    monkeypatch.setattr(box_units, "importlib", Imports)
    monkeypatch.setattr(box_units.rehearsal, "rehearsal_token", lambda: "example-rehearsal")
    monkeypatch.setattr(checks, "emit", lambda envelope, **_kwargs: envelope)
    assert box_units.main(["--config", str(config)]) == 1  # run_check dry runs return 1
    output = capsys.readouterr().out
    assert '"status": "ok"' in output
    assert '"rows":[{' in output
    assert stored == []
    assert box_units.main(["--config", str(config), "--publish"]) == 0
    assert len(stored) == 1
    assert stored[0]["Key"] == box_units.rehearsal.namespaced_key(
        "ops/checks/example-units/units.json", "example-rehearsal")
    assert stored[0]["Bucket"] == CONFIG.bucket
    assert stored[0]["ContentType"] == "application/json"
    assert json.loads(stored[0]["Body"])["rows"][0]["unit"] == "example-job.service"
    output = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["step"] for line in output] == ["read", "published", "check"]
    assert all(line["run_id"] == "example-run" for line in output[:2])


SECRET = "hunter2-example-value"


@pytest.mark.parametrize(("environment", "files", "state"), [
    # A literal credential in Environment= is shown to every local user by systemctl show.
    (f"GITHUB_TOKEN={SECRET} REGION=us-east-1", "", "attention"),
    (f'"DATABASE_URL=postgresql://app:{SECRET}@db.example/app"', "", "attention"),
    # A key that only ends near the word, a path and an SSM name are pointers, not secrets.
    ("GITHUB_TOKEN_FILE=/run/box-secrets/GITHUB_TOKEN API_KEY=/alpha/example/key "
     "HEALTHCHECKS_API_KEY=ssm:/example/key", "", "ok"),
    # A credential's bare name, which the job looks up, and a reference are pointers too.
    # A key the config lists as holding a credential's bare name, and a reference, are pointers too.
    ("ROUTER_CREDENTIAL_SECRET=ROUTER_CONSUMER_EXAMPLE DB_PASS=$DB_PASS", "", "ok"),
    # A literal in capitals is still a literal under a key the config does not list.
    ("GITHUB_TOKEN=ABC123DEF", "", "attention"),
    ("", "{capitals} (ignore_errors=no)", "attention"),
    (f"SENTRY_DSN={SECRET}", "", "attention"),
    (f'"BROKER_URL=amqp://:{SECRET}@mq.example/"', "", "attention"),
    ("", "{world} (ignore_errors=no)", "attention"),
    # A file others can read that holds settings and credential names only is fine.
    ("", "{names} (ignore_errors=no)", "ok"),
    ("", "{private} (ignore_errors=no)", "ok"),
    ("", "{absent} (ignore_errors=yes)", "ok"),
    ("", "{absent} (ignore_errors=no)", "ok"),  # nothing to expose: systemd won't even start the unit
])
def test_a_unit_that_shows_a_credential_to_other_users_is_a_finding_that_never_repeats_the_value(
    host: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    environment: str, files: str, state: str,
) -> None:
    world, private, names = tmp_path / "world.env", tmp_path / "private.env", tmp_path / "names.env"
    for path, mode in ((world, 0o644), (private, 0o600)):
        path.write_text(f"# settings\nREGION=us-east-1\nTOKEN={SECRET}\n", encoding="utf-8")
        path.chmod(mode)
    names.write_text("# settings\nREGION=us-east-1\nAPI_TOKEN=ROUTER_CONSUMER_EXAMPLE\n", encoding="utf-8")
    names.chmod(0o644)
    capitals = tmp_path / "capitals.env"
    capitals.write_text("DB_PASSWORD=HUNTER2\n", encoding="utf-8")
    capitals.chmod(0o644)
    listed = "\n".join(f"EnvironmentFiles={line}" for line in files.format(
        world=world, private=private, names=names, capitals=capitals, absent=tmp_path / "absent").splitlines())
    shown = RUNNING + f"\nEnvironment={environment}" + (f"\n{listed}" if listed else "")
    recorded(monkeypatch, "example-worker@one.service", "", shown)
    document, measured, secrets = box_units.read_units(CONFIG, NOW)
    assert measured.state == "ok"
    assert secrets.state == state
    if state == "attention":
        assert secrets.detail.startswith("example-worker@one.service: ")
        assert secrets.condition == "unit_secrets"
    box_units.measure(CONFIG, NOW, publish=False)
    assert SECRET not in secrets.detail + document.model_dump_json() + capsys.readouterr().out


def test_two_environment_files_are_both_read(host: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    first, second = tmp_path / "first.env", tmp_path / "second.env"
    first.write_text("A=1\n", encoding="utf-8")
    first.chmod(0o600)
    second.write_text(f"B_TOKEN={SECRET}\n", encoding="utf-8")
    second.chmod(0o644)
    recorded(monkeypatch, "example-worker@one.service", "", RUNNING + f"\nEnvironmentFiles={first} (ignore_errors=no)"
             f"\nEnvironmentFiles={second} (ignore_errors=no)")
    _, measured, secrets = box_units.read_units(CONFIG, NOW)
    assert (measured.state, secrets.state) == ("ok", "attention")



@pytest.mark.parametrize(("uid", "mode", "acl", "state"), [
    (0, 0o500, errno.ENODATA, "ok"),  # the box's secrets directory: only root reaches what is inside
    (1001, 0o700, errno.ENODATA, "ok"),  # the unit's own user's private directory: it holds the secret anyway
    (0, 0o500, errno.EOPNOTSUPP, "ok"),  # the same on ramfs, which holds no ACL at all
    (0, 0o750, errno.ENODATA, "unknown"),  # its group may search it, so a world-readable file there is readable by them
    (1000, 0o700, errno.ENODATA, "unknown"),  # another user owns it
    (0, 0o500, None, "unknown"),  # an ACL may let someone else in
    (0, 0o500, errno.EIO, "unknown"),  # whether it has one can't be read
])
def test_a_file_this_check_cannot_reach_is_healthy_only_behind_a_directory_only_its_owner_can_search(
    host: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, uid: int, mode: int, acl: int | None, state: str,
) -> None:
    """2026-12-25: the box's secrets directory is 0500 root, so the DynamicUser check got EACCES on every run and the
    measurement was unknown. A refusal proves only what this process can't reach, so only a directory that no user but
    root can search makes the file safe; any other refusal stays unknown. 2026-12-26: the box's older product units keep
    their environment files in their own user's 0700 home, so that user, the unit's own, counts as an owner too."""
    closed = tmp_path / "box-secrets"
    hidden = closed / "env"
    real_stat = os.stat

    def refused(path: object, *args: object, **kwargs: object) -> os.stat_result:
        if str(path) == str(hidden):
            raise PermissionError(13, "Permission denied")
        if str(path) == str(closed):
            return os.stat_result((stat.S_IFDIR | mode, 0, 0, 2, uid, 0, 0, 0, 0, 0))
        return real_stat(path, *args, **kwargs)  # pyright: ignore[reportArgumentType]

    def xattr(path: object, name: str) -> bytes:
        if acl is None:
            return b"acl"
        raise OSError(acl, os.strerror(acl))

    monkeypatch.setattr(box_units.os, "stat", refused)
    monkeypatch.setattr(box_units.os, "getxattr", xattr)
    monkeypatch.setattr(box_units.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid={"example": 1001}[name]))
    recorded(monkeypatch, "example-worker@one.service", "",
             RUNNING + f"\nEnvironmentFiles={hidden} (ignore_errors=no)\nUser=example")
    _, measured, secrets = box_units.read_units(CONFIG, NOW)
    assert (measured.state, secrets.state) == ("ok", state)
    if state == "unknown":  # the record names the unit to look at, so nobody has to rerun the check to find it
        assert secrets.detail.startswith(f"not measured: example-worker@one.service: {hidden} ")
        assert "behind" in secrets.detail or "ACL" in secrets.detail
