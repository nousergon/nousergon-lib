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
ARGS = ["--org", "example", "--repo", "private-a", "--daily-cap", "100", "--days", "2"]


def item(day: str, quantity: float, repo: str | None = "private-a", **changes: object) -> dict[str, object]:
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
    monkeypatch.setattr(fleet_check_result, "emit", lambda envelope, **_: sent.append(envelope) or "uri")
    monkeypatch.setenv("GITHUB_BILLING_TOKEN", "t")
    return sent


def fake_github(monkeypatch: pytest.MonkeyPatch, rows: list[dict], names: dict[str, str] | None = None) -> list[str]:
    """GitHub's two endpoints: usage filtered by month, and a repository by its current name or 404."""
    asked: list[str] = []

    def api(_method, path, _token):
        asked.append(path)
        if path.startswith("/repos/"):
            name = (names or {}).get(path.rpartition("/")[2])
            if name is None:
                raise urllib.error.HTTPError(path, 404, "Not Found", Message(), io.BytesIO())
            return {"name": name, "full_name": f"example/{name}"}, ""
        month = f"-{int(path.rpartition('=')[2]):02d}-"
        return {"usageItems": [row for row in rows if month in str(row["date"])]}, ""

    monkeypatch.setattr(actions_billing, "api_json", api)
    return asked


def keys(check: dict) -> list[str]:
    return [finding["key"] for finding in check["findings"]]


def test_a_run_keeps_fields_another_writer_stored_and_ignores_an_older_run(
    database_url, published, monkeypatch, capsys
):
    asked = fake_github(monkeypatch, [
        item("2030-02-28", 60), item("2030-03-01", 70), item("2030-03-01", 80, "Example/Private-A"),
        item("2030-03-01", 9, "public-b"),
    ])
    monkeypatch.setenv("DATABASE_URL", database_url)
    earlier = {"github_billed_minutes": None, "lines_of_code": {"private-a": 5}}
    actions_billing.store(database_url, {YESTERDAY: earlier}, "other-writer", NOW - timedelta(hours=1))

    assert actions_billing.main(ARGS) == 0
    late = {YESTERDAY: {"github_billed_minutes": 1}}
    assert actions_billing.store(database_url, late, "late", NOW - timedelta(hours=1)) == [YESTERDAY]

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
    assert "not counted: public-b" in published[0]["summary"]
    assert '"stored": 2, "skipped_days": []' in capsys.readouterr().out


SETTLED = [item("2030-02-28", 60), item("2030-03-01", 70)]


def run(monkeypatch, published, rows, *args, names=None, skipped=()):
    """Run the command with a stubbed database; ``(exit status, stored days, check)``."""
    stored: list[date] = []
    fake_github(monkeypatch, rows, names)
    monkeypatch.setattr(actions_billing, "store", lambda _url, reports, *_: stored.extend(reports) or list(skipped))
    monkeypatch.setenv("DATABASE_URL", "unused")
    return actions_billing.main([*ARGS, *args]), stored, published[-1]


def test_a_gap_or_over_cap_day_early_in_the_window_is_graded_after_an_outage(monkeypatch, published):
    status, _, check = run(monkeypatch, published, [item("2030-02-27", 500), *SETTLED], "--days", "3")
    assert (status, check["status"], keys(check)) == (0, "attention", ["over-cap:2030-02-27"])
    status, _, check = run(monkeypatch, published, SETTLED, "--days", "3")
    assert (status, check["status"], keys(check)) == (1, "error", ["unknown:2030-02-27"])


def test_storage_does_not_make_a_missing_day_measured(monkeypatch, published):
    storage = item("2030-03-01", 3.5, None, sku="Actions storage", unitType="GigabyteHours")
    status, stored, check = run(monkeypatch, published, [SETTLED[0], storage])
    assert (status, stored, keys(check)) == (1, [DAY_BEFORE], ["unknown:2030-03-01"])


def test_minutes_just_after_midnight_do_not_page_as_an_over_cap_pace(monkeypatch, published):
    _, _, check = run(monkeypatch, published, [*SETTLED, item("2030-03-02", 51)])
    assert (check["status"], keys(check)) == ("attention", ["pace:2030-03-02"])  # noon: on pace for 102
    monkeypatch.setattr(f"{__name__}.NOW", NOW.replace(hour=0, minute=5))
    _, _, check = run(monkeypatch, published, [*SETTLED, item("2030-03-02", 20)])
    assert (check["status"], keys(check)) == ("ok", [])


@pytest.mark.parametrize("bad", [
    pytest.param({"repositoryName": None}, id="unattributed-minutes-are-dropped"),
    pytest.param({"product": ""}, id="a-line-without-a-product-is-dropped"),
    pytest.param({"quantity": -40}, id="negative-minutes-cancel-real-usage"),
    pytest.param({"quantity": 1.5}, id="fractional-minutes-are-truncated"),
    pytest.param({"unitType": "Seconds"}, id="a-changed-unit-is-dropped"),
    pytest.param({"sku": ""}, id="minutes-without-a-sku-are-stored"),
])
def test_a_line_that_cannot_be_counted_is_an_error_and_keeps_the_stored_total(bad, monkeypatch, published):
    rows = [*SETTLED, item("2030-03-01", 5) | bad]
    status, stored, check = run(monkeypatch, published, rows)
    assert (status, check["status"]) == (1, "error")
    assert stored == [DAY_BEFORE]
    assert keys(check) == ["invalid:2030-03-01"]


def test_a_counted_repo_without_minutes_is_healthy_only_when_github_confirms_it(monkeypatch, published):
    status, _, check = run(monkeypatch, published, SETTLED, "--repo", "Example/quiet", names={"quiet": "quiet"})
    assert (status, check["status"]) == (0, "ok")
    assert "idle yesterday: quiet" in check["summary"]
    for names in ({"quiet": "new-name"}, {}):  # renamed (GitHub redirects), then deleted or mistyped
        status, _, check = run(monkeypatch, published, SETTLED, "--repo", "quiet", names=names)
        assert (status, check["status"], keys(check)) == (1, "error", ["repo:quiet"])
    status, _, check = run(monkeypatch, published, SETTLED, "--repo", "example/PRIVATE-A")
    assert (status, check["status"]) == (0, "ok")
    with pytest.raises(SystemExit):
        actions_billing.main([*ARGS, "--repo", "other-org/private-a"])


def test_a_figure_that_was_not_stored_or_published_is_not_a_success(monkeypatch, published):
    status, _, check = run(monkeypatch, published, SETTLED, skipped=[YESTERDAY])
    assert (status, check["status"], keys(check)) == (1, "error", ["not-stored:2030-03-01"])
    monkeypatch.setattr(fleet_check_result, "emit", lambda envelope, **_: published.append(envelope))
    status, _, check = run(monkeypatch, published, SETTLED)
    assert (status, check["status"]) == (1, "ok")


def test_a_report_that_ignores_the_month_filter_is_not_counted_twice(monkeypatch, published):
    monkeypatch.setattr(actions_billing, "api_json", lambda *_: ({"usageItems": SETTLED}, ""))
    assert actions_billing.main(ARGS) == 1
    assert "outside the month" in published[0]["summary"]


def test_a_denied_read_or_a_database_failure_is_an_error_and_leaks_no_host(published, monkeypatch, capsys):
    def denied(method, path, token):
        raise urllib.error.HTTPError(path, 403, "Forbidden", Message(), io.BytesIO())

    monkeypatch.setattr(actions_billing, "api_json", denied)
    assert actions_billing.main(ARGS) == 1
    fake_github(monkeypatch, SETTLED)
    monkeypatch.setenv("DATABASE_URL", "host=/nonexistent-db-host user=u")
    assert actions_billing.main(ARGS) == 1
    assert [check["status"] for check in published] == ["error", "error"]
    assert "HTTP 403" in published[0]["summary"]
    assert "OperationalError" in published[1]["summary"]
    assert "nonexistent-db-host" not in capsys.readouterr().out + json.dumps(published)
