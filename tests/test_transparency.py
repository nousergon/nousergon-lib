"""Tests for the transparency substrate health checker."""

from __future__ import annotations

import io
import json
import sqlite3
import textwrap
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

import pytest
import yaml

from nousergon_lib import transparency
from nousergon_lib.transparency import (
    CheckResult,
    InventoryError,
    check_inventory,
    emit_cloudwatch_metrics,
    format_report,
    load_inventory,
)

# ---------------------------------------------------------------------------
# Stub clients
# ---------------------------------------------------------------------------


class StubS3:
    """Minimal in-memory stand-in for boto3 s3 client used by the checker."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, datetime]] = {}

    def put(self, bucket: str, key: str, body: bytes, age_days: int = 0) -> None:
        ts = datetime.now(timezone.utc).replace(microsecond=0)
        if age_days:
            ts = ts.replace(day=max(1, ts.day))  # placeholder; we replace below
            from datetime import timedelta

            ts = ts - timedelta(days=age_days)
        self.objects[(bucket, key)] = (body, ts)

    def head_object(self, *, Bucket: str, Key: str) -> dict:
        if (Bucket, Key) not in self.objects:
            raise KeyError(f"NoSuchKey: {Bucket}/{Key}")
        _, ts = self.objects[(Bucket, Key)]
        return {"LastModified": ts}

    def get_object(self, *, Bucket: str, Key: str) -> dict:
        body, _ = self.objects[(Bucket, Key)]
        return {"Body": io.BytesIO(body)}


class StubCloudWatch:
    def __init__(self) -> None:
        self.put_calls: list[dict] = []
        self.stats: dict[tuple[str, str, tuple[tuple[str, str], ...]], list[dict]] = {}
        self.get_calls: list[dict] = []

    def set_stats(
        self,
        *,
        namespace: str,
        metric: str,
        dimensions: list[tuple[str, str]] | None = None,
        datapoints: list[dict],
    ) -> None:
        key = (namespace, metric, tuple(dimensions or ()))
        self.stats[key] = datapoints

    def get_metric_statistics(self, **kw):
        self.get_calls.append(kw)
        ns = kw["Namespace"]
        m = kw["MetricName"]
        dims = tuple(
            (d["Name"], d["Value"]) for d in kw.get("Dimensions", [])
        )
        return {"Datapoints": self.stats.get((ns, m, dims), [])}

    def put_metric_data(self, *, Namespace: str, MetricData: list[dict]) -> None:
        self.put_calls.append({"Namespace": Namespace, "MetricData": MetricData})


# ---------------------------------------------------------------------------
# Inventory shape
# ---------------------------------------------------------------------------


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setattr(
        "nousergon_lib.transparency.resolve_environment",
        lambda: SimpleNamespace(account="123456789012", region="us-east-1", bucket=lambda role: f"example-{role}"),
    )


MACHINES = {"StateMachineName": ["example-weekly", "example-daily"]}
RATE = {
    "kind": "cloudwatch", "namespace": "AWS/States", "metric": "ExecutionsSucceeded", "dimensions": MACHINES,
    "assert": {"op": "success_rate_pct_gte", "value": 99},
}
COUNT = {"kind": "cloudwatch", "namespace": "n", "metric": "m", "assert": {"op": "datapoints_gte", "value": 1}}
JSON = {"kind": "s3_json", "key": "a.json"}
CSV = {"kind": "s3_csv", "key": "a.csv"}


def _inventory(**changes) -> dict:
    row = {
        "id": "runs",
        "cadence": "weekly",
        "effective_date": "2026-04-01",
        "producer": "example service",
        "description": "the pipeline ran",
        "sources": [RATE, COUNT, JSON, {**JSON, "bucket": "other"}],
        **changes,
    }
    return {"version": 1, "inventory": [{k: v for k, v in row.items() if v is not None}]}


def _without(source: dict, *keys: str) -> dict:
    return {k: v for k, v in source.items() if k not in keys}


def _file(tmp_path: Path, doc: object) -> Path:
    path = tmp_path / "inventory.yaml"
    path.write_text(yaml.safe_dump(doc))
    return path


def test_the_registry_fills_in_the_account_the_region_and_the_bucket(tmp_path, registry, monkeypatch):
    """AWS/States is keyed on the full ARN: a short name returns no datapoints and reads as a gap."""
    monkeypatch.setenv("NE_TRANSPARENCY_INVENTORY", str(_file(tmp_path, _inventory())))
    cloudwatch, _, default, named = load_inventory()["inventory"][0]["sources"]
    assert cloudwatch["dimensions"] == {
        "StateMachineArn": [
            "arn:aws:states:us-east-1:123456789012:stateMachine:example-weekly",
            "arn:aws:states:us-east-1:123456789012:stateMachine:example-daily",
        ]
    }
    assert (default["bucket"], named["bucket"]) == ("example-research", "other")


def test_the_registry_is_read_only_for_what_the_inventory_leaves_out(tmp_path, monkeypatch):
    def unavailable():
        raise AssertionError("the registry was read")

    monkeypatch.setattr("nousergon_lib.transparency.resolve_environment", unavailable)
    machine = {"StateMachineArn": ["arn:aws:states:us-east-1:123456789012:stateMachine:example"]}
    sources = [{"kind": "s3_json", "key": "a.json", "bucket": "own"}, {**RATE, "dimensions": machine}]
    assert load_inventory(_file(tmp_path, _inventory(sources=sources)))["inventory"][0]["sources"] == sources


def test_an_unconfigured_inventory_raises(monkeypatch):
    monkeypatch.delenv("NE_TRANSPARENCY_INVENTORY", raising=False)
    with pytest.raises(InventoryError, match="NE_TRANSPARENCY_INVENTORY"):
        check_inventory("weekly")


@pytest.mark.parametrize(
    ("doc", "needle"),
    [
        ({"version": 1, "inventory": []}, "at least 1 item"),
        ([], "valid dictionary"),
        ({"version": 1, "inventory": _inventory()["inventory"] * 2}, "share an id"),
        (_inventory(producer=None), "producer"),
        (_inventory(sources=[]), "sources"),
        (_inventory(cadence="monthly"), "cadence"),
        (_inventory(effective_date="soon"), "effective_date"),
        (_inventory(non_fatl=True), "does not know"),
        (_inventory(gate_reason="retired"), "gated_on_events_rule"),
    ],
)
def test_a_row_the_checker_would_skip_or_misread_is_refused(doc, needle, tmp_path, registry):
    with pytest.raises(InventoryError, match=needle):
        load_inventory(_file(tmp_path, doc))


@pytest.mark.parametrize(
    ("source", "needle"),
    [
        ({"kind": "s3_xml", "key": "a"}, "must be one of"),
        (_without(JSON, "key"), "key or key_pattern"),
        ({**JSON, "key_pattern": "{date}.json"}, "key or key_pattern"),
        ({"kind": "s3_json", "key_pattern": "{day}.json"}, "key_pattern"),
        ({**JSON, "max_age_days": "8"}, "max_age_days"),
        ({**JSON, "assert_keys": ["a"]}, "does not know"),
        ({**JSON, "assert": [{"path": "a", "op": "gtr", "value": 1}]}, "assert.0.op"),
        ({**JSON, "treat_absent_as": "ok_if_companion_present"}, "companion_key_pattern"),
        ({**CSV, "assert_columns_non_null_for_rows_after": {"date_column": "d", "rows_after": "2026-01-01"}}, "columns"),
        ({**CSV, "assert_value_on_latest_row": {"column": "c", "op": "lte"}}, "value"),
        ({"kind": "sqlite_via_s3", "key": "a.db"}, "table"),
        (_without(RATE, "namespace"), "namespace"),
        (_without(RATE, "assert"), "assert"),
        (_without(RATE, "dimensions"), "needs dimensions"),
        ({**RATE, "assert": {"op": "success_rate_gte", "value": 99}}, "assert.op"),
        ({**RATE, "metric": "ExecutionsStarted"}, "ExecutionsSucceeded"),
        ({**RATE, "dimensions": {"StateMachineName": []}}, "StateMachineName"),
        ({**RATE, "dimensions": {"StateMachine": ["one"]}}, "does not know"),
        ({**COUNT, "dimensions": MACHINES}, "does not read dimensions"),
        ({**RATE, "assert": {"op": "success_rate_pct_gte", "value": True}}, "assert.value"),
        ({**JSON, "assert": [{"path": "a", "op": "gte", "value": True}]}, "assert.0.value"),
    ],
)
def test_a_source_whose_check_could_not_run_is_refused(source, needle, tmp_path, registry):
    """Inside a non-fatal row the same fault reads as "degraded", which emits SubstrateRowOK=1."""
    with pytest.raises(InventoryError, match=needle):
        load_inventory(_file(tmp_path, _inventory(sources=[source], non_fatal=True)))


def _optional_fields() -> list[tuple[dict, str]]:
    sources = {"s3_json": JSON, "s3_csv": CSV, "s3_parquet": {"kind": "s3_parquet", "key": "a"},
               "sqlite_via_s3": {"kind": "sqlite_via_s3", "key": "a", "table": "t"}, "cloudwatch": COUNT}
    return [
        (sources[get_args(model.model_fields["kind"].annotation)[0]], field.alias or name)
        for model in get_args(get_args(get_args(transparency._Row.model_fields["sources"].annotation)[0])[0])
        for name, field in model.model_fields.items()
        if not field.is_required()
    ]


@pytest.mark.parametrize(("source", "field"), _optional_fields())
def test_a_field_with_no_value_is_refused(source, field, tmp_path, registry):
    """YAML reads "assert:" with nothing after it as null, and the check would be skipped."""
    with pytest.raises(InventoryError, match=f"{field}: a key with no value"):
        load_inventory(_file(tmp_path, _inventory(sources=[{**source, field: None}])))


def test_a_refused_inventory_prints_no_value_or_key_from_the_file(tmp_path, registry):
    bad = {**JSON, "Secret-Key": 1, "assert": [{"path": "a", "op": "secret-op", "value": 1}]}
    for sources in ([bad], [{"kind": "secret-kind"}], [{"kind": "cloudwatch", "metric": {"secret-metric": 1}}]):
        with pytest.raises(InventoryError) as raised:
            load_inventory(_file(tmp_path, _inventory(cadence="secret-cadence", sources=sources)))
        assert "secret" not in str(raised.value).lower()


# ---------------------------------------------------------------------------
# check_inventory: cadence filtering + effective_date gating
# ---------------------------------------------------------------------------


def _mini_inventory() -> dict:
    return {
        "version": 1,
        "inventory": [
            {
                "id": "weekly_row",
                "cadence": "weekly",
                "effective_date": "2026-01-01",
                "description": "test weekly row",
                "sources": [
                    {
                        "kind": "s3_json",
                        "bucket": "b",
                        "key": "weekly.json",
                        "max_age_days": 8,
                        "assert_keys_present": ["foo"],
                    }
                ],
            },
            {
                "id": "daily_row",
                "cadence": "daily",
                "effective_date": "2026-01-01",
                "description": "test daily row",
                "sources": [
                    {
                        "kind": "s3_json",
                        "bucket": "b",
                        "key": "daily.json",
                        "max_age_days": 4,
                        "assert_keys_present": ["bar"],
                    }
                ],
            },
            {
                "id": "future_row",
                "cadence": "daily",
                "effective_date": "2099-01-01",
                "description": "row not yet effective",
                "sources": [
                    {
                        "kind": "s3_json",
                        "bucket": "b",
                        "key": "future.json",
                    }
                ],
            },
        ],
    }


def test_weekly_cadence_includes_daily_rows():
    """Sat SF check sweeps everything — weekly + daily rows."""
    inv = _mini_inventory()
    s3 = StubS3()
    s3.put("b", "weekly.json", json.dumps({"foo": 1}).encode())
    s3.put("b", "daily.json", json.dumps({"bar": 2}).encode())

    res = check_inventory(
        "weekly", today=date(2026, 6, 1), inventory=inv, s3_client=s3
    )

    by_id = {r.row_id: r for r in res}
    assert by_id["weekly_row"].status == "ok"
    assert by_id["daily_row"].status == "ok"
    assert by_id["future_row"].status == "not_yet_effective"


def test_daily_cadence_excludes_weekly_rows():
    """Pre-open Trading SF check skips weekly rows."""
    inv = _mini_inventory()
    s3 = StubS3()
    s3.put("b", "daily.json", json.dumps({"bar": 2}).encode())

    res = check_inventory(
        "daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3
    )
    ids = {r.row_id for r in res}
    assert "weekly_row" not in ids
    assert "daily_row" in ids


def test_future_effective_date_returns_not_yet_effective():
    inv = _mini_inventory()
    s3 = StubS3()
    res = check_inventory(
        "daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3
    )
    by_id = {r.row_id: r for r in res}
    assert by_id["future_row"].status == "not_yet_effective"


# ---------------------------------------------------------------------------
# s3_json source kind
# ---------------------------------------------------------------------------


def test_s3_json_missing_artifact_fails():
    inv = _mini_inventory()
    s3 = StubS3()  # nothing uploaded
    res = check_inventory(
        "daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3
    )
    daily = next(r for r in res if r.row_id == "daily_row")
    assert daily.status == "fail"
    assert "missing" in daily.detail


def test_s3_json_assert_keys_present_failure():
    inv = _mini_inventory()
    s3 = StubS3()
    s3.put("b", "daily.json", json.dumps({"baz": 1}).encode())  # wrong key
    res = check_inventory(
        "daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3
    )
    daily = next(r for r in res if r.row_id == "daily_row")
    assert daily.status == "fail"
    assert "missing key 'bar'" in daily.detail


def test_s3_json_path_assertion_gte_passes():
    inv = {
        "version": 1,
        "inventory": [
            {
                "id": "row",
                "cadence": "daily",
                "effective_date": "2026-01-01",
                "description": "x",
                "sources": [
                    {
                        "kind": "s3_json",
                        "bucket": "b",
                        "key": "k.json",
                        "max_age_days": 4,
                        "assert": [{"path": "coverage_pct", "op": "gte", "value": 99}],
                    }
                ],
            }
        ],
    }
    s3 = StubS3()
    s3.put("b", "k.json", json.dumps({"coverage_pct": 99.5}).encode())
    res = check_inventory(
        "daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3
    )
    assert res[0].status == "ok"


def test_a_true_in_the_artifact_does_not_pass_as_the_number_one():
    source = {"kind": "s3_json", "bucket": "b", "key": "k.json", "assert": [{"path": "n", "op": "gte", "value": 1}]}
    s3 = StubS3()
    s3.put("b", "k.json", json.dumps({"n": True}).encode())
    results = check_inventory("weekly", today=date(2026, 6, 1), inventory=_inventory(sources=[source]), s3_client=s3)
    assert results[0].status == "fail"


def test_s3_json_path_assertion_gte_fails_when_below_threshold():
    inv = {
        "version": 1,
        "inventory": [
            {
                "id": "row",
                "cadence": "daily",
                "effective_date": "2026-01-01",
                "description": "x",
                "sources": [
                    {
                        "kind": "s3_json",
                        "bucket": "b",
                        "key": "k.json",
                        "max_age_days": 4,
                        "assert": [{"path": "coverage_pct", "op": "gte", "value": 99}],
                    }
                ],
            }
        ],
    }
    s3 = StubS3()
    s3.put("b", "k.json", json.dumps({"coverage_pct": 95.0}).encode())
    res = check_inventory(
        "daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3
    )
    assert res[0].status == "fail"
    assert "95" in res[0].detail


def test_s3_json_walks_back_for_templated_key():
    inv = {
        "version": 1,
        "inventory": [
            {
                "id": "row",
                "cadence": "weekly",
                "effective_date": "2026-01-01",
                "description": "x",
                "sources": [
                    {
                        "kind": "s3_json",
                        "bucket": "b",
                        "key_pattern": "backtest/{date}/decision_capture_coverage.json",
                        "max_age_days": 8,
                        "assert_keys_present": ["coverage_pct"],
                    }
                ],
            }
        ],
    }
    s3 = StubS3()
    # Only 3-day-old object exists; checker should walk back and find it.
    s3.put(
        "b",
        "backtest/2026-05-30/decision_capture_coverage.json",
        json.dumps({"coverage_pct": 99.5}).encode(),
    )
    res = check_inventory(
        "weekly", today=date(2026, 6, 2), inventory=inv, s3_client=s3
    )
    assert res[0].status == "ok"
    assert "2026-05-30" in (res[0].artifact or "")


# ---------------------------------------------------------------------------
# s3_csv source kind
# ---------------------------------------------------------------------------


def test_s3_csv_missing_columns_fails():
    inv = {
        "version": 1,
        "inventory": [
            {
                "id": "row",
                "cadence": "daily",
                "effective_date": "2026-01-01",
                "description": "x",
                "sources": [
                    {
                        "kind": "s3_csv",
                        "bucket": "b",
                        "key": "trades.csv",
                        "max_age_days": 4,
                        "assert_columns_present": ["signal_date", "prediction_date"],
                    }
                ],
            }
        ],
    }
    s3 = StubS3()
    csv = b"date,ticker\n2026-06-01,AAPL\n"
    s3.put("b", "trades.csv", csv)
    res = check_inventory(
        "daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3
    )
    assert res[0].status == "fail"
    assert "signal_date" in res[0].detail


def test_s3_csv_non_null_for_rows_after_passes():
    inv = {
        "version": 1,
        "inventory": [
            {
                "id": "row",
                "cadence": "daily",
                "effective_date": "2026-01-01",
                "description": "x",
                "sources": [
                    {
                        "kind": "s3_csv",
                        "bucket": "b",
                        "key": "trades.csv",
                        "max_age_days": 4,
                        "assert_columns_present": ["signal_date", "prediction_date"],
                        "assert_columns_non_null_for_rows_after": {
                            "date_column": "date",
                            "rows_after": "2026-05-07",
                            "action_filter": {"column": "action", "equals": "BUY"},
                            "columns": ["signal_date", "prediction_date"],
                        },
                    }
                ],
            }
        ],
    }
    s3 = StubS3()
    csv = textwrap.dedent(
        """\
        date,action,ticker,signal_date,prediction_date
        2026-04-01,BUY,AAPL,,
        2026-05-08,BUY,NVDA,2026-05-08,2026-05-08
        2026-05-09,SELL,AAPL,,
        """
    ).encode()
    s3.put("b", "trades.csv", csv)
    res = check_inventory(
        "daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3
    )
    # Pre-2026-05-07 nulls are excluded; SELL rows are filtered out;
    # only the BUY row on 2026-05-08 is checked.
    assert res[0].status == "ok"


def test_s3_csv_non_null_fails_when_buy_after_threshold_has_null():
    inv = {
        "version": 1,
        "inventory": [
            {
                "id": "row",
                "cadence": "daily",
                "effective_date": "2026-01-01",
                "description": "x",
                "sources": [
                    {
                        "kind": "s3_csv",
                        "bucket": "b",
                        "key": "trades.csv",
                        "max_age_days": 4,
                        "assert_columns_present": ["signal_date"],
                        "assert_columns_non_null_for_rows_after": {
                            "date_column": "date",
                            "rows_after": "2026-05-07",
                            "action_filter": {"column": "action", "equals": "BUY"},
                            "columns": ["signal_date"],
                        },
                    }
                ],
            }
        ],
    }
    s3 = StubS3()
    csv = textwrap.dedent(
        """\
        date,action,ticker,signal_date
        2026-05-08,BUY,NVDA,
        """
    ).encode()
    s3.put("b", "trades.csv", csv)
    res = check_inventory(
        "daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3
    )
    assert res[0].status == "fail"
    assert "null" in res[0].detail


def test_s3_csv_assert_value_on_latest_row_lte():
    inv = {
        "version": 1,
        "inventory": [
            {
                "id": "row",
                "cadence": "daily",
                "effective_date": "2026-01-01",
                "description": "x",
                "sources": [
                    {
                        "kind": "s3_csv",
                        "bucket": "b",
                        "key": "eod.csv",
                        "max_age_days": 4,
                        "assert_columns_present": ["unattributed_residual_pct"],
                        "assert_value_on_latest_row": {
                            "column": "unattributed_residual_pct",
                            "op": "lte",
                            "value": 1.0,
                        },
                    }
                ],
            }
        ],
    }
    s3 = StubS3()
    csv_pass = b"date,unattributed_residual_pct\n2026-06-01,0.4\n"
    s3.put("b", "eod.csv", csv_pass)
    assert check_inventory(
        "daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3
    )[0].status == "ok"

    s3 = StubS3()
    csv_fail = b"date,unattributed_residual_pct\n2026-06-01,2.5\n"
    s3.put("b", "eod.csv", csv_fail)
    assert check_inventory(
        "daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3
    )[0].status == "fail"


# ---------------------------------------------------------------------------
# sqlite_via_s3 source kind
# ---------------------------------------------------------------------------


def test_sqlite_via_s3_validates_table_schema(tmp_path: Path):
    db_path = tmp_path / "trades.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE risk_events (rule TEXT, reason TEXT, value REAL, threshold REAL)"
    )
    conn.commit()
    conn.close()

    inv = {
        "version": 1,
        "inventory": [
            {
                "id": "row",
                "cadence": "daily",
                "effective_date": "2026-01-01",
                "description": "x",
                "sources": [
                    {
                        "kind": "sqlite_via_s3",
                        "bucket": "b",
                        "key": "trades.db",
                        "max_age_days": 4,
                        "table": "risk_events",
                        "assert_columns_present": ["rule", "reason", "value", "threshold"],
                    }
                ],
            }
        ],
    }
    s3 = StubS3()
    s3.put("b", "trades.db", db_path.read_bytes())
    res = check_inventory(
        "daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3
    )
    assert res[0].status == "ok"


def test_sqlite_via_s3_missing_column_fails(tmp_path: Path):
    db_path = tmp_path / "trades.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE risk_events (rule TEXT, reason TEXT)")
    conn.commit()
    conn.close()

    inv = {
        "version": 1,
        "inventory": [
            {
                "id": "row",
                "cadence": "daily",
                "effective_date": "2026-01-01",
                "description": "x",
                "sources": [
                    {
                        "kind": "sqlite_via_s3",
                        "bucket": "b",
                        "key": "trades.db",
                        "max_age_days": 4,
                        "table": "risk_events",
                        "assert_columns_present": ["rule", "reason", "value", "threshold"],
                    }
                ],
            }
        ],
    }
    s3 = StubS3()
    s3.put("b", "trades.db", db_path.read_bytes())
    res = check_inventory(
        "daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3
    )
    assert res[0].status == "fail"
    assert "value" in res[0].detail


# ---------------------------------------------------------------------------
# CloudWatch source kind
# ---------------------------------------------------------------------------


def test_cloudwatch_success_rate_passes():
    inv = {
        "version": 1,
        "inventory": [
            {
                "id": "row",
                "cadence": "weekly",
                "effective_date": "2026-01-01",
                "description": "x",
                "sources": [
                    {
                        "kind": "cloudwatch",
                        "namespace": "AWS/States",
                        "metric": "ExecutionsSucceeded",
                        "window_days": 7,
                        "dimensions": {
                            "StateMachineArn": ["ne-weekly-freshness-pipeline"]
                        },
                        "assert": {"op": "success_rate_pct_gte", "value": 99},
                    }
                ],
            }
        ],
    }
    cw = StubCloudWatch()
    cw.set_stats(
        namespace="AWS/States",
        metric="ExecutionsSucceeded",
        dimensions=[("StateMachineArn", "ne-weekly-freshness-pipeline")],
        datapoints=[{"Sum": 100.0}],
    )
    cw.set_stats(
        namespace="AWS/States",
        metric="ExecutionsFailed",
        dimensions=[("StateMachineArn", "ne-weekly-freshness-pipeline")],
        datapoints=[{"Sum": 0.0}],
    )
    res = check_inventory(
        "weekly", today=date(2026, 6, 1), inventory=inv,
        s3_client=StubS3(), cloudwatch_client=cw,
    )
    assert res[0].status == "ok"


@pytest.mark.parametrize("window_days", [1, 7, 14, 28, 90])
def test_cloudwatch_period_is_multiple_of_60(window_days):
    """AWS GetMetricStatistics rejects ``Period`` values that are not multiples
    of 60. Regression for the 2026-05-06 first-substrate-exercise bug where
    ``window_days=7`` produced ``Period=6048`` (=7*86400//100), getting
    rejected with ``InvalidParameterValue: The parameter Period must be a
    multiple of 60``."""
    inv = {
        "version": 1,
        "inventory": [
            {
                "id": "row",
                "cadence": "weekly",
                "effective_date": "2026-01-01",
                "description": "x",
                "sources": [
                    {
                        "kind": "cloudwatch",
                        "namespace": "AWS/States",
                        "metric": "ExecutionsSucceeded",
                        "window_days": window_days,
                        "dimensions": {
                            "StateMachineArn": ["ne-weekly-freshness-pipeline"]
                        },
                        "assert": {"op": "success_rate_pct_gte", "value": 99},
                    }
                ],
            }
        ],
    }
    cw = StubCloudWatch()
    cw.set_stats(
        namespace="AWS/States",
        metric="ExecutionsSucceeded",
        dimensions=[("StateMachineArn", "ne-weekly-freshness-pipeline")],
        datapoints=[{"Sum": 100.0}],
    )
    cw.set_stats(
        namespace="AWS/States",
        metric="ExecutionsFailed",
        dimensions=[("StateMachineArn", "ne-weekly-freshness-pipeline")],
        datapoints=[{"Sum": 0.0}],
    )
    check_inventory(
        "weekly", today=date(2026, 6, 1), inventory=inv,
        s3_client=StubS3(), cloudwatch_client=cw,
    )
    assert cw.get_calls, "expected at least one get_metric_statistics call"
    for call in cw.get_calls:
        period = call["Period"]
        assert period >= 60, f"Period={period} below 60s minimum"
        assert period % 60 == 0, (
            f"Period={period} for window_days={window_days} is not a multiple "
            f"of 60 — AWS GetMetricStatistics will reject this"
        )


@pytest.mark.parametrize("window_days", [1, 7, 14, 28])
def test_cloudwatch_datapoints_period_is_multiple_of_60(window_days):
    """Same multiple-of-60 invariant for the datapoints_gte assertion path
    (used by agent_quality row in the inventory)."""
    inv = {
        "version": 1,
        "inventory": [
            {
                "id": "row",
                "cadence": "weekly",
                "effective_date": "2026-01-01",
                "description": "x",
                "sources": [
                    {
                        "kind": "cloudwatch",
                        "namespace": "AlphaEngine/Eval",
                        "metric": "agent_quality_score_4w_mean_min",
                        "window_days": window_days,
                        "assert": {"op": "datapoints_gte", "value": 1},
                    }
                ],
            }
        ],
    }
    cw = StubCloudWatch()
    cw.set_stats(
        namespace="AlphaEngine/Eval",
        metric="agent_quality_score_4w_mean_min",
        datapoints=[{"SampleCount": 1.0}],
    )
    check_inventory(
        "weekly", today=date(2026, 6, 1), inventory=inv,
        s3_client=StubS3(), cloudwatch_client=cw,
    )
    assert cw.get_calls
    for call in cw.get_calls:
        period = call["Period"]
        assert period >= 60
        assert period % 60 == 0, (
            f"Period={period} for window_days={window_days} is not a multiple "
            f"of 60 (datapoints_gte path)"
        )


def test_cloudwatch_success_rate_fails_below_threshold():
    inv = {
        "version": 1,
        "inventory": [
            {
                "id": "row",
                "cadence": "weekly",
                "effective_date": "2026-01-01",
                "description": "x",
                "sources": [
                    {
                        "kind": "cloudwatch",
                        "namespace": "AWS/States",
                        "metric": "ExecutionsSucceeded",
                        "window_days": 7,
                        "dimensions": {
                            "StateMachineArn": ["ne-weekly-freshness-pipeline"]
                        },
                        "assert": {"op": "success_rate_pct_gte", "value": 99},
                    }
                ],
            }
        ],
    }
    cw = StubCloudWatch()
    cw.set_stats(
        namespace="AWS/States",
        metric="ExecutionsSucceeded",
        dimensions=[("StateMachineArn", "ne-weekly-freshness-pipeline")],
        datapoints=[{"Sum": 90.0}],
    )
    cw.set_stats(
        namespace="AWS/States",
        metric="ExecutionsFailed",
        dimensions=[("StateMachineArn", "ne-weekly-freshness-pipeline")],
        datapoints=[{"Sum": 10.0}],
    )
    res = check_inventory(
        "weekly", today=date(2026, 6, 1), inventory=inv,
        s3_client=StubS3(), cloudwatch_client=cw,
    )
    assert res[0].status == "fail"
    assert "90" in res[0].detail


# ---------------------------------------------------------------------------
# Companion-key fallback (config_changes pattern)
# ---------------------------------------------------------------------------


def test_companion_key_fallback_when_primary_absent():
    inv = {
        "version": 1,
        "inventory": [
            {
                "id": "row",
                "cadence": "weekly",
                "effective_date": "2026-01-01",
                "description": "x",
                "sources": [
                    {
                        "kind": "s3_json",
                        "bucket": "b",
                        "key_pattern": "backtest/{date}/optimizer_changes.json",
                        "max_age_days": 8,
                        "treat_absent_as": "ok_if_companion_present",
                        "companion_key_pattern": "backtest/{date}/metrics.json",
                    }
                ],
            }
        ],
    }
    s3 = StubS3()
    s3.put("b", "backtest/2026-05-30/metrics.json", b"{}")
    res = check_inventory(
        "weekly", today=date(2026, 6, 2), inventory=inv, s3_client=s3
    )
    assert res[0].status == "ok"
    assert "companion present" in res[0].detail


# ---------------------------------------------------------------------------
# CloudWatch metric emission + report formatting
# ---------------------------------------------------------------------------


def test_emit_cloudwatch_metrics_sends_per_row_plus_aggregate():
    cw = StubCloudWatch()
    results = [
        CheckResult(row_id="a", cadence="daily", status="ok", detail="", effective_date="2026-01-01"),
        CheckResult(row_id="b", cadence="daily", status="fail", detail="x", effective_date="2026-01-01"),
        CheckResult(row_id="c", cadence="daily", status="not_yet_effective", detail="", effective_date="2099-01-01"),
    ]
    emit_cloudwatch_metrics(results, cloudwatch_client=cw)

    flat = [m for call in cw.put_calls for m in call["MetricData"]]
    per_row = [m for m in flat if m["MetricName"] == "SubstrateRowOK"]
    assert len(per_row) == 3
    by_id = {m["Dimensions"][0]["Value"]: m["Value"] for m in per_row}
    assert by_id["a"] == 1.0
    assert by_id["b"] == 0.0
    assert by_id["c"] == 1.0  # not_yet_effective counts as healthy

    aggregates = {m["MetricName"]: m["Value"] for m in flat if "Dimensions" not in m}
    assert aggregates["SubstrateChecksOK"] == 1.0
    assert aggregates["SubstrateChecksFailed"] == 1.0
    assert aggregates["SubstrateChecksPending"] == 1.0


def test_format_report_lists_actions_for_failed_rows():
    results = [
        CheckResult(row_id="a", cadence="daily", status="ok", detail="ok", effective_date="2026-01-01"),
        CheckResult(row_id="b", cadence="daily", status="fail", detail="missing column", effective_date="2026-01-01"),
    ]
    out = format_report(results)
    assert "ACTIONS NEEDED" in out
    assert "b: missing column" in out


# ---------------------------------------------------------------------------
# Phase 1 — degraded (non-fatal) status: non_fatal_statuses + non_fatal row
# ---------------------------------------------------------------------------


def _s3_json_row(extra_src=None):
    src = {
        "kind": "s3_json",
        "bucket": "b",
        "key": "k.json",
        "max_age_days": 4,
        "assert": [{"path": "coverage_pct", "op": "gte", "value": 99}],
    }
    if extra_src:
        src.update(extra_src)
    return {
        "version": 1,
        "inventory": [{
            "id": "agent_decisions", "cadence": "daily",
            "effective_date": "2026-01-01", "description": "x",
            "sources": [src],
        }],
    }


def test_s3_json_non_fatal_status_degrades_not_fails():
    """A present artifact carrying a benign producer status (no_recent_sf_run)
    degrades — it is NOT a coverage failure and NOT a missing diagnostic."""
    inv = _s3_json_row({"non_fatal_statuses": ["no_recent_sf_run"]})
    s3 = StubS3()
    s3.put("b", "k.json", json.dumps(
        {"status": "no_recent_sf_run", "coverage_pct": 0.0}).encode())
    res = check_inventory("daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3)
    assert res[0].status == "degraded"
    assert "no_recent_sf_run" in res[0].detail


def test_s3_json_non_fatal_status_ok_passes_normally():
    """status=ok + coverage passing → ok (non_fatal_statuses doesn't interfere)."""
    inv = _s3_json_row({"non_fatal_statuses": ["no_recent_sf_run"]})
    s3 = StubS3()
    s3.put("b", "k.json", json.dumps(
        {"status": "ok", "coverage_pct": 100.0}).encode())
    res = check_inventory("daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3)
    assert res[0].status == "ok"


def test_s3_json_status_not_in_non_fatal_set_still_fails():
    """A failing status NOT in non_fatal_statuses (here: low coverage) still
    fails — only the listed benign statuses degrade."""
    inv = _s3_json_row({"non_fatal_statuses": ["no_recent_sf_run"]})
    s3 = StubS3()
    s3.put("b", "k.json", json.dumps(
        {"status": "ok", "coverage_pct": 50.0}).encode())
    res = check_inventory("daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3)
    assert res[0].status == "fail"


def test_missing_artifact_still_fails_even_with_non_fatal_statuses():
    """Absence is a real failure: always-emit (producer) means a missing
    object = diagnostic never ran, distinct from a benign present status."""
    inv = _s3_json_row({"non_fatal_statuses": ["no_recent_sf_run"]})
    s3 = StubS3()  # nothing put
    res = check_inventory("daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3)
    assert res[0].status == "fail"


def test_row_non_fatal_degrades_on_source_failure():
    """A row marked non_fatal: true degrades instead of failing when its
    source fails (Phase 1c: pipeline_execution success_rate is a diagnostic)."""
    inv = _s3_json_row()
    inv["inventory"][0]["non_fatal"] = True
    inv["inventory"][0]["id"] = "pipeline_execution"
    s3 = StubS3()
    s3.put("b", "k.json", json.dumps({"coverage_pct": 10.0}).encode())
    res = check_inventory("daily", today=date(2026, 6, 1), inventory=inv, s3_client=s3)
    assert res[0].status == "degraded"


def test_format_report_separates_degraded_from_actions():
    from nousergon_lib.transparency import CheckResult, format_report
    results = [
        CheckResult("ok_row", "daily", "ok", "fine", "2026-01-01"),
        CheckResult("bad_row", "daily", "fail", "broke", "2026-01-01"),
        CheckResult("degr_row", "daily", "degraded", "no upstream data", "2026-01-01"),
    ]
    report = format_report(results)
    assert "Degraded: 1" in report
    assert "[DEGR] degr_row" in report
    # degraded must NOT appear under ACTIONS NEEDED
    actions = report.split("ACTIONS NEEDED:")[1]
    assert "degr_row" not in actions
    assert "bad_row" in actions
    assert "DEGRADED (non-fatal" in report
    # ...and DEGRADED must come BEFORE it, so the report ends on the cause.
    assert report.index("DEGRADED (non-fatal") < report.index("ACTIONS NEEDED:")


def test_the_last_line_of_a_failing_report_names_the_failing_row():
    """alpha-engine-config-I7393.

    `krepis.ssm_log_capture` summarises a non-zero exit by quoting the
    command's LAST output line, so the last line has to be the cause. When
    DEGRADED printed last, the weekly SF's substrate-health failure named
    `agent_decisions` — a row whose degraded status can never produce a
    non-zero exit — and the real cause appeared nowhere in the alert.
    """
    from nousergon_lib.transparency import CheckResult, format_report
    results = [
        CheckResult("ok_row", "weekly", "ok", "fine", "2026-01-01"),
        CheckResult("degr_row", "weekly", "degraded", "no upstream data", "2026-01-01"),
        CheckResult("cost_telemetry", "weekly", "fail", "missing column 'run_id'", "2026-01-01"),
    ]
    last = format_report(results).strip().splitlines()[-1]
    assert last.startswith("EXIT 1 — failing row(s): ")
    assert "cost_telemetry" in last
    assert "missing column 'run_id'" in last
    assert "degr_row" not in last


def test_a_clean_report_has_no_exit_cause_line():
    from nousergon_lib.transparency import CheckResult, format_report
    results = [
        CheckResult("ok_row", "weekly", "ok", "fine", "2026-01-01"),
        CheckResult("degr_row", "weekly", "degraded", "no upstream data", "2026-01-01"),
    ]
    assert "EXIT 1" not in format_report(results)


from unittest.mock import MagicMock  # noqa: E402

# ── config-I7412: a switched-off producer is GATED, not failing ─────────────
# `cost_telemetry` failed EVERY week against decision_artifacts/_cost/, whose
# only remaining producer is the Think Tank — the agentic research graph was
# retired 2026-07-12 (config#1580) and `alpha-research-thinktank-daily` is
# DISABLED per Brian's 2026-08-07 ruling. That single FAIL took the weekly SF's
# terminal to DEGRADED. Same shape as the config_research_params tombstone:
# "paging on 88 days of staleness against a producer that will never write
# again".

_GATED_ROW = {
    "id": "gated_row",
    "cadence": "weekly",
    "effective_date": "2026-01-01",
    "gated_on_events_rule": "alpha-research-thinktank-daily",
    "gate_reason": "the sole producer's schedule is DISABLED",
    "sources": [{"kind": "s3_json", "key_pattern": "nope/{date}.json",
                 "max_age_days": 1}],
}


def _events(state):
    ev = MagicMock()
    ev.describe_rule.return_value = {"State": state}
    return ev


class TestGatedRows:
    def test_a_disabled_producer_gates_the_row(self):
        r = transparency._check_row(
            dict(_GATED_ROW), date(2026, 8, 15), MagicMock(), MagicMock(),
            _events("DISABLED"),
        )
        assert r.status == "gated"
        assert "DISABLED" in r.detail or "sole producer" in r.detail

    def test_an_enabled_producer_does_not_gate(self):
        r = transparency._check_row(
            dict(_GATED_ROW), date(2026, 8, 15), MagicMock(), MagicMock(),
            _events("ENABLED"),
        )
        assert r.status != "gated"

    def test_a_gated_row_costs_no_s3_calls(self):
        """The point of gating before the sources, not after."""
        s3 = MagicMock()
        transparency._check_row(
            dict(_GATED_ROW), date(2026, 8, 15), s3, MagicMock(),
            _events("DISABLED"),
        )
        s3.get_object.assert_not_called()
        s3.head_object.assert_not_called()

    def test_an_UNREADABLE_rule_state_never_gates(self):
        """A denied lookup must not silence a real failure — the exact class
        config-I7400 was filed for (a denial rendered as an absence)."""
        ev = MagicMock()
        ev.describe_rule.side_effect = RuntimeError("AccessDenied")
        r = transparency._check_row(
            dict(_GATED_ROW), date(2026, 8, 15), MagicMock(), MagicMock(), ev,
        )
        assert r.status != "gated"
        assert "gate UNKNOWN" in r.detail

    def test_a_row_with_no_gate_declared_is_unaffected(self):
        row = {k: v for k, v in _GATED_ROW.items()
               if k not in ("gated_on_events_rule", "gate_reason")}
        ev = MagicMock()
        r = transparency._check_row(
            row, date(2026, 8, 15), MagicMock(), MagicMock(), ev,
        )
        assert r.status != "gated"
        ev.describe_rule.assert_not_called()

    def test_gated_is_not_counted_as_a_failure(self):
        results = [
            transparency.CheckResult("a", "weekly", "gated", "g", "2026-01-01"),
            transparency.CheckResult("b", "weekly", "ok", "o", "2026-01-01"),
        ]
        report = transparency.format_report(results)
        assert "Failed: 0" in report
        assert "Gated: 1" in report
        # The gating denominator excludes it, so one ok row is 100%.
        assert "100.0% of gating rows passing" in report

    def test_gated_is_named_in_its_own_section(self):
        results = [transparency.CheckResult(
            "cost_telemetry", "weekly", "gated",
            "gated: the sole producer's schedule is DISABLED", "2026-01-01")]
        report = transparency.format_report(results)
        assert "[GATE]" in report
        assert "not a fault, and not a pass" in report

    def test_gated_emits_a_passing_row_metric_and_its_own_counter(self):
        cw = MagicMock()
        transparency.emit_cloudwatch_metrics(
            [transparency.CheckResult("a", "weekly", "gated", "g", "2026-01-01")],
            cloudwatch_client=cw,
        )
        published = [m for c in cw.put_metric_data.call_args_list
                     for m in c.kwargs["MetricData"]]
        row = next(m for m in published if m["MetricName"] == "SubstrateRowOK")
        assert row["Value"] == 1.0, "a gated row must not trip SubstrateRowOK"
        gated = next(m for m in published
                     if m["MetricName"] == "SubstrateChecksGated")
        assert gated["Value"] == 1.0
