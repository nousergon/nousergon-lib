"""Each test names the production failure it prevents. All names and figures are invented.

The catalog tests came from alert-sorter's tests of its sql/catalog.sql (alert-sorter#18 included), with their titles; the rows the sorter wrote
for them are written out here, at the same times.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing
from datetime import datetime, timedelta, timezone

import boto3
import psycopg2
import pytest
from moto import mock_aws
from psycopg2.extensions import connection as Connection

from nousergon_lib import alerts_catalog
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV
from nousergon_lib.run_check import PAGING_EXIT

BUCKET = "example-bucket"
PREFIX = "catalog/"
HOUR = timedelta(hours=1)
Row = dict[str, object]


def iso(at: datetime) -> str:
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def ndjson(rows: Sequence[object]) -> bytes:
    return "".join(json.dumps(row) + "\n" for row in rows).encode()


def files(start: datetime, events: Sequence[Row], faults: Sequence[Row], clears: Sequence[Row] = ()) -> dict[str, bytes]:
    """One run's files as the sorter writes them, for a window that starts at ``start``."""
    window = {"run_id": "r", "run_at": iso(start + 24 * HOUR), "window_start": iso(start), "clears": list(clears)}
    return {"faults.ndjson": ndjson(faults), "events.ndjson": ndjson(events), "run.json": ndjson([window])}


@pytest.fixture
def db(server: str) -> Iterator[Connection]:
    with closing(psycopg2.connect(server)) as conn:
        with conn, conn.cursor() as cursor:
            cursor.execute("DROP SCHEMA IF EXISTS alerts CASCADE; DROP SCHEMA IF EXISTS console CASCADE")
        yield conn


def load(conn: Connection, run: str, start: datetime, events: Sequence[Row], faults: Sequence[Row],
         clears: Sequence[Row] = ()) -> alerts_catalog.Loaded:
    return alerts_catalog.load_run(conn, run, files(start, events, faults, clears))


def query(conn: Connection, statement: str, *params: object) -> list[tuple[object, ...]]:
    with conn, conn.cursor() as cursor:
        cursor.execute(statement, params or None)
        return cursor.fetchall()


def fault(condition: str, start: datetime, end: datetime | None = None, **more: object) -> Row:
    """A fault's episode as a run sees it: its records from ``start`` to ``end``."""
    return {"component": "job", "condition": condition, "opened_at": iso(start), "last_seen_at": iso(end or start),
            "state": "open", "treatment": "person", "work_link": None, "wait_until": None, "closed_at": None,
            "close_reason": None, **more}


TEXT = 'it said "no"\\ \x01 and\nthen'


def event(source_id: str, condition: str | None, at: datetime) -> Row:
    return {"source": "alert log", "source_id": source_id, "seen_at": iso(at), "component": "job",
            "condition": condition or "trade", "severity": "error" if condition else "info", "text": TEXT,
            "run_id": None, "link": None, "sent_to": {"telegram": True}, "fault": condition}


def test_loading_a_run_twice_changes_nothing_a_fault_gone_quiet_is_closed_and_an_event_past_90_days_is_not_kept(
    db: Connection,
) -> None:
    now = datetime.now(timezone.utc)
    first = [event("a", "job_failed", now - 2 * HOUR), event("old", "job_failed", now - 91 * 24 * HOUR)]
    out = load(db, "run-1", now - 4 * HOUR, [*first, event("info", None, now - HOUR)], [fault("job_failed", now - 2 * HOUR)])
    assert out.counts is not None and out.counts["events_new"] == 2
    assert load(db, "run-1", now - 4 * HOUR, first, [fault("job_failed", now - 2 * HOUR)]).reason == "already loaded"
    _ = load(db, "run-2", now - 4 * HOUR, first, [fault("job_failed", now - 2 * HOUR)])
    assert query(db, "SELECT state, event_count, (SELECT count(*) FROM alerts.event), "
                     "(SELECT text FROM alerts.event WHERE source_id = 'a') FROM alerts.fault") == [("open", 1, 2, TEXT)]
    assert query(db, "SELECT fault_id IS NULL FROM alerts.event WHERE source_id = 'info'") == [(True,)]
    _ = load(db, "run-3", now - HOUR, [event("b", "disk", now)], [fault("disk", now)])
    assert query(db, "SELECT condition, state, close_reason FROM alerts.fault ORDER BY 1") == [
        ("disk", "open", None), ("job_failed", "closed", "quiet")]


def test_a_fault_that_closes_and_comes_back_is_a_new_episode_and_its_events_stay_with_their_own_episode(
    db: Connection,
) -> None:
    t = datetime.now(timezone.utc) - 20 * HOUR
    # Episode 1: fires, then is cleared. A later copy of the same window opens nothing.
    _ = load(db, "r1", t - 2 * HOUR, [event("e1", "job_failed", t)], [fault("job_failed", t)])
    cleared = {"state": "closed", "closed_at": iso(t + HOUR), "close_reason": "cleared"}
    _ = load(db, "r2", t - 2 * HOUR, [event("e1", "job_failed", t)], [fault("job_failed", t, t, **cleared)])
    _ = load(db, "r3", t - 2 * HOUR, [event("e1", "job_failed", t)], [fault("job_failed", t, t, **cleared)])
    # Episode 2: fires again after its clear, in the same window, which the run writes as two episodes.
    _ = load(db, "r4", t, [event("e1", "job_failed", t), event("e2", "job_failed", t + 2 * HOUR)],
             [fault("job_failed", t, t, **cleared), fault("job_failed", t + 2 * HOUR)])
    # Episode 2 goes quiet; episode 3 starts with a record in a later window.
    _ = load(db, "r5", t + 5 * HOUR, [], [])
    _ = load(db, "r6", t + 5 * HOUR, [event("e3", "job_failed", t + 7 * HOUR)], [fault("job_failed", t + 7 * HOUR)])
    assert query(db, "SELECT state, coalesce(close_reason, ''), event_count FROM alerts.fault "
                     "WHERE condition = 'job_failed' ORDER BY fault_id") == [
        ("closed", "cleared", 1), ("closed", "quiet", 1), ("open", "", 1)]
    assert query(db, "SELECT string_agg(e.source_id, ',' ORDER BY e.source_id) FROM alerts.event e "
                     "JOIN alerts.fault f USING (fault_id) WHERE f.condition = 'job_failed' "
                     "GROUP BY f.fault_id ORDER BY f.fault_id") == [("e1",), ("e2",), ("e3",)]


def test_the_catalog_rows_name_only_columns_of_their_tables(db: Connection) -> None:
    """A field the sorter writes that is not a column is dropped without a word by jsonb_populate_record."""
    now = datetime.now(timezone.utc)
    _ = load(db, "r1", now - HOUR, [], [])

    def columns(table: str) -> set[str]:
        return {str(name) for (name,) in query(db, "SELECT column_name FROM information_schema.columns "
                                                   "WHERE table_schema = 'alerts' AND table_name = %s", table)}

    assert sorted(set(event("a", "c", now)) - columns("event")) == ["fault"]
    assert sorted(set(fault("c", now)) - columns("fault")) == []


def test_a_run_that_saw_no_fault_still_closes_a_fault_gone_quiet(db: Connection) -> None:
    t = datetime.now(timezone.utc) - 30 * HOUR
    _ = load(db, "r1", t - 2 * HOUR, [event("e1", "job_failed", t)], [fault("job_failed", t)])
    # The next run's window starts after that record, and it saw nothing at all.
    _ = load(db, "r2", t + HOUR, [], [])
    assert query(db, "SELECT state, close_reason FROM alerts.fault") == [("closed", "quiet")]
    assert query(db, "SELECT closed FROM alerts.load WHERE run = 'r2'") == [(1,)]


def _hours(now: datetime) -> Mapping[int, str]:
    """``at(h)`` of the sorter's tests: hours from 20 hours ago, near the clock, since no event older than 90 days is kept."""
    return {h: iso(now - 20 * HOUR + h * HOUR) for h in range(-1, 4)}


def alarm(at: str, state: str, fault_of: str | None, component: str = "deploy") -> Row:
    """A cloud alarm's state change as the sorter writes it."""
    return {"source": "cloudwatch", "source_id": f"deploy-missing@{at}", "seen_at": at, "component": component,
            "condition": "deploy-missing", "severity": "error" if state == "ALARM" else "info",
            "text": f"deploy-missing is {state}: Threshold crossed", "run_id": None, "link": None,
            "sent_to": {"sns": None}, "fault": fault_of}


def episode(component: str, condition: str, opened: str, **more: object) -> Row:
    return {"component": component, "condition": condition, "opened_at": opened, "last_seen_at": opened,
            "state": "open", "treatment": "fix", "work_link": None, "wait_until": None, "closed_at": None,
            "close_reason": None, **more}


def check_events(at: str, fault_of: bool) -> list[Row]:
    """A bad check result: its failure and a finding condition of its own, or, without ``fault_of``, information."""
    return [
        {"source": "checks", "source_id": f"check_failed:job@{at}", "seen_at": at, "component": "job",
         "condition": "check_failed", "severity": "error" if fault_of else "info", "text": "\na: failed",
         "run_id": None, "link": None, "sent_to": None, "fault": "check_failed" if fault_of else None},
        {"source": "checks", "source_id": f"disk_full:job:disk_full@{at}", "seen_at": at, "component": "job",
         "condition": "disk_full", "severity": "error" if fault_of else "info", "text": "\n/: full",
         "run_id": None, "link": None, "sent_to": None, "fault": "disk_full" if fault_of else None},
    ]


def check_clears(at: str, raised: list[str]) -> list[Row]:
    return [{"component": "job", "condition": "check_overdue", "cleared_at": at},
            {"component": "job", "condition": None, "cleared_at": at, "check": "job", "raised": raised}]


def test_an_alarm_that_clears_and_fires_again_in_one_window_is_two_episodes(db: Connection) -> None:
    now = datetime.now(timezone.utc)
    at = _hours(now)
    events = [alarm(at[0], "ALARM", "deploy-missing"), alarm(at[1], "OK", "deploy-missing"),
              alarm(at[3], "ALARM", "deploy-missing")]
    faults = [episode("deploy", "deploy-missing", at[0], state="closed", closed_at=at[1], close_reason="cleared"),
              episode("deploy", "deploy-missing", at[3])]
    _ = load(db, "r1", now - 24 * HOUR, events, faults)
    assert query(db, "SELECT f.state FROM alerts.fault f JOIN alerts.event e USING (fault_id) "
                     "GROUP BY f.fault_id, f.state ORDER BY f.fault_id") == [("closed",), ("open",)]
    assert query(db, "SELECT count(*) FROM alerts.event GROUP BY fault_id ORDER BY fault_id") == [(2,), (1,)]


def test_a_fault_opened_before_the_window_and_cleared_inside_it_closes_its_stored_episode(db: Connection) -> None:
    now = datetime.now(timezone.utc)
    at = _hours(now)
    incident = {"source": "incidents", "source_id": "example-I1:open", "seen_at": at[0],
                "component": "incident records", "condition": "open incident", "severity": "critical",
                "text": "SEV2: \nhttps://example.org/INC-1", "run_id": None, "link": "https://example.org/INC-1",
                "sent_to": None, "fault": "open incident"}
    # One run of the sorter: an alarm, a check result and the incident list, each firing at at(0).
    _ = load(db, "r1", now - 21 * HOUR, [alarm(at[0], "ALARM", "deploy-missing"), *check_events(at[0], True), incident],
             [episode("deploy", "deploy-missing", at[0]), episode("job", "check_failed", at[0]),
              episode("job", "disk_full", at[0]),
              episode("incident records", "open incident", at[0], treatment="incident",
                      work_link="https://example.org/INC-1")],
             check_clears(at[0], ["check_failed", "disk_full"]))
    assert query(db, "SELECT count(*) FROM alerts.fault WHERE state = 'open'") == [(4,)]
    # The next window starts after each fault fired: it sees only the clears.
    clears = [{"component": "deploy", "condition": "deploy-missing", "cleared_at": at[3]}, *check_clears(at[3], []),
              {"component": "job", "condition": "check_failed", "cleared_at": at[3]},
              {"component": "incident records", "condition": "open incident", "cleared_at": at[3]}]
    _ = load(db, "r2", now - 18 * HOUR, [alarm(at[3], "OK", None)], [], clears)
    assert query(db, "SELECT component, condition, state, close_reason, closed_at = %s FROM alerts.fault ORDER BY 1, 2",
                 at[3]) == [
        ("deploy", "deploy-missing", "closed", "cleared", True),
        ("incident records", "open incident", "closed", "cleared", True),
        ("job", "check_failed", "closed", "cleared", True),
        ("job", "disk_full", "closed", "cleared", True),
    ]
    assert query(db, "SELECT closed FROM alerts.load WHERE run = 'r2'") == [(4,)]


def test_an_acknowledged_finding_clears_its_stored_episode(db: Connection) -> None:
    now = datetime.now(timezone.utc)
    at = _hours(now)
    _ = load(db, "r1", now - 21 * HOUR, check_events(at[0], True),
             [episode("job", "check_failed", at[0]), episode("job", "disk_full", at[0])],
             check_clears(at[0], ["check_failed", "disk_full"]))
    assert query(db, "SELECT string_agg(condition, ',' ORDER BY condition) FROM alerts.fault WHERE state = 'open'") == [
        ("check_failed,disk_full",)]
    # The same bad result, now accepted by a person: it is information, so neither alert is still raised.
    _ = load(db, "r2", now - 18 * HOUR, check_events(at[3], False), [],
             [*check_clears(at[3], []), {"component": "job", "condition": "check_failed", "cleared_at": at[3]}])
    assert query(db, "SELECT string_agg(condition || '|' || close_reason, ',' ORDER BY condition) FROM alerts.fault") == [
        ("check_failed|cleared,disk_full|cleared",)]


def test_a_retired_component_gives_no_open_fault_and_its_stored_episode_closes_as_retired(db: Connection) -> None:
    now = datetime.now(timezone.utc)
    at = {h: iso(now - 20 * HOUR + h * HOUR) for h in (0, 1)}

    def overdue(when: str, fault_of: str | None) -> Row:
        return {"source": "checks", "source_id": f"check_overdue:one@{when}", "seen_at": when,
                "component": "component_id=old_run", "condition": "check_overdue", "severity": "error",
                "text": "it failed", "run_id": None, "link": None, "sent_to": None, "fault": fault_of}

    # Stored while it had no row: under the name its sender gave.
    _ = load(db, "r1", now - 21 * HOUR, [overdue(at[0], "check_overdue")],
             [episode("component_id=old_run", "check_overdue", at[0], treatment="fix-alert")])
    assert query(db, "SELECT component FROM alerts.fault WHERE state = 'open'") == [("component_id=old_run",)]
    # Its row is now retired, and the same check is overdue again inside the window: no fault, one retired clear.
    _ = load(db, "r2", now - 19.5 * HOUR, [overdue(at[1], None)], [],
             [{"component": "component_id=old_run", "condition": None, "cleared_at": at[1], "reason": "retired"}])
    assert query(db, "SELECT state, close_reason FROM alerts.fault") == [("closed", "retired")]


def test_a_fault_table_made_before_the_unrouted_outcome_takes_an_unrouted_fault(db: Connection) -> None:
    at = datetime.now(timezone.utc) - 2 * HOUR
    _ = load(db, "r1", at - HOUR, [], [])
    _ = query(db, "ALTER TABLE alerts.fault DROP CONSTRAINT fault_treatment_check, ADD CONSTRAINT fault_treatment_check "
                  "CHECK (treatment IN ('fix', 'fix-alert', 'person', 'incident', 'waiting')); SELECT 1")
    _ = load(db, "r2", at - HOUR, [event("e1", "job_failed", at)], [fault("job_failed", at, at, treatment="unrouted")])
    assert query(db, "SELECT treatment FROM alerts.fault") == [("unrouted",)]


def test_the_console_views_show_each_open_fault_and_only_what_a_channel_delivered_per_day(db: Connection) -> None:
    """The console page reads both views; a count of attempts as deliveries would hide what the send gate stopped."""
    now = datetime.now(timezone.utc)
    # Noon of two whole days in the past, so each event's day is certain whatever the clock.
    day = (now - 24 * HOUR).replace(hour=12, minute=0, second=0, microsecond=0)
    yesterday = day - 24 * HOUR

    # The console's schema may already hold console_metrics' objects; the loader adds its views and leaves those.
    _ = query(db, "CREATE SCHEMA console; CREATE TABLE console.component (component_id text); SELECT 1")

    def sent(source_id: str, at: datetime, sent_to: object) -> Row:
        return {**event(source_id, None, at), "sent_to": sent_to}

    events = [sent("a", yesterday, {"telegram": True, "sns": None}), sent("b", yesterday, {"telegram": True}),
              sent("c", day, {"telegram": False, "sns": True}), sent("d", day, None), sent("e", day, ["telegram"]),
              event("f", "job_failed", now - 2 * HOUR)]
    _ = load(db, "r1", yesterday - HOUR, events, [fault("job_failed", now - 2 * HOUR, now - HOUR, wait_until="2030-01-01"),
                                                fault("disk", now - 3 * HOUR, state="closed", closed_at=iso(now),
                                                      close_reason="cleared")])
    # f, the fault's own event, went to Telegram as event() says.
    assert query(db, "SELECT day, channel, delivered FROM console.sent_per_day ORDER BY 1, 2") == [
        (yesterday.date(), "telegram", 2), (day.date(), "sns", 1), ((now - 2 * HOUR).date(), "telegram", 1)]
    rows = query(db, "SELECT component, condition, treatment, event_count, wait_until::text, work_link, "
                     "age_hours >= 2 FROM console.fault_open")
    assert rows == [("job", "job_failed", "person", 1, "2030-01-01", None, True)]
    assert query(db, "SELECT table_name FROM information_schema.tables WHERE table_schema = 'console' ORDER BY 1") == [
        ("component",), ("fault_open",), ("sent_per_day",)]
    assert query(db, "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'alerts' "
                     "AND table_type = 'VIEW'") == [(0,)]


def test_a_stored_message_is_not_a_delivery_and_evidence_is_not_a_channel(db: Connection) -> None:
    now = datetime.now(timezone.utc)
    outcomes = [{"telegram": True, "telegram_delivered": False, "telegram_action_requested": False},
                {"telegram_delivered": True, "telegram_action_requested": True, "sns": True, "other": True},
                {"telegram_delivered": True, "telegram_action_requested": False}]
    events = [{**event(str(i), None, now), "sent_to": outcome} for i, outcome in enumerate(outcomes)]
    _ = load(db, "r1", now - HOUR, events, [])
    assert query(db, "SELECT channel, delivered FROM console.sent_per_day ORDER BY channel") == [
        ("sns", 1), ("telegram", 2)]
    assert query(db, alerts_catalog.MESSAGE_ROWS, now)[0][1:] == (2, 1, 1, 0)


def test_missing_evidence_never_means_a_message_asked_nothing(
    db: Connection, bucket: object, server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(timezone.utc)
    outcomes = [{"telegram": True}, {"telegram": True, "telegram_delivered": "false", "telegram_action_requested": False},
                {"telegram_delivered": True}, {"telegram_delivered": True, "telegram_action_requested": 0},
                None, ["telegram"]]
    events = [{**event(str(i), None, now - HOUR), "sent_to": outcome} for i, outcome in enumerate(outcomes)]
    _ = _upload(bucket, now - HOUR, files(now - 2 * HOUR, events, []))
    assert _run(monkeypatch, server)[:2] == (0, "ok")
    assert query(db, "SELECT delivered FROM console.sent_per_day") == [(4,)]
    key = "ops/checks/alerts-catalog-load/messages.json"
    document = json.loads(bucket.get_object(Bucket=BUCKET, Key=key)["Body"].read())
    assert document["generated_utc"]
    assert sum(row["telegram_delivered"] for row in document["rows"]) == 2
    assert sum(row["not_known"] for row in document["rows"]) == 4
    assert all(row["asked_nothing"] == row["asked_action"] == 0 for row in document["rows"])

    _ = query(db, "ALTER TABLE alerts.event RENAME COLUMN sent_to TO missing; SELECT 1")
    assert _run(monkeypatch, server)[2]["freshness"] == "not read: sqlstate 42703"
    assert json.loads(bucket.get_object(Bucket=BUCKET, Key=key)["Body"].read()) == document


def test_a_late_evening_message_stays_on_its_los_angeles_day(db: Connection) -> None:
    now = datetime.now(timezone.utc)
    _ = load(db, "r1", now - HOUR, [event("a", None, now)], [])
    # Set the winter timestamp after loading so the 90-day retention rule cannot remove it.
    january = datetime(2026, 1, 8, 7, 30, tzinfo=timezone.utc)
    _ = query(db, "UPDATE alerts.event SET seen_at = %s RETURNING seen_at", january)
    rows = alerts_catalog.fault_rows(db, alerts_catalog.MESSAGE_ROWS, january + HOUR)
    assert rows == [{"day": f"2026-01-{day:02}", "telegram_delivered": 0, "asked_nothing": 0,
                     "asked_action": 0, "not_known": int(day == 7)} for day in range(8, 1, -1)]


def _upload(client: object, run: datetime, content: Mapping[str, bytes], complete: bool = True) -> str:
    name = run.strftime("%Y-%m-%dT%H:%M:%SZ")
    folder = f"{PREFIX}dt={run.date().isoformat()}/{name}/"
    for key, body in {**content, **({"complete": b"{}\n"} if complete else {})}.items():
        client.put_object(Bucket=BUCKET, Key=folder + key, Body=body)
    return name


def _run(monkeypatch: pytest.MonkeyPatch, server: str) -> tuple[int, str, dict[str, str]]:
    """The exit status, the published status and the detail of each key that is not ok."""
    monkeypatch.setenv("DATABASE_URL", server)
    code = alerts_catalog.main(["--bucket", BUCKET, "--prefix", PREFIX, "--cadence-minutes", "60",
                                "--grace-minutes", "30", "--publish"])
    client = boto3.client("s3", region_name="us-east-1")
    body = client.get_object(Bucket=BUCKET, Key="ops/checks/alerts-catalog-load/latest.json")["Body"].read()
    record = json.loads(body)
    return code, record["status"], {item["key"]: item["detail"] for item in record["findings"]}


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> Iterator[object]:
    with mock_aws():
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        yield client


def test_an_incomplete_upload_is_skipped_and_never_fails_the_run(
    db: Connection, bucket: object, server: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    whole = _upload(bucket, now - HOUR, files(now - 7 * HOUR, [event("a", "job_failed", now - 2 * HOUR)],
                                            [fault("job_failed", now - 2 * HOUR)]))
    part = _upload(bucket, now - HOUR + timedelta(seconds=1), {"faults.ndjson": b""}, complete=False)
    code, status, findings = _run(monkeypatch, server)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    runs = {line.get("run"): line for line in lines if line.get("step") == "load"}
    assert runs[part]["outcome"] == "skipped" and runs[part]["reason"] == "incomplete upload"
    assert runs[whole]["outcome"] == "loaded" and runs[whole]["events_new"] == 1
    assert (code, status, findings) == (0, "ok", {})
    assert query(db, "SELECT run FROM alerts.load") == [(whole,)]
    # A reader of S3 records that cannot reach Postgres gets the open faults, as the console's view shows them.
    rows = json.loads(bucket.get_object(Bucket=BUCKET, Key="ops/checks/alerts-catalog-load/rows.json")["Body"].read())
    assert [{**row, "age_hours": None} for row in rows["rows"]] == [
        {"component": "job", "condition": "job_failed", "treatment": "person", "opened_at": (now - 2 * HOUR).isoformat(),
         "last_seen_at": (now - 2 * HOUR).isoformat(), "age_hours": None, "event_count": 1, "wait_until": None,
         "work_link": None}]
    # The next hour: the run already loaded is neither read again nor logged; it is counted.
    bucket.delete_object(Bucket=BUCKET, Key=f"{PREFIX}dt={(now - HOUR).date().isoformat()}/{whole}/events.ndjson")
    assert _run(monkeypatch, server)[:2] == (0, "ok")
    out = capsys.readouterr().out
    assert whole not in out and '"detail": "0 loaded, 1 already loaded, 1 incomplete skipped"' in out


def test_a_fault_that_is_over_by_morning_is_never_seen(
    db: Connection, bucket: object, server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    old, over, still = (now - hours * HOUR for hours in (30, 5, 2))
    faults = [fault(name, at, state="closed" if closed else "open", closed_at=iso(closed) if closed else None,
                    close_reason="cleared" if closed else None)
              for name, at, closed in (("old", old, old + HOUR), ("over", over, over + HOUR), ("still", still, None),
                                       ("ended", old, over))]
    events = [event(name, name, at) for name, at in (("old", old), ("over", over), ("still", still), ("ended", old))]
    _ = _upload(bucket, now - HOUR, files(now - 31 * HOUR, events, faults))
    assert _run(monkeypatch, server)[:2] == (0, "ok")
    rows = json.loads(bucket.get_object(Bucket=BUCKET, Key="ops/checks/alerts-catalog-load/recent.json")["Body"].read())["rows"]
    assert [(row["condition"], row["closed_at"], row["close_reason"]) for row in rows] == [
        ("still", None, None), ("over", (over + HOUR).isoformat(), "cleared"), ("ended", over.isoformat(), "cleared")]


def test_a_failed_run_logs_a_fixed_reason_never_the_rejected_row_and_the_next_run_still_loads(
    db: Connection, bucket: object, server: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    broken = files(now - 7 * HOUR, [], [])
    broken["events.ndjson"] = b'{"secret-looking row": \n'
    bad = _upload(bucket, now - 2 * HOUR, broken)
    unnamed = files(now - 7 * HOUR, [{**event("x", "nobody", now - 2 * HOUR)}], [])
    raised = _upload(bucket, now - 2 * HOUR + timedelta(seconds=1), unnamed)
    good = _upload(bucket, now - HOUR, files(now - 7 * HOUR, [], []))
    code, status, findings = _run(monkeypatch, server)
    out = capsys.readouterr().out
    runs = {line["run"]: line for line in map(json.loads, (x for x in out.splitlines() if x.startswith("{")))
            if line.get("step") == "load"}
    assert runs[bad]["reason"] == "sqlstate 22P02"
    assert runs[raised]["reason"] == "an event names a fault that the run did not write"
    assert runs[good]["outcome"] == "loaded"
    assert "secret-looking" not in out and "secret-looking" not in json.dumps(findings)
    assert findings["runs"].startswith("2 failed: ") and (code, status) == (1, "error")
    assert query(db, "SELECT run FROM alerts.load") == [(good,)]


def test_a_catalog_that_stopped_arriving_or_was_never_loaded_fails_the_freshness_verdict(
    db: Connection, bucket: object, server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, status, findings = _run(monkeypatch, server)
    assert (code, status, findings) == (1, "error", {"freshness": "alerts.load has no row"})
    # No catalog was ever loaded, so no table of open faults stands in for one: none is written.
    assert bucket.list_objects_v2(Bucket=BUCKET, Prefix="ops/checks/alerts-catalog-load/rows.json")["KeyCount"] == 0
    old = datetime.now(timezone.utc) - 4 * HOUR
    _ = alerts_catalog.load_run(db, old.strftime("%Y-%m-%dT%H:%M:%SZ"), files(old - 6 * HOUR, [], []))
    code, status, findings = _run(monkeypatch, server)
    assert status == "attention" and findings["freshness"].endswith("minutes old, over 180") and code == PAGING_EXIT


def test_an_unreachable_database_is_named_by_a_fixed_class_not_the_driver_text(
    bucket: object, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, status, findings = _run(monkeypatch, "host=/nonexistent-socket-dir user=secret-role dbname=postgres")
    assert findings["freshness"] == "not read: connection refused" and (code, status) == (1, "error")
    assert "secret-role" not in capsys.readouterr().out + json.dumps(findings)
