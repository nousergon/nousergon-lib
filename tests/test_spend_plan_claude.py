"""Claude plan usage meter reading a measured snapshot file. Each test names the failure it prevents."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import boto3
import pytest
import yaml
from botocore.exceptions import ClientError
from moto import mock_aws

from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV
from nousergon_lib.spend import plan
from nousergon_lib.spend.models import ClaudePlanSource, PlanConfig
from nousergon_lib.spend.plan import measure

NOW = datetime(2031, 1, 1, 12, tzinfo=timezone.utc)
WEEK = 10080


class FakeS3:
    def __init__(self, *, payload: bytes | None = None, read_error: Exception | None = None) -> None:
        self.payload = payload
        self.read_error = read_error
        self.puts: list[dict[str, Any]] = []

    def get_object(self, **kwargs: Any) -> dict[str, Any]:
        if self.read_error is not None:
            raise self.read_error
        assert self.payload is not None
        return {"Body": io.BytesIO(self.payload)}

    def put_object(self, **kwargs: Any) -> dict[str, Any]:
        self.puts.append(kwargs)
        return {}


def _config(measured: str, *, max_age_minutes: int = 60) -> PlanConfig:
    return PlanConfig(
        check_id="example-claude-plan",
        checks_bucket="example-bucket",
        cadence_minutes=60,
        grace_minutes=20,
        record="s3://example-bucket/plan/claude-current.json",
        source=ClaudePlanSource(
            meter="claude_plan",
            measured=measured,
            window_minutes=WEEK,
            max_age_minutes=max_age_minutes,
        ),
    )


def _snapshot(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "meter": "example-weekly",
        "state": "on_pace",
        "weekly_pct": 37.5,
        "weekly_resets_at": (NOW + timedelta(days=3)).isoformat(),
        "error": None,
    }
    if "row" in overrides:
        row.update(overrides.pop("row"))  # type: ignore[arg-type]
    doc: dict[str, object] = {
        "schema_version": 1,
        "generated_at": (NOW - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "rows": [row],
    }
    doc.update(overrides)
    return doc


def test_measured_claude_snapshot_writes_the_same_record_shape_as_codex() -> None:
    s3 = FakeS3(payload=json.dumps(_snapshot()).encode())
    measured = {m.key: m for m in measure(_config("s3://example-bucket/measured.json"), NOW, "run-1",
                                          publish=True, s3=s3, s3_read=s3)}
    assert measured["plan:claude"].state == "ok"
    assert measured["plan:claude"].observed_at == NOW - timedelta(minutes=5)
    assert measured["plan:claude"].detail == "37.5% of the weekly window used; resets 2031-01-04T12:00:00+00:00"
    assert measured["record"].state == "ok" and measured["record"].detail == "written"
    assert len(s3.puts) == 1
    record = json.loads(s3.puts[0]["Body"])
    assert set(record) == {"schema", "utc", "weekly", "reason", "meter"}
    assert record["schema"] == "claude-usage/1"
    assert record["utc"] == "2031-01-01T12:00:00Z"
    assert record["reason"] is None
    assert record["weekly"] == {
        "used_percent": 37.5,
        "resets_at": "2031-01-04T12:00:00+00:00",
        "week_start": "2030-12-28T12:00:00+00:00",
    }
    assert set(record["meter"]) == {
        "source", "scope", "model_calls", "confidence", "observed_at", "age_hours", "stale", "windows",
    }
    assert record["meter"]["model_calls"] == 0
    assert record["meter"]["confidence"] == "measured"
    assert record["meter"]["stale"] is False
    assert record["meter"]["observed_at"] == "2031-01-01T11:55:00+00:00"


@pytest.mark.parametrize(
    "bad_doc",
    [
        _snapshot(generated_at=(NOW - timedelta(minutes=61)).strftime("%Y-%m-%dT%H:%M:%SZ")),
        _snapshot(generated_at=(NOW + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")),
        _snapshot(generated_at="2031-01-01T11:55:00"),
        _snapshot(rows=[]),
        _snapshot(row={"state": "unmeasured"}),
        _snapshot(row={"error": "auth_expired"}),
        _snapshot(row={"weekly_pct": None}),
        _snapshot(row={"weekly_pct": True}),
        _snapshot(row={"weekly_pct": 101}),
        _snapshot(row={"weekly_resets_at": (NOW - timedelta(minutes=1)).isoformat()}),
        _snapshot(row={"weekly_resets_at": None}),
        {k: v for k, v in _snapshot().items() if k != "schema_version"},
        _snapshot(schema_version=2),
        _snapshot(schema_version=True),
        _snapshot(row={"state": None}),
        _snapshot(row={"state": "unknown_state"}),
        _snapshot(row={"meter": None}),
        _snapshot(row={"meter": "example-daily"}),
        _snapshot(rows=["not-a-dict"]),
        _snapshot(rows=[_snapshot()["rows"][0], _snapshot()["rows"][0]]),
    ],
)
def test_stale_unmeasured_or_invalid_claude_snapshot_is_unknown_and_never_zero(bad_doc: dict[str, object]) -> None:
    s3 = FakeS3(payload=json.dumps(bad_doc).encode())
    measured = {m.key: m for m in measure(_config("s3://example-bucket/measured.json"), NOW, "run-1",
                                          publish=True, s3=s3, s3_read=s3)}
    assert measured["plan:claude"].state == "unknown"
    assert measured["record"].detail == "nothing to write"
    assert s3.puts == []


def test_missing_or_unreadable_claude_snapshot_is_unknown_without_leaking_error_text(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    s3 = FakeS3()
    measured = {m.key: m for m in measure(_config(str(missing)), NOW, "run-1", publish=True, s3=s3)}
    assert measured["plan:claude"].state == "unknown"
    assert "not read (FileNotFoundError)" == measured["plan:claude"].detail
    assert s3.puts == []

    denied = ClientError({"Error": {"Code": "NoSuchKey", "Message": "private-bucket-detail"}}, "GetObject")
    s3_err = FakeS3(read_error=denied)
    measured = {m.key: m for m in measure(_config("s3://example-bucket/measured.json"), NOW, "run-1",
                                          publish=True, s3=s3_err, s3_read=s3_err)}
    assert measured["plan:claude"].state == "unknown"
    assert measured["plan:claude"].detail == "not read (S3 answered NoSuchKey)"
    assert "private-bucket-detail" not in measured["plan:claude"].detail
    assert s3_err.puts == []


def test_cli_runs_claude_plan_from_local_measured_file_and_publishes_to_s3(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name, value in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_REGION": "us-east-1"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    now = datetime.now(timezone.utc)
    snap_path = tmp_path / "last_measured.json"
    snap_path.write_text(json.dumps({
        "schema_version": 1,
        "generated_at": (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "rows": [{
            "meter": "example-weekly",
            "state": "on_pace",
            "weekly_pct": 25.0,
            "weekly_resets_at": (now + timedelta(days=2)).isoformat(),
            "error": None,
        }],
    }), encoding="utf-8")
    cfg_path = tmp_path / "claude-plan.yaml"
    cfg_path.write_text(yaml.safe_dump({
        "check_id": "example-claude-plan",
        "checks_bucket": "example-bucket",
        "cadence_minutes": 60,
        "grace_minutes": 20,
        "record": "s3://example-bucket/plan/claude-current.json",
        "source": {
            "meter": "claude_plan",
            "measured": str(snap_path),
            "window_minutes": WEEK,
            "max_age_minutes": 60,
        },
    }), encoding="utf-8")
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="example-bucket")
        assert plan.main(["--config", str(cfg_path)]) == 1
        assert "Contents" not in s3.list_objects_v2(Bucket="example-bucket")
        assert plan.main(["--config", str(cfg_path), "--publish"]) == 0
        record = json.loads(s3.get_object(Bucket="example-bucket", Key="plan/claude-current.json")["Body"].read())
        assert record["schema"] == "claude-usage/1"
        assert record["weekly"]["used_percent"] == 25.0
        check = json.loads(
            s3.get_object(Bucket="example-bucket", Key="ops/checks/example-claude-plan/latest.json")["Body"].read()
        )
        assert check["status"] == "ok"


@pytest.mark.parametrize("state", ["on_pace", "over_pace", "limit_reached"])
def test_all_recognized_measured_claude_states_are_accepted(state: str) -> None:
    s3 = FakeS3(payload=json.dumps(_snapshot(row={"state": state})).encode())
    measured = {m.key: m for m in measure(_config("s3://example-bucket/measured.json"), NOW, "run-1",
                                          publish=True, s3=s3, s3_read=s3)}
    assert measured["plan:claude"].state == "ok"
    assert len(s3.puts) == 1


def test_sample_observed_before_new_window_start_is_unknown_across_rollover() -> None:
    rollover_resets = NOW + timedelta(minutes=WEEK - 2)
    doc = _snapshot(
        generated_at=(NOW - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        row={"weekly_resets_at": rollover_resets.isoformat()},
    )
    s3 = FakeS3(payload=json.dumps(doc).encode())
    measured = {m.key: m for m in measure(_config("s3://example-bucket/measured.json"), NOW, "run-1",
                                          publish=True, s3=s3, s3_read=s3)}
    assert measured["plan:claude"].state == "unknown"
    assert measured["record"].detail == "nothing to write"
    assert s3.puts == []
