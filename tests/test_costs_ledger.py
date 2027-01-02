"""The cost ledger: shadow switch, write window, page projection, forecasts, credits and injected failures.

Every figure here is invented. None is any account's spend or budget.
"""

from __future__ import annotations

import io
import json
import os
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from botocore.exceptions import ClientError
from pydantic import ValidationError

from nousergon_lib.costs.ledger import config as cfg
from nousergon_lib.costs.ledger.config import AwsSpec, UsageSpec
from nousergon_lib.costs.ledger.cur import CUR_COLUMNS, CurExport, publish_closed_period, read_current
from nousergon_lib.costs.ledger.lines import (
    Line,
    aws_export_through,
    credit_split,
    fell_from,
    line_forecast,
    spend_document_lines,
    trend_daily,
    trend_line,
)
from nousergon_lib.costs.ledger.page import AWS_SUBTOTAL_ID, GROUP, TOTAL_ID, daily_spend, page_rows
from nousergon_lib.costs.ledger.run import Ledger, OutsidePrefix, exclusive, main, run, usage_readings
from nousergon_lib.costs.ledger.store import (
    COLUMNS,
    HEALTH_COLUMNS,
    LINE_COLUMNS,
    MONTH_FIELDS,
    USAGE_COLUMNS,
    WEEK_FIELDS,
    LedgerState,
    StateFormatError,
    Statements,
    atomic_write,
)
from nousergon_lib.costs.ledger.trust import grade_sum, health
from nousergon_lib.costs.ledger.usage import Reading, collect_usage, plan_rows, usage_row, usage_rows, usage_values
from nousergon_lib.costs.ledger.window import write_window
from nousergon_lib.pg_schema import create_schema

UTC = timezone.utc
FIXTURES = Path(__file__).parent / "fixtures" / "cost_ledger"
BUCKET = "example-bucket"
CUR_BUCKET = "example-cur"
CUR_PREFIX = "cur/example/data/"
MARCH = date(2026, 3, 1)
IN_WINDOW = datetime(2026, 3, 20, 0, 2, tzinfo=UTC)
OUT_OF_WINDOW = datetime(2026, 3, 20, 0, 12, tzinfo=UTC)


# ----------------------------------------------------------------------------- fakes


class Body:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data


class Paginator:
    def __init__(self, s3: FakeS3) -> None:
        self._s3 = s3

    def paginate(self, **kwargs: object) -> Iterable[Mapping[str, object]]:
        bucket, prefix = str(kwargs["Bucket"]), str(kwargs["Prefix"])
        found = [
            {"Key": k, "ETag": etag, "LastModified": datetime(2026, 3, 19, tzinfo=UTC)}
            for (b, k), (_, etag) in sorted(self._s3.objects.items())
            if b == bucket and k.startswith(prefix)
        ]
        return [{"Contents": found}]


class FakeS3:
    """Objects by (bucket, key). ``fail_put`` and ``swap_on_get`` inject failures."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.puts: list[str] = []
        self.fail_put: set[str] = set()
        self.fail_get: dict[str, str] = {}
        self.swap_on_get: set[str] = set()

    def add(self, bucket: str, key: str, data: bytes | Mapping[str, object]) -> None:
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.objects[(bucket, key)] = (raw, f'"{len(self.objects)}-{len(raw)}"')

    def get_object(self, **kwargs: object) -> Mapping[str, object]:
        key = (str(kwargs["Bucket"]), str(kwargs["Key"]))
        if code := self.fail_get.get(key[1]):
            raise ClientError({"Error": {"Code": code, "Message": "fixture response"}}, "GetObject")
        if key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        data, etag = self.objects[key]
        if key[1] in self.swap_on_get:  # the export replaced the file after it was listed
            etag = '"replaced"'
        if "IfMatch" in kwargs and kwargs["IfMatch"] != etag:
            raise RuntimeError("PreconditionFailed")
        return {"Body": Body(data), "ETag": etag}

    def put_object(self, **kwargs: object) -> object:
        key = str(kwargs["Key"])
        if key in self.fail_put:
            raise RuntimeError("injected put failure")
        self.add(str(kwargs["Bucket"]), key, cast(bytes, kwargs["Body"]))
        self.puts.append(key)
        return {}

    def get_paginator(self, operation_name: str) -> Paginator:
        assert operation_name == "list_objects_v2"
        return Paginator(self)

    def json(self, key: str) -> dict[str, Any]:
        return json.loads(self.objects[(BUCKET, key)][0])


class FakeDb:
    """The ledger's tables, with its own upsert precedence, and the console's views with their comments,
    shared by every connection."""

    def __init__(self) -> None:
        self.cost: dict[tuple[object, object], dict[str, object]] = {}
        self.usage: dict[tuple[object, object], dict[str, object]] = {}
        self.lines: dict[object, dict[str, object]] = {}
        self.health: dict[object, dict[str, object]] = {}
        #: Each console view by name: its statement and its comment.
        self.views: dict[str, dict[str, str | None]] = {}
        #: now() for the health table's retention; None keeps every row.
        self.now: datetime | None = None
        self.sql: list[str] = []
        self.commits = 0
        self.fail_commit = False
        self.lose_commit_answer = False
        self.connects = 0
        self.columns: set[str] = set()
        #: A statement containing this text raises, to fail one transaction and not the other.
        self.fail_on: str | None = None
        self.column_lookups: list[tuple[object, ...]] = []

    def connect(self) -> FakeConn:
        self.connects += 1
        return FakeConn(self)


class FakeCursor:
    def __init__(self, conn: FakeConn) -> None:
        self.conn = conn
        self.rows: list[tuple[object, ...]] = []

    def execute(self, query: str, values: Any = None) -> object:
        db, staged = self.conn.db, self.conn.staged
        db.sql.append(query)
        if db.fail_on is not None and db.fail_on in query:
            raise RuntimeError("injected statement failure")
        if query.startswith("CREATE OR REPLACE VIEW"):
            name = query.split()[4].split(".")[1]
            staged["views"][name] = {"sql": query, "mark": staged["views"].get(name, {}).get("mark")}
        elif query.startswith("COMMENT ON VIEW"):
            staged["views"][query.split()[3].split(".")[1]]["mark"] = query.split(" IS '")[1].rstrip("'")
        elif "pg_class" in query:
            self.rows = [(name, view["mark"]) for name, view in sorted(staged["views"].items())]
        elif query.startswith("DELETE FROM") and query.split()[2].endswith("_lines"):
            staged["lines"] = {}
        elif query.startswith("DELETE FROM") and query.split()[2].endswith("_health"):
            if db.now is not None:
                staged["health"] = {
                    k: v
                    for k, v in staged["health"].items()
                    if datetime.fromisoformat(str(k)) >= db.now - timedelta(days=90)
                }
        elif query.startswith("INSERT") and query.split()[2].endswith("_lines"):
            row = dict(zip(LINE_COLUMNS, values))
            staged["lines"][row["line_id"]] = row
        elif query.startswith("INSERT") and query.split()[2].endswith("_health"):
            row = dict(zip(HEALTH_COLUMNS, values))
            _ = staged["health"].setdefault(row["checked_at"], row)
        elif query.startswith("ALTER"):
            db.columns.add(query.split("ADD COLUMN IF NOT EXISTS ")[1].split()[0])
        elif "information_schema" in query:
            db.column_lookups.append(tuple(values))
            self.rows = [(c,) for c in sorted(db.columns)]
        elif query.startswith("INSERT"):
            table = "cost" if "line_id" in query.split("(")[1] else "usage"
            columns = COLUMNS if table == "cost" else USAGE_COLUMNS
            row = dict(zip(columns, values))
            key = (row["line_id"], row["day"]) if table == "cost" else (row["model"], row["hour"])
            current = staged[table].get(key)
            if current is None or (
                "DO UPDATE" in query and (current["source"] == "backfill" or current["read_at"] <= row["read_at"])
            ):
                staged[table][key] = row
        elif query.startswith("SELECT"):
            if "billing_period = %s" in query:
                self.rows = [
                    tuple(r[f] for f in MONTH_FIELDS)
                    for _, r in sorted(staged["cost"].items(), key=lambda kv: (str(kv[0][0]), str(kv[0][1])))
                    if r["billing_period"] == values[0]
                ]
            else:
                self.rows = [
                    tuple(r[f] for f in WEEK_FIELDS)
                    for _, r in sorted(staged["usage"].items(), key=lambda kv: str(kv[0][1]))
                    if r["model"] == values[0] and r["week_resets_at"] == values[1]
                ]
        return None

    def fetchall(self) -> list[tuple[object, ...]]:
        return self.rows

    def close(self) -> None:
        pass


class FakeConn:
    def __init__(self, db: FakeDb) -> None:
        self.db = db
        self.staged: dict[str, dict[Any, Any]] = {
            "cost": dict(db.cost),
            "usage": dict(db.usage),
            "lines": dict(db.lines),
            "health": dict(db.health),
            "views": {k: dict(v) for k, v in db.views.items()},
        }
        self.rolled_back = False

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def commit(self) -> None:
        if self.db.fail_commit:
            raise RuntimeError("injected commit failure")
        self.db.cost, self.db.usage = self.staged["cost"], self.staged["usage"]
        self.db.lines, self.db.health, self.db.views = self.staged["lines"], self.staged["health"], self.staged["views"]
        self.db.commits += 1
        if self.db.lose_commit_answer:
            raise ConnectionError("the commit's answer was lost")

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        pass


class Published:
    """What ``krepis.alerts.publish`` returns: ``any_ok`` true when a channel delivered."""

    def __init__(self, any_ok: bool) -> None:
        self.any_ok = any_ok


class FakeAlerts:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.calls: list[dict[str, object]] = []

    def publish(self, message: str, **kwargs: object) -> object:
        self.sent.append(message)
        self.calls.append({"message": message, **kwargs})
        return Published(True)

    def budget_pages(self) -> list[dict[str, object]]:
        return [c for c in self.calls if str(c.get("dedup_key", "")).startswith("cost-ledger:budget:")]

    def publish_clear(self, message: str, **kwargs: object) -> object:
        self.sent.append(message)
        return None


# ----------------------------------------------------------------------------- inputs


def settings(**overrides: object) -> cfg.LedgerConfig:
    base: dict[str, object] = {
        "shadow": True,
        "bucket": BUCKET,
        "prefix": "ops/checks/ledger/",
        "monitor_key": "ops/monitor/latest.json",
        "snapshot_key": "ops/monitor/{day}.json",
        "spend_document_prefix": "ops/checks/spend/",
        "schema_name": "example",
        "region": "us-east-1",
        "aws": {
            "monthly_budget_usd": 60.0,
            "cur_bucket": CUR_BUCKET,
            "cur_prefix": CUR_PREFIX,
            "services": {
                "Example Compute": {"monthly_budget_usd": 40.0},
                "Example Commitment": {"monthly_budget_usd": 3.1, "fixed": {"daily_usd": 0.1}},
            },
        },
        "providers": {
            "vendor_a": {"label": "Vendor A", "monthly_budget_usd": 40.0},
            "vendor_b": {
                "label": "Vendor B",
                "monthly_budget_usd": 20.0,
                "credits": [{"amount_usd": 15.0, "start": date(2026, 3, 1), "end": date(2026, 3, 31)}],
            },
            "metered": {"label": "Metered", "monthly_budget_usd": 10.0},
        },
        "usage": {
            "backstop_key": "ops/usage/backstop.json",
            "backstop_night_key": "ops/usage/{night}.json",
            "labels": {"alpha": "Alpha"},
            "pace_hours": 150.0,
            "cap_pct": 95.0,
        },
    }
    base.update(overrides)
    return cfg.LedgerConfig.model_validate(base)


def cur_row(day: date, amount: float, product: str, kind: str = "Usage", usage: str = "BoxUsage") -> dict[str, object]:
    return {
        "line_item_usage_start_date": f"{day.isoformat()}T00:00:00Z",
        "line_item_usage_end_date": f"{(day + timedelta(days=1)).isoformat()}T00:00:00Z",
        "line_item_line_item_type": kind,
        "line_item_usage_type": usage,
        "line_item_product_code": product,
        "product_service_name": product,
        "line_item_unblended_cost": amount,
        "line_item_net_unblended_cost": amount,
        "bill_billing_period_start_date": "2026-03-01T00:00:00Z",
    }


def parquet(rows: list[dict[str, object]]) -> bytes:
    out = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(rows), out)
    return out.getvalue()


def seed(s3: FakeS3, *, through: int = 20, skip_day: int | None = None) -> None:
    """March 1 to ``through`` (the last one partial): compute at 2.0 a day, then 0.5 a day from the 14th;
    a daily commitment of 0.1; two providers and a metered line."""
    rows: list[dict[str, object]] = []
    for n in range(1, through + 1):
        if n == skip_day:
            continue
        d = date(2026, 3, n)
        rows.append(cur_row(d, 2.0 if n < 14 else 0.5, "Example Compute"))
        rows.append(cur_row(d, 0.1, "Example Commitment", usage="Commitment"))
    s3.add(CUR_BUCKET, f"{CUR_PREFIX}BILLING_PERIOD=2026-03/part-0.parquet", parquet(rows))
    s3.add(
        BUCKET,
        "ops/monitor/latest.json",
        {
            "checked_at": "2026-03-20T00:01:00+00:00",
            "expenses_as_of": "2026-03-19T23:00:00+00:00",
            "providers": [
                {"key": "aws", "mtd_usd": 1.0},
                {"key": "vendor_a", "label": "Vendor A", "mtd_usd": 19.0, "budget_usd": 999.0},
                {"key": "vendor_b", "label": "Vendor B", "mtd_usd": 19.0},
            ],
        },
    )
    for n in range(1, 20):  # each day's month to date: one a day for both providers
        s3.add(
            BUCKET,
            f"ops/monitor/2026-03-{n:02d}.json",
            {"providers": [{"key": "vendor_a", "mtd_usd": float(n)}, {"key": "vendor_b", "mtd_usd": float(n)}]},
        )
    s3.add(
        BUCKET,
        "ops/checks/spend/2026-03.json",
        {
            "period": "2026-03",
            "providers": [
                {
                    "key": "metered",
                    "label": "Metered",
                    "last_read": {"at": "2026-03-19T23:30:00+00:00", "mtd_cost_usd": 4.0},
                }
            ],
        },
    )
    s3.add(
        BUCKET,
        "ops/usage/backstop.json",
        {
            "read_at": "2026-03-19T23:40:00+00:00",
            "rows": [
                {
                    "meter": "alpha",
                    "week_resets_at": "2026-03-21T00:00:00+00:00",
                    "meter_pct": 40.0,
                    "backstop_pct": 60.0,
                    "night": "2026-03-19",
                }
            ],
        },
    )


def ledger(tmp_path: Path, s3: FakeS3, db: FakeDb, now: datetime = IN_WINDOW, **overrides: object) -> Ledger:
    return Ledger(settings(**overrides), s3, tmp_path, db.connect, clock=lambda: now)


@pytest.fixture
def world(tmp_path: Path) -> tuple[FakeS3, FakeDb, Path]:
    s3 = FakeS3()
    seed(s3)
    return s3, FakeDb(), tmp_path


# ----------------------------------------------------------------------------- budgets role


def test_the_budgets_role_is_optional_and_must_be_a_role_arn() -> None:
    assert settings().budgets_role_arn is None
    arn = "arn:aws:iam::123456789012:role/example-budgets-read"
    assert settings(budgets_role_arn=arn).budgets_role_arn == arn
    with pytest.raises(ValidationError):
        settings(budgets_role_arn="arn:aws:iam::123456789012:user/someone")


def test_budgets_are_read_through_the_role_when_one_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    from nousergon_lib.costs.ledger import run as run_mod

    made: list[tuple[str, dict[str, object]]] = []

    class FakeSts:
        def assume_role(self, **kwargs: object) -> dict[str, object]:
            made.append(("assume", dict(kwargs)))
            return {"Credentials": {"AccessKeyId": "AK", "SecretAccessKey": "SK", "SessionToken": "ST"}}

    class FakeBoto3:
        def client(self, name: str, **kwargs: object) -> object:
            made.append((name, dict(kwargs)))
            return FakeSts() if name == "sts" else object()

    monkeypatch.setattr(run_mod.importlib, "import_module", lambda _name: FakeBoto3())
    arn = "arn:aws:iam::123456789012:role/example-budgets-read"
    assert run_mod._budgets_client(arn) is not None  # pyright: ignore[reportPrivateUsage]
    assert made[1] == ("assume", {"RoleArn": arn, "RoleSessionName": "cost-ledger"})
    assert made[2] == (
        "budgets",
        {
            "region_name": "us-east-1",
            "aws_access_key_id": "AK",
            "aws_secret_access_key": "SK",
            "aws_session_token": "ST",
        },
    )


def test_a_failed_assume_is_a_missing_budgets_client(monkeypatch: pytest.MonkeyPatch) -> None:
    from nousergon_lib.costs.ledger import run as run_mod

    def refuse(_name: str) -> object:
        raise RuntimeError("AccessDenied")

    monkeypatch.setattr(run_mod.importlib, "import_module", refuse)
    assert run_mod._budgets_client("arn:aws:iam::123456789012:role/example-budgets-read") is None  # pyright: ignore[reportPrivateUsage]
    seen: list[str] = []
    monkeypatch.setattr(run_mod, "_client", lambda name, _region: seen.append(name))
    run_mod._budgets_client(None)  # pyright: ignore[reportPrivateUsage]
    assert seen == ["budgets"]


# ----------------------------------------------------------------------------- shadow switch


def test_shadow_is_required_and_never_pages() -> None:
    raw = settings().model_dump(mode="python")
    del raw["shadow"]
    with pytest.raises(ValidationError):
        cfg.LedgerConfig.model_validate(raw)
    with pytest.raises(ValidationError, match="does not page"):
        settings(alerts=True)


def plan_record(pct: float | None = 42.0, at: datetime = IN_WINDOW, **row: object) -> dict[str, object]:
    """A plan meter's own record: its newest reading of the week, as the meter writes it."""
    resets = "2026-03-21T00:00:00+00:00"
    return {
        "generated_at": at.isoformat(),
        "rows": [{"weekly_pct": pct, "weekly_resets_at": resets, **row}],
    }


def meter_only_spec(*models: str) -> dict[str, object]:
    models = models or ("alpha",)
    return {
        "live_meters": [{"key": f"{m}.json", "model": m} for m in models],
        "labels": {m: m.capitalize() for m in models},
        "pace_hours": 150.0,
        "cap_pct": 95.0,
    }


@pytest.mark.parametrize("key", ["backstop_key", "backstop_night_key"])
def test_usage_refuses_half_a_backstop_pair(key: str) -> None:
    raw = settings().model_dump(mode="python")["usage"]
    del raw[key]
    with pytest.raises(ValidationError, match="backstop_key and backstop_night_key go together"):
        cfg.UsageSpec.model_validate(raw)


def test_free_pct_refuses_a_model_whose_name_has_no_label() -> None:
    with pytest.raises(ValidationError, match="free_pct names a model that labels does not"):
        UsageSpec.model_validate({**meter_only_spec(), "free_pct": {"beta": 50}})


@pytest.mark.parametrize("pct", [-1, 0, 95, 96, float("nan"), float("inf")])
def test_free_pct_refuses_a_threshold_outside_the_open_range(pct: float) -> None:
    with pytest.raises(ValidationError, match="free_pct must be above 0 and below cap_pct"):
        UsageSpec.model_validate({**meter_only_spec(), "free_pct": {"alpha": pct}})


@pytest.mark.parametrize("free_pct", [None, 50, {"alpha": "50"}, {"alpha": True}])
def test_free_pct_refuses_malformed_settings(free_pct: object) -> None:
    with pytest.raises(ValidationError, match="free_pct"):
        UsageSpec.model_validate({**meter_only_spec(), "free_pct": free_pct})


def free_share_chart(readings: dict[int, float | None], now_hour: float) -> tuple[list[float | None], object]:
    spec = UsageSpec.model_validate({**meter_only_spec(), "free_pct": {"alpha": 50}})
    start = datetime(2026, 3, 14, tzinfo=UTC)
    resets = start + timedelta(hours=168)
    now = start + timedelta(hours=now_hour)
    measured = []
    for hour, pct in readings.items():
        at = start + timedelta(hours=hour)
        measured.append(Reading("alpha", at, resets, pct, spec.cap_pct, "", at))
    state = LedgerState()
    collect_usage(state, lambda _: None, now, measured, spec)
    [row] = usage_rows(state.weeks, now, spec)
    return list(cast(dict[str, float | None], row["pace_pct"]).values()), row["pace_now_pct"]


@pytest.mark.parametrize(
    ("reached", "pct", "hourly", "current"),
    [(24, 50, 77.14, 77.32), (72, 53, 66.15, 66.44)],
    ids=["reached-at-hour-24", "reached-at-hour-72"],
)
def test_pace_spreads_the_remainder_from_the_first_hour_at_or_above_free_pct(
    reached: int, pct: float, hourly: float, current: float
) -> None:
    pace, now_pace = free_share_chart({reached - 1: 49, reached: pct}, 100.5)
    assert pace[:reached] == [None] * reached
    assert pace[reached] == 50
    assert pace[100] == hourly
    assert now_pace == current


def test_pace_stays_null_even_past_pace_hours_if_free_pct_was_never_reached() -> None:
    pace, now_pace = free_share_chart({24: 49, 150: 49, 156: 49}, 156)
    assert pace == [None] * 157
    assert now_pace is None


@pytest.mark.parametrize("reached", [24, 150, 156], ids=["before-pace-hours", "at-pace-hours", "after-pace-hours"])
def test_pace_caps_from_pace_hours_but_never_before_the_threshold_reading(reached: int) -> None:
    pace, now_pace = free_share_chart({reached: 50}, 160)
    assert pace[:reached] == [None] * reached
    assert pace[max(150, reached) :] == [95] * (161 - max(150, reached))
    assert now_pace == 95


def test_a_missing_hour_cannot_start_the_free_share_pace() -> None:
    pace, now_pace = free_share_chart({22: 49, 24: None, 25: 51}, 25)
    assert pace[22:26] == [None, None, None, 50]
    assert now_pace == 50


def test_a_drop_below_free_pct_does_not_restart_the_pace() -> None:
    pace, now_pace = free_share_chart({24: 51, 50: 49, 72: 51}, 100)
    assert pace[50] == 59.29
    assert pace[72] == 67.14
    assert now_pace == 77.14


def test_a_label_repeated_by_the_fall_back_carries_its_zone_and_keeps_both_readings() -> None:
    """The night clocks fall back: two UTC hours share "Sun 11-01 01:00", and the second overwrote the first."""
    spec = UsageSpec(labels={"alpha": "Alpha"}, pace_hours=168, cap_pct=100, timezone="America/New_York")
    resets = datetime(2026, 11, 7, 12, tzinfo=UTC)
    now = datetime(2026, 11, 1, 8, tzinfo=UTC)
    stored = [
        usage_values(
            Reading(
                "alpha",
                datetime(2026, 11, 1, 5, tzinfo=UTC),
                resets,
                10.0,
                50.0,
                datetime(2026, 11, 1, 5, 30, tzinfo=UTC),
                "2026-10-31",
            ),
            "reading",
            now,
        ),
        usage_values(
            Reading(
                "alpha",
                datetime(2026, 11, 1, 6, tzinfo=UTC),
                resets,
                20.0,
                60.0,
                datetime(2026, 11, 1, 6, 30, tzinfo=UTC),
                "2026-10-31",
            ),
            "reading",
            now,
        ),
    ]
    row = usage_row("alpha", resets, stored, now, spec)
    used = cast(dict[str, float | None], row["used_pct"])
    assert len(used) == 21  # one point per UTC hour, though two share a local hour
    assert used["Sun 11-01 01:00 EDT"] == 10.0
    assert used["Sun 11-01 01:00 EST"] == 20.0
    # The three series keep identical keys.
    assert set(used) == set(cast(dict[str, float | None], row["backstop_pct"]))
    assert set(used) == set(cast(dict[str, float | None], row["pace_pct"]))
    # Every other hour keeps today's form.
    assert "Sat 10-31 08:00" in used and "Sun 11-01 00:00" in used and "Sun 11-01 03:00" in used
    assert sum(1 for k in used if k.endswith(("EDT", "EST"))) == 2


def test_usage_refuses_a_meter_whose_model_has_no_label() -> None:
    with pytest.raises(ValidationError, match="a live meter names a model that labels does not: beta"):
        cfg.UsageSpec(
            labels={"alpha": "Alpha"}, pace_hours=150.0, cap_pct=95.0, live_meters=[{"key": "b.json", "model": "beta"}]
        )


def test_usage_refuses_a_meter_setting_that_it_would_not_read() -> None:
    with pytest.raises(ValidationError, match=r"(?s)old_meter_key.*Extra inputs are not permitted"):
        cfg.UsageSpec.model_validate(
            {"labels": {"alpha": "Alpha"}, "pace_hours": 150.0, "cap_pct": 95.0, "old_meter_key": "a.json"}
        )


def test_current_config_produces_the_same_usage_rows(world: tuple[FakeS3, FakeDb, Path]) -> None:
    """The backstop plus one live meter: the meter's newer reading replaces alpha's copy, as before."""
    s3, db, tmp = world
    s3.add(BUCKET, "ops/usage/live.json", plan_record(43.0, row={"weekly_resets_at": "2026-03-21T00:30:00+00:00"}))
    raw = settings().model_dump(mode="python")["usage"]
    raw["live_meters"] = [{"key": "ops/usage/live.json", "model": "alpha"}]
    [rd] = usage_readings(ledger(tmp, s3, db, usage=raw))
    assert (rd.model, rd.meter_pct, rd.backstop_pct) == ("alpha", 43.0, 60.0)
    assert rd.week_resets_at == datetime(2026, 3, 21, tzinfo=UTC) and rd.night == "2026-03-19"


def test_meter_only_config_produces_rows_from_the_meters(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    s3.add(BUCKET, "alpha.json", plan_record(42.0))
    s3.add(BUCKET, "beta.json", plan_record(0.0))
    lg = ledger(tmp, s3, db, usage=meter_only_spec("alpha", "beta"))
    assert [(r.model, r.meter_pct, r.backstop_pct) for r in usage_readings(lg)] == [
        ("alpha", 42.0, 95.0),
        ("beta", 0.0, 95.0),
    ]
    summary = run(lg)
    assert summary["errors"] == [] and summary["usage"] == 2
    rows = {r["model"]: r for r in s3.json(lg.config.table_key)["usage"]}
    assert rows["alpha"]["meter_pct"] == 42.0 and rows["alpha"]["backstop_now_pct"] == 95.0
    assert rows["alpha"]["week_started_at"] == "2026-03-14T00:00:00+00:00"
    assert rows["alpha"]["week_resets_at"] == "2026-03-21T00:00:00+00:00"
    assert rows["alpha"]["pace_now_pct"] == pytest.approx(91.22)
    assert {float(str(r["meter_pct"])) for r in db.usage.values()} == {0.0, 42.0}
    # A later missing record gives no reading; the week already charted is kept, not zeroed or dropped.
    del s3.objects[(BUCKET, "alpha.json")]
    lg.clock = lambda: IN_WINDOW + timedelta(hours=1)
    assert [r.model for r in usage_readings(lg)] == ["beta"]
    assert run(lg)["usage"] == 2
    rows = {r["model"]: r for r in s3.json(lg.config.table_key)["usage"]}
    assert rows["alpha"]["meter_pct"] == 42.0


def test_the_table_publishes_pace_gaps_only_for_the_models_with_free_share(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    for model in ("alpha", "beta"):
        s3.add(BUCKET, f"{model}.json", plan_record(42.0))
    lg = ledger(tmp, s3, db, usage={**meter_only_spec("alpha", "beta"), "free_pct": {"alpha": 50}})
    assert run(lg)["errors"] == []
    rows = {r["model"]: r for r in s3.json(lg.config.table_key)["usage"]}
    assert set(rows["alpha"]["pace_pct"]) == set(rows["alpha"]["used_pct"])
    assert set(rows["alpha"]["pace_pct"].values()) == {None}
    assert rows["alpha"]["pace_now_pct"] is None
    assert rows["beta"]["pace_pct"]["Sat 03-14 00:00"] == 0.0
    assert rows["beta"]["pace_pct"]["Sun 03-15 00:00"] == 15.2
    assert rows["beta"]["pace_now_pct"] == 91.22


def weekly_window_record(
    pct: float | None = 61.0, at: datetime = IN_WINDOW, schema: str = "codex-usage/1", **meter: object
) -> dict[str, object]:
    """A plan meter's weekly-window record (nousergon_lib.spend.plan: codex-usage/1 or claude-usage/1)."""
    return {
        "schema": schema,
        "utc": at.isoformat(),
        "reason": None,
        "meter": {"observed_at": at.isoformat(), "confidence": "measured", "stale": False, **meter},
        "weekly": {
            "used_percent": pct,
            "resets_at": "2026-03-21T00:00:00+00:00",
            "week_start": "2026-03-14T00:00:00+00:00",
        },
    }


def test_a_weekly_window_record_is_a_meter_reading(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    s3.add(BUCKET, "alpha.json", plan_record(42.0))
    s3.add(BUCKET, "beta.json", weekly_window_record(61.0))
    lg = ledger(tmp, s3, db, usage=meter_only_spec("alpha", "beta"))
    assert [(r.model, r.meter_pct, r.backstop_pct) for r in usage_readings(lg)] == [
        ("alpha", 42.0, 95.0),
        ("beta", 61.0, 95.0),
    ]


def test_the_claude_meters_weekly_window_record_is_a_meter_reading(world: tuple[FakeS3, FakeDb, Path]) -> None:
    """The Claude plan meter writes claude-usage/1; read as unknown, its model's chart gets no reading."""
    s3, db, tmp = world
    s3.add(BUCKET, "alpha.json", weekly_window_record(37.0, schema="claude-usage/1"))
    lg = ledger(tmp, s3, db, usage=meter_only_spec("alpha"))
    assert [(r.model, r.meter_pct, r.backstop_pct) for r in usage_readings(lg)] == [("alpha", 37.0, 95.0)]
    assert plan_rows(weekly_window_record(37.0, schema="claude-usage/1"))["rows"] == [
        {"weekly_pct": 37.0, "weekly_resets_at": "2026-03-21T00:00:00+00:00", "stale": False}
    ]


def test_an_unknown_weekly_window_schema_passes_through_unchanged(world: tuple[FakeS3, FakeDb, Path]) -> None:
    """A schema the ledger does not know is never read as a weekly window, so it gives no reading."""
    record = weekly_window_record(schema="other-usage/1")
    assert plan_rows(record) is record
    s3, db, tmp = world
    s3.add(BUCKET, "alpha.json", record)
    assert usage_readings(ledger(tmp, s3, db, usage=meter_only_spec("alpha"))) == []


@pytest.mark.parametrize(
    "record",
    [
        weekly_window_record(at=IN_WINDOW - timedelta(hours=3)),
        weekly_window_record(pct=None),
        weekly_window_record(stale=True),
        weekly_window_record(confidence="estimated"),
        {**weekly_window_record(), "weekly": None},
    ],
)
def test_a_stale_weekly_window_record_never_becomes_a_reading(
    world: tuple[FakeS3, FakeDb, Path], record: dict[str, object]
) -> None:
    s3, db, tmp = world
    s3.add(BUCKET, "beta.json", record)
    lg = ledger(tmp, s3, db, usage=meter_only_spec("beta"))
    assert usage_readings(lg) == []


@pytest.mark.parametrize(
    "record",
    [
        None,
        plan_record(at=IN_WINDOW - timedelta(hours=3)),
        plan_record(at=IN_WINDOW + timedelta(minutes=1)),
        plan_record(pct=None),
        plan_record(state="unmeasured"),
        plan_record(stale=True),
        {"generated_at": IN_WINDOW.isoformat(), "stale": True, "rows": plan_record()["rows"]},
        {"generated_at": IN_WINDOW.isoformat()},
    ],
)
def test_a_missing_or_stale_meter_never_becomes_a_zero(
    world: tuple[FakeS3, FakeDb, Path], record: dict[str, object] | None
) -> None:
    s3, db, tmp = world
    if record is not None:
        s3.add(BUCKET, "alpha.json", record)
    lg = ledger(tmp, s3, db, usage=meter_only_spec())
    assert usage_readings(lg) == []
    state = LedgerState()
    assert lg.config.usage is not None

    def no_backfill(key: str) -> None:
        pytest.fail(f"unexpected nightly read: {key}")

    collect_usage(state, no_backfill, IN_WINDOW, usage_readings(lg), lg.config.usage)
    assert usage_rows(state.weeks, IN_WINDOW, lg.config.usage) == []


def test_a_meter_only_week_is_never_backfilled_from_the_nightly_copies(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    s3.add(BUCKET, "alpha.json", plan_record())
    lg = ledger(tmp, s3, db, usage=meter_only_spec())
    run(lg)
    assert not any(k.startswith("ops/usage/2026-") for k in s3.puts)
    summary = run(ledger(tmp, s3, db, IN_WINDOW + timedelta(hours=1), usage=meter_only_spec()))
    assert summary["errors"] == [] and summary["usage"] == 1


def test_unknown_usage_timezone_is_refused_at_load() -> None:
    raw = settings().model_dump(mode="python")
    raw["usage"]["timezone"] = "Mars/Olympus"
    with pytest.raises(ValidationError, match="timezone: unknown zone") as caught:
        cfg.LedgerConfig.model_validate(raw)
    assert "Mars/Olympus" not in str(caught.value)


def test_shadow_and_live_keys_and_tables() -> None:
    shadow, live = settings(), settings(shadow=False)
    assert shadow.table_key == "ops/checks/ledger/shadow/table.json"
    assert shadow.health_key == "ops/checks/ledger/shadow/health.json"
    assert shadow.monthly_key(MARCH) == "ops/checks/ledger/shadow/monthly/2026-03.json"
    assert (shadow.cost_relation, shadow.usage_relation) == (
        "example.cost_line_day_shadow",
        "example.usage_meter_hour_shadow",
    )
    assert live.table_key == "ops/checks/ledger/table.json"
    assert live.cost_relation == "example.cost_line_day"
    assert shadow.state_file != live.state_file


def test_shadow_run_writes_only_shadow_keys_and_tables(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    alerts = FakeAlerts()
    lg = ledger(tmp, s3, db)
    lg.alerts = alerts
    summary = run(lg)
    assert summary["errors"] == [] and summary["postgres"] == "written"
    assert s3.puts and all(k.startswith("ops/checks/ledger/shadow/") for k in s3.puts)
    touched = [
        q
        for q in db.sql
        if q.startswith(("INSERT", "SELECT", "CREATE TABLE", "ALTER", "DELETE", "CREATE OR REPLACE VIEW"))
        and "information_schema" not in q
        and "pg_class" not in q
    ]
    assert touched and all("_shadow" in q for q in touched)
    assert db.column_lookups == [("example", "cost_line_day_shadow")]
    assert alerts.sent == []


def test_a_write_outside_the_prefix_is_refused(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    lg = ledger(tmp, s3, db)
    with pytest.raises(OutsidePrefix):
        lg.put("ops/checks/ledger/table.json", {})  # the live key, from a shadow ledger
    assert s3.puts == []


# ----------------------------------------------------------------------------- write window


@pytest.mark.parametrize(
    ("at", "inside"),
    [((0, 0, 0), True), ((0, 4, 59), True), ((0, 5, 0), False), ((0, 59, 59), False), ((13, 3, 0), True)],
)
def test_write_window_is_the_first_five_minutes_of_each_utc_hour(at: tuple[int, int, int], inside: bool) -> None:
    now = datetime(2026, 3, 20, *at, tzinfo=UTC)
    start = write_window(now)
    assert (start is not None) is inside
    if start is not None:
        assert start == now.replace(minute=0, second=0)


def test_write_window_refuses_a_naive_time() -> None:
    with pytest.raises(ValueError, match="aware"):
        write_window(datetime(2026, 3, 20, 0, 1))


def test_outside_the_window_nothing_connects_and_the_page_still_publishes(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    summary = run(ledger(tmp, s3, db, OUT_OF_WINDOW))
    assert summary["postgres"] == "buffered" and db.connects == 0
    assert "ops/checks/ledger/shadow/table.json" in s3.puts


def test_only_the_first_run_in_a_window_flushes(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    assert run(ledger(tmp, s3, db))["postgres"] == "written"
    s3.add(
        BUCKET,
        "ops/checks/spend/2026-03.json",
        {
            "period": "2026-03",
            "providers": [
                {
                    "key": "metered",
                    "label": "Metered",
                    "last_read": {"at": "2026-03-20T00:03:00+00:00", "mtd_cost_usd": 5.0},
                }
            ],
        },
    )
    second = run(ledger(tmp, s3, db, IN_WINDOW + timedelta(minutes=2)))
    assert second["postgres"] == "buffered" and db.connects == 1
    assert run(ledger(tmp, s3, db, IN_WINDOW + timedelta(hours=1)))["postgres"] == "written"


def test_a_window_that_closes_during_the_run_does_not_flush(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    times = iter([IN_WINDOW.replace(minute=4, second=59), IN_WINDOW.replace(minute=5, second=1)])
    lg = ledger(tmp, s3, db)
    lg.clock = lambda: next(times)
    assert run(lg)["postgres"] == "buffered" and db.connects == 0


# ----------------------------------------------------------------------------- projection to table.json


def test_table_json_has_the_live_shape(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    run(ledger(tmp, s3, db))
    table = s3.json("ops/checks/ledger/shadow/table.json")
    shape = json.loads((FIXTURES / "table.json").read_text())
    shape.pop("_comment")
    assert set(table) == set(shape)
    for name in ("rows", "services", "daily_charts", "usage"):
        assert table[name], name
        assert set(shape[name][0]) <= set(table[name][0]), name
    assert set(shape["providers"][0]) <= set(table["providers"][0])
    assert set(shape["fleet_totals"]) == set(table["fleet_totals"])
    assert set(shape["aws"]) <= set(table["aws"])
    health = s3.json("ops/checks/ledger/shadow/health.json")
    expected = json.loads((FIXTURES / "health.json").read_text())
    expected.pop("_comment")
    assert set(expected) <= set(health)
    assert {"attention", "outbox_oldest_utc", "outbox_age_minutes"} <= set(health)
    assert set(health["checks"][0]) == set(expected["checks"][0])


def test_the_total_is_paid_only_and_aws_has_a_subtotal(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    run(ledger(tmp, s3, db))
    rows = {r["line_id"]: r for r in s3.json("ops/checks/ledger/shadow/table.json")["rows"]}
    total, aws = rows[TOTAL_ID], rows[AWS_SUBTOTAL_ID]
    assert total["rank"] == 0 and aws["rank"] == 1
    lines = [r for k, r in rows.items() if k not in (TOTAL_ID, AWS_SUBTOTAL_ID)]
    assert total["mtd_usd"] == pytest.approx(sum(r["mtd_usd"] for r in lines))
    assert aws["mtd_usd"] == pytest.approx(sum(r["mtd_usd"] for r in lines if r["provider"] == "aws"))
    # Vendor B's 15.0 promotional credit paid its first 15.0: only the rest is spend.
    assert rows["vendor_b"]["gross_mtd_usd"] == 19.0
    assert rows["vendor_b"]["credit_usd"] == 15.0 and rows["vendor_b"]["mtd_usd"] == 4.0
    assert total["credit_usd"] == 15.0
    assert total["mtd_usd"] == pytest.approx(total["gross_mtd_usd"] - 15.0)


def test_budgets_come_from_the_config_never_the_source(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    run(ledger(tmp, s3, db))
    rows = {r["line_id"]: r for r in s3.json("ops/checks/ledger/shadow/table.json")["rows"]}
    assert rows["vendor_a"]["budget_usd"] == 40.0  # the monitor said 999.0


def test_aws_budgets_come_from_the_capability_file_and_expire_with_it(tmp_path: Path) -> None:
    """One home for an AWS budget: a second copy, or a temporary allocation left in after its end, is refused or gone."""
    raw = settings().model_dump(mode="json")
    raw["aws"] |= {
        "monthly_budget_usd": None,
        "services": {"Example Compute": {"stopped": True}},
        "budgets_file": "capability.yaml",
    }
    services: dict[str, object] = {
        "Example Compute": {
            "monthly_budget_usd": 40.0,
            "temporary_allocation": {"monthly_budget_usd": 55.5, "expires": "2026-03-31"},
        },
        "Example Storage": {"monthly_budget_usd": 3.25},
    }
    capability = {
        "check_id": "example",
        "checks_bucket": BUCKET,
        "cadence_minutes": 60,
        "grace_minutes": 5,
        "enforcement": {"loop_calls_per_day": 1000, "alert_cycle_days": 2},
        "services": services,
        "capability_gate": {},
    }
    path = tmp_path / "ledger.yaml"
    path.write_text(json.dumps(raw))
    (tmp_path / "capability.yaml").write_text(json.dumps(capability))

    aws = cfg.load(path, date(2026, 3, 31)).aws
    assert {k: v.monthly_budget_usd for k, v in aws.services.items()} == {
        "Example Compute": 55.5,
        "Example Storage": 3.25,
    }
    assert aws.monthly_budget_usd == 58.75
    assert aws.services["Example Compute"].stopped
    after = cfg.load(path, date(2026, 4, 1)).aws
    assert after.services["Example Compute"].monthly_budget_usd == 40.0
    assert after.monthly_budget_usd == 43.25

    raw["aws"]["services"]["Exampel Storage"] = {"stopped": True}
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="no budget in budgets_file"):
        cfg.load(path)
    raw["aws"]["services"] = {"Example Compute": {"monthly_budget_usd": 40.0}}
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="no AWS budget is stated here"):
        cfg.load(path)


def test_a_providers_temporary_budget_ends_by_itself(tmp_path: Path) -> None:
    raw = settings().model_dump(mode="json")
    raw["providers"]["vendor_a"]["temporary_allocation"] = {"monthly_budget_usd": 90.0, "expires": "2026-03-31"}
    path = tmp_path / "ledger.yaml"
    path.write_text(json.dumps(raw))
    assert cfg.load(path, date(2026, 3, 31)).providers["vendor_a"].monthly_budget_usd == 90.0
    assert cfg.load(path, date(2026, 4, 1)).providers["vendor_a"].monthly_budget_usd == 40.0
    del raw["providers"]["vendor_a"]["monthly_budget_usd"]
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="needs the budget that follows it"):
        cfg.load(path)


def test_a_metered_line_without_a_stated_budget_carries_the_spend_monitors() -> None:
    document = {
        "period": "2026-03",
        "providers": [
            {
                "key": "metered",
                "last_read": {"at": "2026-03-19T23:30:00+00:00", "mtd_cost_usd": 4.0, "budget_usd": 25.0},
            }
        ],
    }

    def budget(spec: cfg.LineSpec) -> float | None:
        ((line, _),) = spend_document_lines(document, "2026-03", {"metered": spec})
        return line.budget_usd

    assert budget(cfg.LineSpec()) == 25.0
    assert budget(cfg.LineSpec(monthly_budget_usd=10.0)) == 10.0


# ----------------------------------------------------------------------------- forecast


def test_forecast_runs_at_recent_pace_not_the_month_average(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    run(ledger(tmp, s3, db))
    rows = {r["line_id"]: r for r in s3.json("ops/checks/ledger/shadow/table.json")["rows"]}
    compute = rows["aws:Example Compute"]
    # Through the 19th: 13 days at 2.0 and 6 at 0.5 is 29.0; today's partial 0.5 makes 29.5.
    # The last seven paced days: one 2.0 and six 0.5, a pace of 5/7; twelve days remain.
    assert compute["mtd_usd"] == pytest.approx(29.5)
    assert compute["forecast_usd"] == pytest.approx(round(29.0 + 12 * 5 / 7, 2))
    month_average = 29.0 / 19 * 31
    assert compute["forecast_usd"] < month_average


def test_a_daily_fixed_fee_forecasts_the_whole_month(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    run(ledger(tmp, s3, db))
    rows = {r["line_id"]: r for r in s3.json("ops/checks/ledger/shadow/table.json")["rows"]}
    assert rows["aws:Example Commitment"]["forecast_usd"] == pytest.approx(3.1)


def test_line_forecast_one_off_fixed_and_stopped() -> None:
    daily = {date(2026, 3, n): (10.0 if n == 1 else 1.0) for n in range(1, 11)}
    through = date(2026, 3, 10)
    plain = cfg.LineSpec()
    assert line_forecast(daily, MARCH, through, 19.0, cfg.LineSpec(one_off_days=[1])) == pytest.approx(19.0 + 21 * 1.0)
    assert line_forecast(daily, MARCH, through, 19.0, cfg.LineSpec(stopped=True)) == 19.0
    fixed = cfg.LineSpec(fixed=cfg.Fixed(monthly_usd=25.0))
    assert line_forecast(daily, MARCH, through, 19.0, fixed) == 25.0
    assert line_forecast(daily, MARCH, through, None, plain) is None
    assert line_forecast(daily, MARCH, None, 19.0, plain) is None  # no complete day: no guess


def test_a_non_finite_figure_is_an_unknown_reading_never_a_nan_line() -> None:
    """``json.loads`` accepts NaN and Infinity, and ``decimal`` then raised in ``reading_rows``."""
    from decimal import Decimal

    from nousergon_lib.costs.ledger.lines import lines_from, num, reading_rows

    for v in (float("nan"), float("inf"), float("-inf"), Decimal("NaN"), Decimal("Infinity")):
        assert num(v) is None, v
    assert num(1) == 1.0 and num(2.5) == 2.5 and num(True) is None and num("3.0") is None and num(None) is None
    now = datetime(2026, 12, 10, 6, tzinfo=UTC)
    doc = json.loads(
        '{"checked_at": "2026-12-10T06:00:00+00:00", "providers": [{"key": "llm", "mtd_usd": NaN},'
        ' {"key": "other", "mtd_usd": Infinity}]}'
    )
    lines = lines_from(doc, date(2026, 12, 10), {})
    assert [ln.mtd_usd for ln in lines] == [None, None]
    rows = reading_rows(lines, "2026-12", date(2026, 12, 10), now, now)
    assert [row[COLUMNS.index("mtd_usd")] for row in rows] == [None, None]


def test_trend_line_keeps_an_earlier_lump_out_of_the_pace() -> None:
    line = Line("vendor_a", "vendor_a", "Vendor A", 40.0, 30.0, None, 9)
    trend = {date(2026, 3, 5): 20.0, **{date(2026, 3, n): 20.0 + (n - 5) for n in range(6, 10)}}
    out = trend_line(line, trend, date(2026, 3, 10), cfg.LineSpec())
    # The 5th holds every earlier day: one-off. The pace is 1.0 a day over the 6th to the 9th.
    assert out.forecast_usd == pytest.approx(24.0 + 22 * 1.0)


def test_a_falling_month_to_date_is_an_unknown_day_not_a_negative_one() -> None:
    d1, d2, d3, d4 = (date(2026, 3, n) for n in range(1, 5))
    # The 3rd reads 0.00 after 11.97: a bad read. The 4th is compared with 11.97, not with 0.00.
    assert trend_daily({d1: 5.0, d2: 11.97, d3: 0.0, d4: 12.5}) == {d1: 5.0, d2: 6.97, d3: None, d4: 0.53}


def test_a_falling_month_to_date_gives_no_forecast_rather_than_going_over() -> None:
    line = Line("vendor_a", "vendor_a", "Vendor A", 40.0, 0.0, None, 3)
    trend = {date(2026, 3, 1): 5.0, date(2026, 3, 2): 11.97, date(2026, 3, 3): 0.0}
    assert trend_line(line, trend, date(2026, 3, 4), cfg.LineSpec()).forecast_usd is None


def test_the_page_counts_daily_spend_as_the_ledger_does() -> None:
    trend: dict[str, float | None] = {"2026-03-01": 5.0, "2026-03-02": 11.97, "2026-03-03": 0.0, "2026-03-04": 12.5}
    expected = trend_daily({date.fromisoformat(d): v for d, v in trend.items()})
    assert daily_spend(trend) == {d.isoformat(): v for d, v in expected.items()}
    assert daily_spend(trend)["2026-03-03"] is None


def test_fixed_needs_exactly_one_amount() -> None:
    with pytest.raises(ValidationError):
        cfg.Fixed()
    with pytest.raises(ValidationError):
        cfg.Fixed(monthly_usd=1.0, daily_usd=1.0)


# ----------------------------------------------------------------------------- credit


def test_credit_pays_first_and_covers_the_rest_of_its_window() -> None:
    spec = cfg.LineSpec(credits=[cfg.CreditSpec(amount_usd=10.0, start=date(2026, 3, 1), end=date(2026, 3, 31))])
    daily = {date(2026, 3, n): 1.0 for n in range(1, 5)}
    split = credit_split(daily, spec, MARCH, forecast=31.0, mtd=4.0)
    assert split.credit_usd == 4.0
    # 6.0 of credit is left for the 27.0 still to come: 21.0 of it is cash.
    assert split.paid_forecast_usd == pytest.approx(21.0)


def test_a_credit_whose_balance_is_unknown_makes_paid_unknown() -> None:
    spec = cfg.LineSpec(credits=[cfg.CreditSpec(amount_usd=10.0, start=date(2026, 2, 20), end=date(2026, 3, 31))])
    daily = {date(2026, 3, n): 1.0 for n in range(1, 5)}
    assert credit_split(daily, spec, MARCH, forecast=31.0, mtd=4.0).credit_usd is None
    with_balance = cfg.LineSpec(credits=[cfg.CreditSpec(amount_usd=10.0, start=date(2026, 2, 20), remaining_usd=2.0)])
    assert credit_split(daily, with_balance, MARCH, forecast=31.0, mtd=4.0).credit_usd == 2.0


def test_an_unknown_paid_line_makes_the_total_unknown_not_smaller() -> None:
    day = date(2026, 3, 10)
    at = datetime(2026, 3, 10, 12, tzinfo=UTC)
    stored = [
        ("vendor_a", "vendor_a", "Vendor A", day, 40.0, 10.0, 30.0, 9, "reading", at, day, 0.0, 30.0),
        ("vendor_b", "vendor_b", "Vendor B", day, 20.0, 10.0, 30.0, 9, "reading", at, day, None, None),
    ]
    spec = cfg.LineSpec(credits=[cfg.CreditSpec(amount_usd=5.0, start=date(2026, 2, 1))])
    rows = {r["line_id"]: r for r in page_rows(stored, "2026-03", today=day, credits={"vendor_b": spec})}
    assert rows["vendor_b"]["mtd_usd"] is None and rows["vendor_b"]["status"] == "unknown"
    assert rows[TOTAL_ID]["mtd_usd"] is None


# ----------------------------------------------------------------------------- injected failures


def test_a_failed_commit_keeps_the_outbox_and_the_next_window_replays_it(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    db.fail_commit = True
    summary = run(ledger(tmp, s3, db))
    assert summary["postgres"] == "failed" and summary["console"] == "failed"
    assert summary["errors"] == ["flush: RuntimeError", "console: RuntimeError"]
    assert db.cost == {}
    assert "ops/checks/ledger/shadow/table.json" in s3.puts  # the page publishes from the local view
    kept = LedgerState.load(tmp / settings().state_file)
    assert kept.costs and kept.usage
    db.fail_commit = False
    assert run(ledger(tmp, s3, db, IN_WINDOW + timedelta(hours=1)))["postgres"] == "written"
    assert db.cost and LedgerState.load(tmp / settings().state_file).costs == []


def test_a_lost_commit_answer_replays_without_changing_the_rows(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    db.lose_commit_answer = True
    assert run(ledger(tmp, s3, db))["postgres"] == "failed"
    committed = {k: dict(v) for k, v in db.cost.items()}
    assert committed
    db.lose_commit_answer = False
    assert run(ledger(tmp, s3, db, IN_WINDOW + timedelta(hours=1)))["postgres"] == "written"
    for key, row in committed.items():
        if row["source"] == "backfill":
            assert db.cost[key] == row  # a filled day is never replaced


class Killed(BaseException):
    pass


def test_death_after_claiming_the_window_is_replayed_next_window(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world

    def die() -> FakeConn:
        raise Killed

    lg = ledger(tmp, s3, db)
    lg.connect = die
    with pytest.raises(Killed):
        run(lg)
    state = LedgerState.load(tmp / settings().state_file)
    assert state.window == IN_WINDOW.replace(minute=0) and state.costs  # claimed, outbox kept
    assert run(ledger(tmp, s3, db, IN_WINDOW + timedelta(minutes=1)))["postgres"] == "buffered"
    assert run(ledger(tmp, s3, db, IN_WINDOW + timedelta(hours=1)))["postgres"] == "written"


def test_death_between_the_table_and_the_health_line(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    s3.fail_put = {"ops/checks/ledger/shadow/health.json"}
    with pytest.raises(RuntimeError, match="injected put"):
        run(ledger(tmp, s3, db))
    assert s3.puts == ["ops/checks/ledger/shadow/table.json"]
    s3.fail_put = set()
    run(ledger(tmp, s3, db, OUT_OF_WINDOW))
    assert "ops/checks/ledger/shadow/health.json" in s3.puts


def test_an_export_file_replaced_mid_read_fails_before_anything_is_written(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    s3.swap_on_get = {f"{CUR_PREFIX}BILLING_PERIOD=2026-03/part-0.parquet"}
    with pytest.raises(RuntimeError, match="PreconditionFailed"):
        run(ledger(tmp, s3, db))
    assert s3.puts == [] and db.connects == 0
    assert not (tmp / settings().state_file).exists()


def test_a_day_missing_from_the_export_is_an_unknown_forecast(tmp_path: Path) -> None:
    s3, db = FakeS3(), FakeDb()
    seed(s3, skip_day=10)
    run(ledger(tmp_path, s3, db))
    rows = {r["line_id"]: r for r in s3.json("ops/checks/ledger/shadow/table.json")["rows"]}
    assert rows["aws:Example Compute"]["forecast_usd"] is None
    assert rows["aws:Example Compute"]["status"] == "too early"


def test_an_unreadable_state_file_is_not_overwritten(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    path = tmp / settings().state_file
    path.write_text("{not json")
    with pytest.raises(ValueError):
        run(ledger(tmp, s3, db))
    assert path.read_text() == "{not json" and s3.puts == []


def test_two_runs_never_overlap_on_one_state_directory(tmp_path: Path) -> None:
    lock = tmp_path / "x.lock"
    with exclusive(lock) as first, exclusive(lock) as second:
        assert first is True and second is False
    with exclusive(lock) as again:
        assert again is True


def test_main_skips_while_another_run_holds_the_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "ledger.yaml"
    raw = settings().model_dump(mode="json", exclude_none=True)
    path.write_text(json.dumps(raw))  # JSON is YAML
    monkeypatch.setattr("nousergon_lib.costs.ledger.run._client", lambda *_: None)
    monkeypatch.setattr("nousergon_lib.costs.ledger.run._account", lambda *_: None)
    with exclusive(tmp_path / f"{settings().state_file}.lock"):
        assert main(["--config", str(path), "--publish", "--state-dir", str(tmp_path)]) == 0


def test_main_refuses_to_publish_without_a_state_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "ledger.yaml"
    path.write_text(json.dumps(settings().model_dump(mode="json", exclude_none=True)))
    monkeypatch.delenv("STATE_DIRECTORY", raising=False)
    monkeypatch.setattr("nousergon_lib.costs.ledger.run._client", lambda *_: None)
    monkeypatch.setattr("nousergon_lib.costs.ledger.run._account", lambda *_: None)
    assert main(["--config", str(path), "--publish"]) == 2


def test_missing_previous_health_is_a_first_run(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    lg = ledger(tmp, s3, db)
    assert (BUCKET, lg.config.health_key) not in s3.objects
    assert run(lg)["errors"] == []
    assert lg.config.health_key in s3.puts


@pytest.fixture
def previous_health_run(world: tuple[FakeS3, FakeDb, Path], monkeypatch: pytest.MonkeyPatch):
    s3, db, tmp = world
    config = settings()
    path = tmp / "ledger.yaml"
    path.write_text(json.dumps(config.model_dump(mode="json", exclude_none=True)))
    monkeypatch.setattr("nousergon_lib.costs.ledger.run._client", lambda name, _: s3 if name == "s3" else None)
    monkeypatch.setattr("nousergon_lib.costs.ledger.run._account", lambda _: None)
    monkeypatch.setattr("nousergon_lib.costs.ledger.run.database_connection", lambda _: db.connect())
    return s3, db, config.health_key, ["--config", str(path), "--publish", "--state-dir", str(tmp)]


def test_unreadable_previous_health_fails_the_run_and_writes_nothing(previous_health_run, capsys) -> None:
    s3, db, key, argv = previous_health_run
    s3.fail_get[key] = "SlowDown"
    assert main(argv) == 1
    assert json.loads(capsys.readouterr().out) == {"step": "run: read previous health", "error": "LedgerReadError"}
    assert s3.puts == [] and db.connects == 0


@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"value": NaN}'])
def test_corrupt_previous_health_fails_the_run(previous_health_run, capsys, body) -> None:
    s3, db, key, argv = previous_health_run
    s3.add(BUCKET, key, body)
    assert main(argv) == 1
    assert json.loads(capsys.readouterr().out) == {"step": "run: read previous health", "error": "LedgerReadError"}
    assert s3.puts == [] and db.connects == 0


def test_a_failed_closed_month_fails_the_run_but_not_the_page(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    feb = [cur_row(date(2026, 2, 3), 1.0, "Example Compute")]
    for r in feb:
        r["bill_billing_period_start_date"] = "2026-02-01T00:00:00Z"
    s3.add(CUR_BUCKET, f"{CUR_PREFIX}BILLING_PERIOD=2026-02/part-0.parquet", parquet(feb))
    s3.fail_put = {"ops/checks/ledger/shadow/monthly/2026-02.json"}
    summary = run(ledger(tmp, s3, db))
    assert summary["errors"] == ["closed 2026-02: RuntimeError"]
    assert "ops/checks/ledger/shadow/table.json" in s3.puts
    s3.fail_put = set()
    assert run(ledger(tmp, s3, db, OUT_OF_WINDOW))["closed"] == ["2026-02"]
    assert run(ledger(tmp, s3, db, OUT_OF_WINDOW + timedelta(minutes=5)))["closed"] == []  # once per revision


def test_live_alerts_page_and_a_failing_transport_fails_the_run(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    s3.add(
        BUCKET,
        "ops/monitor/latest.json",
        {
            "checked_at": "2026-03-20T00:01:00+00:00",
            "expenses_as_of": "2026-03-10T00:00:00+00:00",
            "providers": [{"key": "vendor_a", "mtd_usd": 10.0}],
        },
    )
    lg = ledger(tmp, s3, db, shadow=False, alerts=True)
    alerts = FakeAlerts()
    lg.alerts = alerts
    run(lg)
    assert alerts.sent  # vendor lines read through the 10th are stale

    class Broken(FakeAlerts):
        def publish(self, message: str, **kwargs: object) -> object:
            raise RuntimeError("down")

    lg2 = ledger(tmp, s3, db, OUT_OF_WINDOW, shadow=False, alerts=True)
    lg2.alerts = Broken()
    assert run(lg2)["errors"] == ["alerts: stale: RuntimeError"]


# ----------------------------------------------------------------------------- the fence


def test_the_fence_refuses_any_statement_outside_the_two_tables() -> None:
    sql = Statements("example", "example.cost_line_day_shadow", "example.usage_meter_hour_shadow")
    for query in sql.all():
        sql.check(query)
    for bad in (
        "DROP TABLE example.cost_line_day_shadow",
        "SELECT * FROM example.cost_line_day",
        "INSERT INTO example.other (a) VALUES (%s)",
        "DELETE FROM example.cost_line_day_shadow",
        "SELECT 1; DROP TABLE x",
    ):
        with pytest.raises(ValueError):
            sql.check(bad)


# ----------------------------------------------------------------------------- the console's views

#: The console reads these by name and column: a change here is a change to the console.
CONSOLE_VIEWS = {
    "cost_day": "billing_period, day, line_id, provider, label, budget_usd, mtd_usd, forecast_usd, data_days, "
    "data_through, credit_usd, paid_forecast_usd, source, read_at",
    "usage_hour": "model, hour, week_resets_at, meter_pct, backstop_pct, night",
    "cost_lines": "line_id, provider, label, budget_usd, mtd_usd, forecast_usd, paid_forecast_usd, credit_usd, "
    "verdict, verdict_label, note, as_of",
    "cost_health": "checked_at, status, conditions",
    "allowance_day": "day, source, unit, used, even, will_lapse, ends",
}


def view_sources(db: FakeDb) -> dict[str, str]:
    """Each view's columns and the table it reads."""
    out: dict[str, str] = {}
    for name, view in db.views.items():
        assert view["mark"] is not None and str(view["mark"]).startswith("cost ledger ")
        out[name] = str(view["sql"]).split(" AS SELECT ")[1]
    return out


def test_the_window_writes_the_page_rows_the_health_line_and_the_console_views(
    world: tuple[FakeS3, FakeDb, Path],
) -> None:
    s3, db, tmp = world
    summary = run(ledger(tmp, s3, db))
    assert summary["errors"] == [] and summary["console"] == "written"
    views = view_sources(db)
    allowance = views.pop("allowance_day")
    assert allowance.startswith(f"{CONSOLE_VIEWS['allowance_day']} FROM (")
    assert "FROM example.usage_meter_hour_shadow " in allowance
    assert views == {
        "cost_day": f"{CONSOLE_VIEWS['cost_day']} FROM example.cost_line_day_shadow",
        "usage_hour": f"{CONSOLE_VIEWS['usage_hour']} FROM example.usage_meter_hour_shadow",
        "cost_lines": f"{CONSOLE_VIEWS['cost_lines']} FROM example.cost_line_day_shadow_lines",
        "cost_health": f"{CONSOLE_VIEWS['cost_health']} FROM example.cost_line_day_shadow_health",
    }
    assert all(q.split()[4].startswith("console.") for q in db.sql if q.startswith("CREATE OR REPLACE VIEW"))
    page = {r["line_id"]: r for r in s3.json("ops/checks/ledger/shadow/table.json")["rows"]}
    assert set(db.lines) == set(page) and {TOTAL_ID, AWS_SUBTOTAL_ID} <= set(db.lines)
    for line_id, row in db.lines.items():
        shown = page[line_id]
        assert row["verdict"] == shown["status"] and row["verdict"] in GROUP
        assert (row["label"], row["verdict_label"], row["note"]) == (shown["service"], shown["verdict"], shown["note"])
        assert row["as_of"] == date.fromisoformat(shown["as_of"])
        # Gross figures as in the cost table, and the page's paid forecast beside them.
        assert (row["mtd_usd"], row["paid_forecast_usd"]) == (shown["gross_mtd_usd"], shown["forecast_usd"])
    credited = db.lines["vendor_b"]
    gross, credit = cast(float, credited["mtd_usd"]), cast(float, credited["credit_usd"])
    assert credit > 0 and gross - credit == pytest.approx(page["vendor_b"]["mtd_usd"])
    health = s3.json("ops/checks/ledger/shadow/health.json")
    assert list(db.health.values()) == [
        {
            "checked_at": health["generated_utc"],
            "status": health["status"],
            "conditions": json.dumps(health["conditions"]),
        }
    ]
    assert LedgerState.load(tmp / settings().state_file).health == []


def test_allowance_uses_the_last_utc_hour_even_when_its_meter_is_missing() -> None:
    view = Statements("example", "example.cost", "example.usage").views["allowance_day"]
    assert "DISTINCT ON (model, day) model, (hour AT TIME ZONE 'UTC')::date AS day" in view
    assert "FROM example.usage ORDER BY model, day, hour DESC" in view
    assert "(week_resets_at AT TIME ZONE 'UTC')::date AS ends" in view
    assert "model AS source, 'pct'::text AS unit, meter_pct AS used" in view
    assert "CASE WHEN meter_pct IS NOT NULL AND passed IS NOT NULL " in view
    assert "THEN GREATEST(0, 100 - meter_pct / passed) END AS will_lapse" in view


def test_allowance_projects_at_the_reading_hour_with_at_least_one_hour_passed() -> None:
    view = Statements("example", "example.cost", "example.usage").views["allowance_day"]
    assert (
        "CASE WHEN week_resets_at IS NOT NULL THEN "
        "GREATEST(3600, 604800 - EXTRACT(EPOCH FROM (week_resets_at - hour))::numeric) / 604800 END AS passed"
    ) in view
    assert "100 * passed AS even" in view


def test_unchanged_views_are_not_made_again_and_every_run_keeps_a_health_line(
    world: tuple[FakeS3, FakeDb, Path],
) -> None:
    s3, db, tmp = world
    assert run(ledger(tmp, s3, db))["console"] == "written"
    db.sql.clear()
    # Outside the window nothing connects: the run's health line waits for the next window.
    assert run(ledger(tmp, s3, db, OUT_OF_WINDOW))["console"] == "buffered" and db.connects == 1
    assert len(LedgerState.load(tmp / settings().state_file).health) == 1
    # The next window connects with nothing in the outbox, rewrites the page rows and adds both health lines.
    later = run(ledger(tmp, s3, db, IN_WINDOW + timedelta(hours=1)))
    assert (later["postgres"], later["console"]) == ("unchanged", "written")
    assert len(db.health) == 3
    assert not any(q.startswith(("CREATE OR REPLACE VIEW", "COMMENT", "DO $$ BEGIN")) for q in db.sql)
    assert not any(q.startswith("ALTER") or "information_schema" in q for q in db.sql)


def test_the_live_ledger_takes_the_views_at_cutover_and_a_shadow_never_takes_them_back(
    world: tuple[FakeS3, FakeDb, Path],
) -> None:
    s3, db, tmp = world
    assert run(ledger(tmp, s3, db))["console"] == "written"
    assert run(ledger(tmp, s3, db, IN_WINDOW + timedelta(hours=1), shadow=False))["console"] == "written"
    live = view_sources(db)
    assert live["cost_day"].endswith("FROM example.cost_line_day")
    assert live["cost_lines"].endswith("FROM example.cost_line_day_lines")
    assert all(str(v["mark"]).startswith("cost ledger live ") for v in db.views.values())
    db.sql.clear()
    assert run(ledger(tmp, s3, db, IN_WINDOW + timedelta(hours=2)))["console"] == "written"
    assert view_sources(db) == live
    assert not any(q.startswith("CREATE OR REPLACE VIEW") for q in db.sql)


def test_a_failed_console_write_keeps_the_health_lines_for_the_next_window(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    db.fail_on = "_health"
    summary = run(ledger(tmp, s3, db))
    assert (summary["postgres"], summary["console"]) == ("written", "failed")
    assert summary["errors"] == ["console: RuntimeError"]
    assert db.cost and db.lines == {} and db.views == {}
    assert len(LedgerState.load(tmp / settings().state_file).health) == 1
    db.fail_on = None
    assert run(ledger(tmp, s3, db, IN_WINDOW + timedelta(hours=1)))["console"] == "written"
    assert len(db.health) == 2 and db.lines and db.views.keys() == CONSOLE_VIEWS.keys()


def test_health_lines_are_kept_ninety_days(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    old = (IN_WINDOW - timedelta(days=91)).isoformat()
    db.health = {old: {"checked_at": old, "status": "ok", "conditions": "[]"}}
    db.now = IN_WINDOW
    assert run(ledger(tmp, s3, db))["console"] == "written"
    assert list(db.health) == [IN_WINDOW.isoformat()]
    assert any(q.endswith("_health WHERE checked_at < now() - interval '90 days'") for q in db.sql)
    state = LedgerState()
    state.health = [(old, "ok", "[]")]
    state.note_health({"generated_utc": IN_WINDOW.isoformat(), "status": "error", "conditions": ["stale"]})
    assert state.health == [(IN_WINDOW.isoformat(), "error", '["stale"]')]
    path = tmp / "health-state.json"
    state.save(path)
    assert LedgerState.load(path).health == state.health


def test_queued_health_lines_stop_at_a_week_of_runs() -> None:
    from nousergon_lib.costs.ledger.store import HEALTH_QUEUE_MAX

    state = LedgerState()
    start = IN_WINDOW - timedelta(minutes=5 * (HEALTH_QUEUE_MAX + 10))
    state.health = [((start + timedelta(minutes=5 * i)).isoformat(), "ok", "[]") for i in range(HEALTH_QUEUE_MAX + 10)]
    state.note_health({"generated_utc": IN_WINDOW.isoformat(), "status": "ok", "conditions": []})
    assert len(state.health) == HEALTH_QUEUE_MAX
    assert state.health[-1][0] == IN_WINDOW.isoformat()
    assert state.health[0][0] == (start + timedelta(minutes=5 * 11)).isoformat()


def test_the_fence_admits_the_console_statements_by_exact_text_only() -> None:
    sql = Statements("example", "example.cost_line_day_shadow", "example.usage_meter_hour_shadow")
    for query in sql.console_statements:
        sql.check(query)
    for bad in (
        "DELETE FROM example.cost_line_day_shadow_lines WHERE line_id = %s",
        "DELETE FROM example.cost_line_day_shadow_health",
        "CREATE OR REPLACE VIEW console.cost_day AS SELECT * FROM example.secrets",
        "CREATE OR REPLACE VIEW console.other AS SELECT line_id FROM example.cost_line_day_shadow",
        "COMMENT ON VIEW console.cost_day IS 'x'",
        "CREATE SCHEMA IF NOT EXISTS other",
        create_schema("other"),
        "DROP VIEW console.cost_day",
    ):
        with pytest.raises(ValueError):
            sql.check(bad)


# ----------------------------------------------------------------------------- review fixes


def test_an_ops_ledger_state_file_is_refused_not_read(tmp_path: Path) -> None:
    """The ops ledger's table-copy.json has 13-wide cost rows and no version: reading it raised KeyError."""
    ops = {
        "period": "2026-03",
        "month": [
            [
                "vendor_a",
                "vendor_a",
                "Vendor A",
                {"d": "2026-03-01"},
                1.0,
                1.0,
                2.0,
                1,
                "reading",
                {"t": "2026-03-01T00:00:00+00:00"},
                {"d": "2026-03-01"},
            ]
        ],
        "weeks": [],
        "costs": [
            [
                "2026-03",
                {"d": "2026-03-01"},
                "vendor_a",
                "vendor_a",
                "Vendor A",
                1.0,
                1.0,
                2.0,
                1,
                "reading",
                {"t": "2026-03-01T00:00:00+00:00"},
                {"t": "2026-03-01T00:00:00+00:00"},
                {"d": "2026-03-01"},
            ]
        ],
        "usage": [],
        "window": None,
    }
    path = tmp_path / "state.json"
    path.write_text(json.dumps(ops))
    with pytest.raises(StateFormatError, match="version 2"):
        LedgerState.load(path)
    path.write_text(json.dumps({**ops, "version": 2}))
    with pytest.raises(StateFormatError, match="month row is not 13 wide"):
        LedgerState.load(path)


def test_state_names_never_collide_with_the_ops_ledger(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    (tmp / "table-copy.json").write_text("ops ledger's")
    (tmp / "cur-copy.json").write_text("ops ledger's")
    for shadow in (True, False):
        c = settings(shadow=shadow)
        assert {c.state_file, c.cur_cache_file}.isdisjoint({"table-copy.json", "cur-copy.json"})
    run(ledger(tmp, s3, db))
    assert (tmp / "table-copy.json").read_text() == "ops ledger's"
    assert (tmp / "cur-copy.json").read_text() == "ops ledger's"


def test_a_closed_month_cannot_be_written_outside_the_prefix(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    feb = [cur_row(date(2026, 2, 3), 1.0, "Example Compute")]
    feb[0]["bill_billing_period_start_date"] = "2026-02-01T00:00:00Z"
    s3.add(CUR_BUCKET, f"{CUR_PREFIX}BILLING_PERIOD=2026-02/part-0.parquet", parquet(feb))
    lg = ledger(tmp, s3, db)
    with pytest.raises(OutsidePrefix):
        publish_closed_period(
            s3, CurExport(CUR_BUCKET, CUR_PREFIX), lg.read, lg.put, "ops/elsewhere.json", date(2026, 2, 1)
        )
    assert "ops/elsewhere.json" not in s3.puts


def test_writes_are_flushed_to_disk_before_the_rename(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    synced: list[int] = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real(fd))[1])
    atomic_write(tmp_path / "x.json", "{}")
    assert len(synced) == 2  # the file, then its directory
    assert (tmp_path / "x.json").read_text() == "{}" and not list(tmp_path.glob("*.tmp"))


def test_main_names_only_the_step_and_the_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "ledger.yaml"
    path.write_text(json.dumps(settings().model_dump(mode="json", exclude_none=True)))

    def boom(*_: object) -> None:
        raise RuntimeError("secret-looking text postgres://user:pw@host")  # kingfisher:ignore

    monkeypatch.setattr("nousergon_lib.costs.ledger.run._client", lambda name, _: FakeS3() if name == "s3" else None)
    monkeypatch.setattr("nousergon_lib.costs.ledger.run._account", lambda *_: None)
    monkeypatch.setattr("nousergon_lib.costs.ledger.run.read_current", boom)
    assert main(["--config", str(path), "--publish", "--state-dir", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert json.loads(out.strip().splitlines()[-1]) == {"step": "run: read sources", "error": "RuntimeError"}
    assert "pw@host" not in out


def test_a_missing_day_says_forecast_unknown_and_the_total_names_the_line(tmp_path: Path) -> None:
    s3, db = FakeS3(), FakeDb()
    seed(s3, skip_day=10)
    run(ledger(tmp_path, s3, db))
    rows = {r["line_id"]: r for r in s3.json("ops/checks/ledger/shadow/table.json")["rows"]}
    assert rows["aws:Example Compute"]["note"] == "forecast unknown: AWS Example Compute is missing a day of data"
    assert "AWS Example Compute" in rows[TOTAL_ID]["note"]
    assert rows[TOTAL_ID]["note"].startswith("forecast unknown:")


def test_rows_waiting_over_two_hours_turn_the_health_line_amber(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    run(ledger(tmp, s3, db, OUT_OF_WINDOW))
    first = s3.json("ops/checks/ledger/shadow/health.json")
    assert first["outbox_age_minutes"] == 0 and first["attention"] == []
    db.fail_commit = True
    later = OUT_OF_WINDOW + timedelta(hours=3)  # 03:12, so 03:02 is in a window and 2h50m on
    run(ledger(tmp, s3, db, later.replace(minute=2)))
    stuck = s3.json("ops/checks/ledger/shadow/health.json")
    assert stuck["attention"] == ["outbox-unflushed"] and stuck["status"] in ("attention", "error")
    assert stuck["outbox_oldest_utc"] == OUT_OF_WINDOW.isoformat()
    db.fail_commit = False
    run(ledger(tmp, s3, db, later.replace(minute=2) + timedelta(hours=1)))
    assert s3.json("ops/checks/ledger/shadow/health.json")["outbox_oldest_utc"] is None


def test_columns_are_added_only_when_missing(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    run(ledger(tmp, s3, db))
    assert sum(q.startswith("ALTER") for q in db.sql) == 3
    db.sql.clear()
    s3.add(
        BUCKET,
        "ops/checks/spend/2026-03.json",
        {
            "period": "2026-03",
            "providers": [
                {
                    "key": "metered",
                    "label": "Metered",
                    "last_read": {"at": "2026-03-20T01:01:00+00:00", "mtd_cost_usd": 6.0},
                }
            ],
        },
    )
    assert run(ledger(tmp, s3, db, IN_WINDOW + timedelta(hours=1)))["postgres"] == "written"
    assert not any(q.startswith("ALTER") for q in db.sql)


def test_only_the_needed_parquet_columns_are_read(
    world: tuple[FakeS3, FakeDb, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    s3, db, tmp = world
    asked: list[list[str]] = []
    real = pq.read_table

    def spy(source: Any, *, columns: list[str]) -> Any:
        asked.append(columns)
        return real(source, columns=columns)

    monkeypatch.setattr(pq, "read_table", spy)
    row = cur_row(date(2026, 3, 1), 1.0, "Example Compute")
    row["identity_line_item_id"] = "not read"
    s3.add(CUR_BUCKET, f"{CUR_PREFIX}BILLING_PERIOD=2026-03/part-0.parquet", parquet([row]))
    run(ledger(tmp, s3, db))
    assert asked and all(set(cols) <= set(CUR_COLUMNS) for cols in asked)
    assert "identity_line_item_id" not in asked[0]


# ----------------------------------------------------------------------------- source completeness and clears


def test_no_cur_export_yet_makes_the_total_and_aws_subtotal_unknown(tmp_path: Path) -> None:
    """Codex's case: a new month whose CUR export has not arrived, with the provider snapshot populated."""
    s3, db = FakeS3(), FakeDb()
    seed(s3)
    del s3.objects[(CUR_BUCKET, f"{CUR_PREFIX}BILLING_PERIOD=2026-03/part-0.parquet")]
    run(ledger(tmp_path, s3, db))
    table = s3.json("ops/checks/ledger/shadow/table.json")
    rows = {r["line_id"]: r for r in table["rows"]}
    assert rows["vendor_a"]["mtd_usd"] == 19.0  # the other lines still read
    for key in (TOTAL_ID, AWS_SUBTOTAL_ID):
        assert rows[key]["mtd_usd"] is None and rows[key]["forecast_usd"] is None, key
        assert rows[key]["status"] == "unknown"
        assert "the AWS CUR export for 2026-03" in rows[key]["note"]
    assert table["fleet_totals"]["mtd_usd"] is None and "aws" in table["fleet_totals"]["missing_mtd"]
    health = s3.json("ops/checks/ledger/shadow/health.json")
    assert health["missing_sources"] == ["the AWS CUR export for 2026-03"] and health["status"] != "ok"


def test_no_provider_snapshot_makes_the_total_unknown_but_not_the_aws_subtotal(tmp_path: Path) -> None:
    s3, db = FakeS3(), FakeDb()
    seed(s3)
    del s3.objects[(BUCKET, "ops/monitor/latest.json")]
    run(ledger(tmp_path, s3, db))
    rows = {r["line_id"]: r for r in s3.json("ops/checks/ledger/shadow/table.json")["rows"]}
    assert rows[TOTAL_ID]["mtd_usd"] is None
    assert "provider snapshot" in rows[TOTAL_ID]["note"]
    assert rows[AWS_SUBTOTAL_ID]["mtd_usd"] == pytest.approx(31.5)


def test_a_failed_clear_is_sent_again_on_the_next_run(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    stale_monitor = {
        "checked_at": "2026-03-20T00:01:00+00:00",
        "expenses_as_of": "2026-03-10T00:00:00+00:00",
        "providers": [{"key": "vendor_a", "mtd_usd": 10.0}],
    }
    fresh_monitor = json.loads(s3.objects[(BUCKET, "ops/monitor/latest.json")][0])
    s3.add(BUCKET, "ops/monitor/latest.json", stale_monitor)
    lg = ledger(tmp, s3, db, OUT_OF_WINDOW, shadow=False, alerts=True)
    lg.alerts = FakeAlerts()
    run(lg)
    assert "stale" in s3.json("ops/checks/ledger/health.json")["conditions"]

    class ClearFails(FakeAlerts):
        def publish_clear(self, message: str, **kwargs: object) -> object:
            raise RuntimeError("down")

    s3.add(BUCKET, "ops/monitor/latest.json", fresh_monitor)
    lg2 = ledger(tmp, s3, db, OUT_OF_WINDOW + timedelta(minutes=5), shadow=False, alerts=True)
    lg2.alerts = ClearFails()
    assert run(lg2)["errors"] == ["alerts: cleared:stale: RuntimeError"]
    h = s3.json("ops/checks/ledger/health.json")
    assert "stale" not in h["conditions"] and h["pending_clears"] == ["stale"]

    lg3 = ledger(tmp, s3, db, OUT_OF_WINDOW + timedelta(minutes=10), shadow=False, alerts=True)
    delivered = FakeAlerts()
    lg3.alerts = delivered
    summary = run(lg3)
    assert "cleared:stale" in summary["alerts"] and summary["errors"] == []
    assert delivered.sent == ["Costs page: stale cleared."]
    assert s3.json("ops/checks/ledger/health.json")["pending_clears"] == []


def test_a_monitor_checked_in_another_month_is_graded_in_utc(tmp_path: Path) -> None:
    """The string test copied last month's 00:30+05:00 snapshot and dropped this month's -05:00 one."""
    now = datetime(2026, 12, 1, 3, tzinfo=UTC)
    aws = AwsSpec(cur_bucket="b", cur_prefix="cur/")
    providers = [{"key": "vendor_a", "mtd_usd": 1.0}]

    def current(checked_at: object) -> dict[str, object]:
        monitor = {"checked_at": checked_at, "providers": providers}
        return read_current(FakeS3(), CurExport(CUR_BUCKET, CUR_PREFIX), aws, now, monitor, None)

    # 00:30+05:00 is 2026-11-30 19:30 UTC: last month's snapshot, so not copied.
    assert "providers" not in current("2026-12-01T00:30:00+05:00")
    # 20:30-05:00 is 2026-12-01 01:30 UTC: this month's snapshot, so copied.
    assert "providers" in current("2026-11-30T20:30:00-05:00")
    # An unreadable or naive value names no month: no providers, so the run reports a missing source.
    for unreadable in ("unknown", "2026-12-01T01:00:00"):
        assert "providers" not in current(unreadable), unreadable


def test_a_closed_month_carries_its_month_end_budgets_not_the_next_months(world: tuple[FakeS3, FakeDb, Path]) -> None:
    """The monthly review graded March against April's budgets when only table.json held budgets."""
    s3, db, tmp = world
    run(ledger(tmp, s3, db))
    april_budgets = settings().model_dump(mode="python", exclude_none=True)["providers"]
    april_budgets["vendor_a"]["monthly_budget_usd"] = 99.0
    april = datetime(2026, 4, 2, 0, 12, tzinfo=UTC)
    assert run(ledger(tmp, s3, db, april, providers=april_budgets))["closed"] == ["2026-03"]
    record = s3.json("ops/checks/ledger/shadow/monthly/2026-03.json")
    lines = record["lines"]
    assert record["lines_source"] == "ledger at month end"
    assert lines["vendor_a"]["budget_usd"] == 40.0  # March's budget, not April's 99
    assert "credit_usd" not in lines["vendor_a"]
    b = lines["vendor_b"]
    assert b["budget_usd"] == 20.0 and b["credit_usd"] is not None
    assert b["paid_usd"] == pytest.approx(b["mtd_usd"] - b["credit_usd"])
    assert lines["aws:Example Compute"]["budget_usd"] == 40.0
    # A later run with no month-end view (a lost state directory) keeps the record's lines.
    fresh = tmp / "fresh"
    fresh.mkdir()
    assert run(ledger(fresh, s3, db, april + timedelta(minutes=5)))["closed"] == []
    assert s3.json("ops/checks/ledger/shadow/monthly/2026-03.json")["lines"] == lines


# ----------------------------------------------------------------------------- a fallen month to date


def provider_days(line_id: str, values: Mapping[int, float], budget: float = 40.0) -> list[tuple[object, ...]]:
    """Stored rows for one provider line, one reading a day in March: day -> month to date."""
    return [
        (
            line_id,
            line_id,
            "Vendor A",
            date(2026, 3, n),
            budget,
            mtd,
            30.0,
            n - 1,
            "reading",
            datetime(2026, 3, n, 23, tzinfo=UTC),
            date(2026, 3, n),
            0.0,
            30.0,
        )
        for n, mtd in values.items()
    ]


def test_a_month_to_date_that_falls_to_zero_shows_the_last_good_one_as_stale() -> None:
    stored = provider_days("vendor_a", {8: 8.0, 9: 9.0, 10: 0.0})
    rows = {r["line_id"]: r for r in page_rows(stored, "2026-03", today=date(2026, 3, 10))}
    row = rows["vendor_a"]
    assert row["mtd_usd"] == 9.0 and row["gross_mtd_usd"] == 9.0
    assert row["data_through"] == "2026-03-09"
    assert row["status"] == "stale" and row["state"] == "FAILED"
    assert "bad source read" in str(row["note"])
    assert rows[TOTAL_ID]["mtd_usd"] == 9.0  # the total carries the good figure, not the fallen one


@pytest.mark.parametrize(
    ("good", "now"),
    [(9.0, 8.995), (9.0, 8.01), (100.0, 98.01)],  # within max(1, 2% of the good figure)
)
def test_a_fall_within_the_reconciliation_tolerance_is_shown_as_read(good: float, now: float) -> None:
    stored = provider_days("vendor_a", {8: good - 1.0, 9: good, 10: now}, budget=200.0)
    row = next(r for r in page_rows(stored, "2026-03", today=date(2026, 3, 10)) if r["line_id"] == "vendor_a")
    assert row["mtd_usd"] == pytest.approx(now, abs=0.01) and row["data_through"] == "2026-03-10"
    assert row["status"] != "stale"


def test_successive_downward_revisions_are_shown_as_read() -> None:
    stored = provider_days("vendor_a", {8: 9.0, 9: 8.5, 10: 7.75}, budget=200.0)
    row = next(r for r in page_rows(stored, "2026-03", today=date(2026, 3, 10)) if r["line_id"] == "vendor_a")
    assert row["mtd_usd"] == 7.75 and row["data_through"] == "2026-03-10" and row["status"] != "stale"


def test_a_drop_to_zero_after_revisions_shows_the_last_revision_as_stale() -> None:
    stored = provider_days("vendor_a", {7: 9.0, 8: 8.5, 9: 7.75, 10: 0.0}, budget=200.0)
    row = next(r for r in page_rows(stored, "2026-03", today=date(2026, 3, 10)) if r["line_id"] == "vendor_a")
    assert row["mtd_usd"] == 7.75 and row["data_through"] == "2026-03-09" and row["status"] == "stale"


@pytest.mark.parametrize(
    ("good", "now"),
    [(9.0, 7.99), (100.0, 97.99)],  # just past max(1, 2% of the good figure)
)
def test_a_fall_past_the_reconciliation_tolerance_is_stale(good: float, now: float) -> None:
    stored = provider_days("vendor_a", {8: good - 1.0, 9: good, 10: now}, budget=200.0)
    row = next(r for r in page_rows(stored, "2026-03", today=date(2026, 3, 10)) if r["line_id"] == "vendor_a")
    assert row["mtd_usd"] == good and row["data_through"] == "2026-03-09" and row["status"] == "stale"


def test_fell_from_finds_the_last_good_day_and_skips_an_earlier_fall() -> None:
    d = {n: date(2026, 3, n) for n in range(1, 6)}
    assert fell_from({d[1]: 5.0, d[2]: 9.0, d[3]: 0.0}, d[3]) == (d[2], 9.0)
    assert fell_from({d[1]: 5.0, d[2]: 9.0, d[3]: 0.0, d[4]: 0.0}, d[4]) == (d[2], 9.0)
    assert fell_from({d[1]: 5.0, d[2]: 9.0, d[3]: 8.995}, d[3]) is None
    assert fell_from({d[1]: 5.0, d[2]: 9.0, d[3]: 8.5}, d[3]) is None  # a refund: under $1 and 2%
    assert fell_from({d[1]: 5.0, d[2]: 9.0, d[3]: 8.5, d[4]: 0.0}, d[4]) == (d[3], 8.5)  # 8.5 is a good revision
    # Two revisions, each within tolerance of the one before: 7.75 is compared with 8.50, not 9.00.
    assert fell_from({d[1]: 9.0, d[2]: 8.5, d[3]: 7.75}, d[3]) is None
    # A real drop to 0 after them is flagged against the last good revision, 7.75.
    assert fell_from({d[1]: 9.0, d[2]: 8.5, d[3]: 7.75, d[4]: 0.0}, d[4]) == (d[3], 7.75)
    assert fell_from({d[1]: 5.0, d[2]: None, d[3]: 0.0}, d[3]) is None  # nothing known to compare with
    assert fell_from({d[1]: 5.0, d[2]: 9.0}, d[2]) is None


def test_the_forecast_after_a_fall_works_from_the_last_good_month_to_date() -> None:
    trend = {date(2026, 3, n): float(n) for n in range(1, 10)}
    fallen = trend_line(
        Line("vendor_a", "vendor_a", "Vendor A", 40.0, 0.0, None, 9), trend, date(2026, 3, 10), cfg.LineSpec()
    )
    good = trend_line(
        Line("vendor_a", "vendor_a", "Vendor A", 40.0, 9.0, None, 9), trend, date(2026, 3, 10), cfg.LineSpec()
    )
    assert fallen.mtd_usd == 0.0  # stored as read
    assert fallen.forecast_usd == good.forecast_usd == pytest.approx(9.0 + 22 * 1.0)


def test_a_fall_to_zero_in_a_run_is_stale_on_the_page_and_the_health_line(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    run(ledger(tmp, s3, db))
    monitor = s3.json("ops/monitor/latest.json")
    monitor["checked_at"] = "2026-03-20T01:01:00+00:00"
    monitor["expenses_as_of"] = "2026-03-20T01:00:00+00:00"
    monitor["providers"] = [{**p, "mtd_usd": 0.0} if p["key"] == "vendor_a" else p for p in monitor["providers"]]
    s3.add(BUCKET, "ops/monitor/latest.json", monitor)
    run(ledger(tmp, s3, db, IN_WINDOW + timedelta(hours=1)))
    row = next(r for r in s3.json("ops/checks/ledger/shadow/table.json")["rows"] if r["line_id"] == "vendor_a")
    assert row["mtd_usd"] == 19.0 and row["status"] == "stale" and row["data_through"] == "2026-03-19"
    assert row["forecast_usd"] is not None and row["forecast_usd"] >= 19.0
    health = s3.json("ops/checks/ledger/shadow/health.json")
    assert "stale" in health["conditions"] and "Vendor A" in health["stale_lines"]


# ----------------------------------------------------------------------------- one budget page per line per month


def over_budget(s3: FakeS3, mtd: float = 50.0, at: str = "2026-03-20T00:01:00+00:00") -> None:
    """Vendor A's month to date above its 40.0 budget."""
    monitor = s3.json("ops/monitor/latest.json")
    monitor["checked_at"] = at
    if not at.startswith("2026-03"):
        monitor["expenses_as_of"] = at
    monitor["providers"] = [{**p, "mtd_usd": mtd} if p["key"] == "vendor_a" else p for p in monitor["providers"]]
    s3.add(BUCKET, "ops/monitor/latest.json", monitor)


def live(tmp: Path, s3: FakeS3, db: FakeDb, now: datetime, transport: FakeAlerts, **overrides: object) -> Ledger:
    lg = ledger(tmp, s3, db, now, **{"shadow": False, "alerts": True, **overrides})
    lg.alerts = transport
    return lg


def test_a_line_over_budget_pages_once_that_month(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    over_budget(s3)
    alerts = FakeAlerts()
    summary = run(live(tmp, s3, db, IN_WINDOW, alerts))
    assert summary["budget_alerts"] == ["vendor_a"]
    (page,) = alerts.budget_pages()
    assert page["dedup_key"] == page["identity_key"] == "cost-ledger:budget:vendor_a:2026-03"
    assert cast(int, page["dedup_window_min"]) >= 31 * 24 * 60
    assert page["severity"] == "warning"
    assert page["message"] == "Vendor A is over its budget: $50 month to date against a $40 budget for 2026-03."
    # The second run that month, and a run after the line went back under and over again, stay quiet.
    again = FakeAlerts()
    assert run(live(tmp, s3, db, OUT_OF_WINDOW, again))["budget_alerts"] == []
    over_budget(s3, 30.0, "2026-03-20T00:20:00+00:00")
    run(live(tmp, s3, db, OUT_OF_WINDOW + timedelta(minutes=10), again))
    over_budget(s3, 55.0, "2026-03-20T00:30:00+00:00")
    run(live(tmp, s3, db, OUT_OF_WINDOW + timedelta(minutes=20), again))
    assert again.budget_pages() == []


def test_a_new_month_pages_afresh(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    over_budget(s3)
    run(live(tmp, s3, db, IN_WINDOW, FakeAlerts()))
    over_budget(s3, 45.0, "2026-04-02T00:01:00+00:00")
    april = FakeAlerts()
    summary = run(live(tmp, s3, db, datetime(2026, 4, 2, 0, 12, tzinfo=UTC), april))
    assert summary["budget_alerts"] == ["vendor_a"]
    assert [p["dedup_key"] for p in april.budget_pages()] == ["cost-ledger:budget:vendor_a:2026-04"]
    state = LedgerState.load(tmp / settings(shadow=False).state_file)
    assert state.budget_paged == [("vendor_a", "2026-04")]  # March's pair is dropped once April pages


def test_a_failed_budget_page_is_sent_again_next_run(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    over_budget(s3)

    class Down(FakeAlerts):
        def publish(self, message: str, **kwargs: object) -> object:
            if str(kwargs.get("dedup_key", "")).startswith("cost-ledger:budget:"):
                raise RuntimeError("down")
            return super().publish(message, **kwargs)

    summary = run(live(tmp, s3, db, IN_WINDOW, Down()))
    assert summary["budget_alerts"] == [] and "budget alerts: vendor_a: RuntimeError" in cast(
        list[str], summary["errors"]
    )
    alerts = FakeAlerts()
    assert run(live(tmp, s3, db, OUT_OF_WINDOW, alerts))["budget_alerts"] == ["vendor_a"]
    assert len(alerts.budget_pages()) == 1


@pytest.mark.parametrize("overrides", [{"shadow": True, "alerts": False}, {"alerts": False}])
def test_shadow_or_alerts_off_never_pages_a_budget(
    world: tuple[FakeS3, FakeDb, Path], overrides: dict[str, object]
) -> None:
    s3, db, tmp = world
    over_budget(s3)
    alerts = FakeAlerts()
    summary = run(live(tmp, s3, db, IN_WINDOW, alerts, **overrides))
    assert summary["budget_alerts"] == [] and alerts.calls == []
    assert LedgerState.load(tmp / settings(**overrides).state_file).budget_paged == []


def test_a_forecast_over_budget_does_not_page(world: tuple[FakeS3, FakeDb, Path]) -> None:
    from nousergon_lib.costs.ledger.trust import send_budget_alerts

    alerts = FakeAlerts()
    rows: list[dict[str, object]] = [
        {"line_id": "vendor_a", "service": "Vendor A", "status": "going over", "mtd_usd": 30.0, "budget_usd": 40.0},
        {"line_id": TOTAL_ID, "service": "All", "status": "over now", "mtd_usd": 90.0, "budget_usd": 80.0},
    ]
    assert send_budget_alerts(rows, "2026-03", set(), alerts, None).sent == []
    assert alerts.calls == []


def test_aws_over_budget_as_a_whole_pages_once_a_month_with_no_line_over() -> None:
    from nousergon_lib.costs.ledger.trust import send_budget_alerts

    alerts = FakeAlerts()
    rows: list[dict[str, object]] = [
        {"line_id": "aws-subtotal", "service": "AWS (subtotal)", "status": "over now", "mtd_usd": 30.0, "budget_usd": 20.0},
        {"line_id": "aws_a", "service": "AWS A", "status": "ok", "mtd_usd": 30.0, "budget_usd": 40.0},
    ]
    assert send_budget_alerts(rows, "2026-03", set(), alerts, None).sent == ["aws-subtotal"]
    assert send_budget_alerts(rows, "2026-03", {("aws-subtotal", "2026-03")}, alerts, None).sent == []
    assert len(alerts.calls) == 1


def test_a_state_file_without_budget_pages_loads(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    run(ledger(tmp, s3, db))
    path = tmp / settings().state_file
    body = json.loads(path.read_text())
    del body["budget_paged"]
    path.write_text(json.dumps(body))
    assert LedgerState.load(path).budget_paged == []
    over_budget(s3)
    assert run(live(tmp, s3, db, OUT_OF_WINDOW, FakeAlerts()))["budget_alerts"] == ["vendor_a"]


# ----------------------------------------------------------------------------- the expense document as the provider source

EXPENSES: dict[str, object] = {"provider_source": "expenses", "expenses_key": "ops/expenses/latest.json"}


def expense_row(key: str, mtd: float | None, status: str = "ok", **extra: object) -> dict[str, object]:
    """One provider row in the expense collector's shape."""
    return {
        "key": key,
        "label": key.replace("_", " ").title(),
        "status": status,
        "mtd_cost_usd": mtd,
        "projected_month_end_usd": None if mtd is None else mtd * 2,
        "budget_usd": 999.0,
        "pace": "under",
        "quota": None,
        "funded_balance_usd": None,
        "days_to_zero": None,
        "source": "example_api",
        "note": None,
        "error": None if status in ("ok", "fixed") else "fixture failure",
        "detail": {},
        **extra,
    }


def expense_document(monitor: Mapping[str, object]) -> dict[str, object]:
    """The expense document holding the same provider facts as a monitor snapshot."""
    as_of = monitor.get("expenses_as_of") or monitor.get("checked_at")
    return {
        "schema_version": 1,
        "period": "2026-03",
        "as_of": as_of,
        "month_start": "2026-03-01T00:00:00+00:00",
        "providers": [
            {**expense_row(str(p["key"]), cast(float, p["mtd_usd"])), **({"label": p["label"]} if "label" in p else {})}
            for p in cast(list[dict[str, object]], monitor["providers"])
        ],
        "totals": {"mtd_usd": 0.0, "projected_usd": 0.0, "budget_usd": 0.0, "incomplete": False},
        "warnings": [],
    }


def as_expenses(s3: FakeS3, *, dated: bool = True) -> None:
    """Write the seeded monitor's facts as expense documents; ``dated`` also writes each day's copy."""
    s3.add(BUCKET, "ops/expenses/latest.json", expense_document(s3.json("ops/monitor/latest.json")))
    for n in range(1, 20):
        if dated:
            day = s3.json(f"ops/monitor/2026-03-{n:02d}.json")
            s3.add(BUCKET, f"ops/expenses/2026-03-{n:02d}.json", expense_document({**day, "checked_at": "x"}))


def test_the_provider_source_defaults_to_the_monitor_and_each_source_needs_its_key() -> None:
    assert settings().provider_source == "monitor"
    assert settings().provider_key == "ops/monitor/latest.json"
    chosen = settings(**EXPENSES, monitor_key=None, snapshot_key=None)
    assert chosen.provider_key == "ops/expenses/latest.json"
    assert chosen.provider_day_key(date(2026, 3, 4)) is None
    assert chosen.provider_source_name == "the expense document"
    dated = settings(**EXPENSES, expenses_snapshot_key="ops/expenses/{day}.json")
    assert dated.provider_day_key(date(2026, 3, 4)) == "ops/expenses/2026-03-04.json"
    with pytest.raises(ValidationError, match="needs expenses_key"):
        settings(provider_source="expenses")
    with pytest.raises(ValidationError, match="needs monitor_key and snapshot_key"):
        settings(monitor_key=None)
    with pytest.raises(ValidationError):
        settings(provider_source="ledger")
    with pytest.raises(ValidationError):
        settings(**EXPENSES, expenses_snapshot_key="ops/expenses/latest.json")


def test_the_adapter_gives_the_monitors_shape() -> None:
    from nousergon_lib.costs.ledger.expenses import provider_snapshot

    doc = {
        "as_of": "2026-03-19T23:00:00+00:00",
        "providers": [
            expense_row("vendor_a", 12.5, label="Vendor A"),
            expense_row("flat_fee", 30.0, status="fixed"),
            {"label": "no key", "status": "ok", "mtd_cost_usd": 1.0},
            "not a row",
        ],
    }
    snap = provider_snapshot(doc)
    assert snap is not None
    assert snap["checked_at"] == snap["expenses_as_of"] == "2026-03-19T23:00:00+00:00"
    assert snap["providers"] == [
        {
            "key": "vendor_a",
            "label": "Vendor A",
            "mtd_usd": 12.5,
            "projected_usd": 25.0,
            "budget_usd": 999.0,
            "status": "ok",
        },
        {
            "key": "flat_fee",
            "label": "Flat Fee",
            "mtd_usd": 30.0,
            "projected_usd": 60.0,
            "budget_usd": 999.0,
            "status": "fixed",
        },
    ]


@pytest.mark.parametrize(
    "row",
    [
        expense_row("vendor_a", 12.5, status="error"),
        expense_row("vendor_a", 12.5, status="not_configured"),
        expense_row("vendor_a", 12.5, status="unheard_of"),
        expense_row("vendor_a", None),
        expense_row("vendor_a", None, status="fixed"),
        {**expense_row("vendor_a", 12.5), "mtd_cost_usd": "12.5"},
        {**expense_row("vendor_a", 12.5), "status": None},
    ],
)
def test_a_row_the_collector_could_not_read_is_unknown_never_zero(row: dict[str, object]) -> None:
    from nousergon_lib.costs.ledger.expenses import provider_snapshot

    snap = provider_snapshot({"as_of": "2026-03-19T23:00:00+00:00", "providers": [row]})
    assert snap is not None
    (got,) = cast(list[dict[str, object]], snap["providers"])
    assert got["key"] == "vendor_a" and got["mtd_usd"] is None and got["projected_usd"] is None


def test_a_missing_or_listless_expense_document_is_no_snapshot() -> None:
    from nousergon_lib.costs.ledger.expenses import provider_snapshot

    assert provider_snapshot(None) is None
    assert provider_snapshot({"as_of": "2026-03-19T23:00:00+00:00"}) is None
    assert provider_snapshot({"as_of": "2026-03-19T23:00:00+00:00", "providers": {}}) is None
    # An unreadable time names no month: read_current copies no rows, and the run names a missing source.
    assert provider_snapshot({"as_of": "2026-03-19T23:00:00", "providers": []}) == {
        "checked_at": None,
        "expenses_as_of": None,
        "providers": [],
    }


def test_the_expense_document_gives_the_monitors_rows(tmp_path: Path) -> None:
    by_monitor, by_expenses = FakeS3(), FakeS3()
    seed(by_monitor)
    seed(by_expenses)
    as_expenses(by_expenses)
    for key in [k for b, k in by_expenses.objects if b == BUCKET and k.startswith("ops/monitor/")]:
        del by_expenses.objects[(BUCKET, key)]
    for name in ("m", "e"):
        (tmp_path / name).mkdir()
    run(ledger(tmp_path / "m", by_monitor, FakeDb()))
    overrides = {
        **EXPENSES,
        "expenses_snapshot_key": "ops/expenses/{day}.json",
        "monitor_key": None,
        "snapshot_key": None,
    }
    run(ledger(tmp_path / "e", by_expenses, FakeDb(), IN_WINDOW, **overrides))
    table = "ops/checks/ledger/shadow/table.json"
    monitor_rows, expense_rows = by_monitor.json(table)["rows"], by_expenses.json(table)["rows"]
    assert expense_rows == monitor_rows
    assert {r["line_id"] for r in expense_rows} >= {"vendor_a", "vendor_b"}
    health = "ops/checks/ledger/shadow/health.json"
    assert by_monitor.json(health)["providers_text"] == "2 of 2 provider lines match the spend monitor's snapshot"
    assert by_expenses.json(health)["providers_text"] == "2 of 2 provider lines match the expense document's snapshot"
    renamed = json.dumps(by_expenses.json(health)["checks"]).replace("the expense document", "the spend monitor")
    assert json.loads(renamed) == by_monitor.json(health)["checks"]


def test_without_dated_copies_the_month_to_date_still_matches(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    as_expenses(s3, dated=False)
    run(ledger(tmp, s3, db, IN_WINDOW, **EXPENSES))
    rows = {r["line_id"]: r for r in s3.json("ops/checks/ledger/shadow/table.json")["rows"]}
    assert rows["vendor_a"]["mtd_usd"] == 19.0 and rows["vendor_a"]["data_through"] == "2026-03-19"
    assert rows["vendor_a"]["budget_usd"] == 40.0  # the document said 999.0
    # No earlier day to read: the month to date so far is one-off, so no pace until the ledger stores days.
    assert rows["vendor_a"]["forecast_usd"] == 19.0
    assert not [k for k in s3.puts if k.startswith("ops/expenses/")]


def test_a_provider_the_collector_could_not_read_is_a_gap_on_the_page(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    doc = expense_document(s3.json("ops/monitor/latest.json"))
    providers = cast(list[dict[str, object]], doc["providers"])
    doc["providers"] = [
        expense_row("vendor_a", 0.0, status="error") if p["key"] == "vendor_a" else p for p in providers
    ]
    s3.add(BUCKET, "ops/expenses/latest.json", doc)
    run(ledger(tmp, s3, db, IN_WINDOW, **EXPENSES))
    rows = {r["line_id"]: r for r in s3.json("ops/checks/ledger/shadow/table.json")["rows"]}
    assert rows["vendor_a"]["mtd_usd"] is None
    assert rows[TOTAL_ID]["mtd_usd"] is None
    health = s3.json("ops/checks/ledger/shadow/health.json")
    check = next(c for c in health["checks"] if c["check"] == "vendor_a")
    assert check["result"] == "unavailable"
    assert health["providers_text"] == "1 of 2 provider lines match the expense document's snapshot; 1 do not"


def test_no_expense_document_names_it_as_the_missing_source(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    run(ledger(tmp, s3, db, IN_WINDOW, **EXPENSES))
    rows = {r["line_id"]: r for r in s3.json("ops/checks/ledger/shadow/table.json")["rows"]}
    assert rows[TOTAL_ID]["mtd_usd"] is None
    assert "the expense document's provider snapshot for 2026-03" in rows[TOTAL_ID]["note"]


def test_a_budget_page_that_reached_no_channel_is_sent_again_next_run(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    over_budget(s3)

    class NoChannel(FakeAlerts):
        def publish(self, message: str, **kwargs: object) -> object:
            _ = super().publish(message, **kwargs)
            return Published(False)

    summary = run(live(tmp, s3, db, IN_WINDOW, NoChannel()))
    assert summary["budget_alerts"] == []
    assert "budget alerts: vendor_a: reached no channel" in cast(list[str], summary["errors"])
    assert LedgerState.load(tmp / settings(shadow=False).state_file).budget_paged == []
    alerts = FakeAlerts()
    assert run(live(tmp, s3, db, OUT_OF_WINDOW, alerts))["budget_alerts"] == ["vendor_a"]
    assert len(alerts.budget_pages()) == 1


def _aws_days(line_id: str, through: int, mtd: float) -> list[tuple[object, ...]]:
    return [
        (
            line_id,
            "aws",
            line_id.removeprefix("aws:"),
            date(2026, 3, n + 1),
            None,
            mtd,
            mtd,
            n,
            "reading",
            datetime(2026, 3, n + 1, 23, tzinfo=UTC),
            date(2026, 3, n),
            0.0,
            mtd,
        )
        for n in range(1, through + 1)
    ]


def _stale_and_through(rows: list[dict[str, object]]) -> dict[str, tuple[bool, object]]:
    return {
        str(r["line_id"]): (r["status"] == "stale", r["data_through"])
        for r in rows
        if str(r["line_id"]).startswith("aws:")
    }


def test_an_aws_service_that_left_a_fresh_billing_export_is_not_stale() -> None:
    """The incident: a service renamed in the export kept its old line, stale for weeks at $0."""
    stored = _aws_days("aws:Example Stream", 3, 0.0) + _aws_days("aws:Example Compute", 9, 12.0)
    rows = page_rows(stored, "2026-03", today=date(2026, 3, 10), aws_through=date(2026, 3, 9))
    assert _stale_and_through(rows) == {
        "aws:Example Stream": (False, "2026-03-09"),
        "aws:Example Compute": (False, "2026-03-09"),
    }


def _export(s3: FakeS3, last: int, *names: str) -> None:
    """March so far: 1.0 a day for a service, its days shared by ``names`` in turn, and 2.0 for another one."""
    rows = [cur_row(date(2026, 3, n), 1.0, names[n % len(names)]) for n in range(1, last + 1)]
    rows += [cur_row(date(2026, 3, n), 2.0, "Example Compute") for n in range(1, last + 1)]
    s3.add(CUR_BUCKET, f"{CUR_PREFIX}BILLING_PERIOD=2026-03/part-0.parquet", parquet(rows))


@pytest.mark.parametrize("old", ["Old", "Example Commitment"])  # without a budget, and with one
def test_an_aws_service_with_a_new_name_counts_twice(world: tuple[FakeS3, FakeDb, Path], old: str) -> None:
    s3, db, tmp = world

    def shown(last: int, *names: str, hour: int = 0) -> tuple[object, ...]:
        _export(s3, last, *names)
        now = datetime(2026, 3, last, hour, 12, tzinfo=UTC)
        run(ledger(tmp, s3, db, now))
        table = s3.json("ops/checks/ledger/shadow/table.json")
        rows = {r["line_id"]: r for r in table["rows"]}
        subtotal = rows[AWS_SUBTOTAL_ID]
        assert subtotal["gross_mtd_usd"] == subtotal["mtd_usd"] == 3.0 * last
        assert next(r for r in table["providers"] if r["key"] == "aws")["mtd_usd"] == 3.0 * last
        health = s3.json("ops/checks/ledger/shadow/health.json")
        check = next(c for c in health["checks"] if c["check"] == "aws-sum")
        assert check["result"] == "pass" and health["stale_sources"] == 0, check
        # Nor in the days before, also those on which nothing ran.
        assert subtotal["mtd_trend"] == {f"2026-03-{n:02d}": 3.0 * n for n in range(1, last + 1)}
        state = LedgerState.load(tmp / settings().state_file)
        run(ledger(tmp, s3, db, now + timedelta(minutes=5)))
        assert LedgerState.load(tmp / settings().state_file).costs == state.costs  # nothing new to write
        return tuple(rows[f"aws:{one}"]["mtd_usd"] if f"aws:{one}" in rows else None for one in (old, "New"))

    assert shown(10, old) == (10.0, None)
    assert shown(10, "New", hour=6) == (0.0, 10.0)  # both names on one day
    assert shown(11, "New") == (0.0, 11.0)
    assert shown(14, "New") == (0.0, 14.0)
    assert shown(17, old) == (17.0, 0.0)
    assert shown(20, old, "New") == (10.0, 10.0)  # both names in one export
    shown(21, "New")
    april = datetime(2026, 4, 2, 0, 12, tzinfo=UTC)
    run(ledger(tmp, s3, db, april))
    lines = s3.json("ops/checks/ledger/shadow/monthly/2026-03.json")["lines"]
    assert sum(r["mtd_usd"] for r in lines.values() if r["provider"] == "aws") == 63.0


def test_a_missing_export_sets_the_stored_aws_lines_to_zero(world: tuple[FakeS3, FakeDb, Path]) -> None:
    s3, db, tmp = world
    run(ledger(tmp, s3, db))
    del s3.objects[(CUR_BUCKET, f"{CUR_PREFIX}BILLING_PERIOD=2026-03/part-0.parquet")]
    run(ledger(tmp, s3, db, IN_WINDOW + timedelta(minutes=5)))
    rows = {r["line_id"]: r for r in s3.json("ops/checks/ledger/shadow/table.json")["rows"]}
    assert rows["aws:Example Compute"]["mtd_usd"] == 29.5


@pytest.mark.parametrize(("billed", "result"), [(12.0, "pass"), (12.02, "fail"), (11.98, "fail")])
def test_lines_that_do_not_add_up_to_their_export_pass_unnoticed(billed: float, result: str) -> None:
    rows = page_rows(_aws_days("aws:Example Compute", 9, 12.0), "2026-03", today=date(2026, 3, 10))
    (check,) = grade_sum(rows, {"totals": {"mtd_usd": 99.0}, "services": [{"key": "Example Compute", "mtd_usd": billed}]})
    assert check.result == result and "$12.00" in check.why and f"${billed:.2f}" in check.why
    h = health(cast("list[dict[str, object]]", rows), [check], "", {}, IN_WINDOW)
    assert ("reconciliation-failed" in cast("list[str]", h["conditions"])) == (result == "fail")


def test_aws_lines_take_an_old_export_cutoff_even_when_their_own_rows_run_later() -> None:
    """A replacement export through day 4: no line may keep the day 9 an earlier export gave it."""
    stored = _aws_days("aws:Example Stream", 3, 0.0) + _aws_days("aws:Example Compute", 9, 12.0)
    rows = page_rows(stored, "2026-03", today=date(2026, 3, 10), aws_through=date(2026, 3, 4))
    assert _stale_and_through(rows) == {
        "aws:Example Stream": (True, "2026-03-04"),
        "aws:Example Compute": (True, "2026-03-04"),
    }


def test_without_an_export_cutoff_each_aws_line_keeps_its_own() -> None:
    stored = _aws_days("aws:Example Stream", 3, 0.0) + _aws_days("aws:Example Compute", 9, 12.0)
    rows = page_rows(stored, "2026-03", today=date(2026, 3, 10))
    assert _stale_and_through(rows) == {
        "aws:Example Stream": (True, "2026-03-03"),
        "aws:Example Compute": (False, "2026-03-09"),
    }


def test_the_cutoff_is_the_current_documents_not_the_stored_rows() -> None:
    """Rows equal but for their read time are not rewritten, so the stored rows cannot tell which export
    is newest: the cutoff comes from the document this run read."""
    doc = {"totals": {"through": "2026-03-04"}}
    assert aws_export_through(doc) == date(2026, 3, 4)
    assert aws_export_through({"totals": {}}) is None
    assert aws_export_through({}) is None


def test_a_fallen_line_carries_its_last_good_forecast_so_the_total_has_one() -> None:
    """The incident: one provider's bad read made the whole month's forecast unknown on the cost page."""
    stored = provider_days("vendor_a", {8: 8.0, 9: 9.0, 10: 0.0})
    fallen = list(stored[-1])
    fallen[6] = fallen[12] = None  # the bad read gave no forecast either
    stored[-1] = tuple(fallen)
    rows = {r["line_id"]: r for r in page_rows(stored, "2026-03", today=date(2026, 3, 10))}
    assert rows["vendor_a"]["status"] == "stale" and rows["vendor_a"]["forecast_usd"] == 30.0
    assert rows[TOTAL_ID]["forecast_usd"] == 30.0
    assert "short of today" in str(rows[TOTAL_ID]["note"])
