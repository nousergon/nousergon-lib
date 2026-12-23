"""What runs on this host, as systemd and the kernel answer for it.

``run_command`` is replaced by a function that returns recorded ``systemctl`` text, so no test here starts a
systemd or depends on one: the unit names are invented.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

import pytest

from nousergon_lib import box_units
from nousergon_lib.box_units import Config, Row

#: A fixed "now", so an average CPU share computed against a start time is a figure and not a race.
NOW = datetime(2024, 5, 1, 12, 0, tzinfo=timezone.utc)
CONFIG = Config(check_id="box-units", bucket="example-bucket", cadence_minutes=15, grace_minutes=5,
                unit_prefixes=["orchid-", "orchid2-"])


def show(*blocks: str) -> str:
    """``systemctl show``'s answer: blocks separated by an empty line."""
    return "\n\n".join(blocks) + "\n"


def every_property(block: dict[str, str]) -> str:
    """One ``Key=value`` per line, for every property the read asks for, in that order."""
    return "\n".join(f"{key}={block.get(key, '')}" for key in box_units.PROPERTIES)


class Recorder:
    """A ``run_command`` that answers from recorded text and keeps the argument lists it was given."""

    def __init__(self, answers: dict[str, str]) -> None:
        self.answers = answers
        self.calls: list[list[str]] = []

    def __call__(self, arguments: Sequence[str]) -> str:
        self.calls.append(list(arguments))
        subcommand = next((argument for argument in arguments if argument in self.answers), None)
        if subcommand is None:
            raise AssertionError(f"no recorded answer for {arguments[:2]}")
        return self.answers[subcommand]


def test_a_missing_value_is_null_and_never_zero() -> None:
    listed = "orchid-api.service loaded active running Orchid API\norchid-job.service loaded inactive dead Orchid Job\n"
    running = {
        "Id": "orchid-api.service",
        "LoadState": "loaded",
        "ActiveState": "active",
        "SubState": "running",
        "Result": "success",
        "UnitFileState": "enabled",
        "InvocationID": "0f9c2b7e4d1a4c7f9c1d2e3f4a5b6c7d",
        "TriggeredBy": "",
        "ActiveEnterTimestamp": "@1714561200",
        "StateChangeTimestamp": "@1714561200",
        "ExecMainStartTimestamp": "@1714561199",
        "ExecMainExitTimestamp": "",
        "CPUUsageNSec": "3600000000000",
        "MemoryCurrent": "67108864",
        "TasksCurrent": "4",
        "NRestarts": "1",
        "ControlGroup": "/system.slice/orchid-api.service",
        "LastTriggerUSec": "",
    }
    finished = {
        "Id": "orchid-job.service",
        "LoadState": "loaded",
        "ActiveState": "inactive",
        "SubState": "dead",
        "Result": "success",
        "UnitFileState": "static",
        "InvocationID": "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d",
        "TriggeredBy": "orchid-job.timer",
        "ActiveEnterTimestamp": "",
        "StateChangeTimestamp": "@1714560000",
        "ExecMainStartTimestamp": "@1714559940",
        "ExecMainExitTimestamp": "@1714560000",
        "CPUUsageNSec": "100000000",
        "MemoryCurrent": "[not set]",
        "TasksCurrent": "[not set]",
        "NRestarts": "0",
        "ControlGroup": "",
        "LastTriggerUSec": "",
    }
    recorder = Recorder({"list-units": listed, "list-unit-files": "",
                         "show": show(every_property(running), every_property(finished))})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(box_units, "peak_bytes", lambda _control_group: None)
        rows, missing = box_units.read(CONFIG, recorder, now=NOW)

    assert missing == []
    assert rows == [
        Row(unit="orchid-api.service", kind="service", template=None, active_state="active",
            sub_state="running", result="success", enabled_state="enabled", started_by=(),
            invocation_id="0f9c2b7e4d1a4c7f9c1d2e3f4a5b6c7d",
            since=datetime(2024, 5, 1, 11, 0, tzinfo=timezone.utc),
            changed=datetime(2024, 5, 1, 11, 0, tzinfo=timezone.utc), last_trigger=None,
            cpu_seconds=3600.0, avg_cpu_share_pct=50.0, last_run_seconds=None,
            memory_current_bytes=67108864, memory_peak_bytes=None, tasks=4, restarts=1),
        Row(unit="orchid-job.service", kind="service", template=None, active_state="inactive",
            sub_state="dead", result="success", enabled_state="static",
            started_by=("orchid-job.timer",), invocation_id="1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d",
            since=None, changed=datetime(2024, 5, 1, 10, 40, tzinfo=timezone.utc), last_trigger=None,
            cpu_seconds=0.1, avg_cpu_share_pct=None, last_run_seconds=60.0,
            memory_current_bytes=None, memory_peak_bytes=None, tasks=None, restarts=0),
    ]
    # Every value the systemd did not give is `null`, so neither a zero nor an empty string reads as a figure.
    assert rows[1].model_dump()["memory_current_bytes"] is None
    assert rows[1].model_dump()["since"] is None


def test_a_unit_that_gave_no_answer_makes_the_record_unknown() -> None:
    listed = "orchid-api.service loaded active running Orchid API\norchid2-worker.service loaded active running\n"
    one = every_property({"Id": "orchid-api.service", "ActiveState": "active", "SubState": "running"})
    recorder = Recorder({"list-units": listed, "list-unit-files": "", "show": show(one)})

    rows, missing = box_units.read(CONFIG, recorder, now=NOW)
    assert [row.unit for row in rows] == ["orchid-api.service"]
    assert missing == ["orchid2-worker.service"]

    # No name at all is unknown too, and never an ok with nothing read.
    empty = Recorder({"list-units": "", "list-unit-files": "", "show": ""})
    assert box_units.read(CONFIG, empty, now=NOW) == ([], [])

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(box_units, "publish", lambda *arguments: None)
        for answers in ({"list-units": listed, "list-unit-files": "", "show": show(one)},
                        {"list-units": "", "list-unit-files": "", "show": ""}):
            measurements = box_units.measure(CONFIG, Recorder(answers), storing=False, now=NOW)
            assert [measurement.state for measurement in measurements] == ["unknown"]
            assert [measurement.key for measurement in measurements] == ["systemd-read"]


def test_a_finished_unit_that_systemd_unloaded_is_still_listed() -> None:
    # `orchid2-report.service` is unloaded: no list-units line has it, but its unit file is still there.
    unloaded = "orchid2-report.service static -\n"
    listed = "orchid-run@alpha.service loaded inactive dead\norchid-run@.service bad -\nnginx.service enabled -\n"
    showed = every_property({"Id": "orchid-run@alpha.service", "ActiveState": "inactive", "SubState": "dead"})
    reported = every_property({"Id": "orchid2-report.service", "ActiveState": "inactive", "SubState": "dead"})
    recorder = Recorder({"list-units": listed, "list-unit-files": unloaded,
                         "show": show(showed, reported)})

    rows, missing = box_units.read(CONFIG, recorder, now=NOW)

    assert missing == []
    assert [row.unit for row in rows] == ["orchid-run@alpha.service", "orchid2-report.service"]
    assert rows[0].template == "orchid-run@.service"
    assert rows[1].template is None
    # The template itself and a unit outside the prefixes were never asked about: one call, two names.
    show_call = next(call for call in recorder.calls if call[1] == "show")
    assert show_call[-2:] == ["orchid-run@alpha.service", "orchid2-report.service"]
    assert box_units.wanted(["orchid-run@.service", "orchid-run@a.service", "nginx.service", "ok-"],
                            ["orchid-"]) == ["orchid-run@a.service"]


def test_the_record_prints_and_the_document_carries_the_host(tmp_path: Path) -> None:
    listed = "orchid-api.service loaded active running\n"
    showed = every_property({"Id": "orchid-api.service", "ActiveState": "active", "SubState": "running",
                             "ActiveEnterTimestamp": "@1714561200", "CPUUsageNSec": "1000000000"})
    writes: list[dict[str, object]] = []

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(box_units, "run_command", lambda arguments: {
            "list-units": listed, "list-unit-files": "", "show": show(showed),
        }[next(argument for argument in arguments if argument in ("list-units", "list-unit-files", "show"))])
        patch.setattr(box_units, "publish", lambda *arguments: writes.append({"arguments": arguments}))
        # run_check itself publishes to S3; here only the document this module builds is under test.
        patch.setattr(box_units, "run_check",
                        lambda _check_id, supplier, **_keywords: supplier() and 0)
        config = tmp_path / "box-units.yaml"
        config.write_text(
            "check_id: box-units\nbucket: example-bucket\ncadence_minutes: 15\ngrace_minutes: 5\n"
            "unit_prefixes: [orchid-]\n", encoding="utf-8")

        assert box_units.main(["--config", str(config), "--publish"]) == 0

    assert len(writes) == 1
    body = writes[0]["arguments"]
    rows = body[2]["rows"]  # type: ignore[index]
    assert [row["unit"] for row in rows] == ["orchid-api.service"]
    assert set(body[2]) == {"generated_utc", "host", "rows"}  # type: ignore[arg-type]
    assert set(body[2]["host"]) == {"vcpus", "load_1m", "mem_available_bytes"}  # type: ignore[index]

    # A config that is not what the file says is one JSON line and exit 1, never a traceback.
    bad = tmp_path / "bad.yaml"
    bad.write_text("check_id: box-units\nbucket: example-bucket\ncadence_minutes: 0\ngrace_minutes: 5\n"
                   "unit_prefixes: []\n", encoding="utf-8")
    assert box_units.main(["--config", str(bad)]) == 1


def test_a_document_is_json_with_null_for_what_nobody_gave() -> None:
    row = Row(unit="orchid-job.service", kind="service")
    body = box_units.document([row], NOW)
    assert json.loads(json.dumps(body))["rows"][0]["memory_peak_bytes"] is None
    assert body["generated_utc"] == "2024-05-01T12:00:00+00:00"
