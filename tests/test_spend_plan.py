"""The Codex plan meter: the app-server exchange, the record, and what a failure writes."""

from __future__ import annotations

import json
import sys
import textwrap
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from nousergon_lib.spend.models import CodexPlanSource, PlanConfig
from nousergon_lib.spend.plan import measure, read_windows

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
WEEK = 10080
RECORD = "s3://example-bucket/plan/current.json"


class FakeS3:
    """A client that keeps the bodies it was told to write."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def put_object(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {}


def script(tmp_path: Path, body: str) -> str:
    """An executable Python script standing in for ``codex``."""
    path = tmp_path / "codex"
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body), encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def config(tmp_path: Path, codex_bin: str, *, timeout_seconds: float = 10) -> PlanConfig:
    return PlanConfig(
        check_id="spend-plan",
        checks_bucket="example-bucket",
        cadence_minutes=60,
        grace_minutes=20,
        record=RECORD,
        source=CodexPlanSource(
            meter="codex_plan",
            codex_bin=codex_bin,
            codex_home=str(tmp_path),
            window_minutes=WEEK,
            timeout_seconds=timeout_seconds,
        ),
    )


ANSWER = """
import json, sys

def send(payload):
    sys.stdout.write(json.dumps(payload) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    message = json.loads(line)
    if message.get("id") == 1:
        send({"id": 1, "result": {}})
    elif message.get("id") == 2:
        send({"id": 2, "result": %s})
"""


def state_of(measurements: list[Any], key: str) -> str:
    return next(m.state for m in measurements if m.key == key)


def test_a_refused_or_silent_app_server_writes_nothing_and_is_unknown(tmp_path: Path) -> None:
    refused = script(
        tmp_path,
        """
        import json, sys
        sys.stdout.write(json.dumps({"id": 1, "error": {"code": -1}}) + "\\n")
        sys.stdout.flush()
        sys.stdin.read()
        """,
    )
    silent = script(tmp_path, "import sys\nsys.exit(0)\n")

    for binary in (refused, silent):
        s3 = FakeS3()
        measurements = measure(config(tmp_path, binary), NOW, "run-1", publish=True, s3=s3)
        assert state_of(measurements, "plan:codex") == "unknown"
        assert s3.calls == []


def test_a_hung_app_server_is_killed_at_the_timeout(tmp_path: Path) -> None:
    hung = script(tmp_path, "import time\ntime.sleep(60)\n")
    s3 = FakeS3()
    started = time.monotonic()
    measurements = measure(config(tmp_path, hung, timeout_seconds=1), NOW, "run-1", publish=True, s3=s3)
    assert time.monotonic() - started < 10
    assert state_of(measurements, "plan:codex") == "unknown"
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
    measurements = measure(config(tmp_path, binary), NOW, "run-1", publish=True, s3=s3)
    assert state_of(measurements, "plan:codex") == "unknown"
    assert s3.calls == []


def test_the_record_has_every_field_the_reader_needs(tmp_path: Path) -> None:
    resets = NOW + timedelta(days=3)
    result = {
        "rateLimitsByLimitId": {
            "codex": {
                "limitId": "codex",
                "primary": {
                    "usedPercent": 42,
                    "windowDurationMins": WEEK,
                    "resetsAt": int(resets.timestamp() * 1000),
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
    measurements = measure(config(tmp_path, binary), NOW, "run-1", publish=True, s3=s3)

    assert state_of(measurements, "plan:codex") == "ok"
    assert state_of(measurements, "record") == "ok"
    assert len(s3.calls) == 1
    call = s3.calls[0]
    assert call["Bucket"] == "example-bucket"
    assert call["Key"] == "plan/current.json"
    assert call["ContentType"] == "application/json"

    record = json.loads(call["Body"])
    assert set(record) == {"schema", "utc", "weekly", "reason", "meter"}
    assert set(record["weekly"]) == {"used_percent", "resets_at", "week_start"}
    assert set(record["meter"]) == {
        "source",
        "scope",
        "model_calls",
        "confidence",
        "observed_at",
        "age_hours",
        "stale",
        "windows",
    }
    assert record["schema"] == "codex-usage/1"
    assert record["utc"] == "2026-01-01T12:00:00Z"
    assert record["reason"] is None
    assert record["weekly"]["used_percent"] == 42
    assert record["weekly"]["resets_at"] == "2026-01-04T12:00:00+00:00"
    assert record["weekly"]["week_start"] == "2025-12-28T12:00:00+00:00"
    assert record["meter"]["confidence"] == "measured"
    assert record["meter"]["stale"] is False
    assert record["meter"]["model_calls"] == 0
    assert record["meter"]["observed_at"] == "2026-01-01T12:00:00+00:00"
    assert [window["name"] for window in record["meter"]["windows"]] == ["primary", "secondary"]
    assert record["meter"]["windows"][1]["resets_at"] == "2026-01-01T13:00:00+00:00"


def test_a_rate_limits_answer_without_a_codex_bucket_is_unknown(tmp_path: Path) -> None:
    result = {"rateLimitsByLimitId": {"other": {"limitId": "other", "primary": {"usedPercent": 5}}}}
    binary = script(tmp_path, ANSWER % json.dumps(result))
    with pytest.raises(ValueError):
        read_windows(config(tmp_path, binary).source, NOW)
    s3 = FakeS3()
    measurements = measure(config(tmp_path, binary), NOW, "run-1", publish=True, s3=s3)
    assert state_of(measurements, "plan:codex") == "unknown"
    assert s3.calls == []
