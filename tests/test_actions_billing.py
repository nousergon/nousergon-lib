"""Each test names the production failure it prevents. All names and figures are invented."""

from __future__ import annotations

import io
import json
import urllib.error
from datetime import date, datetime, timedelta, timezone
from email.message import Message

import boto3
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from moto import mock_aws

from nousergon_lib import actions_billing

psycopg2 = pytest.importorskip("psycopg2")

NOW = datetime(2030, 3, 4, 12, tzinfo=timezone.utc)
NEWEST, DAY_BEFORE = date(2030, 3, 1), date(2030, 2, 28)  # settled 48 hours after their end
ARGS = ["--org", "example", "--daily-cap", "100", "--days", "2", "--bucket", "example-bucket",
        "--cadence-minutes", "1440", "--grace-minutes", "120", "--publish"]


def item(day: str, quantity: float, repo: str | None = "private-a", **changes: object) -> dict[str, object]:
    return {"date": f"{day}T00:00:00Z", "product": "actions", "sku": "Actions Linux", "quantity": quantity,
            "unitType": "Minutes", "organizationName": "example", "repositoryName": repo, **changes}


@pytest.fixture
def database_url(server: str) -> str:
    """The server without the tables, so no test sees another's rows."""
    with psycopg2.connect(server) as conn, conn.cursor() as cursor:
        cursor.execute("DROP TABLE IF EXISTS actions_usage_daily, github_repository_snapshots")
    conn.close()
    return server


@pytest.fixture
def row_publisher(monkeypatch):
    """Keep grading tests independent of publication; the publication test restores the real writer."""
    publish = actions_billing.publish_rows
    monkeypatch.setattr(actions_billing, "publish_rows", lambda *_: None)
    return publish


@pytest.fixture
def measured(monkeypatch: pytest.MonkeyPatch, row_publisher) -> list[dict]:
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


def repo(key: int, name: str, visibility: str = "private", created: str = "2020-01-01T00:00:00Z") -> dict[str, object]:
    return {"id": key, "name": name, "full_name": f"example/{name}", "visibility": visibility, "created_at": created}


REPOS = [repo(1, "private-a"), repo(2, "public-b", "public"), repo(3, "private-c"), repo(4, "private-d"), repo(5, "new-one")]


def fake_github(monkeypatch: pytest.MonkeyPatch, rows: list[dict], repos: list[dict] | None = None) -> list[str]:
    """GitHub's list of repositories, and its usage endpoint filtered by month."""
    asked: list[str] = []

    def api(_method, path, _token):
        asked.append(path)
        if path.startswith("/orgs/"):
            return (REPOS if repos is None else repos), ""
        month = f"-{int(path.rpartition('=')[2]):02d}-"
        return {"usageItems": [row for row in rows if month in str(row["date"])]}, ""

    monkeypatch.setattr(actions_billing, "api_json", api)
    return asked


def seen(day: int, *repos: dict, month: int = 3) -> actions_billing.Snapshot:
    return actions_billing.snapshot(datetime(2030, month, day, 6, tzinfo=timezone.utc), repos or REPOS)


#: Taken before and after every day that the tests below grade.
AROUND = [seen(1, month=1), seen(4)]


def rows(database_url):
    with psycopg2.connect(database_url) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT day, report || jsonb_build_object('total_minutes', total_minutes) FROM actions_usage_daily ORDER BY day")
        found = dict(cursor.fetchall())
    conn.close()
    return found


def test_a_published_run_writes_each_stored_day_as_a_row(database_url, measured, monkeypatch, row_publisher, capsys):
    monkeypatch.setattr(actions_billing, "publish_rows", row_publisher)
    monkeypatch.setenv("DATABASE_URL", database_url)
    repos = [*REPOS, repo(8, "x", "public", MADE)]
    fake_github(monkeypatch, [item("2030-03-01", 40), item("2030-02-28", 60), item("2030-03-01", 9, "public-b"),
                              item("2030-03-01", 60, "x")], repos)
    for taken in [AROUND[0], seen(1), seen(4, *repos)]:
        actions_billing.store_snapshot(database_url, taken, "around")
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="example-bucket")
        assert actions_billing.main(ARGS) == 0
        response = s3.get_object(Bucket="example-bucket", Key="ops/checks/actions-billing/rows.json")
        assert response["ContentType"] == "application/json"
        assert json.loads(response["Body"].read()) == {
            "generated_utc": NOW.isoformat(),
            "rows": [
                {"day": "2030-02-28", "total_minutes": 60, "billed_minutes": 60, "daily_cap": 100},
                {"day": "2030-03-01", "total_minutes": 109, "billed_minutes": 40, "max_billed_minutes": 100, "daily_cap": 100},
            ],
        }
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [entry["rows"] for entry in logs if entry["step"] == "rows"] == [2]


def test_a_corrected_total_replaces_the_stored_one_and_a_rerun_changes_nothing(database_url, measured, monkeypatch, capsys):
    asked = fake_github(monkeypatch, [
        item("2030-02-28", 60), item("2030-03-01", 70), item("2030-03-01", 80, "example/private-a"),
        item("2030-03-01", 9, "Example/Public-B"), item("2030-03-02", 30),
    ])
    monkeypatch.setenv("DATABASE_URL", database_url)
    for taken in AROUND:
        actions_billing.store_snapshot(database_url, taken, "around")
    actions_billing.store(database_url, {NEWEST: (158, {})}, "earlier", datetime(2020, 1, 1, tzinfo=timezone.utc))

    for _ in range(2):  # a rerun writes the same rows
        assert actions_billing.main(ARGS) == 0
        stored = rows(database_url)
        assert set(stored) == {DAY_BEFORE, NEWEST}  # not the day that can still grow
        assert stored[NEWEST] == {
            "day": "2030-03-01", "daily_cap": 100, "total_minutes": 159, "billed_minutes": 150, "lines": [
                {"repo": "Public-B", "sku": "actions linux", "minutes": 9, "billed": False},
                {"repo": "private-a", "sku": "actions linux", "minutes": 150, "billed": True},
            ],
        }
    assert asked[:3] == ["/orgs/example/repos?per_page=100&page=1", *(
        f"/organizations/example/settings/billing/usage?year=2030&month={month}" for month in (2, 3))]
    assert measured[0] == {
        "day:2030-02-28": ("ok", "60 minutes, cap 100"), "day:2030-03-01": ("attention", "150 minutes, cap 100"),
    }
    assert "private-a" not in capsys.readouterr().out.lower()


@pytest.mark.parametrize("first_to_commit", ["started-first", "started-second"])
def test_a_paused_run_does_not_put_an_older_report_back(database_url, first_to_commit):
    day = date(2031, 1, 1 if first_to_commit == "started-first" else 2)
    early = actions_billing.database_time(database_url)
    late = actions_billing.database_time(database_url)
    assert early < late
    # Equal totals, so that only the order of the runs decides.
    runs = [((70, {"daily_cap": cap}), run_id, at)
            for cap, run_id, at in ((100, "early", early), (200, "late", late))]
    if first_to_commit == "started-second":
        runs.reverse()
    refused = [actions_billing.store(database_url, {day: report}, run_id, at) for report, run_id, at in runs]
    assert refused == [{}, {} if first_to_commit == "started-first" else {day: "a run that did not start earlier wrote this row"}]
    assert rows(database_url)[day]["daily_cap"] == 200


def test_a_day_whose_row_was_refused_is_not_healthy(database_url, measured, monkeypatch):
    """A row dated in the future would otherwise refuse every write while the check stays ok."""
    fake_github(monkeypatch, [item("2030-02-28", 60), item("2030-03-01", 70)])
    monkeypatch.setenv("DATABASE_URL", database_url)
    for taken in AROUND:
        actions_billing.store_snapshot(database_url, taken, "around")
    actions_billing.store(database_url, {NEWEST: (0, {})}, "future", datetime(2999, 1, 1, tzinfo=timezone.utc))
    actions_billing.main(ARGS)
    assert (measured[-1]["day:2030-02-28"][0], measured[-1]["day:2030-03-01"]) == (
        "ok", ("unknown", "not stored, a run that did not start earlier wrote this row; 70 minutes, cap 100"))


def test_no_rename_hides_minutes_and_a_partial_answer_never_lowers_a_stored_total(database_url, measured, monkeypatch):
    """Each step is one run over the same settled day; 120 minutes are stored first."""
    monkeypatch.setenv("DATABASE_URL", database_url)
    for taken in AROUND:
        actions_billing.store_snapshot(database_url, taken, "around")
    for used, total in (
        ({"private-a": 30, "private-c": 90}, 120),
        ({"private-a": 30, "private-d": 90}, 120),  # renamed: only the new name is left
        ({"private-a": 30, "private-c": 40, "private-d": 50}, 120),  # renamed that day: split over both names
        ({"private-a": 80, "private-c": 40, "private-d": 50}, 170),  # split, while another repository's figure rises
    ):
        fake_github(monkeypatch, [item("2030-03-01", minutes, repo) for repo, minutes in used.items()])
        actions_billing.main(ARGS)
        assert measured[-1]["day:2030-03-01"] == ("attention", f"{total} minutes, cap 100")
        report = rows(database_url)[NEWEST]
        assert report["billed_minutes"] == report["total_minutes"] == total
        assert {line["repo"]: line["minutes"] for line in report["lines"]} == used

    fake_github(monkeypatch, [item("2030-03-01", 80)])
    actions_billing.main(ARGS)
    assert measured[-1]["day:2030-03-01"] == (
        "unknown", "not stored, the new total is lower than the stored 170; 80 minutes, cap 100")
    assert rows(database_url)[NEWEST] == report


def test_the_database_time_is_noted_before_github_is_read(monkeypatch, measured):
    order = []
    fake_github(monkeypatch, SETTLED)
    api = actions_billing.api_json
    monkeypatch.setattr(actions_billing, "api_json", lambda *a: order.append("github") or api(*a))
    monkeypatch.setattr(actions_billing, "database_time", lambda _url: order.append("clock") or NOW)
    monkeypatch.setattr(actions_billing, "store_snapshot", lambda *_: order.append("snapshot"))
    monkeypatch.setattr(actions_billing, "load_snapshots", lambda *_: AROUND)
    monkeypatch.setattr(actions_billing, "store", lambda *a: order.append("store") or {})
    monkeypatch.setenv("DATABASE_URL", "unused")
    actions_billing.main(ARGS)
    assert order == ["clock", "github", "snapshot", "github", "github", "store"]  # the repositories, then two months


def test_a_direct_run_writes_neither_the_database_nor_the_record(database_url, monkeypatch, capsys):
    now = datetime.now(timezone.utc)
    settled = [(now - timedelta(hours=48)).date() - timedelta(days=back) for back in (1, 2)]
    fake_github(monkeypatch, [item(str(day), 1) for day in settled])
    monkeypatch.setenv("GITHUB_BILLING_TOKEN", "t")
    monkeypatch.setenv("DATABASE_URL", database_url)
    actions_billing.store_snapshot(database_url, actions_billing.snapshot(now - timedelta(days=9), REPOS), "before")
    actions_billing.store(database_url, {}, "", now)
    monkeypatch.setattr("boto3.client", lambda *_: pytest.fail("opened S3"))
    assert actions_billing.main([arg for arg in ARGS if arg != "--publish"]) == 1
    assert '"status": "ok"' in capsys.readouterr().out
    assert rows(database_url) == {}
    assert len(actions_billing.load_snapshots(database_url, now.date())) == 1


SETTLED = [item("2030-02-28", 60), item("2030-03-01", 70)]


def run(monkeypatch, measured, rows, *args):
    """Measure with a stubbed database; ``({key: (state, detail)}, stored days)``."""
    stored: list[date] = []
    fake_github(monkeypatch, rows)
    monkeypatch.setattr(actions_billing, "database_time", lambda _url: NOW)
    monkeypatch.setattr(actions_billing, "store_snapshot", lambda *_: None)
    monkeypatch.setattr(actions_billing, "load_snapshots", lambda *_: AROUND)
    monkeypatch.setattr(actions_billing, "store", lambda _url, reports, *_: stored.extend(reports) or {})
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
    assert facts["day:2030-03-01"][0] == "unknown"


@pytest.mark.parametrize("sku, state, minutes", [
    ("Actions Linux", "ok", 70), ("actions_windows_arm", "ok", 70), ("Actions macOS", "ok", 70),
    ("actions_linux_4_core", "attention", 120), ("Actions Linux ARM 4-core", "attention", 120), ("actions_macos_xl", "attention", 120),
    ("actions_linux_quantum", "unknown", 70),
])
def test_only_a_standard_runner_in_a_public_repository_is_free(sku, state, minutes, monkeypatch, measured):
    facts, stored = run(monkeypatch, measured, [*SETTLED, item("2030-03-01", 50, "public-b", sku=sku)])
    assert facts["day:2030-03-01"][0] == state
    assert f"{minutes} minutes" in facts["day:2030-03-01"][1]
    assert (NEWEST in stored) == (state != "unknown")
    facts, _ = run(monkeypatch, measured, [*SETTLED, item("2030-03-01", 50, "private-c", sku=sku)])
    assert facts["day:2030-03-01"] == ("attention", "120 minutes, cap 100")


PUBLIC, PRIVATE, INTERNAL = (repo(7, "x", visibility) for visibility in ("public", "private", "internal"))
MADE = "2030-03-01T12:00:00Z"  # between the two snapshots


@pytest.mark.parametrize("before, after, public", [
    pytest.param([PUBLIC], [PUBLIC], True, id="public"),
    pytest.param([PRIVATE], [INTERNAL], False, id="never-public"),
    pytest.param([PRIVATE], [PUBLIC], None, id="billed-minutes-of-a-repository-made-public-are-called-free"),
    pytest.param([PUBLIC], [PRIVATE], None, id="free-minutes-of-a-repository-made-private-are-called-billed"),
    pytest.param([PUBLIC], [repo(7, "new", "public")], True, id="a-renamed-public-repository-is-red"),
    pytest.param([repo(7, "old", "public")], [PRIVATE], None, id="a-rename-hides-that-it-was-made-private"),
    pytest.param([PRIVATE], [repo(7, "y"), repo(8, "x", "public", MADE)], None, id="a-reused-name-makes-billed-minutes-free"),
    pytest.param([PUBLIC], [repo(8, "x", created=MADE)], None, id="a-deleted-repository-is-judged-by-a-new-one-of-that-name"),
    pytest.param([], [repo(7, "x", created=MADE)], False, id="a-new-private-repository-is-red"),
    pytest.param([], [repo(7, "x", "public", MADE)], None, id="a-repository-private-for-its-first-hours-is-called-free"),
    pytest.param([], [PRIVATE], None, id="a-repository-once-hidden-from-the-token-is-called-new"),
    pytest.param([PUBLIC], [], None, id="a-repository-made-private-and-hidden-from-the-token-is-called-free"),
    pytest.param([PUBLIC], [{"id": 7, "name": "x"}], None, id="a-repository-without-a-visibility-is-called-private"),
    pytest.param([], [{**PRIVATE, "created_at": None}], None, id="a-repository-without-a-creation-time-is-called-new"),
    pytest.param([], [], None, id="a-repository-the-token-may-not-see-is-called-billed-or-free"),
])
def test_a_repository_is_judged_only_by_the_lists_around_the_day(before, after, public):
    found = actions_billing.was_public("X", [seen(1, repo(1, "a"), *before), seen(2, repo(1, "a"), *after)])
    assert found is public if public is not None else isinstance(found, str)


@pytest.fixture
def daily(database_url, measured, monkeypatch):
    """One published run at 06:00 of a day in March: ``(day:DATE of the day graded, its state and detail)``."""
    monkeypatch.setenv("DATABASE_URL", database_url)

    def at(day: int, usage: list[dict], repos: list[dict], days: int = 1, hour: int = 6) -> dict:
        now = datetime(2030, 3, day, hour, tzinfo=timezone.utc)
        monkeypatch.setattr(f"{__name__}.NOW", now)
        monkeypatch.setattr(actions_billing, "database_time", lambda _url: now)
        fake_github(monkeypatch, usage, repos)
        actions_billing.main([*ARGS, "--days", str(days)])
        return measured[-1]

    return at


def test_free_minutes_of_a_renamed_repository_made_private_later_are_not_billed(daily, database_url):
    """80 free minutes under the new name; the repository becomes private before the day settles."""
    usage = [item("2030-03-11", 40), item("2030-03-11", 80, "new")]
    a = repo(1, "private-a")
    daily(10, [], [a, repo(7, "old", "public")])
    daily(12, [], [a, repo(7, "new", "public")])
    assert daily(14, usage, [a, repo(7, "new")]) == {"day:2030-03-11": ("ok", "40 minutes, cap 100")}
    report = rows(database_url)[date(2030, 3, 11)]
    assert (report["billed_minutes"], report["total_minutes"]) == (40, 120)


def test_a_repository_made_private_does_not_rewrite_a_stored_day(daily, database_url):
    usage = [item(f"2030-03-{day}", *used) for day in range(10, 20) for used in ((40,), (80, "x"))]
    a = repo(1, "private-a")
    for day in range(10, 15):
        daily(day, usage, [a, PUBLIC], days=3)
    assert rows(database_url)[date(2030, 3, 11)]["billed_minutes"] == 40
    states = {}
    for day in range(15, 20):  # made private after the run of the 14th, before that of the 15th
        states |= {int(key[-2:]): state for key, (state, _) in daily(day, usage, [a, PRIVATE], days=3).items()}
    assert states == {10: "unknown", 11: "ok", 12: "ok", 13: "ok", 14: "unknown", 15: "unknown", 16: "attention"}
    assert {day.day: report["billed_minutes"] for day, report in rows(database_url).items()} == {11: 40, 12: 40, 13: 40, 16: 120}


def test_a_day_with_only_free_minutes_is_not_red(daily, database_url):
    usage = [item("2030-03-11", 80, "x")]
    daily(10, usage, [PUBLIC])
    assert daily(14, usage, [PUBLIC]) == {"day:2030-03-11": ("ok", "0 minutes, cap 100")}
    assert rows(database_url)[date(2030, 3, 11)]["total_minutes"] == 80


def test_a_day_without_a_list_from_before_it_is_not_judged_by_a_later_one(daily, database_url):
    usage = [item(f"2030-03-{day:02d}", 40) for day in range(1, 20)]
    states = [[state for state, _ in daily(day, usage, REPOS, days=3).values()] for day in range(10, 17)]
    # The first run is on the 10th, so the 11th is the first day with a list on both sides.
    assert states == [["unknown"] * 3] * 4 + [["unknown", "unknown", "ok"], ["unknown", "ok", "ok"], ["ok"] * 3]
    assert min(rows(database_url)) == date(2030, 3, 11)


def test_a_failed_usage_read_does_not_lose_the_list_of_that_day(daily, database_url, monkeypatch):
    usage = [item("2030-03-11", 80, "x")]
    monkeypatch.setattr(actions_billing, "fetch_usage", denied)
    for day in (10, 12):
        assert set(daily(day, usage, [PUBLIC]).values()) == {("unknown", "GitHub answered HTTP 403 for billing usage")}
    monkeypatch.undo()
    assert [one.taken_at.day for one in actions_billing.load_snapshots(database_url, date(2030, 3, 11))] == [10, 12]


def test_a_repository_private_at_noon_is_not_free_that_day(daily, database_url):
    usage = [item("2030-03-11", 80, "x")]
    daily(10, usage, [PUBLIC])
    daily(11, usage, [PRIVATE], hour=12)
    daily(12, usage, [PUBLIC])
    assert daily(14, usage, [PUBLIC]) == {"day:2030-03-11": (
        "unknown", "x became public or stopped being public; at least 0 minutes counted, cap 100")}
    assert rows(database_url) == {}


@pytest.mark.parametrize("known, new, sku, state, detail", [
    (40, 60, "actions linux", "ok", "40 to 100"), (40, 61, "actions linux", "unknown", "40 to 101"),
    (101, 5, "actions linux", "attention", "101 to 106"), (40, 61, "actions_linux_4_core", "attention", "101"),
])
def test_a_new_public_repository_makes_a_day_unknown_only_if_its_minutes_decide(known, new, sku, state, detail):
    a = repo(1, "private-a")
    usage = actions_billing.DayUsage()
    usage.minutes.update({("private-a", "actions linux"): known, ("x", sku): new})
    actions_billing.bill(date(2030, 3, 1), usage, [seen(1, a, month=2), seen(2, a, repo(8, "x", "public", MADE))])
    found, text = actions_billing.grade_day(usage, 100)
    assert (found, text.rpartition("; ")[2]) == (state, f"{detail} minutes, cap 100")
    report = actions_billing.day_report(date(2030, 3, 1), usage, 100)
    assert report["billed_minutes"] == (known if "to" in detail else known + new)
    assert report.get("max_billed_minutes") == (known + new if "to" in detail else None)
    assert [line["billed"] for line in report["lines"]] == [True, None if "to" in detail else True]


@pytest.mark.parametrize("old, replacement, last", [
    (PRIVATE, 8, [repo(7, "y")]),
    (PUBLIC, 8, []),
    (repo(8, "x", "public"), 7, []),
    ({"id": 7, "name": "x"}, 8, [repo(7, "y")]),
])
def test_new_public_minutes_cannot_hide_a_change_or_an_incomplete_history(old, replacement, last):
    a = repo(1, "a")
    new = repo(replacement, "x", "public", MADE)
    snapshots = [seen(1, a, old, month=2), seen(2, a, *last, new)]
    usage = actions_billing.DayUsage()
    usage.minutes["x", "actions linux"] = 60
    actions_billing.bill(NEWEST, usage, snapshots)
    assert actions_billing.grade_day(usage, 100)[0] == "unknown"


@pytest.mark.parametrize("created, later", [
    ("2030-03-01T01:00:00Z", "private"),  # made private after first sighting
    (MADE, "public"),  # first seen before its reported creation
])
def test_a_new_public_repository_needs_a_consistent_history(created, later):
    new = repo(8, "x", "public", created)
    snapshots = [seen(1, month=2), seen(1, new), seen(2, repo(8, "x", later, created))]
    usage = actions_billing.DayUsage()
    usage.minutes["x", "actions linux"] = 60
    actions_billing.bill(NEWEST, usage, snapshots)
    assert actions_billing.grade_day(usage, 100)[0] == "unknown"


def test_a_new_public_repository_cannot_make_an_unknown_runner_healthy(monkeypatch, measured):
    monkeypatch.setattr(f"{__name__}.AROUND", [AROUND[0], seen(2, *REPOS, repo(8, "x", "public", MADE))])
    facts, stored = run(monkeypatch, measured, [item("2030-03-01", 60, "x", sku="actions_linux_quantum")])
    assert facts["day:2030-03-01"][0] == "unknown"
    assert stored == []


def test_a_row_of_an_older_writer_does_not_refuse_a_day_for_good(daily, database_url):
    with psycopg2.connect(database_url) as conn, conn.cursor() as cursor:
        cursor.execute("""DROP TABLE IF EXISTS actions_minutes_daily; CREATE TABLE actions_minutes_daily AS
            SELECT date '2030-03-11' AS day, now() AS observed_at, '' AS run_id, '{"github_billed_minutes": 40}'::jsonb AS report""")
    conn.close()
    usage = [item("2030-03-11", 80)]
    daily(10, usage, REPOS)
    assert daily(14, usage, REPOS) == {"day:2030-03-11": ("ok", "80 minutes, cap 100")}


def test_an_unknown_visibility_is_not_taken_for_a_private_one():
    with pytest.raises(ValueError, match="visibility"):
        seen(1, repo(1, "a", "secret"))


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


@settings(deadline=None)  # a slow CI runner is not a failure
@given(st.lists(st.integers(0, 200), max_size=4), st.integers(0, 2), st.integers(1, 400))
def test_no_unusable_line_or_empty_day_is_healthy_and_none_hides_a_breach(minutes, unusable, cap):
    usage = actions_billing.DayUsage()
    for index, used in enumerate(minutes):
        usage.minutes["private-a", f"sku-{index}"] += used
        usage.billed["private-a", f"sku-{index}"] = used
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


@pytest.mark.parametrize("bad", [["--days", "rejected-value"], ["--free-repo", "rejected-value"]])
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
    monkeypatch.setattr(actions_billing, "api_json", lambda _method, path, _token: ([] if "/orgs/" in path else {"usageItems": SETTLED}, ""))
    monkeypatch.setattr(actions_billing, "store_snapshot", lambda *_: None)
    monkeypatch.setattr(actions_billing, "database_time", lambda _url: NOW)
    monkeypatch.setenv("DATABASE_URL", "unused")
    with pytest.raises(ValueError, match="outside the month asked for"):
        actions_billing.main(ARGS)


def denied(*_):
    raise urllib.error.HTTPError("", 403, "Forbidden", Message(), io.BytesIO())


def test_a_denied_read_leaves_every_key_unknown(monkeypatch, measured):
    monkeypatch.setattr(actions_billing, "api_json", denied)
    monkeypatch.setattr(actions_billing, "database_time", lambda _url: NOW)
    monkeypatch.setattr(actions_billing, "store", lambda *_: pytest.fail("stored"))
    monkeypatch.setenv("DATABASE_URL", "unused")
    actions_billing.main(ARGS)
    assert set(measured[0].values()) == {("unknown", "GitHub answered HTTP 403 for the list of repositories")}


def test_a_database_failure_reaches_the_check_without_its_host(monkeypatch, capsys):
    published = {}
    monkeypatch.setattr("nousergon_lib.run_check.emit", lambda record, **_: published.update(record))
    fake_github(monkeypatch, [])
    monkeypatch.setenv("GITHUB_BILLING_TOKEN", "t")
    monkeypatch.setenv("DATABASE_URL", "host=/example.invalid user=u")
    assert actions_billing.main(ARGS) == 1
    assert "OperationalError" in published["summary"]
    assert "example.invalid" not in published["summary"] + capsys.readouterr().out
