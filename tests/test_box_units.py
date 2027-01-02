"""Recorded systemd answers: no live host, credentials or version-specific clock APIs."""

from __future__ import annotations

import errno
import json
import os
import stat
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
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
MemoryMax=infinity
MemoryHigh=1363148800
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


def recorded(monkeypatch: pytest.MonkeyPatch, loaded: str, installed: str, shown: str,
             journal: str | CommandFailed | None = None,
             commands: Mapping[str, str | Mapping[str, Sequence[Sequence[str]]]] | None = None) -> list[list[str]]:
    """``example-alias.service`` is another name of ``example-job.service``; only ``example-`` units are the operator's."""
    calls: list[list[str]] = []

    def run(argv: Sequence[str]) -> str:
        calls.append(list(argv))
        if argv[0] == "journalctl":
            assert journal is not None
            if isinstance(journal, CommandFailed):
                raise journal
            return journal
        if argv[0] == "busctl":
            told = (commands or {}).get(argv[4].rpartition("/")[2], {})
            return told if isinstance(told, str) else "\n".join(
                json.dumps({"type": "a(sasbttttuii)", "data": [[line[0], line, False, 0, 0, 0, 0, 0, 0, 0] for line in told.get(name, [])]})
                for name in argv[6:])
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
        "schema_version": 2,
        "generated_utc": "2023-11-14T22:15:00+00:00",
        "host": {"vcpus": 4, "load_1m": 0.5, "mem_total_bytes": 8388608, "mem_available_bytes": 2097152},
        "rows": [
            {"unit": "example-job.service", "kind": "service", "template": None,
             "active_state": "inactive", "sub_state": "dead", "result": "success", "enabled_state": "static",
             "started_by": ["example-job.timer"], "invocation_id": None, "since": None,
             "changed": "2023-11-14T22:13:25+00:00", "last_trigger": None, "cpu_seconds": 1.0,
             "avg_cpu_share_pct": None, "cpu_pct_interval": None, "last_run_seconds": 5.0, "memory_current_bytes": None,
             "memory_peak_bytes": None, "memory_max_bytes": None, "memory_high_bytes": None, "tasks": None, "restarts": 0},
            {"unit": "example-worker@one.service", "kind": "service", "template": "example-worker@.service",
             "active_state": "active", "sub_state": "running", "result": "success", "enabled_state": "enabled",
             "started_by": ["example-worker.timer"], "invocation_id": "0123456789abcdef0123456789abcdef",
             "since": "2023-11-14T22:13:20+00:00", "changed": "2023-11-14T22:13:21+00:00", "last_trigger": None,
             "cpu_seconds": 20.0, "avg_cpu_share_pct": 5.0, "cpu_pct_interval": None, "last_run_seconds": None,
             "memory_current_bytes": 4096, "memory_peak_bytes": 8192, "memory_max_bytes": None,
             "memory_high_bytes": 1363148800, "tasks": 3, "restarts": 0},
        ],
    }
    assert calls == [
        ["systemctl", "list-units", "--all", "--plain", "--no-legend", "--full", "--type=service,timer,slice"],
        ["systemctl", "list-unit-files", "--plain", "--no-legend", "--full", "--type=service,timer,slice"],
        ["systemctl", "show", "--property=Id,FragmentPath", "--", "example-job.service", "example-worker@one.service"],
        ["systemctl", "show", "--timestamp=unix", "--property=" + ",".join(box_units.PROPERTIES), "--",
         "example-job.service", "example-worker@one.service"],
        *(["busctl", "--json=short", "get-property", "org.freedesktop.systemd1", f"/org/freedesktop/systemd1/unit/{unit}",
           "org.freedesktop.systemd1.Service", *box_units.COMMANDS] for unit in ("example_2djob_2eservice", WORKER)),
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
    assert len([call for call in calls if call[0] == "systemctl"]) == (4 if loaded else 2)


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
    assert calls[-2][-2:] == ["--", "example-job.service"]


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
    assert document.host.model_dump() == {"vcpus": None, "load_1m": None, "mem_total_bytes": None,
                                          "mem_available_bytes": None}
    assert document.rows[0].avg_cpu_share_pct is None


LATER = NOW + timedelta(seconds=900)
ONE = "example-worker@one.service"


def _shares(monkeypatch: pytest.MonkeyPatch, stored: list[dict[str, str | bytes]], state: Path,
            scans: Sequence[tuple[datetime, str]]) -> list[float | None]:
    """``cpu_pct_interval`` in each published document, one scan after another."""
    shares: list[float | None] = []
    for at, shown in scans:
        recorded(monkeypatch, ONE, "", shown)
        box_units.measure(CONFIG, at, publish=True, state=state)
        published = [json.loads(put["Body"]) for put in stored if str(put["Key"]).endswith("units.json")]
        shares.append(published[-1]["rows"][0]["cpu_pct_interval"])
    return shares


def _used(seconds: int, invocation: str = "0123456789abcdef0123456789abcdef") -> str:
    return (RUNNING.replace("CPUUsageNSec=20000000000", f"CPUUsageNSec={seconds * 10**9}")
            .replace("InvocationID=0123456789abcdef0123456789abcdef", f"InvocationID={invocation}"))


def test_the_cpu_share_since_the_last_scan_is_of_the_whole_host(
    host: None, monkeypatch: pytest.MonkeyPatch, stored: list[dict[str, str | bytes]], tmp_path: Path
) -> None:
    monkeypatch.setattr(box_units.os, "cpu_count", lambda: 2)
    assert _shares(monkeypatch, stored, tmp_path, [
        (NOW, _used(20)), (LATER, _used(50)), (LATER + timedelta(seconds=900), _used(50))]) == [None, 1.67, 0.0]


@pytest.mark.parametrize("again", [
    (LATER, _used(5)), (LATER, _used(50, "fedcba9876543210fedcba9876543210")), (LATER, _used(50, "")),
    (LATER, RUNNING.replace("CPUUsageNSec=20000000000", "CPUUsageNSec=[not set]")), (NOW, _used(50)),
], ids=["counter-went-down", "another-start", "start-not-known", "counter-missing", "clock-stood-still"])
def test_a_unit_that_started_again_gets_no_invented_cpu_share(
    host: None, monkeypatch: pytest.MonkeyPatch, stored: list[dict[str, str | bytes]], tmp_path: Path,
    again: tuple[datetime, str]
) -> None:
    assert _shares(monkeypatch, stored, tmp_path, [(NOW, _used(20)), again]) == [None, None]


@pytest.mark.parametrize("broken", [
    ("}", ""), (NOW.isoformat(), "yesterday"), (NOW.isoformat(), NOW.replace(tzinfo=None).isoformat()),
], ids=["cut-off", "no-time", "time-without-a-zone"])
def test_a_lost_or_broken_last_scan_costs_one_cpu_share_only(
    host: None, monkeypatch: pytest.MonkeyPatch, stored: list[dict[str, str | bytes]], tmp_path: Path,
    broken: tuple[str, str]
) -> None:
    assert _shares(monkeypatch, stored, tmp_path, [(NOW, _used(20))]) == [None]
    last = tmp_path / "previous.json"
    assert broken[0] in last.read_text(encoding="utf-8")
    last.write_text(last.read_text(encoding="utf-8").replace(*broken), encoding="utf-8")
    assert _shares(monkeypatch, stored, tmp_path, [
        (LATER, _used(50)), (LATER + timedelta(seconds=900), _used(86))]) == [None, 1.0]


def test_only_a_complete_published_scan_replaces_the_last_one(
    host: None, monkeypatch: pytest.MonkeyPatch, stored: list[dict[str, str | bytes]], tmp_path: Path
) -> None:
    _shares(monkeypatch, stored, tmp_path, [(NOW, _used(20))])
    kept = (tmp_path / "previous.json").read_bytes()
    recorded(monkeypatch, ONE, "", _used(50))
    box_units.measure(CONFIG, LATER, publish=False, state=tmp_path)
    recorded(monkeypatch, f"{ONE}\nexample-job.service", "", _used(50))
    assert box_units.measure(CONFIG, LATER, publish=True, state=tmp_path)[0].state == "unknown"
    assert (tmp_path / "previous.json").read_bytes() == kept


def test_a_state_folder_that_cannot_be_written_does_not_stop_the_record(
    host: None, monkeypatch: pytest.MonkeyPatch, stored: list[dict[str, str | bytes]], tmp_path: Path,
    capsys: pytest.CaptureFixture[str]
) -> None:
    assert _shares(monkeypatch, stored, tmp_path / "gone", [(NOW, _used(20)), (LATER, _used(50))]) == [None, None]
    steps = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [step["state"] for step in steps if step["step"] == "kept"] == ["failed", "failed"]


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


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str | bytes]]:
    stored: list[dict[str, str | bytes]] = []

    class S3:
        def put_object(self, **fields: str | bytes) -> None:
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
    return stored


def test_cli_prints_record_and_publish_uses_rehearsal_namespace(
    host: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stored: list[dict[str, str | bytes]],
    capsys: pytest.CaptureFixture[str]
) -> None:
    import yaml

    from nousergon_lib import run_check as checks

    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(CONFIG.model_dump()), encoding="utf-8")
    recorded(monkeypatch, "example-job.service", "", FINISHED)

    def emit(envelope: object, **_kwargs: object) -> object:
        return envelope

    monkeypatch.setattr(checks, "emit", emit)
    assert box_units.main(["--config", str(config)]) == 1  # run_check dry runs return 1
    output = capsys.readouterr().out
    assert '"status": "ok"' in output
    assert '"rows":[{' in output
    assert stored == []
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    assert box_units.main(["--config", str(config), "--publish"]) == 0
    assert (tmp_path / "previous.json").exists()
    assert len(stored) == 2
    assert stored[1]["Key"] == box_units.rehearsal.namespaced_key(
        "ops/checks/example-units/failed.json", "example-rehearsal")
    assert json.loads(stored[1]["Body"]) == []
    assert stored[0]["Key"] == box_units.rehearsal.namespaced_key(
        "ops/checks/example-units/units.json", "example-rehearsal")
    assert stored[0]["Bucket"] == CONFIG.bucket
    assert stored[0]["ContentType"] == "application/json"
    assert json.loads(stored[0]["Body"])["rows"][0]["unit"] == "example-job.service"
    output = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["step"] for line in output] == ["read", "published", "check"]
    assert all(line["run_id"] == "example-run" for line in output[:2])
    kept = (tmp_path / "previous.json").read_bytes()
    with box_units._claimed(tmp_path) as alone:  # an overlapping run publishes, and leaves the kept scan alone
        assert alone == tmp_path
        assert box_units.main(["--config", str(config), "--publish"]) == 0
    assert (tmp_path / "previous.json").read_bytes() == kept
    assert json.loads(stored[2]["Body"])["rows"][0]["cpu_pct_interval"] is None


SECRET = "hunter2-example-value"
FAILED = RUNNING.replace("ActiveState=active", "ActiveState=failed").replace("Result=success", "Result=exit-code")


def test_only_the_failed_invocation_is_shown_and_recovery_clears_it(
    host: None, monkeypatch: pytest.MonkeyPatch, stored: list[dict[str, str | bytes]], capsys: pytest.CaptureFixture[str],
) -> None:
    name = "example-worker@one.service"
    invocation = "0123456789abcdef0123456789abcdef"
    lines = [f"message {i}" for i in range(30)] + ["x" * 501, "Failed with result 'exit-code'."]
    calls = recorded(monkeypatch, name, "", FAILED, "\n".join(lines) + "\n")
    assert all(item.state == "ok" for item in box_units.measure(CONFIG, NOW, publish=True))
    assert calls[-1] == ["journalctl", "--output=cat", "--no-pager", "-n", "30",
                         f"_SYSTEMD_INVOCATION_ID={invocation}", "+", f"INVOCATION_ID={invocation}"]
    assert json.loads(stored[-1]["Body"]) == [
        {"unit": name, "result": "exit-code", "since": "2023-11-14T22:13:20+00:00", "invocation_id": invocation,
         "lines": [line[:500] for line in lines[-30:]]}]
    output = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert output[-1] == {"component": "box-units", "step": "published", "run_id": "example-run", "units": 1, "failed": 1}
    recorded(monkeypatch, name, "", RUNNING)
    box_units.measure(CONFIG, NOW, publish=True)
    assert stored[-1]["Key"] == stored[1]["Key"]
    assert json.loads(stored[-1]["Body"]) == []


@pytest.mark.parametrize("shown", [FINISHED, FINISHED + "\n\n" + FAILED.replace("ActiveState=failed\n", "")])
def test_an_incomplete_snapshot_cannot_clear_a_previous_failure(
    host: None, monkeypatch: pytest.MonkeyPatch, stored: list[dict[str, str | bytes]], shown: str,
) -> None:
    recorded(monkeypatch, "example-worker@one.service\nexample-job.service", "", shown)
    assert box_units.measure(CONFIG, NOW, publish=True)[0].state == "unknown"
    assert len(stored) == 1
    assert str(stored[0]["Key"]).endswith("/units.json")


def test_a_password_in_a_log_line_never_leaves_the_host(
    host: None, monkeypatch: pytest.MonkeyPatch, stored: list[dict[str, str | bytes]], capsys: pytest.CaptureFixture[str],
) -> None:
    unsafe = [f"https://user:{SECRET}@example.org", "EXAMPLE_TOKEN: value", 'forgot {"password": "abc"}',
              'PASSWORD="$VAR other"', 'PASS="$VAR"abc', r'{\"password\":\"abc\"}',
              "TOKEN=/path?PASS=abc", "API_TOKEN=/path PASS=abc",
              "AKIA" + "IOSFODNN7EXAMPLE", "a" * 501 + " token=value"]
    pointer = 'TOKEN=/run/key DB_PASS="$DB_PASS"'
    recorded(monkeypatch, "example-worker@one.service", "", FAILED, "\n".join(["before", *unsafe, pointer, "after"]))
    box_units.measure(CONFIG, NOW, publish=True)
    assert json.loads(stored[-1]["Body"])[0]["lines"] == ["before", *(["(line withheld)"] * len(unsafe)), pointer, "after"]
    assert SECRET not in str(stored) + capsys.readouterr().out


@pytest.mark.parametrize("journal", [CommandFailed(1, stdout=SECRET), None])
def test_an_unreadable_or_unidentified_journal_keeps_the_failure_without_changing_the_check(
    host: None, monkeypatch: pytest.MonkeyPatch, stored: list[dict[str, str | bytes]], capsys: pytest.CaptureFixture[str],
    journal: CommandFailed | None,
) -> None:
    shown = FAILED if journal else FAILED.replace("0123456789abcdef0123456789abcdef", "")
    recorded(monkeypatch, "example-worker@one.service", "", shown, journal)
    assert all(item.state == "ok" for item in box_units.measure(CONFIG, NOW, publish=True))
    assert json.loads(stored[-1]["Body"])[0]["lines"] is None
    assert SECRET not in str(stored) + capsys.readouterr().out


def test_many_failures_read_at_most_forty_service_journals(
    host: None, monkeypatch: pytest.MonkeyPatch, stored: list[dict[str, str | bytes]],
) -> None:
    names = ["example-clock.timer", *(f"example-job{i}.service" for i in range(41))]
    shown = "\n\n".join(FAILED.replace("example-worker@one.service", name) for name in names)
    calls = recorded(monkeypatch, "\n".join(names), "", shown, "failed")
    box_units.measure(CONFIG, NOW, publish=True)
    assert sum(call[0] == "journalctl" for call in calls) == 40
    assert [row["unit"] for row in json.loads(stored[-1]["Body"])] == sorted(names[1:])[:40]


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


WORKER = "example_2dworker_40one_2eservice"  # example-worker@one.service, as systemd spells it in its D-Bus path


def command(text: str | list[str]) -> list[str]:
    """The arguments of one command; ``-c`` is a shell's, and any other text has no argument with white space."""
    if isinstance(text, str):
        text = ["-c", text[3:]] if text.startswith("-c ") else text.split(" ")
    return ["/bin/sh" if text[0] == "-c" else "/opt/example/bin/worker", *text]


@pytest.mark.parametrize("text", [
    f"--token {SECRET}",
    f"--api-key {SECRET} --quiet",
    f"-password {SECRET}",
    f"--api-key={SECRET}",
    f"--env=API_KEY={SECRET}",
    f"-c export GITHUB_TOKEN='{SECRET}'; exec worker",
    f"--url postgresql://app:{SECRET}@db.example/app",
    f"--url=https://api.example/v1?size=9&access_token={SECRET}",
    # Another parameter behind the value does not excuse it.
    f"--url=https://api.example/v1?access_token={SECRET}&user=$USER",
    f"--set=db_password={SECRET},user=$USER",
    f"-c A_TOKEN={SECRET};USER=$NAME worker",
    f"--token=-{SECRET}",  # a generated token can begin with a dash
    f"A_TOKEN=-{SECRET}",
    f"--env=API_KEY=-{SECRET}",
    f'-c worker "--token" {SECRET}',
    f"-c worker '-password' '{SECRET}'",
    f'-c worker --args="--api-key {SECRET}"',
    f"-c exec /usr/bin/env bash -o pipefail -ec 'worker --token {SECRET}'",
    f"-c worker # it's late\nA_TOKEN={SECRET} worker",  # an apostrophe in a comment opens no quote
    # A program takes these signs as they are; only a shell cuts at them.
    f"--password=-&{SECRET}",
    f"--password=;{SECRET}",
    f"--password &{SECRET}",
    f"-c PASSWORD='-;{SECRET}' worker",
    f"-c worker --set=\"PASSWORD=-)\" --password '{SECRET} with spaces'",
    f"A_TOKEN={SECRET}$USER",
    f"-c first\n\nGITHUB_TOKEN={SECRET} worker",
    f"-c A_TOKEN=$(read it){SECRET} worker",  # fixed text behind a command
    f"-c A_TOKEN=`read it`{SECRET} worker",
    f"-c worker --url postgresql://app:$(read it){SECRET}@db.example/app",
    f"-c A_TOKEN=${{A_TOKEN:-{SECRET}}} worker",  # the value when the variable is empty
    f"-c worker --token \"$(read --password '{SECRET}')\"",  # within a command that is filled in
    "-c A_TOKEN='pw$" + SECRET.replace("-", "") + "' worker",  # no reference: the quotes or the backslash make it a plain $
    "-c A_TOKEN=pw\\$" + SECRET.replace("-", "") + " worker",
    "-c worker --password '&&;|()'",
    "-c worker --password \\&\\&",
    ["--password", f"{SECRET} with spaces"],
    [f"--password={SECRET} with spaces"],
    ["run", f"worker --token {SECRET}"],
])
@pytest.mark.parametrize("name", ["ExecStart", "ExecStopPost"])
def test_a_credential_on_a_command_line_is_found_and_never_repeated(
    host: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], text: str | list[str], name: str,
) -> None:
    recorded(monkeypatch, "example-worker@one.service\nexample-job.service", "", RUNNING + "\n\n" + FINISHED, commands={
        WORKER: {name: [command("--quiet"), command(text), command("last")], "ExecReload": [command(text)]}})
    document, measured, secrets = box_units.read_units(CONFIG, NOW)
    assert (measured.state, secrets.state) == ("ok", "attention")
    assert secrets.detail == "example-worker@one.service: credential on a command line"
    _ = box_units.measure(CONFIG, NOW, publish=False)
    assert SECRET not in secrets.detail + document.model_dump_json() + capsys.readouterr().out


@pytest.mark.parametrize("text", [
    "--key-file /run/example/key --token-file x --bypass x",
    "-c TOKEN=$(read it) worker",
    '-c export API_KEY="$(read it)"; API_TOKEN=`read` worker --token "$API_KEY"',
    "NAME_TOKEN=/run/example/token",
    "--api-token ROUTER_CONSUMER_EXAMPLE",  # a pointer key of the config, spelled as an option
    "--env=ROUTER_CREDENTIAL_SECRET=ROUTER_CONSUMER_EXAMPLE",
    "--token --quiet",
    "--quiet --token",
    "--unit=example-token other",
    "--url=https://api.example/v1?access_token=none&user=me",
    "--url=https://api.example/v1?access_token=$API_TOKEN&user=me",
    "--set=api_token=$API_TOKEN,user=me",
    "--token - --password=-",  # read from standard input
    "--url=https://api.example/v1?access_token=&user=me",
    '-c PASSWORD=""; worker first',
    '-c PASSWORD=; worker first',
    '-c worker --token "" first',
    "-c worker --token | first",
    '-c A_TOKEN=$(/opt/example/bin/read-it --long) worker; B_TOKEN="$(/opt/example/bin/read-it --long)" worker',
    '-c worker "--token" "$API_TOKEN"',
    '-c worker --token "$(read it)" --password `read` --api-key=""',
    '--command=["worker","--token","--quiet"]',
    '-c GITHUB_TOKEN=none; CODEX_KEY="sk-$EXAMPLE_API_KEY" DB_PASSWORD="sk-$DB_PASS" worker',
    "-c printf A_TOKEN=%s\\\\nB_TOKEN=%s\\\\n $a $b",
    "--url postgresql://app:${DB_PASS}@db.example/app",
    "-c worker --token\nexample-command --long",  # the next line is another command
    "-c A_TOKEN=\\\n$EXAMPLE_TOKEN_OF_THE_JOB worker",  # the shell joins the two lines
    f"-c worker # once A_TOKEN={SECRET}\n# and --token {SECRET}\nworker",
    "-c A_TOKEN=${A_TOKEN:-} B_TOKEN=${B_TOKEN:-$OTHER} C_TOKEN=${C_TOKEN:?is not set at all} worker",
    "-c worker \"$(read \"it)\" --long)\" --token \"$(read 'a)' \"b)\")\"",  # a bracket within quotes ends nothing
    "-c A_TOKEN=$HOME/.config/example/token worker",
    "-c remote example 'A_TOKEN=$EXAMPLE worker --quiet --long'",  # a script within the script
    ["run", "A_TOKEN=$(read it) worker --quiet --long"],
    ["--token", "$(read it) and more text"],
])
def test_a_command_line_without_a_literal_credential_is_no_finding(
    host: None, monkeypatch: pytest.MonkeyPatch, text: str | list[str],
) -> None:
    recorded(monkeypatch, "example-worker@one.service", "", RUNNING, commands={WORKER: {"ExecStart": [command(text)]}})
    _, measured, secrets = box_units.read_units(CONFIG, NOW)
    assert (measured.state, secrets.state, secrets.detail) == ("ok", "ok", "no unit holds a credential")


@pytest.mark.parametrize("told", [
    "",
    "not JSON",
    '{"type":"a(sasbttttuii)","data":[]}',  # one answer for six properties
    "\n".join(['{"type":"s","data":"anything"}'] * 6),
])
def test_command_lines_that_systemd_does_not_tell_are_unknown_and_not_healthy(
    host: None, monkeypatch: pytest.MonkeyPatch, told: str,
) -> None:
    recorded(monkeypatch, "example-worker@one.service", "", RUNNING, commands={WORKER: told})
    _, measured, secrets = box_units.read_units(CONFIG, NOW)
    assert (measured.state, secrets.state) == ("ok", "unknown")
    assert secrets.detail == "not measured: example-worker@one.service: command lines not read"


def test_a_script_that_cannot_be_split_is_unknown_and_hides_no_credential_behind_it(
    host: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = command("-c worker 'without an end")
    recorded(monkeypatch, "example-worker@one.service", "", RUNNING, commands={WORKER: {"ExecStart": [broken, broken]}})
    _, _, secrets = box_units.read_units(CONFIG, NOW)
    assert (secrets.state, secrets.detail) == ("unknown", "not measured: example-worker@one.service: ExecStart= not parsed")
    recorded(monkeypatch, "example-worker@one.service", "", RUNNING,
             commands={WORKER: {"ExecStart": [broken, command(f"--token {SECRET}")]}})
    _, _, secrets = box_units.read_units(CONFIG, NOW)
    assert (secrets.state, secrets.detail) == ("attention", "example-worker@one.service: credential on a command line")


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


@pytest.mark.parametrize(("entry", "state"), [
    ({"filters": [{"type": "exclude", "expression": "token"}, {"type": "include", "expression": '"(_SYSTEMD_)?UNIT":"example-'}]}, "ok"),
    ({"filters": [{"type": "include", "expression": '"(_SYSTEMD_)?UNIT":"example-job'}]}, "attention"),
    ({"filters": [{"type": "include", "expression": "example-"}, {"type": "exclude", "expression": "example-worker"}]}, "attention"),
    ({"filters": [{"type": "include", "expression": "example-"}, {"type": "exclude", "expression": '"MESSAGE":'}]}, "attention"),
    ({"units": ["example-*"]}, "attention"),  # settled at the agent's start, so a later unit is left out
    ({"matches": [{"MESSAGE_ID": "0123"}], "filters": [{"type": "include", "expression": "example-"}]}, "attention"),  # failures only
    ({"filters": [{"type": "include", "expression": '"UNIT":"example-'}]}, "attention"),  # what systemd says of it, not its own lines
    ({"filters": [{"type": "include", "expression": "("}]}, "unknown"),
])
def test_a_service_whose_lines_the_log_agent_leaves_out_is_a_finding(
    host: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    entry: dict[str, object], state: str,
) -> None:
    """2026-12-27: after a move to a new machine 31 running services had no line in the log group, and nothing said so."""
    agent = tmp_path / "agent.json"
    agent.write_text(json.dumps({"logs": {"logs_collected": {"journald": {"collect_list": [entry]}}}}), encoding="utf-8")
    recorded(monkeypatch, "example-worker@one.service\nexample-job.service", "", RUNNING + "\n\n" + FINISHED)
    config = box_units.Config.model_validate(CONFIG.model_dump(exclude_none=True) | {"log_agent_config": str(agent)})
    *_, logs = box_units.measure(config, NOW, publish=False)
    _ = capsys.readouterr()
    assert (logs.key, logs.state) == ("unit-logs", state)
    if state == "attention":
        assert "example-worker@one.service" in logs.detail
    if state == "ok":  # a unit that systemd did not answer for may be the one left out
        recorded(monkeypatch, "example-worker@one.service\nexample-job.service", "", RUNNING)
        *_, logs = box_units.measure(config, NOW, publish=False)
        assert logs.state == "unknown"
