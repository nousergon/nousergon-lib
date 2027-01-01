"""Each test names the failure it prevents. All names and figures are invented."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import boto3
import psycopg2
import pytest
from moto import mock_aws
from psycopg2.extensions import connection as Connection

from nousergon_lib import work_days
from nousergon_lib.work_days import DayRow, RefusedError, Settings, Source

ZONE = work_days.ZoneInfo("America/Los_Angeles")
TODAY = date(2026, 12, 28)
NOW = datetime(2026, 12, 28, 20, tzinfo=timezone.utc)
BUCKET = "example-bucket"
SHIPRU = Source(name="shipru", kind="shipru_record", key="ops/checks/shipru-metrics/latest.json", caller="shipru")
OTHER = Source(name="other", kind="shipru_record", key="ops/other/latest.json")
PRAXIS = Source(name="praxis", kind="praxis_history", key="ops/checks/praxis-metrics/history.jsonl", caller="praxis",
                daily=False)


def settings(*sources: Source, **extra: object) -> Settings:
    return Settings.model_validate({
        "schema": "console", "sources": [s.model_dump() for s in (sources or (SHIPRU,))],
        "api_prices": {"model-a": [{"from": "2026-01-01", "input": "2", "cached": "0.10", "output": "10"},
                                   {"from": "2027-01-10", "input": "4", "cached": "0.20", "output": "20"}]},
        "plans": {"plan-model": {"name": "the-plan", "prices": [{"from": "2026-01-01", "usd_per_month": "100"}]}},
        **extra,
    })


def row(day: str, **fields: object) -> dict[str, object]:
    return {"date": day, "model": "model-a", "role": "writer", **fields}


def rows(document: Mapping[str, object], source: Source = SHIPRU, today: date = TODAY) -> list[work_days.Row]:
    return work_days.priced(settings(), source, work_days.shipru_rows(document), today)


@pytest.fixture
def db(server: str) -> Iterator[Connection]:
    with closing(psycopg2.connect(server)) as conn:
        with conn, conn.cursor() as cursor:
            cursor.execute("DROP SCHEMA IF EXISTS console CASCADE")
        yield conn


def store(conn: Connection, given: Settings, loaded: Mapping[str, list[work_days.Row]],
          yesterday: date = date(2026, 12, 27)) -> work_days.Stored:
    with conn, conn.cursor() as cursor:
        return work_days.store(cursor, given, loaded, yesterday, NOW)


def table(conn: Connection, columns: str = "source, date, model, paid_usd, api_usd") -> list[tuple[object, ...]]:
    with conn, conn.cursor() as cursor:
        cursor.execute(f"SELECT {columns} FROM console.work_day ORDER BY source, date, caller, model")  # noqa: S608 - the test's own text
        return cursor.fetchall()


def test_a_cost_by_api_is_its_tokens_at_the_list_price() -> None:
    [found] = rows({"days": [row("2026-12-24", tokens_in=1_000_000, tokens_cached=400_000, tokens_out=100_000)]})
    assert found.api_usd == Decimal("2.24")  # 1.2 + 0.04 + 1.0


def test_a_model_without_a_price_costs_nothing_by_api() -> None:
    [found] = rows({"days": [row("2026-12-24", model="model-z", tokens_in=10, tokens_out=1)]})
    assert found.api_usd is None


def test_a_new_price_rewrites_old_days() -> None:
    old, new = rows({"days": [row("2027-01-09", tokens_in=1_000_000, tokens_out=0),
                              row("2027-01-10", tokens_in=1_000_000, tokens_out=0)]}, today=date(2027, 1, 11))
    assert (old.api_usd, new.api_usd) == (Decimal(2), Decimal(4))


def test_an_api_row_is_paid_what_it_cost() -> None:
    [found] = rows({"days": [row("2026-12-24", cost_microusd=1_500_000)]})
    assert (found.payment, found.paid_usd) == ("api", Decimal("1.5"))


@pytest.mark.parametrize("bad", [
    {"days": [row("2026-12-29")]},  # a date in the future
    {"days": [row("2026-12-24", attempts=-1)]},
    {"days": [row("2026-12-24", merged_unreviewed=-1)]},
    {"days": [row("2026-12-24"), row("2026-12-24")]},  # one key twice
    {"no_days": []},
])
def test_odd_input_is_refused(bad: Mapping[str, object]) -> None:
    with pytest.raises(RefusedError):
        rows(bad)


def test_an_unknown_field_is_ignored() -> None:
    assert rows({"days": [row("2026-12-24", something_new=3)]})


def test_praxis_credits_a_merge_to_the_family_that_drafted_last() -> None:
    lines = [json.dumps({"repo": "o/r", "issue": 1, "history": [
        {"stage": "drafted", "at": "2026-12-10T18:00:00Z", "family": "deepseek"},
        {"stage": "failed", "at": "2026-12-10T19:00:00Z"},
        {"stage": "drafted", "at": "2026-12-11T18:00:00Z", "family": "openai"},
        {"stage": "landed", "at": "2026-12-11T20:00:00Z"}]}),
        json.dumps({"repo": "o/r", "issue": 2, "history": []})]
    found = {(r.model, r.date): (r.attempts, r.merged) for r in work_days.praxis_rows(lines, ZONE)}
    assert found == {("deepseek", date(2026, 12, 10)): (1, 0), ("openai", date(2026, 12, 11)): (1, 1)}
    assert {r.repository for r in work_days.praxis_rows(lines, ZONE)} == {"o/r"}


def test_a_plan_is_split_by_token_share_across_sources(db: Connection) -> None:
    given = settings(SHIPRU, OTHER)
    shipru = rows({"days": [row("2026-12-24", model="plan-model", sessions=1, tokens_in=500, tokens_out=100)]})
    other = work_days.priced(given, OTHER, [DayRow(date=date(2026, 12, 24), caller="neo", model="plan-model", sessions=1,
                                                     tokens_in=300, tokens_out=100)], TODAY)
    store(db, given, {"shipru": shipru, "other": other})
    paid = {source: value for source, _, _, value, _ in table(db)}
    day = Decimal(100) / 31
    assert paid["shipru"] == pytest.approx(day * Decimal("0.6"))
    assert paid["other"] == pytest.approx(day * Decimal("0.4"))


def test_a_plan_share_of_thirty_percent(db: Connection) -> None:
    loaded = rows({"days": [row("2026-12-24", model="plan-model", role="writer", sessions=1, tokens_in=300, tokens_out=0),
                            row("2026-12-24", model="plan-model", role="reviewer", sessions=1, tokens_in=700, tokens_out=0)]})
    store(db, settings(), {"shipru": loaded})
    with db, db.cursor() as cursor:
        cursor.execute("SELECT paid_usd FROM console.work_day WHERE role = 'writer'")
        assert cursor.fetchone() == (pytest.approx(Decimal(100) / 31 * Decimal("0.3")),)


def test_running_twice_leaves_the_same_table(db: Connection) -> None:
    loaded = rows({"days": [row("2026-12-26", attempts=2, cost_microusd=10)]})
    store(db, settings(), {"shipru": loaded})
    first = table(db)
    store(db, settings(), {"shipru": loaded})
    assert table(db) == first


def test_a_date_the_record_no_longer_lists_is_kept_and_named(db: Connection) -> None:
    store(db, settings(), {"shipru": rows({"days": [row("2026-12-20", attempts=1)]})})
    days = [row(f"2026-12-{d}", attempts=1) for d in range(24, 28)]
    stored = store(db, settings(), {"shipru": rows({"days": days})})
    assert stored.kept["shipru"] == [date(2026, 12, 20)]
    assert date(2026, 12, 20) in {d for _, d, *_ in table(db)}
    assert stored.missing["shipru"] == [date(2026, 12, d) for d in range(20, 24)]


def test_a_key_the_record_no_longer_lists_goes(db: Connection) -> None:
    store(db, settings(), {"shipru": rows({"days": [row("2026-12-24"), row("2026-12-24", model="model-b")]})})
    store(db, settings(), {"shipru": rows({"days": [row("2026-12-24")]})})
    assert [m for _, _, m, *_ in table(db)] == ["model-a"]


def test_an_empty_record_stores_nothing_and_names_each_date_missing(db: Connection) -> None:
    store(db, settings(), {"shipru": rows({"days": [row("2026-12-25")]})})
    stored = store(db, settings(), {"shipru": rows({"days": []})})
    assert len(table(db)) == 1
    assert stored.missing["shipru"] == [date(2026, 12, 25), date(2026, 12, 26), date(2026, 12, 27)]


def test_repaired_is_null_when_unknown_and_zero_when_zero(db: Connection) -> None:
    store(db, settings(), {"shipru": rows({"days": [row("2026-12-24", sessions=1), row("2026-12-25", repaired_7d=0)]})})
    assert [r for (r,) in table(db, "repaired_7d")] == [None, 0]
    with db, db.cursor() as cursor:
        cursor.execute("SELECT sum(repaired_7d), sum(sessions_without_api_usd) FROM console.work_period "
                       "WHERE date = '2026-12-24'")
        assert cursor.fetchone() == (None, 1)


def test_the_view_gives_week_and_month(db: Connection) -> None:
    store(db, settings(), {"shipru": rows({"days": [row("2026-12-24", merged=1)]})})
    with db, db.cursor() as cursor:
        cursor.execute("SELECT week, month, all_time FROM console.work_period")
        assert cursor.fetchone() == (date(2026, 12, 21), date(2026, 12, 1), "all")


def test_a_plan_share_with_unknown_tokens_is_unknown_not_the_whole_price(db: Connection) -> None:
    loaded = rows({"days": [row("2026-12-24", model="plan-model", role="writer", sessions=1, tokens_in=300, tokens_out=0),
                            row("2026-12-24", model="plan-model", role="reviewer", sessions=1)]})
    store(db, settings(), {"shipru": loaded})
    assert [paid for *_, paid, _ in table(db)] == [None, None]


def test_a_row_with_tokens_but_no_session_count_takes_its_share(db: Connection) -> None:
    loaded = rows({"days": [row("2026-12-24", model="plan-model", role="writer", tokens_in=600, tokens_out=0),
                            row("2026-12-24", model="plan-model", role="reviewer", sessions=1, tokens_in=400, tokens_out=0)]})
    store(db, settings(), {"shipru": loaded})
    with db, db.cursor() as cursor:
        cursor.execute("SELECT role, paid_usd FROM console.work_day ORDER BY role")
        day = Decimal(100) / 31
        assert cursor.fetchall() == [("reviewer", pytest.approx(day * Decimal("0.4"))),
                                     ("writer", pytest.approx(day * Decimal("0.6")))]


def test_a_corrected_plan_price_reaches_rows_a_source_no_longer_lists(db: Connection) -> None:
    kept = rows({"days": [row("2026-12-24", model="plan-model", sessions=1, tokens_in=600, tokens_out=0)]})
    store(db, settings(), {"shipru": kept})
    cheaper = settings(SHIPRU, OTHER, plans={"plan-model": {"name": "the-plan", "prices": [
        {"from": "2026-01-01", "usd_per_month": "62"}]}})
    other = work_days.priced(cheaper, OTHER, [DayRow(date=date(2026, 12, 24), caller="neo", model="plan-model",
                                                       sessions=1, tokens_in=400, tokens_out=0)], TODAY)
    store(db, cheaper, {"shipru": [], "other": other})
    with db, db.cursor() as cursor:
        cursor.execute("SELECT sum(paid_usd) FROM console.work_day")
        assert cursor.fetchone() == (pytest.approx(Decimal(2)),)


def test_two_sources_with_one_name_are_refused() -> None:
    with pytest.raises(ValueError, match="two sources have one name"):
        settings(SHIPRU, SHIPRU)


def test_a_row_without_sessions_takes_no_share_of_a_plan(db: Connection) -> None:
    loaded = rows({"days": [row("2026-12-24", model="plan-model", role="writer", sessions=1, tokens_in=300, tokens_out=0),
                            row("2026-12-24", model="plan-model", role="reviewer", attempts=1)]})
    store(db, settings(), {"shipru": loaded})
    with db, db.cursor() as cursor:
        cursor.execute("SELECT role, paid_usd FROM console.work_day ORDER BY role")
        assert cursor.fetchall() == [("reviewer", None), ("writer", pytest.approx(Decimal(100) / 31))]


def test_sessions_without_a_cost_are_counted_beside_a_partial_paid_sum(db: Connection) -> None:
    store(db, settings(), {"shipru": rows({"days": [row("2026-12-24", sessions=3, unknown_cost_sessions=1,
                                                        cost_microusd=10)]})})
    with db, db.cursor() as cursor:
        cursor.execute("SELECT sessions_without_paid_usd FROM console.work_period")
        assert cursor.fetchone() == (1,)


def _json_block(capsys: pytest.CaptureFixture[str]) -> str:
    out = capsys.readouterr().out
    return out[out.index("{\n"):out.rindex("\n}") + 2]


def test_a_settings_file_that_cannot_be_read_says_so(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = tmp_path / "settings.yaml"
    config.write_text("a: 1\na: 2\n")
    with pytest.raises(SystemExit):
        work_days.main(["--bucket", BUCKET, "--cadence-minutes", "1440", "--grace-minutes", "60", "--config", str(config)])
    assert "cannot be read" in capsys.readouterr().err


def _call(**fields: object) -> dict[str, object]:
    return {"consumer": "gen", "model_served": "model-a", "started_at": "2026-12-25T18:00:00Z", "status": "success",
            "tokens_prompt": 1_000_000, "tokens_cached": 0, "tokens_completion": 0, "spend_usd": 0.1, **fields}


def test_a_plan_row_with_no_sessions_and_no_tokens_leaves_the_others_their_share(db: Connection) -> None:
    loaded = rows({"days": [row("2026-12-24", model="plan-model", role="writer", sessions=1, tokens_in=300, tokens_out=0),
                            row("2026-12-24", model="plan-model", role="reviewer", sessions=0)]})
    store(db, settings(), {"shipru": loaded})
    with db, db.cursor() as cursor:
        cursor.execute("SELECT role, paid_usd FROM console.work_day ORDER BY role")
        assert cursor.fetchall() == [("reviewer", None), ("writer", pytest.approx(Decimal(100) / 31))]


def test_a_plan_row_with_one_token_count_unknown_makes_the_day_unknown(db: Connection) -> None:
    loaded = rows({"days": [row("2026-12-24", model="plan-model", role="writer", sessions=1, tokens_in=300, tokens_out=0),
                            row("2026-12-24", model="plan-model", role="reviewer", tokens_in=300)]})
    store(db, settings(), {"shipru": loaded})
    assert [paid for *_, paid, _ in table(db)] == [None, None]


def test_a_kept_row_follows_a_model_moved_onto_a_plan(db: Connection) -> None:
    store(db, settings(), {"shipru": rows({"days": [row("2026-12-24", model="model-b", sessions=1, tokens_in=600,
                                                        tokens_out=0, cost_microusd=5)]})})
    moved = settings(SHIPRU, OTHER, plans={"plan-model": {"name": "the-plan", "prices": [
        {"from": "2026-01-01", "usd_per_month": "62"}]}, "model-b": {"name": "the-plan", "prices": [
        {"from": "2026-01-01", "usd_per_month": "62"}]}})
    other = work_days.priced(moved, OTHER, [DayRow(date=date(2026, 12, 24), caller="neo", model="plan-model",
                                                     sessions=1, tokens_in=400, tokens_out=0)], TODAY)
    store(db, moved, {"shipru": [], "other": other})
    with db, db.cursor() as cursor:
        cursor.execute("SELECT model, payment, paid_usd FROM console.work_day ORDER BY model")
        assert cursor.fetchall() == [("model-b", "plan", pytest.approx(Decimal("1.2"))),
                                     ("plan-model", "plan", pytest.approx(Decimal("0.8")))]


def test_the_command_needs_only_its_settings_and_bucket(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = tmp_path / "settings.yaml"
    config.write_text("sources: []\n")
    with pytest.raises(SystemExit) as stopped:
        work_days.main(["--bucket", BUCKET, "--config", str(config)])
    assert stopped.value.code == 2
    assert "the settings are not valid" in capsys.readouterr().err  # not the command line


def test_a_narrower_price_added_later_leaves_past_days_their_price() -> None:
    given = settings(api_prices={"model-a": [{"from": "2026-01-01", "input": "2", "cached": "0", "output": "0"}],
                                 "model-a-mini": [{"from": "2027-01-01", "input": "1", "cached": "0", "output": "0"}]})
    [found] = work_days.priced(given, SHIPRU, work_days.shipru_rows(
        {"days": [row("2026-12-24", model="model-a-mini", tokens_in=1_000_000, tokens_out=0)]}), TODAY)
    assert found.api_usd == Decimal(2)


def test_every_missing_date_is_named_in_ranges() -> None:
    days = [date(2026, 12, d) for d in (1, 2, 3, 5, 9, 10)] + [date(2026, 11, 30)]
    assert work_days._dates(days) == "2026-11-30 to 2026-12-03, 2026-12-05, 2026-12-09 to 2026-12-10"


def test_a_plan_that_starts_later_changes_no_earlier_day() -> None:
    given = settings(plans={"model-a": {"name": "new-plan", "prices": [{"from": "2027-01-01", "usd_per_month": "10"}]}})
    [found] = work_days.priced(given, SHIPRU, work_days.shipru_rows({"days": [row("2026-12-24", cost_microusd=7)]}),
                               TODAY)
    assert (found.payment, found.paid_usd) == ("api", Decimal("0.000007"))


@pytest.mark.parametrize("line", ['{"repo": "o/r"}', '{"repo": "o/r", "history": ["drafted"]}'])
def test_a_damaged_history_line_is_refused(line: str) -> None:
    with pytest.raises(RefusedError):
        work_days.praxis_rows([line], ZONE)


def test_a_known_unpriced_count_is_kept_when_sessions_are_unknown(db: Connection) -> None:
    store(db, settings(), {"shipru": rows({"days": [row("2026-12-24", unknown_cost_sessions=2)]})})
    with db, db.cursor() as cursor:
        cursor.execute("SELECT sessions_without_paid_usd FROM console.work_period")
        assert cursor.fetchone() == (2,)


@mock_aws
def test_a_dry_run_reads_every_source_and_writes_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket=BUCKET)
    s3.put_object(Bucket=BUCKET, Key=SHIPRU.key, Body=json.dumps({"days": [row("2026-12-24", attempts=1)]}))
    s3.put_object(Bucket=BUCKET, Key=PRAXIS.key, Body=b"")
    found = work_days.measure(settings(SHIPRU, PRAXIS), BUCKET, "work-days", False, NOW)
    assert [(m.key, m.state) for m in found] == [("load", "ok"), ("kept", "unknown"), ("missing_shipru", "unknown")]
    printed = json.loads(_json_block(capsys))
    assert {name: len(v) for name, v in printed.items()} == {"shipru": 1, "praxis": 0}


def test_a_plan_row_with_only_unknown_cost_sessions_makes_the_day_unknown(db: Connection) -> None:
    store(db, settings(), {"shipru": rows({"days": [
        row("2026-12-24", model="plan-model", sessions=1, tokens_in=500, tokens_out=0),
        row("2026-12-24", model="plan-model", role="reviewer", unknown_cost_sessions=1)]})})
    assert [paid for *_, paid, _ in table(db)] == [None, None]


def test_a_corrected_list_price_reaches_every_stored_row(db: Connection) -> None:
    store(db, settings(), {"shipru": rows({"days": [row("2026-12-20", sessions=1, tokens_in=1_000_000, tokens_out=0)]})})
    dearer = settings(api_prices={"model-a": [{"from": "2026-01-01", "input": "3", "cached": "0.10", "output": "10"}]})
    store(db, dearer, {"shipru": []})
    assert [api for *_, api in table(db)] == [pytest.approx(Decimal(3))]


def test_unknown_cost_sessions_count_as_without_api_usd_when_sessions_are_unknown(db: Connection) -> None:
    store(db, settings(), {"shipru": rows({"days": [row("2026-12-24", unknown_cost_sessions=2)]})})
    with db, db.cursor() as cursor:
        cursor.execute("SELECT sessions_without_api_usd FROM console.work_period")
        assert cursor.fetchone() == (2,)


def test_store_refuses_a_load_without_every_configured_source(db: Connection) -> None:
    with pytest.raises(RefusedError, match="every configured source"):
        store(db, settings(SHIPRU, OTHER), {"shipru": []})


#: The table and the view as the release before the four added counts made them.
OLD_COUNTS = (
    "attempts", "merged", "withdrawn", "stopped", "first_review_passed", "redone", "retries_ours", "repaired_7d",
    "sessions", "unknown_cost_sessions", "tokens_in", "tokens_cached", "tokens_out", "cost_microusd",
    "seconds", "seconds_count", "landed_under_1h", "landed_1_4h", "landed_4_24h", "landed_over_24h",
    "lines_added", "lines_removed", "aged_count", "aged_kept_lines", "aged_added_lines",
    "verdicts_pass", "verdicts_fail", "findings",
)
OLD_TABLE = f"""CREATE SCHEMA console; CREATE TABLE console.work_day (
    source text NOT NULL, date date NOT NULL, caller text NOT NULL, model text NOT NULL, role text NOT NULL,
    complexity text NOT NULL, kind text NOT NULL, repository text NOT NULL,
    {", ".join(f"{name} bigint" for name in OLD_COUNTS)},
    payment text NOT NULL, plan text NOT NULL, plan_day_usd numeric, paid_usd numeric, api_usd numeric,
    loaded_at timestamptz NOT NULL,
    PRIMARY KEY (source, date, caller, model, role, complexity, kind, repository));
CREATE VIEW console.work_period AS SELECT
    source, date, date_trunc('week', date)::date AS week, date_trunc('month', date)::date AS month, 'all'::text AS all_time,
    caller, model, role, complexity, kind, repository, payment, plan,
    {", ".join(OLD_COUNTS)}, paid_usd, api_usd,
    CASE WHEN paid_usd IS NULL THEN coalesce(sessions, unknown_cost_sessions, 0)
         WHEN payment = 'api' THEN coalesce(unknown_cost_sessions, 0) ELSE 0 END AS sessions_without_paid_usd,
    CASE WHEN api_usd IS NULL THEN coalesce(sessions, unknown_cost_sessions, 0) ELSE 0 END
        AS sessions_without_api_usd
FROM console.work_day;
INSERT INTO console.work_day (source, date, caller, model, role, complexity, kind, repository, attempts,
    first_review_passed, cost_microusd, payment, plan, paid_usd, loaded_at)
VALUES ('shipru', '2026-12-20', 'shipru', 'model-a', 'writer', 'small', 'fix', 'o/r', 3, 2, 1500000, 'api', '(none)',
    1.5, '2026-12-21T00:00:00Z')"""  # noqa: S608 - the test's own text
ADDED = "first_review_failed, unknown_token_sessions, merged_unreviewed, repaired_7d_unreviewed"


def view(conn: Connection, columns: str = "*") -> tuple[list[str], list[tuple[object, ...]]]:
    with conn, conn.cursor() as cursor:
        cursor.execute(f"SELECT {columns} FROM console.work_period ORDER BY date")  # noqa: S608 - the test's own text
        return [column.name for column in cursor.description or ()], cursor.fetchall()


def test_a_table_from_the_release_before_keeps_its_rows_and_gets_the_new_counts(db: Connection) -> None:
    with db, db.cursor() as cursor:
        cursor.execute(OLD_TABLE)
    old_names, [old_row] = view(db)
    old_stored = table(db, "*")[0]
    loaded = rows({"days": [row("2026-12-24", first_review_failed=1, unknown_token_sessions=2, merged_unreviewed=3,
                                repaired_7d_unreviewed=0), row("2026-12-25", first_review_failed=4)]})
    for _ in range(2):
        store(db, settings(), {"shipru": loaded})
        names, found = view(db)
        assert names == [*old_names, *ADDED.split(", ")]
        assert found[0] == (*old_row, None, None, None, None)
        assert table(db, "*")[0] == (*old_stored, None, None, None, None)
        assert view(db, ADDED)[1][1:] == [(1, 2, 3, 0), (4, None, None, None)]


def test_a_run_that_changes_no_column_takes_no_lock_that_waits_for_readers(db: Connection) -> None:
    store(db, settings(), {"shipru": []})
    with db, db.cursor() as cursor:
        work_days.store(cursor, settings(), {"shipru": rows({"days": [row("2026-12-24")]})}, date(2026, 12, 27), NOW)
        cursor.execute("SELECT relation::regclass::text FROM pg_locks WHERE mode = 'AccessExclusiveLock' "
                       "AND relation IN ('console.work_day'::regclass, 'console.work_period'::regclass)")
        assert cursor.fetchall() == []


@mock_aws
def test_an_unknown_count_is_named_and_odd_names_are_only_counted() -> None:
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket=BUCKET)
    s3.put_object(Bucket=BUCKET, Key=SHIPRU.key, Body=json.dumps({"days": [
        row("2026-12-24", attempts=1, note="text", flag=True), row("2026-12-25", surprise=3, **{"odd name\n": 1})]}))
    load = work_days.measure(settings(), BUCKET, "work-days", False, NOW)[0]
    assert (load.key, load.state) == ("load", "ok")
    assert load.detail.endswith("; shipru sends counts that are not stored: surprise, 1 more")
