"""Collector contract tests with invented accounts, dates and amounts."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import pytest
import requests
from botocore.exceptions import ClientError

from nousergon_lib import run_check
from nousergon_lib.costs import neon, providers
from nousergon_lib.costs.ledger.expenses import provider_snapshot
from nousergon_lib.costs.ledger.review import reconciliation_rows

NOW = datetime(2027, 1, 10, 8, 15, tzinfo=timezone.utc)
PERIOD = NOW.strftime("%Y-%m")
BASELINE = f"baselines/{PERIOD}.json"
MONTHLY = f"monthly/{PERIOD}.json"
ALERT = f"alert_state/{providers.CHECK_ID}.json"


class Store:
    """S3 conditional writes distinguish absent, refused and changed objects."""

    def __init__(self):
        self.objects = {}
        self.fail = None

    def get_object(self, *, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        body, tag = self.objects[Bucket, Key]
        return {"Body": BytesIO(body), "ETag": tag}

    def put_object(self, *, Bucket, Key, Body, ContentType, **condition):
        key = Bucket, Key
        old = self.objects.get(key)
        assert ContentType == "application/json"
        assert condition
        if (old and condition != {"IfMatch": old[1]}) or (not old and condition != {"IfNoneMatch": "*"}):
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        if Key == self.fail:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "secret from service"}}, "PutObject")
        tag = str(int(old[1]) + 1) if old else "1"
        self.objects[key] = Body, tag
        return {"ETag": tag}

    def raw(self, path):
        return self.objects["example-bucket", f"example/{path}"][0]

    def read(self, path):
        return json.loads(self.raw(path))


class World:
    def __init__(self, monkeypatch):
        self.s3 = Store()
        self.now = NOW
        self.openrouter = 20
        self.deepseek = 40
        self.anthropic_fail = False
        self.publish_fail = False
        self.checks = []
        self.requests = []

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return self.now.astimezone(tz)

        monkeypatch.setattr(providers, "datetime", Clock)
        monkeypatch.setattr(run_check, "datetime", Clock)
        monkeypatch.setattr(providers.boto3, "client", lambda name: self.s3)
        monkeypatch.setattr(providers, "resolve_region", lambda: "example-region")
        monkeypatch.setattr(providers, "ssm_secret", lambda parameter, *, region: "fake-credential")
        monkeypatch.setattr(providers, "request_with_retry", self.http)
        monkeypatch.setattr(providers, "api_json", self.github)
        monkeypatch.setattr(neon.Api, "get", lambda api, path, params=None: self.neon(path, params))
        monkeypatch.setattr(run_check, "emit", self.publish)
        monkeypatch.setenv(providers.SETTINGS_ENV, json.dumps({
            "bucket": "example-bucket", "prefix": "example/", "checks_bucket": "example-checks",
            "cadence_minutes": 60, "grace_minutes": 10,
            "budgets": {"anthropic_api": 50, "openrouter": 20, "deepseek": 40, "neon": 10,
                        "github_org": 15, "github_user": 10},
            "anthropic": {"parameter": "/example/a", "origin": "https://anthropic.example"},
            "openrouter": {"parameter": "/example/o", "origin": "https://router.example", "floor_usd": 2},
            "deepseek": {"parameter": "/example/d", "origin": "https://deepseek.example", "floor_usd": 2},
            "github_org": {"parameter": "/example/g", "account": "example-org"},
            "github_user": {"parameter": "/example/u", "account": "example-user"},
            "neon": {"parameter": "/example/n", "org_id": "example-org", "compute_usd_per_cu_hour": 2,
                     "transfer_usd_per_gb": 1, "storage_usd_per_gb_month": 0.5},
            "fixed": [{"key": "claude_max", "label": "Claude plan", "monthly_usd": 100}],
        }))

    def http(self, url, *, session, params, label):
        assert label == providers.CHECK_ID
        self.requests.append(url)
        response = requests.Response()
        response.url = url
        response.status_code = 200
        if url.endswith("/credits"):
            assert session.headers["Authorization"] == "Bearer fake-credential"
            data = {"data": {"total_credits": 100, "total_usage": 100 - self.openrouter}}
        elif url.endswith("/user/balance"):
            assert session.headers["Authorization"] == "Bearer fake-credential"
            data = {"is_available": self.deepseek != 0, "balance_infos": [
                {"currency": "USD", "total_balance": str(self.deepseek)},
            ]}
        else:
            assert url.endswith("/v1/organizations/cost_report")
            assert session.headers["x-api-key"] == "fake-credential"
            start, end = (datetime.fromisoformat(params[key]) for key in ("starting_at", "ending_at"))
            day = start if "page" not in params else start + timedelta(days=1)
            buckets = []
            while day < end:
                following = day + timedelta(days=1)
                buckets.append({"starting_at": day.isoformat(), "ending_at": following.isoformat(),
                                "results": [{"currency": "USD", "amount": "800.0"}] if day == start else []})
                day = following
            more = "page" not in params and len(buckets) > 1
            data = {"data": buckets[:1] if more else buckets, "has_more": more, "next_page": "next" if more else None}
            if self.anthropic_fail:
                response.status_code = 403
                data = {"error": {"message": "fake-credential"}}
        response._content = json.dumps(data).encode()
        return response

    def github(self, method, path, token):
        assert method == "GET" and token == "fake-credential"
        if path.startswith("/repos/"):
            return {"visibility": "public" if path.endswith("/open") else "private"}, ""
        assert path.startswith(("/organizations/example-org/", "/users/example-user/"))
        assert "/settings/billing/usage?year=" in path
        query = path.split("?")[1]
        year, month = (int(part.split("=")[1]) for part in query.split("&"))
        return {"usageItems": [
            {"date": f"{year}-{month:02d}-01", "product": "Actions", "sku": "Actions Linux", "unitType": "Minutes",
             "quantity": 20, "netAmount": 0, "repositoryName": "open"},
            {"date": f"{year}-{month:02d}-01T00:00:00Z", "product": "Actions", "sku": "Actions Linux",
             "unitType": "Minutes", "quantity": 4, "netAmount": 0.5, "repositoryName": "closed"},
        ]}, ""

    def neon(self, path, params):
        if path == "/projects":
            return b'{"projects":[{"id":"example-project"}]}'
        assert path == "/consumption_history/v2/projects"
        # The daily and hourly parts each give half a CU-hour and half a GB.
        whole = params["to"].startswith("2027-02-01T00:")
        return json.dumps({"projects": [{"project_id": "example-project", "periods": [{
            "period_start": params["from"][:8] + "01T00:00:00Z", "consumption": [{"metrics": [
                {"metric_name": "compute_unit_seconds", "value": 3600 if whole else 1800},
                {"metric_name": "public_network_transfer_bytes", "value": 1e9 if whole else 0.5e9},
                {"metric_name": "root_branch_bytes_month", "value": 1e9 if whole else 0.5e9},
            ]}],
        }]}]}).encode()

    def publish(self, envelope, *, bucket):
        assert bucket == "example-checks"
        assert envelope["check_id"] == providers.CHECK_ID
        if self.publish_fail:
            return None
        self.checks.append(envelope)
        return "s3://example-checks/example"

    def run(self, **event):
        return providers.handler(event, None)

    def tick(self):
        self.now += timedelta(hours=1)

    def rows(self):
        return {row["key"]: row for row in self.s3.read("latest.json")["providers"]}


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


@pytest.mark.parametrize("key,opening,after,top_up,final", [
    ("deepseek", 40, 35, 60, 52.5),
    ("openrouter", 20, 15, 40, 32.5),
])
def test_top_up_does_not_erase_prepaid_spend(world, key, opening, after, top_up, final):
    for balance, expected in ((opening, 0), (after, 5), (top_up, 5), (final, 12.5), (final, 12.5)):
        setattr(world, key, balance)
        world.run()
        assert world.rows()[key]["mtd_cost_usd"] == expected
        assert world.s3.read(BASELINE)[key] == {
            "balance": opening, "at": NOW.isoformat().replace("+00:00", "Z"),
            "spent_usd": expected, "last_balance": balance,
        }
        world.tick()


def test_first_reading_of_next_month_has_its_own_baseline(world):
    world.run()
    world.tick()
    world.deepseek = 35
    world.run()
    before = world.s3.read(BASELINE)
    world.now = NOW.replace(month=2)
    world.run()
    assert world.rows()["deepseek"]["mtd_cost_usd"] == 0
    assert world.s3.read("baselines/2027-02.json")["deepseek"]["balance"] == 35
    assert world.s3.read(BASELINE) == before


def test_unreadable_balance_is_unknown_and_does_not_replace_state(world, capsys):
    world.run()
    before = world.s3.raw(BASELINE)
    world.tick()
    world.deepseek = "fake-credential"
    with pytest.raises(RuntimeError, match="provider collection failed"):
        world.run()
    row = world.rows()["deepseek"]
    assert row["status"] == "unknown"
    assert row["mtd_cost_usd"] is None
    assert "ValueError" in row["error"]
    assert "fake-credential" not in row["error"] + capsys.readouterr().out
    assert world.s3.raw(BASELINE) == before
    assert world.checks[-1]["status"] == "error"
    assert world.s3.read("latest.json")["totals"]["incomplete"]


def test_alert_is_sent_only_on_each_rising_edge(world):
    statuses = []
    for balance in (20, 1, 1, 30, 1):
        world.openrouter = balance
        world.run()
        check = world.checks[-1]
        statuses.append(check["status"])
        if check["status"] == "attention":
            assert [(item["key"], item["condition"]) for item in check["findings"]] == [
                ("openrouter", "balance_depletion"),
            ]
        world.tick()
    assert statuses == ["ok", "attention", "ok", "ok", "attention"]
    assert world.s3.read(ALERT) == {"openrouter": True, "deepseek": False}
    assert datetime.fromisoformat(world.checks[-1]["valid_until"]) == world.now + timedelta(minutes=10)


def test_a_failed_balance_read_does_not_clear_a_reported_edge(world):
    world.deepseek = 1
    world.run()
    assert world.checks[-1]["status"] == "attention"
    world.tick()
    world.deepseek = "unreadable"
    with pytest.raises(RuntimeError, match="provider collection failed"):
        world.run()
    world.tick()
    world.deepseek = 1
    world.run()
    assert world.checks[-1]["status"] == "ok"


def test_failed_publish_does_not_consume_the_edge(world):
    world.openrouter = 1
    world.publish_fail = True
    with pytest.raises(RuntimeError, match="provider collection failed"):
        world.run()
    assert ("example-bucket", f"example/{ALERT}") not in world.s3.objects
    world.publish_fail = False
    world.run()
    assert world.checks[-1]["status"] == "attention"
    world.run()
    assert world.checks[-1]["status"] == "ok"


def test_failed_latest_write_does_not_double_count_a_decrease_on_retry(world, capsys):
    world.run()
    world.tick()
    world.deepseek = 35
    world.s3.fail = "example/latest.json"
    with pytest.raises(RuntimeError, match="provider collection failed"):
        world.run()
    assert world.rows()["deepseek"]["mtd_cost_usd"] == 0
    assert world.checks[-1]["status"] == "error"
    assert "secret from service" not in str(world.checks) + capsys.readouterr().out
    world.s3.fail = None
    world.run()
    assert world.rows()["deepseek"]["mtd_cost_usd"] == 5


def test_a_losing_conditional_write_does_not_replace_prepaid_state(world, monkeypatch):
    world.run()
    world.tick()
    world.deepseek = 30
    put = world.s3.put_object
    key = "example-bucket", f"example/{BASELINE}"
    newer = world.s3.read(BASELINE)
    newer["deepseek"].update(spent_usd=15, last_balance=25)
    body = json.dumps(newer).encode()

    def overtaken(**kwargs):
        if kwargs["Key"] == key[1]:
            world.s3.objects[key] = body, "2"
        return put(**kwargs)

    monkeypatch.setattr(world.s3, "put_object", overtaken)
    with pytest.raises(RuntimeError, match="provider collection failed"):
        world.run()
    assert world.s3.raw(BASELINE) == body
    assert world.checks[-1]["status"] == "error"
    assert world.rows()["deepseek"]["mtd_cost_usd"] == 0


def test_partial_baseline_is_not_replaced_with_a_reset(world):
    world.run()
    key = "example-bucket", f"example/{BASELINE}"
    raw = b'{"deepseek":{"balance":40,"at":"2027-01-10T08:15:00Z","spent_usd":12}}'
    world.s3.objects[key] = raw, "2"
    with pytest.raises(RuntimeError, match="provider collection failed"):
        world.run()
    assert world.s3.raw(BASELINE) == raw
    assert world.checks[-1]["status"] == "error"


def test_deleted_baseline_does_not_reset_an_already_measured_month(world):
    world.run()
    world.tick()
    world.deepseek = 35
    world.run()
    del world.s3.objects["example-bucket", f"example/{BASELINE}"]
    world.tick()
    with pytest.raises(RuntimeError, match="provider collection failed"):
        world.run()
    assert world.rows()["deepseek"]["mtd_cost_usd"] == 5
    assert world.checks[-1]["status"] == "error"


def test_published_keys_and_rows_keep_the_ledger_document_shape(world):
    world.run()
    world.openrouter, world.deepseek = 17, 27.5
    world.anthropic_fail = True
    world.tick()
    world.run()
    written = world.s3.read("latest.json")
    snapshot = f"snapshots/{world.now.date().isoformat()}/{world.now.time().isoformat()}.json"
    assert world.s3.raw(snapshot) == world.s3.raw(MONTHLY) == world.s3.raw("latest.json")
    fixture = json.loads(Path(__file__).with_name("provider_document.json").read_text(encoding="utf-8"))
    rows = written["providers"]
    # Error locations change with source line numbers, not the document contract.
    assert "HTTPError" in rows[0]["error"]
    rows[0]["error"] = "HTTPError"
    assert written == fixture
    ledger = provider_snapshot(written)
    assert [(row["key"], row["mtd_usd"]) for row in ledger["providers"]] == [
        ("anthropic_api", None), ("openrouter", 3), ("deepseek", 12.5), ("neon", 3.5),
        ("github_org", 0.5), ("github_user", 0.5), ("claude_max", 100),
    ]


def test_neon_month_to_date_keeps_usage_before_a_mid_month_plan_change(world, monkeypatch):
    def history(_api, path, params=None):
        raw = world.neon(path, params)
        if path == "/projects" or params["granularity"] == "daily":
            return raw
        answer = json.loads(raw)
        answer["projects"][0]["periods"][0]["period_start"] = "2027-01-10T00:00:00Z"
        return json.dumps(answer).encode()

    monkeypatch.setattr(neon.Api, "get", history)
    world.run()
    assert world.rows()["neon"]["mtd_cost_usd"] == 3.5


def test_zero_neon_billed_storage_makes_the_expense_unknown(world, monkeypatch):
    def history(_api, path, params=None):
        raw = world.neon(path, params)
        if path == "/projects":
            return raw
        answer = json.loads(raw)
        metrics = answer["projects"][0]["periods"][0]["consumption"][0]["metrics"]
        metrics[:] = [metric for metric in metrics if metric["metric_name"] not in neon.STORAGE_METRICS]
        metrics.extend({"metric_name": name, "value": 0.0} for name in neon.STORAGE_METRICS)
        return json.dumps(answer).encode()

    monkeypatch.setattr(neon.Api, "get", history)
    world.run()
    row = world.rows()["neon"]
    assert row["status"] == "unknown"
    assert row["mtd_cost_usd"] is None
    assert row["detail"] == {}
    assert "NeonError" in row["error"]
    assert world.s3.read("latest.json")["totals"]["incomplete"] is True


def test_reconcile_does_not_read_current_balances_or_replace_live_keys(world):
    world.run()
    previous = world.s3.objects.copy()
    world.requests.clear()
    world.now = NOW.replace(month=2)
    assert world.run(mode="reconcile", period=PERIOD) == {"mode": "reconcile", "period": PERIOD}
    key = "example-bucket", f"example/reconciliation/{PERIOD}.json"
    assert set(world.s3.objects) == {*previous, key}
    assert all(world.s3.objects[path] == value for path, value in previous.items())
    assert all(url.endswith("/cost_report") for url in world.requests)
    saved = world.s3.read(f"reconciliation/{PERIOD}.json")
    assert saved["as_of"] == world.now.isoformat()
    rows = reconciliation_rows(saved, NOW.date().replace(day=1))
    assert rows["anthropic_api"]["actual_final"] == 8
    assert rows["claude_max"]["actual_final"] == 100
    assert rows["deepseek"]["actual_final"] is None
    assert rows["deepseek"]["estimate_usd"] == 0
    assert rows["neon"]["status"] == "unknown"
    assert rows["neon"]["estimate_usd"] == 3.5
