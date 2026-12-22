"""Each test names the production failure it prevents. All names and figures are invented."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import urllib.error
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from email.message import Message
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nousergon_lib import actions_billing

psycopg2 = pytest.importorskip("psycopg2")

NOW = datetime(2030, 3, 4, 12, tzinfo=timezone.utc)
NEWEST, DAY_BEFORE = date(2030, 3, 1), date(2030, 2, 28)  # settled 48 hours after their end
ARGS = ["--org", "example", "--repo", "private-a", "--daily-cap", "100", "--days", "2", "--bucket", "example-bucket",
        "--cadence-minutes", "1440", "--grace-minutes", "120", "--not-counted", "public-b", "--publish"]


def item(day: str, quantity: float, repo: str | None = "private-a", **changes: object) -> dict[str, object]:
    return {"date": f"{day}T00:00:00Z", "product": "actions", "sku": "Actions Linux", "quantity": quantity,
            "unitType": "Minutes", "organizationName": "example", "repositoryName": repo, **changes}


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A throwaway local Postgres: the write rule is SQL, so only a real server can test it."""
    found = sorted(Path("/usr/lib/postgresql").glob("*/bin/pg_ctl")) or [Path(shutil.which("pg_ctl") or "")]
    if not found[-1].is_file():
        assert not os.environ.get("CI"), "CI must run the Postgres tests"
        pytest.skip("no local Postgres")
    root = tmp_path_factory.mktemp("pg")
    ctl = [str(found[-1]), "-D", str(root / "data"), "-w", "-s"]
    subprocess.run([*ctl, "initdb", "-o", "-A trust -U test"], check=True)
    subprocess.run([*ctl, "-l", str(root / "log"), "-o", f"-k {root} -c listen_addresses=''", "start"], check=True)
    yield f"host={root} user=test dbname=postgres"
    subprocess.run([*ctl, "-m", "immediate", "stop"], check=True)


@pytest.fixture
def database_url(server: str) -> str:
    """The server without the table, so no test sees another's rows."""
    with psycopg2.connect(server) as conn, conn.cursor() as cursor:
        cursor.execute("DROP TABLE IF EXISTS actions_minutes_daily")
    conn.close()
    return server


@pytest.fixture
def measured(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Per run, ``{key: (state, detail)}``. ``run_check`` has its own tests; here it checks the keys agree
    and that every ``ok`` is final."""
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    runs: list[dict] = []

    def run_check(_check_id, measure, *, expected, publish, **_):
        found = measure()
        assert all(fact.final_at <= NOW for fact in found)
        facts = {fact.key: (fact.state, fact.detail) for fact in found}
        assert tuple(facts) == expected
        runs.append(facts)
        assert publish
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
            name = {"private-a": "example/private-a", **(names or {})}.get(path.rpartition("/")[2])
            if name is None:
                raise urllib.error.HTTPError(path, 404, "Not Found", Message(), io.BytesIO())
            return {"name": name.rpartition("/")[2], "full_name": name}, ""
        month = f"-{int(path.rpartition('=')[2]):02d}-"
        return {"usageItems": [row for row in rows if month in str(row["date"])]}, ""

    monkeypatch.setattr(actions_billing, "api_json", api)
    return asked


def rows(database_url):
    with psycopg2.connect(database_url) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT day, report FROM actions_minutes_daily ORDER BY day")
        found = dict(cursor.fetchall())
    conn.close()
    return found


def test_a_corrected_total_replaces_the_stored_one_and_a_rerun_changes_nothing(database_url, measured, monkeypatch, capsys):
    asked = fake_github(monkeypatch, [
        item("2030-02-28", 60), item("2030-03-01", 70), item("2030-03-01", 80, "Example/Private-A"),
        item("2030-03-01", 9, "public-b"), item("2030-03-02", 30),
    ])
    monkeypatch.setenv("DATABASE_URL", database_url)
    actions_billing.store(database_url, {NEWEST: {"github_billed_minutes": 149}}, "earlier", datetime(2020, 1, 1, tzinfo=timezone.utc))

    for _ in range(2):  # a rerun writes the same rows
        assert actions_billing.main(ARGS) == 0
        stored = rows(database_url)
        assert set(stored) == {DAY_BEFORE, NEWEST}  # not the day that can still grow
        assert stored[NEWEST] == {
            "day": "2030-03-01", "daily_cap": 100, "github_billed_minutes": 150,
            "github_usage_by_repo_sku": [{"repo": "private-a", "sku": "actions linux", "minutes": "150"}],
        }
    assert asked[:2] == [f"/organizations/example/settings/billing/usage?year=2030&month={month}" for month in (2, 3)]
    assert measured[0] == {
        "day:2030-02-28": ("ok", "60 minutes, cap 100"), "day:2030-03-01": ("attention", "150 minutes, cap 100"),
        "repo:private-a": ("ok", "GitHub knows it by this name"),
        "scope": ("ok", "every repository with minutes from 2030-02-28 to 2030-03-01 is declared"),
    }
    assert "private-a" not in capsys.readouterr().out.lower()


@pytest.mark.parametrize("first_to_commit", ["started-first", "started-second"])
def test_a_paused_run_does_not_put_an_older_report_back(database_url, first_to_commit):
    day = date(2031, 1, 1 if first_to_commit == "started-first" else 2)
    early = actions_billing.database_time(database_url)
    late = actions_billing.database_time(database_url)
    assert early < late
    # Equal totals, so that only the order of the runs decides.
    runs = [({"github_billed_minutes": 70, "daily_cap": cap}, run_id, at)
            for cap, run_id, at in ((100, "early", early), (200, "late", late))]
    if first_to_commit == "started-second":
        runs.reverse()
    refused = [actions_billing.store(database_url, {day: report}, run_id, at) for report, run_id, at in runs]
    assert refused == [{}, {} if first_to_commit == "started-first" else {day: "a run that started later wrote this row"}]
    assert rows(database_url)[day]["daily_cap"] == 200


def test_a_day_whose_row_was_refused_is_not_healthy(database_url, measured, monkeypatch):
    """A row dated in the future would otherwise refuse every write while the check stays ok."""
    fake_github(monkeypatch, [item("2030-02-28", 60), item("2030-03-01", 70)])
    monkeypatch.setenv("DATABASE_URL", database_url)
    actions_billing.store(database_url, {NEWEST: {}}, "future", datetime(2999, 1, 1, tzinfo=timezone.utc))
    actions_billing.main(ARGS)
    assert (measured[-1]["day:2030-02-28"][0], measured[-1]["day:2030-03-01"]) == (
        "ok", ("unknown", "not stored, a run that started later wrote this row; 70 minutes, cap 100"))


def test_a_stored_total_is_never_lowered_whatever_was_left_out(database_url, measured, monkeypatch):
    both = [item("2030-02-28", 60), item("2030-03-01", 30), item("2030-03-01", 90, "private-c")]
    renamed = [*both[:2], item("2030-03-01", 40, "private-c"), item("2030-03-01", 50, "private-d")]
    c, d = {"private-c": "example/private-c"}, {"private-c": "example/private-d", "private-d": "example/private-d"}
    monkeypatch.setenv("DATABASE_URL", database_url)

    def grade(usage, names, *args):
        fake_github(monkeypatch, usage, names)
        actions_billing.main([*ARGS, *args])
        return measured[-1]["day:2030-03-01"]

    assert grade(both, c, "--repo", "private-x")[0] == "unknown"
    assert rows(database_url) == {}  # nor is a partial total the first one stored
    assert grade(both, c, "--repo", "private-c") == ("attention", "120 minutes, cap 100")
    good = rows(database_url)
    assert good[NEWEST]["github_billed_minutes"] == 120

    for usage, names, args in ((both, c, ["--repo", "private-x"]), (renamed, d, ["--repo", "private-c"])):
        state, detail = grade(usage, names, *args)
        assert (state, detail.partition(";")[0]) == ("unknown", "a counted repository was not confirmed")
        assert rows(database_url) == good

    for usage, names, args, total in (
        (renamed, d, ["--repo", "private-d"], 80),  # the operator switches to the new name
        (renamed, d, ["--repo", "private-d", "--not-counted", "private-c"], 80),
        (both, c, ["--not-counted", "private-c"], 30),  # a shortened list
        (both[:2], c, ["--repo", "private-c"], 30),  # a partial answer
    ):
        assert grade(usage, names, *args) == (
            "unknown", f"not stored, the new total is lower than the stored 120; {total} minutes, cap 100")
        assert measured[-1]["scope"][0] != "ok"
        assert rows(database_url)[NEWEST] == good[NEWEST]


def test_the_database_time_is_noted_before_github_is_read(monkeypatch, measured):
    order = []
    fake_github(monkeypatch, SETTLED)
    api = actions_billing.api_json
    monkeypatch.setattr(actions_billing, "api_json", lambda *a: order.append("github") or api(*a))
    monkeypatch.setattr(actions_billing, "database_time", lambda _url: order.append("clock") or NOW)
    monkeypatch.setattr(actions_billing, "store", lambda *a: order.append("store") or {})
    monkeypatch.setenv("DATABASE_URL", "unused")
    actions_billing.main(ARGS)
    assert order == ["clock", "github", "github", "github", "store"]  # two months, one repository


def test_a_direct_run_touches_neither_the_database_nor_the_record(monkeypatch, capsys):
    now = datetime.now(timezone.utc)
    settled = [(now - timedelta(hours=48)).date() - timedelta(days=back) for back in (1, 2)]
    fake_github(monkeypatch, [item(str(day), 1) for day in settled])
    monkeypatch.setenv("GITHUB_BILLING_TOKEN", "t")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr("boto3.client", lambda *_: pytest.fail("opened S3"))
    assert actions_billing.main([arg for arg in ARGS if arg != "--publish"]) == 1
    assert '"status": "ok"' in capsys.readouterr().out


SETTLED = [item("2030-02-28", 60), item("2030-03-01", 70)]


def run(monkeypatch, measured, rows, *args, names=None):
    """Measure with a stubbed database; ``({key: (state, detail)}, stored days)``."""
    stored: list[date] = []
    fake_github(monkeypatch, rows, names)
    monkeypatch.setattr(actions_billing, "database_time", lambda _url: NOW)
    monkeypatch.setattr(actions_billing, "store", lambda _url, reports, *_: stored.extend(reports) or {})
    monkeypatch.setenv("DATABASE_URL", "unused")
    actions_billing.main([*ARGS, *args])
    return measured[-1], stored


def test_every_day_of_the_window_is_graded_after_an_outage(monkeypatch, measured):
    facts, _ = run(monkeypatch, measured, [item("2030-02-27", 500), *SETTLED], "--days", "3")
    assert facts["day:2030-02-27"][0] == "attention"
    facts, _ = run(monkeypatch, measured, SETTLED, "--days", "3")
    assert (facts["day:2030-02-27"][0], facts["scope"][0]) == ("unknown", "unknown")


def test_storage_does_not_make_a_missing_day_measured(monkeypatch, measured):
    storage = item("2030-03-01", 3.5, None, sku="Actions storage", unitType="GigabyteHours")
    facts, stored = run(monkeypatch, measured, [SETTLED[0], storage])
    assert stored == [DAY_BEFORE]
    assert facts["day:2030-03-01"][0] == "unknown"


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
def test_a_day_that_can_still_grow_is_neither_graded_nor_stored(monkeypatch, measured, now, newest):
    monkeypatch.setattr(f"{__name__}.NOW", now)
    facts, stored = run(monkeypatch, measured, [item("2030-02-27", 50), *SETTLED, item("2030-03-02", 500), item("2030-03-03", -1),
                                                  item("2030-03-03", 5, "new-one")])
    assert [key for key in facts if key.startswith("day:")][-1] == f"day:{newest}"
    assert max(stored) == date.fromisoformat(newest)
    assert facts["scope"][0] == "ok"


@settings(deadline=None)  # a slow CI runner is not a failure
@given(st.lists(st.integers(0, 200), max_size=4), st.integers(0, 2), st.integers(1, 400))
def test_no_unusable_line_or_empty_day_is_healthy_and_none_hides_a_breach(minutes, unusable, cap):
    usage = actions_billing.DayUsage()
    for index, used in enumerate(minutes):
        usage.minutes["private-a", f"sku-{index}"] += used
    usage.unusable += ["a bad line"] * unusable
    state, detail = actions_billing.grade_day(usage, cap)
    assert (state == "ok") == (not unusable and bool(minutes) and sum(minutes) <= cap)
    assert (state == "attention") == (not unusable and sum(minutes) > cap)
    if unusable:
        assert f"at least {sum(minutes):,} minutes counted" in detail


@pytest.mark.parametrize("bad", [
    pytest.param({"repositoryName": None}, id="unattributed-minutes-are-dropped"),
    pytest.param({"repositoryName": "other-org/private-a"}, id="another-owner-s-repository-is-counted-as-ours"),
    pytest.param({"repositoryName": "/private-a"}, id="a-name-with-an-empty-owner-is-counted-as-ours"),
    pytest.param({"repositoryName": "example/private-a/x"}, id="a-longer-path-is-counted-by-one-part"),
    pytest.param({"product": "acti\x00ons"}, id="a-damaged-product-is-taken-for-another-product"),
    pytest.param({"product": "act"}, id="minutes-under-an-unknown-product-are-dropped"),
    pytest.param({"unitType": ""}, id="a-line-without-a-unit-is-dropped"),
    pytest.param({"product": ""}, id="a-line-without-a-product-is-dropped"),
    pytest.param({"quantity": -40}, id="negative-minutes-cancel-real-usage"),
    pytest.param({"quantity": 1.5}, id="fractional-minutes-are-truncated"),
    pytest.param({"unitType": "Seconds"}, id="a-changed-unit-is-dropped"),
    pytest.param({"sku": ""}, id="minutes-without-a-sku-are-stored"),
])
def test_a_line_that_cannot_be_counted_makes_its_day_unknown_and_keeps_the_stored_total(bad, monkeypatch, measured):
    facts, stored = run(monkeypatch, measured, [*SETTLED, item("2030-03-01", 5) | bad])
    assert (facts["day:2030-03-01"][0], stored) == ("unknown", [DAY_BEFORE])
    assert facts["day:2030-03-01"][1].endswith("at least 70 minutes counted, cap 100")


def test_a_counted_repo_is_healthy_only_when_github_confirms_it(monkeypatch, measured):
    facts, _ = run(monkeypatch, measured, SETTLED, "--repo", "Example/quiet", names={"quiet": "Example/quiet"})
    assert facts["repo:quiet"] == ("ok", "GitHub knows it by this name")
    # Renamed or moved to another owner (GitHub redirects both), then deleted or mistyped.
    for names in ({"quiet": "example/new-name"}, {"quiet": "elsewhere/quiet"}, {}):
        facts, _ = run(monkeypatch, measured, SETTLED, "--repo", "quiet", names=names)
        assert facts["repo:quiet"][0] == "unknown"
    facts, _ = run(monkeypatch, measured, SETTLED, "--repo", "example/PRIVATE-A")
    assert [key for key in facts if key.startswith("repo:")] == ["repo:private-a"]


@pytest.mark.parametrize("bad", [["--repo", "rejected-value/x"], ["--repo", "/rejected-value"], ["--not-counted", "example/rejected-value/"], ["--days", "rejected-value"], ["--repo", "public-b"]])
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
    monkeypatch.setattr(actions_billing, "database_time", lambda _url: NOW)
    monkeypatch.setenv("DATABASE_URL", "unused")
    with pytest.raises(ValueError, match="outside the month asked for"):
        actions_billing.main(ARGS)


def test_a_denied_read_leaves_every_key_unknown(monkeypatch, measured):
    def denied(_method, path, _token):
        raise urllib.error.HTTPError(path, 403, "Forbidden", Message(), io.BytesIO())

    monkeypatch.setattr(actions_billing, "api_json", denied)
    monkeypatch.setattr(actions_billing, "database_time", lambda _url: NOW)
    monkeypatch.setattr(actions_billing, "store", lambda *_: pytest.fail("stored"))
    monkeypatch.setenv("DATABASE_URL", "unused")
    actions_billing.main(ARGS)
    assert set(measured[0].values()) == {("unknown", "GitHub billing usage answered HTTP 403")}


def test_a_database_failure_reaches_the_check_without_its_host(monkeypatch, capsys):
    published = {}
    monkeypatch.setattr("nousergon_lib.run_check.emit", lambda record, **_: published.update(record))
    fake_github(monkeypatch, [])
    monkeypatch.setenv("GITHUB_BILLING_TOKEN", "t")
    monkeypatch.setenv("DATABASE_URL", "host=/example.invalid user=u")
    assert actions_billing.main(ARGS) == 1
    assert "OperationalError" in published["summary"]
    assert "example.invalid" not in published["summary"] + capsys.readouterr().out
