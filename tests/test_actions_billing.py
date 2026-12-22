"""Each test names the production failure it prevents. All names and figures are invented."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import urllib.error
from collections.abc import Iterator
from datetime import date, datetime, timezone
from email.message import Message
from pathlib import Path

import pytest

from nousergon_lib import actions_billing

psycopg2 = pytest.importorskip("psycopg2")

NOW = datetime(2030, 3, 4, 12, tzinfo=timezone.utc)
NEWEST, DAY_BEFORE = date(2030, 3, 1), date(2030, 2, 28)  # settled 48 hours after their end
ARGS = ["--org", "example", "--repo", "private-a", "--daily-cap", "100", "--days", "2", "--bucket", "example-bucket",
        "--not-counted", "public-b"]


def item(day: str, quantity: float, repo: str | None = "private-a", **changes: object) -> dict[str, object]:
    return {"date": f"{day}T00:00:00Z", "product": "actions", "sku": "Actions Linux", "quantity": quantity,
            "unitType": "Minutes", "organizationName": "example", "repositoryName": repo, **changes}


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
def measured(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Per run, ``{key: (state, detail)}``. ``run_check`` has its own tests; here it checks the keys agree
    and that every ``ok`` is final."""
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    runs: list[dict] = []

    def run_check(_check_id, measure, *, expected, **_):
        found = measure()
        assert all(fact.final_at <= NOW for fact in found)
        facts = {fact.key: (fact.state, fact.detail) for fact in found}
        assert sorted(facts) == sorted(expected)
        runs.append(facts)
        return 0

    monkeypatch.setattr(actions_billing, "datetime", Clock)
    monkeypatch.setattr(actions_billing, "run_check", run_check)
    monkeypatch.setenv("GITHUB_BILLING_TOKEN", "t")
    return runs


def fake_github(monkeypatch: pytest.MonkeyPatch, rows: list[dict], names: dict[str, str] | None = None) -> list[str]:
    """GitHub's two endpoints: usage filtered by month, and a repository by its current full name or 404."""
    asked: list[str] = []

    def api(_method, path, _token):
        asked.append(path)
        if path.startswith("/repos/"):
            name = (names or {}).get(path.rpartition("/")[2])
            if name is None:
                raise urllib.error.HTTPError(path, 404, "Not Found", Message(), io.BytesIO())
            return {"name": name.rpartition("/")[2], "full_name": name}, ""
        month = f"-{int(path.rpartition('=')[2]):02d}-"
        return {"usageItems": [row for row in rows if month in str(row["date"])]}, ""

    monkeypatch.setattr(actions_billing, "api_json", api)
    return asked


def test_a_run_keeps_fields_another_writer_stored(database_url, measured, monkeypatch, capsys):
    asked = fake_github(monkeypatch, [
        item("2030-02-28", 60), item("2030-03-01", 70), item("2030-03-01", 80, "Example/Private-A"),
        item("2030-03-01", 9, "public-b"), item("2030-03-02", 30),
    ])
    monkeypatch.setenv("DATABASE_URL", database_url)
    earlier = {"github_billed_minutes": None, "lines_of_code": {"private-a": 5}}
    actions_billing.store(database_url, {NEWEST: earlier}, "other-writer", NOW)

    for _ in range(2):  # a rerun writes the same rows
        assert actions_billing.main(ARGS) == 0
        with psycopg2.connect(database_url) as conn, conn.cursor() as cursor:
            cursor.execute("SELECT day, report FROM gha_billing_daily ORDER BY day")
            rows = dict(cursor.fetchall())
        conn.close()
        assert set(rows) == {DAY_BEFORE, NEWEST}  # neither an unreported day nor one that can still grow
        assert rows[NEWEST] == {
            "day": "2030-03-01", "daily_cap": 100, "github_billed_minutes": 150, "lines_of_code": {"private-a": 5},
            "github_usage_by_repo_sku": [{"repo": "private-a", "sku": "actions linux", "minutes": "150"}],
        }
    assert asked[:2] == [f"/organizations/example/settings/billing/usage?year=2030&month={month}" for month in (2, 3)]
    assert measured[0] == {
        "day:2030-02-28": ("ok", "60 minutes, cap 100"), "day:2030-03-01": ("attention", "150 minutes, cap 100"),
        "repo:private-a": ("ok", "had minutes on 2030-03-01"),
        "scope": ("ok", "every repository with minutes up to 2030-03-01 is declared"),
    }
    assert "private-a" not in capsys.readouterr().out.lower()


SETTLED = [item("2030-02-28", 60), item("2030-03-01", 70)]


def run(monkeypatch, measured, rows, *args, names=None):
    """Measure with a stubbed database; ``({key: (state, detail)}, stored days)``."""
    stored: list[date] = []
    fake_github(monkeypatch, rows, names)
    monkeypatch.setattr(actions_billing, "store", lambda _url, reports, *_: stored.extend(reports))
    monkeypatch.setenv("DATABASE_URL", "unused")
    actions_billing.main([*ARGS, *args])
    return measured[-1], stored


def test_every_day_of_the_window_is_graded_after_an_outage(monkeypatch, measured):
    facts, _ = run(monkeypatch, measured, [item("2030-02-27", 500), *SETTLED], "--days", "3")
    assert facts["day:2030-02-27"][0] == "attention"
    facts, _ = run(monkeypatch, measured, SETTLED, "--days", "3")
    assert facts["day:2030-02-27"][0] == "unknown"


def test_storage_does_not_make_a_missing_day_measured(monkeypatch, measured):
    storage = item("2030-03-01", 3.5, None, sku="Actions storage", unitType="GigabyteHours")
    facts, stored = run(monkeypatch, measured, [SETTLED[0], storage])
    assert stored == [DAY_BEFORE]
    assert (facts["day:2030-03-01"][0], facts["repo:private-a"][0]) == ("unknown", "unknown")


def test_a_new_repository_with_minutes_is_not_left_out_silently(monkeypatch, measured):
    facts, _ = run(monkeypatch, measured, [*SETTLED, item("2030-03-01", 5, "new-one"), item("2030-03-01", 5, "Public-B")])
    assert facts["scope"][0] == "attention"
    assert facts["scope"][1].endswith(": new-one")


def test_an_explicit_zero_is_measured(monkeypatch, measured):
    facts, stored = run(monkeypatch, measured, [SETTLED[0], item("2030-03-01", 0)])
    assert facts["day:2030-03-01"] == ("ok", "0 minutes, cap 100")
    assert stored == [DAY_BEFORE, NEWEST]


@pytest.mark.parametrize("now, newest", [
    (datetime(2030, 3, 3, 23, 59, tzinfo=timezone.utc), "2030-02-28"), (datetime(2030, 3, 4, tzinfo=timezone.utc), "2030-03-01"),
])
def test_a_partial_day_is_neither_graded_nor_stored(monkeypatch, measured, now, newest):
    monkeypatch.setattr(f"{__name__}.NOW", now)
    facts, stored = run(monkeypatch, measured, [item("2030-02-27", 50), *SETTLED, item("2030-03-02", 3)])
    assert [key for key in facts if key.startswith("day:")][-1] == f"day:{newest}"
    assert max(stored) == date.fromisoformat(newest)


def test_an_unsettled_day_already_over_the_cap_does_not_wait_to_settle(monkeypatch, measured):
    facts, stored = run(monkeypatch, measured, [*SETTLED, item("2030-03-03", 101)])
    assert facts["day:2030-03-03"] == ("attention", "already 101 minutes, cap 100")
    assert "day:2030-03-02" not in facts
    assert stored == [DAY_BEFORE, NEWEST]


def test_an_unsettled_day_that_cannot_be_judged_claims_no_health(monkeypatch, measured, capsys):
    facts, _ = run(monkeypatch, measured, [*SETTLED, item("2030-03-02", 5), item("2030-03-03", 5), item("2030-03-03", -1)])
    assert [key for key in facts if key.startswith("day:")] == ["day:2030-02-28", "day:2030-03-01"]
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{"component"')]
    assert [line["uncountable_unsettled_days"] for line in lines if line["step"] == "read"] == [1]


@pytest.mark.parametrize("bad", [
    pytest.param({"repositoryName": None}, id="unattributed-minutes-are-dropped"),
    pytest.param({"repositoryName": "other-org/private-a"}, id="another-owner-s-repository-is-counted-as-ours"),
    pytest.param({"product": ""}, id="a-line-without-a-product-is-dropped"),
    pytest.param({"quantity": -40}, id="negative-minutes-cancel-real-usage"),
    pytest.param({"quantity": 1.5}, id="fractional-minutes-are-truncated"),
    pytest.param({"unitType": "Seconds"}, id="a-changed-unit-is-dropped"),
    pytest.param({"sku": ""}, id="minutes-without-a-sku-are-stored"),
])
def test_a_line_that_cannot_be_counted_makes_its_day_unknown_and_keeps_the_stored_total(bad, monkeypatch, measured):
    facts, stored = run(monkeypatch, measured, [*SETTLED, item("2030-03-01", 5) | bad])
    assert (facts["day:2030-03-01"][0], stored) == ("unknown", [DAY_BEFORE])


def test_a_counted_repo_without_minutes_is_healthy_only_when_github_confirms_it(monkeypatch, measured):
    facts, _ = run(monkeypatch, measured, SETTLED, "--repo", "Example/quiet", names={"quiet": "Example/quiet"})
    assert facts["repo:quiet"] == ("ok", "idle on 2030-03-01")
    # Renamed or moved to another owner (GitHub redirects both), then deleted or mistyped.
    for names in ({"quiet": "example/new-name"}, {"quiet": "elsewhere/quiet"}, {}):
        facts, _ = run(monkeypatch, measured, SETTLED, "--repo", "quiet", names=names)
        assert facts["repo:quiet"][0] == "unknown"
    facts, _ = run(monkeypatch, measured, SETTLED, "--repo", "example/PRIVATE-A")
    assert [key for key in facts if key.startswith("repo:")] == ["repo:private-a"]


@pytest.mark.parametrize("bad", [["--repo", "rejected-value/x"], ["--days", "rejected-value"], ["--repo", "public-b"]])
def test_refused_arguments_are_not_echoed(bad, capsys):
    with pytest.raises(SystemExit) as refused:
        actions_billing.main([*ARGS, *bad])
    assert refused.value.code == 2
    assert "rejected-value" not in capsys.readouterr().err


@pytest.mark.parametrize("bad", [
    {"quantity": True}, {"quantity": "5"}, {"quantity": float("nan")}, {"date": "2030-03-01x00:00Z"},
])
def test_a_value_of_the_wrong_type_is_not_coerced_into_minutes(bad, monkeypatch, measured):
    with pytest.raises(ValueError, match="usageItems"):
        run(monkeypatch, measured, [*SETTLED, item("2030-03-01", 5) | bad])

@pytest.mark.parametrize("text", [
    "2030-03-01T00:00:00Z?", "2030-03-01T00:00:00+09:00", "2030-03-01x00:00Z", "2030-03-01T00:00Z", "2030-03-01T00:00:00",
    "2030-W09-5", "20300301", "2030-3-1", "2030-02-30", "2030-03-01T25:00:00Z", "2030-03-01\n", "",
])
def test_a_date_in_an_undocumented_form_is_not_read_as_some_day(text):
    line = item("2030-03-01", 5)
    assert actions_billing.UsageItem.model_validate(line).day == NEWEST
    assert actions_billing.UsageItem.model_validate(line | {"date": "2030-03-01"}).day == NEWEST
    with pytest.raises(ValueError, match="date"):
        actions_billing.UsageItem.model_validate(line | {"date": text})



def test_a_report_that_ignores_the_month_filter_is_not_counted_twice(monkeypatch, measured):
    monkeypatch.setattr(actions_billing, "api_json", lambda *_: ({"usageItems": SETTLED}, ""))
    with pytest.raises(ValueError, match="outside the days asked for"):
        actions_billing.main(ARGS)


def test_a_denied_read_leaves_every_key_unknown(monkeypatch, measured):
    def denied(_method, path, _token):
        raise urllib.error.HTTPError(path, 403, "Forbidden", Message(), io.BytesIO())

    monkeypatch.setattr(actions_billing, "api_json", denied)
    actions_billing.main(ARGS)
    assert set(measured[0].values()) == {("unknown", "GitHub billing usage answered HTTP 403")}


def test_a_database_failure_reaches_the_check_without_its_host(monkeypatch, capsys):
    published = {}
    monkeypatch.setattr("nousergon_lib.run_check.build", lambda **record: published.update(record) or {})
    fake_github(monkeypatch, [])
    monkeypatch.setenv("GITHUB_BILLING_TOKEN", "t")
    monkeypatch.setenv("DATABASE_URL", "host=/example.invalid user=u")
    assert actions_billing.main(ARGS) == 1
    assert "OperationalError" in published["summary"]
    assert "example.invalid" not in published["summary"] + capsys.readouterr().out
