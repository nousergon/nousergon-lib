"""Exercise the real subprocess exchange and the plan record's publication boundary."""

from __future__ import annotations

import json
import sys
import textwrap
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml
from botocore.exceptions import ClientError

from nousergon_lib.run_check import Measurement
from nousergon_lib.spend import plan
from nousergon_lib.spend.models import CodexPlanSource, PlanConfig
from nousergon_lib.spend.plan import measure, read_windows

NOW = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
WEEK = 10080


class FakeS3:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error = error

    def put_object(self, **kwargs: Any) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        self.calls.append(kwargs)
        return {}


def script(tmp_path: Path, body: str) -> str:
    path = tmp_path / "codex"
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body), encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def config(tmp_path: Path, binary: str, *, timeout_seconds: float = 10) -> PlanConfig:
    return PlanConfig(
        check_id="spend-plan",
        checks_bucket="example-bucket",
        cadence_minutes=60,
        grace_minutes=20,
        record="s3://example-bucket/plan/current.json",
        source=CodexPlanSource(
            meter="codex_plan",
            codex_bin=binary,
            codex_home=str(tmp_path),
            window_minutes=WEEK,
            timeout_seconds=timeout_seconds,
        ),
    )


ANSWER = """
import json, os, sys
assert sys.argv[1:] == ["app-server"]
assert "CODEX_HOME" in os.environ
assert "PLAN_TEST_SECRET" not in os.environ
initialize = json.loads(sys.stdin.readline())
assert initialize == {"id": 1, "method": "initialize", "params": {
    "clientInfo": {"name": "nousergon_lib.spend.plan", "version": "1"}}}
print(json.dumps({"id": 1, "result": {}}), flush=True)
assert json.loads(sys.stdin.readline()) == {"method": "initialized"}
assert json.loads(sys.stdin.readline()) == {"id": 2, "method": "account/rateLimits/read"}
print(json.dumps({"method": "notification"}), flush=True)
print(json.dumps({"id": 2, "result": json.loads(%r)}), flush=True)
sys.stdin.read()
"""


def by_key(measurements: list[Measurement]) -> dict[str, Measurement]:
    assert all(m.observed_at == NOW and m.final_at == NOW and m.max_age == timedelta(hours=1) for m in measurements)
    return {m.key: m for m in measurements}


def test_a_refused_or_silent_app_server_writes_nothing_and_is_unknown(tmp_path: Path) -> None:
    bodies = (
        'import json, sys\nprint(json.dumps({"id": 1, "error": {"message": "private-server-text"}}), flush=True)\nsys.stdin.read()\n',
        "import sys\nsys.exit(0)\n",
    )
    for body in bodies:
        binary = script(tmp_path, body)
        s3 = FakeS3()
        measured = by_key(measure(config(tmp_path, binary), NOW, "run-1", publish=True, s3=s3))
        assert measured["plan:codex"].state == "unknown"
        assert measured["plan:codex"].detail.startswith("not read (")
        assert "private-server-text" not in measured["plan:codex"].detail
        assert measured["record"].detail == "nothing to write"
        assert s3.calls == []


def test_the_app_server_ends_by_itself_so_that_it_can_save_a_renewed_sign_in(tmp_path: Path) -> None:
    result = {
        "rateLimits": {
            "limitId": "codex",
            "primary": {
                "usedPercent": 1,
                "windowDurationMins": WEEK,
                "resetsAt": int((NOW + timedelta(days=1)).timestamp()),
            },
        }
    }
    saving = f"\nimport time\ntime.sleep(0.5)\nopen({str(tmp_path / 'saved')!r}, 'w').close()\n"
    binary = script(tmp_path, ANSWER % json.dumps(result) + saving)
    assert (
        by_key(measure(config(tmp_path, binary), NOW, "run-1", publish=True, s3=FakeS3()))["plan:codex"].state == "ok"
    )
    assert (tmp_path / "saved").exists()


def test_a_hung_app_server_is_killed_at_the_timeout(tmp_path: Path) -> None:
    binary = script(tmp_path, "import time\ntime.sleep(60)\n")
    s3 = FakeS3()
    started = time.monotonic()
    measured = by_key(measure(config(tmp_path, binary, timeout_seconds=1), NOW, "run-1", publish=True, s3=s3))
    assert time.monotonic() - started < 10
    assert measured["plan:codex"].state == "unknown"
    assert s3.calls == []


def test_a_week_that_has_reset_is_not_written(tmp_path: Path) -> None:
    result = {
        "rateLimits": {
            "limitId": "codex",
            "primary": {
                "usedPercent": 10,
                "windowDurationMins": WEEK,
                "resetsAt": int((NOW - timedelta(hours=1)).timestamp() * 1000),
            },
        }
    }
    binary = script(tmp_path, ANSWER % json.dumps(result))
    s3 = FakeS3()
    measured = by_key(measure(config(tmp_path, binary), NOW, "run-1", publish=True, s3=s3))
    assert measured["plan:codex"].state == "unknown"
    assert measured["plan:codex"].detail == "no current weekly window"
    assert s3.calls == []


def test_an_unused_week_that_starts_at_the_read_is_written_as_starting_now(tmp_path: Path) -> None:
    # Seen live 12-26: a fresh week with nothing used says it resets a week after the read, by Codex's clock.
    resets = NOW + timedelta(minutes=WEEK, seconds=3)
    result = {
        "rateLimits": {
            "limitId": "codex",
            "primary": {"usedPercent": 0, "windowDurationMins": WEEK, "resetsAt": int(resets.timestamp())},
        }
    }
    binary = script(tmp_path, ANSWER % json.dumps(result))
    s3 = FakeS3()
    measured = by_key(measure(config(tmp_path, binary), NOW, "run-1", publish=True, s3=s3))
    assert measured["plan:codex"].state == "ok"
    record = json.loads(s3.calls[0]["Body"])
    assert record["weekly"]["used_percent"] == 0
    assert record["weekly"]["week_start"] == "2026-01-01T12:00:00+00:00"


def test_a_week_that_starts_in_the_future_is_not_written_when_used_or_far_off(tmp_path: Path) -> None:
    for used, ahead in ((5, timedelta(seconds=3)), (0, timedelta(hours=1))):
        result = {
            "rateLimits": {
                "limitId": "codex",
                "primary": {
                    "usedPercent": used,
                    "windowDurationMins": WEEK,
                    "resetsAt": int((NOW + timedelta(minutes=WEEK) + ahead).timestamp()),
                },
            }
        }
        binary = script(tmp_path, ANSWER % json.dumps(result))
        s3 = FakeS3()
        measured = by_key(measure(config(tmp_path, binary), NOW, "run-1", publish=True, s3=s3))
        assert measured["plan:codex"].detail == "no current weekly window"
        assert s3.calls == []


def test_the_record_has_every_field_the_reader_needs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLAN_TEST_SECRET", "must-not-reach-child")
    result = {
        "rateLimitsByLimitId": {
            "codex": {
                "limitId": "codex",
                "primary": {
                    "usedPercent": 42,
                    "windowDurationMins": WEEK,
                    "resetsAt": int((NOW + timedelta(days=3)).timestamp() * 1000),
                },
                "secondary": {
                    "usedPercent": 1,
                    "windowDurationMins": 300,
                    "resetsAt": int((NOW + timedelta(hours=1)).timestamp()),
                },
            }
        }
    }
    binary = script(tmp_path, ANSWER % json.dumps(result))
    s3 = FakeS3()
    measured = by_key(measure(config(tmp_path, binary), NOW, "run-1", publish=True, s3=s3))
    assert measured["plan:codex"].state == "ok"
    assert measured["plan:codex"].detail == "42% of the weekly window used; resets 2026-01-04T12:00:00+00:00"
    assert measured["record"].state == "ok"
    assert measured["record"].detail == "written"
    assert len(s3.calls) == 1
    call = s3.calls[0]
    assert call["Bucket"] == "example-bucket"
    assert call["Key"] == "plan/current.json"
    assert call["ContentType"] == "application/json"
    record = json.loads(call["Body"])
    assert set(record) == {"schema", "utc", "weekly", "reason", "meter"}
    assert record["schema"] == "codex-usage/1"
    assert record["utc"] == "2026-01-01T12:00:00Z"
    assert record["reason"] is None
    assert record["weekly"] == {
        "used_percent": 42.0,
        "resets_at": "2026-01-04T12:00:00+00:00",
        "week_start": "2025-12-28T12:00:00+00:00",
    }
    assert isinstance(record["weekly"]["used_percent"], float)
    assert record["meter"] == {
        "source": "codex account/rateLimits/read",
        "scope": "account",
        "model_calls": 0,
        "confidence": "measured",
        "observed_at": NOW.isoformat(),
        "age_hours": 0,
        "stale": False,
        "windows": [
            {
                "name": "primary",
                "used_percent": 42.0,
                "window_minutes": float(WEEK),
                "resets_at": "2026-01-04T12:00:00+00:00",
            },
            {
                "name": "secondary",
                "used_percent": 1.0,
                "window_minutes": 300.0,
                "resets_at": "2026-01-01T13:00:00+00:00",
            },
        ],
    }
    start = datetime.fromisoformat(record["weekly"]["week_start"])
    reset = datetime.fromisoformat(record["weekly"]["resets_at"])
    observed = datetime.fromisoformat(record["meter"]["observed_at"])
    assert start.tzinfo is not None and reset.tzinfo is not None and observed.tzinfo is not None
    assert start <= NOW < reset
    assert timedelta(0) <= NOW - observed <= timedelta(hours=2)


def test_a_rate_limits_answer_without_a_codex_bucket_is_unknown(tmp_path: Path) -> None:
    result = {"rateLimitsByLimitId": {"other": {"limitId": "other", "primary": {"usedPercent": 5}}}}
    binary = script(tmp_path, ANSWER % json.dumps(result))
    with pytest.raises(ValueError):
        read_windows(config(tmp_path, binary).source, NOW)
    s3 = FakeS3()
    measured = by_key(measure(config(tmp_path, binary), NOW, "run-1", publish=True, s3=s3))
    assert measured["plan:codex"].state == "unknown"
    assert s3.calls == []


@pytest.mark.parametrize(
    "error",
    [
        ClientError({"Error": {"Code": "AccessDenied", "Message": "private-s3-text"}}, "PutObject"),
        RuntimeError("private-s3-text"),
    ],
)
def test_a_failed_write_reports_unknown_with_the_measurement_timestamp(
    tmp_path: Path,
    error: Exception,
    capsys: pytest.CaptureFixture[str],
) -> None:
    windows = [
        {
            "name": "primary",
            "used_percent": 42,
            "window_minutes": WEEK,
            "resets_at": (NOW + timedelta(days=3)).isoformat(),
        }
    ]
    measured = by_key(
        measure(
            config(tmp_path, str(tmp_path / "unused")),
            NOW,
            "run-1",
            publish=True,
            read=lambda source, now: windows,
            s3=FakeS3(error),
        )
    )
    assert measured["plan:codex"].state == "ok"
    assert measured["record"].state == "unknown"
    if isinstance(error, ClientError):
        assert measured["record"].detail == "S3 answered AccessDenied"
    else:
        assert "RuntimeError" in measured["record"].detail
    assert "private-s3-text" not in measured["record"].detail
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["step"] for line in logs] == ["read", "write"]
    assert all(line["component"] == "spend-plan" and line["run_id"] == "run-1" for line in logs)
    assert "private-s3-text" not in json.dumps(logs)


def test_a_dry_run_does_not_write_a_valid_record(tmp_path: Path) -> None:
    windows = [
        {
            "name": "primary",
            "used_percent": 42,
            "window_minutes": WEEK,
            "resets_at": (NOW + timedelta(days=3)).isoformat(),
        }
    ]
    s3 = FakeS3()
    measured = by_key(
        measure(
            config(tmp_path, str(tmp_path / "unused")),
            NOW,
            "run-1",
            publish=False,
            read=lambda source, now: windows,
            s3=s3,
        )
    )
    assert measured["plan:codex"].state == "ok"
    assert measured["record"].detail == "dry run: not written"
    assert s3.calls == []


def test_a_config_that_asks_for_the_removed_snapshot_reader_stops_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = config(tmp_path, "/unused").model_dump(mode="json")
    settings["source"] = {
        "meter": "claude_plan",
        "measured": "/measured.json",
        "window_minutes": WEEK,
        "max_age_minutes": 60,
    }
    path = tmp_path / "plan.yaml"
    path.write_text(yaml.safe_dump(settings), encoding="utf-8")

    assert plan.main(["--config", str(path), "--publish"]) == 1

    assert json.loads(capsys.readouterr().out) == {"step": "config", "error": "source: union_tag_invalid"}
