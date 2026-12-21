"""Each test names the production failure it prevents. All names and figures are invented."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import urllib.error
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from email.message import Message
from pathlib import Path

import pytest

from nousergon_lib import actions_billing, fleet_check_result

psycopg2 = pytest.importorskip("psycopg2")

NOW = datetime(2030, 3, 2, 12, tzinfo=timezone.utc)
YESTERDAY, DAY_BEFORE = date(2030, 3, 1), date(2030, 2, 28)
ARGS = ["--org", "example", "--repo", "private-a", "--daily-cap", "100"]


def item(day: str, quantity: float, repo: str = "private-a", **changes: object) -> dict[str, object]:
    return {"date": f"{day}T00:00:00Z", "product": "actions", "sku": "Actions Linux", "quantity": quantity,
            "unitType": "Minutes", "pricePerUnit": 1, "grossAmount": 1, "discountAmount": 1, "netAmount": 0,
            "organizationName": "example", "repositoryName": repo, **changes}


@pytest.fixture(scope="module")
def database_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A throwaway local Postgres: the merge rule is SQL, so only a real server can test it."""
    found = sorted(Path("/usr/lib/postgresql").glob("*/bin/pg_ctl")) or [Path(shutil.which("pg_ctl") or "")]
    if not found[-1].is_file():
        assert not os.environ.get("CI"), "CI must run the Postgres merge test"
        pytest.skip("no local Postgres")
    root = tmp_path_factory.mktemp("pg")
    ctl = [str(found[-1]), "-D", str(root / "data"), "-w", "-s"]
    subprocess.run([*ctl, "initdb", "-o", "-A trust -U test"], check=True)
    subprocess.run([*ctl, "-l", str(root / "log"), "-o", f"-k {root} -c listen_addresses=''", "start"], check=True)
    yield f"host={root} user=test dbname=postgres"
    subprocess.run([*ctl, "-m", "immediate", "stop"], check=True)


@pytest.fixture
def published(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    sent: list[dict] = []
    monkeypatch.setattr(actions_billing, "datetime", Clock)
    monkeypatch.setattr(fleet_check_result, "emit", lambda envelope, **_: sent.append(envelope))
    monkeypatch.setenv("GITHUB_BILLING_TOKEN", "t")
    return sent


def test_a_run_keeps_fields_another_writer_stored_and_ignores_an_older_run(
    database_url, published, monkeypatch, capsys
):
    usage = {2: [item("2030-02-28", 60)], 3: [item("2030-03-01", 70), item("2030-03-01", 80, "Example/Private-A"),
                                              item("2030-03-01", 9, "public-b")]}
    asked: list[str] = []

    def api(method, path, token):
        asked.append(path)
        return {"usageItems": usage[int(path.rpartition("=")[2])]}, ""

    monkeypatch.setattr(actions_billing, "api_json", api)
    monkeypatch.setenv("DATABASE_URL", database_url)
    earlier = {"github_billed_minutes": None, "lines_of_code": {"private-a": 5}}
    actions_billing.store(database_url, {YESTERDAY: earlier}, "other-writer", NOW - timedelta(hours=1))

    assert actions_billing.main(ARGS) == 0
    actions_billing.store(database_url, {YESTERDAY: {"github_billed_minutes": 1}}, "late", NOW - timedelta(hours=1))

    with psycopg2.connect(database_url) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT day, report FROM gha_billing_daily ORDER BY day")
        rows = dict(cursor.fetchall())
    conn.close()
    assert set(rows) == {DAY_BEFORE, YESTERDAY}  # a day GitHub does not report gets no row, never a zero
    assert rows[YESTERDAY] == {
        "day": "2030-03-01", "daily_cap": 100, "github_billed_minutes": 150, "lines_of_code": {"private-a": 5},
        "github_usage_by_repo_sku": [{"repo": "private-a", "sku": "actions linux", "minutes": "150"}],
    }
    assert asked == [f"/organizations/example/settings/billing/usage?year=2030&month={month}" for month in (2, 3)]
    assert published[0]["status"] == "attention"
    assert published[0]["findings"] == [{"key": "over-cap:2030-03-01", "detail": "150 minutes, cap 100"}]
    assert json.loads(capsys.readouterr().out.splitlines()[0])["uncounted_repos"] == ["public-b"]


def test_a_missing_day_or_fractional_minute_is_never_graded_healthy():
    def graded(*rows):
        items = actions_billing.UsageReport.model_validate({"usageItems": rows}).items
        return actions_billing.grade(actions_billing.daily_minutes(items, ["private-a"])[0], 100, NOW)[0]

    settled = [item("2030-02-28", 60), item("2030-03-01", 70)]
    assert graded(*settled) == "ok"
    assert graded(*settled, item("2030-03-02", 51)) == "attention"  # half the day gone: on pace for 102
    assert graded(settled[0], item("2030-03-01", 3.5, unitType="GigabyteHours")) == "error"
    with pytest.raises(actions_billing.BillingError):
        graded(*settled, item("2030-03-02", 1.5))


def test_month_spend_excludes_last_month_and_an_empty_report_is_unknown_not_free():
    rows = [item("2030-02-28", 1, netAmount=9), item("2030-03-01", 1, "public-b", product="copilot", netAmount=0.5),
            item("2030-03-02", 1, netAmount=0.25)]
    items = actions_billing.UsageReport.model_validate({"usageItems": rows}).items
    assert actions_billing.month_spend(items, NOW.date()) == (0.75, YESTERDAY)
    assert actions_billing.month_spend(items[:1], NOW.date()) is None


def test_a_denied_read_or_a_database_failure_is_an_error_and_leaks_no_host(published, monkeypatch, capsys):
    def denied(method, path, token):
        raise urllib.error.HTTPError(path, 403, "Forbidden", Message(), io.BytesIO())

    monkeypatch.setattr(actions_billing, "api_json", denied)
    assert actions_billing.main(ARGS) == 1
    monkeypatch.setattr(actions_billing, "api_json", lambda *_: ({"usageItems": [item("2030-03-01", 1)]}, ""))
    monkeypatch.setenv("DATABASE_URL", "host=/nonexistent-db-host user=u")
    assert actions_billing.main(ARGS) == 1
    assert [check["status"] for check in published] == ["error", "error"]
    assert "HTTP 403" in published[0]["summary"]
    assert "OperationalError" in published[1]["summary"]
    assert "nonexistent-db-host" not in capsys.readouterr().out + json.dumps(published)
