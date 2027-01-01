"""Load the alert catalog that the alert sorter writes to S3 into Postgres schema ``alerts``, once an hour.

The alert sorter (nousergon/alert-sorter) writes each run to ``<prefix>dt=<day>/<run time>/``: ``faults.ndjson``,
``events.ndjson``, ``run.json`` (the run's window and the clears it saw) and, written last, ``complete``. Its README
states that format. This reads the run folders of yesterday and today, oldest first, so an outage of up to a day
catches up by itself. A folder without ``complete`` is an upload that stopped part-way: it is skipped and logged,
never a failure, since a later run carries the catalog forward.

Each run loads in one transaction, so it lands whole or not at all:

- ``fault``: one row per episode of a problem. One open row per component and condition, by a partial unique
  index. A fault that comes back after it closed opens a new row, so repeats can be counted. Kept.
- ``event``: one row per message, check result, alarm change or record, keyed by ``(source, source_id)`` and
  never changed. Deleted after 90 days: the text holds private detail.
- ``load``: one row per run loaded, with its counts. A run already there is skipped, so loading a run twice
  changes nothing.

The console reads two views by name and column, in its own schema (``--console-schema``, default ``console``,
the schema console_metrics writes): ``fault_open``, one row per open fault with its ``age_hours``, and
``sent_per_day``, the events Telegram and SNS delivered per UTC day. A boolean ``telegram_delivered`` in
``sent_to`` takes precedence over ``telegram``. Only ``true`` counts.

An open episode last seen before the run's window closes as ``quiet``; a clear the run saw closes the stored
episode it comes after as ``cleared``, and a ``retired`` clear closes every open episode of its component as
``retired``; each episode the run saw joins the stored one it overlaps or opens a new one.
A run that fails does not stop the next one; it is tried again at the next hour.

The verdict comes from :func:`nousergon_lib.run_check.run_check` with two declared keys. ``runs`` is ``ok`` when every
whole run was loaded or was already there, and ``unknown`` when one could not be. ``freshness`` is ``ok`` while the
newest run in ``alerts.load`` is at most ``--stale-after-minutes`` old, ``attention`` past that, and ``unknown`` when
``alerts.load`` has no row: an hourly sorter that stops uploading must not look like success.

Each run it reads logs one JSON line: its run, its outcome and its counts. A run already in ``alerts.load`` is
neither downloaded nor logged again; the ``runs`` detail counts it. A failure's reason is a fixed classification, the
SQLSTATE, a connection class or the AWS error code, never the driver's text, which can hold the address, the role
or a rejected row.

Once its record is stored, a run replaces ``ops/checks/<check id>/rows.json`` with every open fault, the columns of
``fault_open``, oldest first, for a reader of S3 records that cannot reach Postgres. Its ``generated_utc`` and this
check's record say how current it is: a run that could not read the faults leaves the old file, and ``freshness``
unknown beside it. ``recent.json`` beside it has every fault that opened or closed in the last 24 hours, also one that
is over again, the last opened first, with ``closed_at`` and ``close_reason``: what happened overnight.
``messages.json`` counts Telegram deliveries and how many asked for action, asked nothing or lack evidence
for the last seven days in America/Los_Angeles, today first.

``python -m nousergon_lib.alerts_catalog --help`` lists the arguments. With ``--publish`` it reads ``DATABASE_URL``
and writes; without it nothing is read from or written to the database, and the runs it would load are printed.
Needs the ``[postgres]`` extra.
"""

from __future__ import annotations

import argparse
import importlib
import io
import json
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Literal, Protocol, cast
from uuid import uuid4

from botocore.exceptions import (  # pyright: ignore[reportMissingTypeStubs]  # botocore ships no stubs; botocore-stubs is not a dependency
    BotoCoreError,
    ClientError,
)

from nousergon_lib.argument_pattern import argument_pattern
from nousergon_lib.pg_schema import create_schema
from nousergon_lib.required_env import required_env
from nousergon_lib.run_check import Measurement, run_check, store_rows
from nousergon_lib.step_log import step_log

if TYPE_CHECKING:
    from psycopg2.extensions import connection as Connection  # noqa: N812 - the driver's own class name
    from psycopg2.extensions import cursor as Cursor  # noqa: N812 - the driver's own class name

#: A read that takes longer than this grades old figures.
MAX_AGE = timedelta(minutes=30)
EXPECTED = ("runs", "freshness")
#: The file a run writes last. A folder without it is an upload that stopped part-way.
COMPLETE = "complete"
#: Each file of a run and the staging table it is copied into, whole lines as one jsonb each.
FILES = {"faults.ndjson": "staged_fault", "events.ndjson": "staged_event", "run.json": "staged_run"}
_SEGMENT = r"^[A-Za-z0-9._-]+$"

DDL = create_schema("alerts") + """;
CREATE TABLE IF NOT EXISTS alerts.fault (
  fault_id     bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  component    text        NOT NULL,
  condition    text        NOT NULL,
  -- The open fault this one is an effect of. For the dependency rule, which is not built: nothing writes it yet.
  cause_id     bigint      REFERENCES alerts.fault (fault_id),
  state        text        NOT NULL CHECK (state IN ('open', 'closed')),
  treatment    text        NOT NULL,
  -- The rule that gave the treatment, and when it was first marked noisy: for the rules not built yet.
  rule         text,
  noisy_since  timestamptz,
  -- The issue against the sender, when the alert itself is wrong. Nothing files one yet.
  alert_issue  text,
  opened_at    timestamptz NOT NULL,
  last_seen_at timestamptz NOT NULL,
  event_count  bigint      NOT NULL DEFAULT 0,
  wait_until   date,
  -- Where its work is: the issue of a fix, the page of an incident.
  work_link    text,
  closed_at    timestamptz,
  close_reason text
);
-- The sorter's outcomes. Set on every load, so a new outcome reaches a table made before it.
ALTER TABLE alerts.fault DROP CONSTRAINT IF EXISTS fault_treatment_check;
ALTER TABLE alerts.fault ADD CONSTRAINT fault_treatment_check
  CHECK (treatment IN ('fix', 'fix-alert', 'person', 'unrouted', 'incident', 'waiting'));
CREATE UNIQUE INDEX IF NOT EXISTS fault_one_open ON alerts.fault (component, condition) WHERE state = 'open';
CREATE INDEX IF NOT EXISTS fault_key ON alerts.fault (component, condition, opened_at);
-- fault_id is empty for information. sent_to is the sender's delivery outcome per channel, such as {"telegram": true}.
CREATE TABLE IF NOT EXISTS alerts.event (
  source    text        NOT NULL,
  source_id text        NOT NULL,
  seen_at   timestamptz NOT NULL,
  component text        NOT NULL,
  condition text        NOT NULL,
  severity  text        NOT NULL,
  text      text        NOT NULL,
  run_id    text,
  link      text,
  sent_to   jsonb,
  fault_id  bigint      REFERENCES alerts.fault (fault_id),
  PRIMARY KEY (source, source_id)
);
CREATE INDEX IF NOT EXISTS event_seen_at ON alerts.event (seen_at);
CREATE INDEX IF NOT EXISTS event_fault ON alerts.event (fault_id);
CREATE TABLE IF NOT EXISTS alerts.load (
  run         text        PRIMARY KEY,
  loaded_at   timestamptz NOT NULL DEFAULT now(),
  events_read integer     NOT NULL,
  events_new  integer     NOT NULL,
  faults_read integer     NOT NULL,
  closed      integer     NOT NULL
)"""
# Only a JSON boolean is evidence of delivery or non-delivery.
TELEGRAM_DELIVERED = """CASE WHEN jsonb_typeof(e.sent_to -> 'telegram_delivered') = 'boolean'
  THEN e.sent_to -> 'telegram_delivered' END"""
#: The console reads these two views by name and column, so renaming one breaks it. They live in the console's schema,
#: which its read-only role can read; a view runs with its owner's rights, so that role needs no grant on alerts.
#: Nothing else in that schema is touched.
VIEWS = f"""CREATE OR REPLACE VIEW {{schema}}.fault_open AS
SELECT component, condition, treatment, opened_at, last_seen_at,
  round((extract(epoch FROM now() - opened_at) / 3600)::numeric, 1) AS age_hours, event_count, wait_until, work_link
FROM alerts.fault WHERE state = 'open';
-- What each sender delivered per UTC day over the 90 days of retained events.
CREATE OR REPLACE VIEW {{schema}}.sent_per_day AS
SELECT (e.seen_at AT TIME ZONE 'UTC')::date AS day, c.channel, count(*) AS delivered
FROM alerts.event e
  CROSS JOIN LATERAL (VALUES ('telegram', coalesce({TELEGRAM_DELIVERED}, e.sent_to -> 'telegram')),
                             ('sns', e.sent_to -> 'sns')) AS c (channel, outcome)
WHERE c.outcome = 'true'::jsonb
GROUP BY 1, 2"""  # noqa: S608 - only the fixed delivery expression is interpolated
LOADED = "SELECT EXISTS (SELECT 1 FROM alerts.load WHERE run = %s)"
STAGE = """CREATE TEMP TABLE staged_fault (doc jsonb) ON COMMIT DROP;
CREATE TEMP TABLE staged_event (doc jsonb) ON COMMIT DROP;
CREATE TEMP TABLE staged_run (doc jsonb) ON COMMIT DROP"""
#: Whole lines: the CSV quote and delimiter are control characters, which JSON never leaves unescaped.
COPY = r"COPY {} (doc) FROM STDIN WITH (FORMAT csv, QUOTE E'\x01', DELIMITER E'\x02')"
#: The messages of this module's own RAISE statements. Being fixed text, each is logged as the reason it names.
RAISED = frozenset({"run.json holds no window_start", "an event names a fault that the run did not write"})
# The run's window comes from run.json, so a run that saw no fault still closes the ones gone quiet. Then each
# episode this run saw, oldest first per fault: an alarm that clears and fires again in the window is two.
WINDOW = """DO $$ BEGIN
  IF (SELECT count(*) <> 1 OR bool_or(doc ->> 'window_start' IS NULL) FROM staged_run) THEN
    RAISE EXCEPTION 'run.json holds no window_start';
  END IF;
END $$;
CREATE TEMP TABLE run_window ON COMMIT DROP AS SELECT (doc ->> 'window_start')::timestamptz AS window_start FROM staged_run;
CREATE TEMP TABLE seen ON COMMIT DROP AS
SELECT r.component, r.condition, r.opened_at, r.last_seen_at, r.state, r.treatment, r.work_link, r.wait_until,
  r.closed_at, r.close_reason, row_number() OVER (PARTITION BY r.component, r.condition ORDER BY r.opened_at) AS nth
FROM staged_fault, jsonb_populate_record(NULL::alerts.fault, doc) r"""
# Every clear the run saw, also of an alert whose firing was before the window: it closes the stored open episode it
# comes after, unless this run saw the fault fire again before the clear (then the clear ended only one of its alerts).
# A clear with no condition is a check's result in time: it ends each finding condition of that check it no longer
# raises, found by its events' identity `<condition>:<check>:<condition>@` (the sorter's tagged()).
# A clear with reason `retired` is a component whose registry row is retired: each of its open episodes closes.
CLEARED = """WITH clear AS (
  SELECT f.fault_id, max(c.cleared_at) AS cleared_at, max(c.reason) AS reason
  FROM staged_run,
    jsonb_to_recordset(coalesce(doc -> 'clears', '[]'))
      AS c (component text, condition text, cleared_at timestamptz, "check" text, raised text[], reason text),
    alerts.fault f
  WHERE f.state = 'open' AND f.component = c.component
    AND (c.reason = 'retired' OR c.cleared_at > f.last_seen_at
      AND (f.condition = c.condition OR (c.condition IS NULL AND NOT f.condition = ANY (c.raised) AND EXISTS (
        SELECT 1 FROM alerts.event e WHERE e.fault_id = f.fault_id AND e.source = 'checks'
          AND starts_with(e.source_id, f.condition || ':' || c."check" || ':' || f.condition || '@'))))
      AND NOT EXISTS (SELECT 1 FROM seen s WHERE s.component = f.component AND s.condition = f.condition AND s.opened_at < c.cleared_at))
  GROUP BY f.fault_id
), cleared AS (
  UPDATE alerts.fault f SET state = 'closed', closed_at = greatest(c.cleared_at, f.last_seen_at),
    close_reason = coalesce(c.reason, 'cleared')
  FROM clear c WHERE f.fault_id = c.fault_id
  RETURNING 1
)
SELECT count(*) FROM cleared"""
# The sorter's window is its quiet time. An open episode last seen before the window has been quiet that long, unless
# this run still sees the fault from before the window (a check whose bad result is old). It closes first, so a record
# in the window opens a new episode.
QUIET = """WITH closed AS (
  UPDATE alerts.fault f SET state = 'closed', closed_at = w.window_start, close_reason = 'quiet'
  FROM run_window w
  WHERE f.state = 'open' AND f.last_seen_at < w.window_start
    AND NOT EXISTS (SELECT 1 FROM seen s WHERE s.component = f.component AND s.condition = f.condition AND s.opened_at < w.window_start)
  RETURNING 1
)
SELECT count(*) FROM closed"""
# Each episode this run saw joins the stored episode it overlaps: the latest one of its fault that opened by its last
# record and was still open at its start. With none, it opens a new one, unless it is only a copy of an older episode:
# nothing in it after the fault's last stored record. Episodes go in their order, so the first closes before the next opens.
EPISODES = """DO $$
DECLARE
  n bigint;
BEGIN
  FOR n IN SELECT DISTINCT nth FROM seen ORDER BY nth LOOP
    MERGE INTO alerts.fault f
    USING (
      SELECT s.*,
        (SELECT p.fault_id FROM alerts.fault p WHERE p.component = s.component AND p.condition = s.condition
           AND p.opened_at <= s.last_seen_at AND (p.state = 'open' OR p.closed_at >= s.opened_at)
         ORDER BY p.opened_at DESC LIMIT 1) AS episode,
        (SELECT max(p.last_seen_at) FROM alerts.fault p WHERE p.component = s.component AND p.condition = s.condition) AS before,
        (SELECT max(p.closed_at) FROM alerts.fault p WHERE p.component = s.component AND p.condition = s.condition) AS closed_before
      FROM seen s WHERE s.nth = n
    ) s
    ON f.fault_id = s.episode
    WHEN MATCHED AND s.last_seen_at >= f.last_seen_at THEN UPDATE SET
      last_seen_at = s.last_seen_at, state = s.state, treatment = s.treatment, work_link = s.work_link,
      wait_until = s.wait_until, closed_at = s.closed_at, close_reason = s.close_reason
    WHEN NOT MATCHED AND s.episode IS NULL AND s.last_seen_at > coalesce(s.before, '-infinity') THEN
      INSERT (component, condition, state, treatment, opened_at, last_seen_at, wait_until, work_link, closed_at, close_reason)
      VALUES (s.component, s.condition, s.state, s.treatment, greatest(s.opened_at, s.closed_before), s.last_seen_at,
        s.wait_until, s.work_link, s.closed_at, s.close_reason);
  END LOOP;
END $$"""
# Each new event belongs to its fault's episode that had opened by its time, or else to the fault's first episode.
# One already past its retention would come back at each load.
EVENTS = """CREATE TEMP TABLE new_event ON COMMIT DROP AS
SELECT DISTINCT ON (r.source, r.source_id) r.source, r.source_id, r.seen_at, r.component, r.condition, r.severity,
  r.text, r.run_id, r.link, r.sent_to,
  CASE WHEN doc ->> 'fault' IS NOT NULL THEN coalesce(
    (SELECT f.fault_id FROM alerts.fault f WHERE f.component = r.component AND f.condition = doc ->> 'fault'
       AND f.opened_at <= r.seen_at ORDER BY f.opened_at DESC LIMIT 1),
    (SELECT f.fault_id FROM alerts.fault f WHERE f.component = r.component AND f.condition = doc ->> 'fault'
       ORDER BY f.opened_at LIMIT 1)) END AS fault_id
FROM staged_event, jsonb_populate_record(NULL::alerts.event, doc) r
WHERE NOT EXISTS (SELECT 1 FROM alerts.event e WHERE e.source = r.source AND e.source_id = r.source_id)
  AND r.seen_at >= now() - interval '90 days'
ORDER BY r.source, r.source_id, r.seen_at;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM new_event n JOIN staged_event s ON s.doc ->> 'source' = n.source AND s.doc ->> 'source_id' = n.source_id
             WHERE s.doc ->> 'fault' IS NOT NULL AND n.fault_id IS NULL) THEN
    RAISE EXCEPTION 'an event names a fault that the run did not write';
  END IF;
END $$;
MERGE INTO alerts.event e
USING new_event s
ON e.source = s.source AND e.source_id = s.source_id
WHEN NOT MATCHED THEN INSERT (source, source_id, seen_at, component, condition, severity, text, run_id, link, sent_to, fault_id)
  VALUES (s.source, s.source_id, s.seen_at, s.component, s.condition, s.severity, s.text, s.run_id, s.link, s.sent_to, s.fault_id);
UPDATE alerts.fault f SET event_count = f.event_count + n.count
FROM (SELECT fault_id, count(*) FROM new_event WHERE fault_id IS NOT NULL GROUP BY 1) n
WHERE f.fault_id = n.fault_id"""
RECORD = """INSERT INTO alerts.load (run, events_read, events_new, faults_read, closed)
SELECT %s, (SELECT count(*) FROM staged_event), (SELECT count(*) FROM new_event), (SELECT count(*) FROM staged_fault), %s
RETURNING events_read, events_new, faults_read, closed"""
RETAIN = "DELETE FROM alerts.event WHERE seen_at < now() - interval '90 days'"
#: Minutes since the newest run loaded, by its folder name, which is the run's time. Empty when no run was loaded.
#: The rows of ``ops/checks/<check id>/rows.json``: the open faults, for a reader of S3 records that cannot reach
#: Postgres. The columns are the view's, oldest first.
OPEN_ROWS = """SELECT component, condition, treatment, opened_at, last_seen_at, age_hours, event_count, wait_until, work_link
FROM {schema}.fault_open ORDER BY opened_at, component, condition"""
RECENT_ROWS = """SELECT component, condition, treatment, opened_at, last_seen_at, event_count, work_link, closed_at, close_reason
FROM alerts.fault WHERE greatest(opened_at, closed_at) >= now() - interval '24 hours' ORDER BY opened_at DESC, component, condition"""
MESSAGE_ROWS = f"""WITH days AS (
  SELECT (%s AT TIME ZONE zone)::date - n AS day, zone
  FROM generate_series(0, 6) n, (VALUES ('America/Los_Angeles')) tz(zone)
), messages AS (
  SELECT e.seen_at, e.sent_to -> 'telegram' AS telegram, {TELEGRAM_DELIVERED} AS delivered,
    e.sent_to -> 'telegram_action_requested' AS requested
  FROM alerts.event e
)
SELECT day, count(*) FILTER (WHERE delivered = 'true') AS telegram_delivered,
  count(*) FILTER (WHERE delivered = 'true' AND requested = 'false') AS asked_nothing,
  count(*) FILTER (WHERE delivered = 'true' AND requested = 'true') AS asked_action,
  count(*) FILTER (WHERE (delivered IS NULL AND telegram = 'true')
    OR (delivered = 'true' AND jsonb_typeof(requested) IS DISTINCT FROM 'boolean')) AS not_known
FROM days LEFT JOIN messages ON seen_at >= day::timestamp AT TIME ZONE zone
  AND seen_at < (day + 1)::timestamp AT TIME ZONE zone
GROUP BY day ORDER BY day DESC"""  # noqa: S608 - only the fixed delivery expression is interpolated
NEWEST = "SELECT floor(extract(epoch FROM now() - max(run::timestamptz)) / 60)::bigint FROM alerts.load"


@dataclass(frozen=True)
class Loaded:
    """What a run's load did. ``counts`` is empty unless ``outcome`` is ``loaded``."""

    outcome: Literal["loaded", "skipped"]
    reason: str = ""
    counts: Mapping[str, int] | None = None


class _Body(Protocol):
    def read(self) -> bytes: ...


class _S3(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, _Body]: ...  # noqa: N803 - boto3's names

    def list_objects_v2(self, **kwargs: str) -> Mapping[str, object]: ...


def load_run(conn: Connection, run: str, files: Mapping[str, bytes], console_schema: str = "console") -> Loaded:
    """Load one run's files in one transaction, or skip a run already in ``alerts.load``.

    ``files`` holds the bytes of each name in :data:`FILES`. The console's views go to ``console_schema``. Raises the driver's error, after the transaction rolled
    back, when the run could not be loaded.
    """
    from psycopg2 import sql

    with conn, conn.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = '300s'")
        cursor.execute(DDL)
        schema = sql.Identifier(console_schema)
        cursor.execute(create_schema(console_schema))
        cursor.execute(sql.SQL(VIEWS).format(schema=schema))
        cursor.execute(LOADED, (run,))
        if cast("tuple[bool]", cursor.fetchone())[0]:
            return Loaded("skipped", "already loaded")
        cursor.execute(STAGE)
        for name, table in FILES.items():
            cursor.copy_expert(COPY.format(table), io.BytesIO(files[name]))
        cursor.execute(WINDOW)
        cursor.execute(CLEARED)
        cleared = cast("tuple[int]", cursor.fetchone())[0]
        cursor.execute(QUIET)
        quiet = cast("tuple[int]", cursor.fetchone())[0]
        cursor.execute(EPISODES)
        cursor.execute(EVENTS)
        cursor.execute(RECORD, (run, quiet + cleared))
        events_read, events_new, faults_read, closed = cast("tuple[int, int, int, int]", cursor.fetchone())
        cursor.execute(RETAIN)
    return Loaded("loaded", counts={"events_read": events_read, "events_new": events_new,
                                    "faults_read": faults_read, "closed": closed})


def _has_load_table(cursor: Cursor) -> bool:
    # Before the first load the table does not exist, which is no row, not a failure to read.
    cursor.execute("SELECT to_regclass('alerts.load') IS NOT NULL")
    return cast("tuple[bool]", cursor.fetchone())[0]


def loaded_runs(conn: Connection) -> frozenset[str]:
    """Every run in ``alerts.load``; none before the first load."""
    with conn, conn.cursor() as cursor:
        if not _has_load_table(cursor):
            return frozenset()
        cursor.execute("SELECT run FROM alerts.load")
        return frozenset(run for (run,) in cast("list[tuple[str]]", cursor.fetchall()))


def newest_age_minutes(conn: Connection) -> int | None:
    """Minutes since the newest run in ``alerts.load``, or ``None`` when it has no row."""
    with conn, conn.cursor() as cursor:
        if not _has_load_table(cursor):
            return None
        cursor.execute(NEWEST)
        return cast("tuple[int | None]", cursor.fetchone())[0]


def fault_rows(conn: Connection, query: str, *params: object) -> list[dict[str, object]]:
    """Catalog rows for a check file, with dates and times as ISO 8601 text."""
    with conn, conn.cursor() as cursor:
        cursor.execute(query, params or None)
        names = [column[0] for column in cast("Sequence[Sequence[str]]", cursor.description)]
        rows = cast("list[tuple[object, ...]]", cursor.fetchall())
    return [{name: _plain(value) for name, value in zip(names, row, strict=True)} for row in rows]


def _plain(value: object) -> object:
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _connection_class(text: str) -> str:
    """A fixed name for why a connection failed. Only the name leaves this function, never the text."""
    for pattern, name in (("password authentication failed", "authentication failed"),
                          ("could not translate host name", "host not resolved"),
                          ("timeout expired", "timeout"), ("Connection refused", "refused"),
                          ("No such file or directory", "refused"), ("could not connect", "refused")):
        if pattern in text:
            return name
    return "failed"


def reason(exc: BaseException) -> str:
    """A fixed classification of a failure: never the exception's text, which can hold a host, a role or a row."""
    import psycopg2

    if isinstance(exc, psycopg2.Error):
        if exc.pgcode is None:
            return f"connection {_connection_class(str(exc))}"
        message = exc.diag.message_primary or ""
        return message if exc.pgcode == "P0001" and message in RAISED else f"sqlstate {exc.pgcode}"
    if isinstance(exc, ClientError):
        response = cast("Mapping[str, Mapping[str, object]]", exc.response)
        return f"aws {response.get('Error', {}).get('Code', 'unknown')}"
    if isinstance(exc, BotoCoreError):
        return f"aws {type(exc).__name__}"
    return f"unclassified {type(exc).__name__}"


def _list(s3: _S3, bucket: str, prefix: str, delimiter: str = "") -> tuple[list[str], list[str]]:
    """The keys and the folder prefixes under ``prefix``, every page of them."""
    keys: list[str] = []
    folders: list[str] = []
    token = ""
    while True:
        page = s3.list_objects_v2(Bucket=bucket, Prefix=prefix, Delimiter=delimiter,
                                  **({"ContinuationToken": token} if token else {}))
        keys += [cast(str, item["Key"]) for item in cast("list[dict[str, object]]", page.get("Contents", []))]
        folders += [cast(str, item["Prefix"]) for item in cast("list[dict[str, object]]", page.get("CommonPrefixes", []))]
        token = cast(str, page.get("NextContinuationToken", ""))
        if not page.get("IsTruncated") or not token:
            return keys, folders


def run_folders(s3: _S3, bucket: str, prefix: str, now: datetime) -> tuple[list[str], dict[str, str]]:
    """The run folders of yesterday and today, oldest first, and each day that could not be listed with why."""
    found: list[str] = []
    failed: dict[str, str] = {}
    for day in ((now - timedelta(days=1)).date().isoformat(), now.date().isoformat()):
        try:
            found += sorted(_list(s3, bucket, f"{prefix}dt={day}/", "/")[1])
        except (ClientError, BotoCoreError) as exc:
            failed[day] = reason(exc)
    return found, failed


@dataclass(frozen=True)
class Options:
    bucket: str
    prefix: str
    check_id: str
    stale_after_minutes: int
    console_schema: str
    publish: bool


def measure(options: Options, now: datetime, faults: dict[str, list[dict[str, object]]] | None = None) -> list[Measurement]:
    """Load each whole run of yesterday and today, then state the two expected keys.

    With ``faults``, read the faults and daily message counts by file name after loading the runs.
    A failed read makes ``freshness`` unknown and leaves that file untouched.
    """
    run_id = uuid4().hex
    database_url = required_env("DATABASE_URL") if options.publish else ""
    s3 = cast("_S3", importlib.import_module("boto3").client("s3"))

    def stated(key: str, state: Literal["ok", "attention", "unknown"], detail: str) -> Measurement:
        step_log(options.check_id, key, run_id, state=state, detail=detail)
        return Measurement(key=key, state=state, detail=detail, observed_at=now, max_age=MAX_AGE, final_at=now,
                           pages=True)  # the alert sorter has stopped, so no reader of the records can tell anyone

    folders, unlisted = run_folders(s3, options.bucket, options.prefix, now)
    failed = [f"day {day} ({why})" for day, why in unlisted.items()]
    for day, why in unlisted.items():
        step_log(options.check_id, "list", run_id, day=day, outcome="failed", reason=why)
    runs = [(folder.rstrip("/").rpartition("/")[2], folder) for folder in folders]
    if not options.publish:
        print(json.dumps({"would_read": [run for run, _ in runs]}, indent=1), flush=True)
        return [stated("runs", "ok", f"nothing loaded: a dry run; {len(runs)} run folders"),
                stated("freshness", "unknown", "not read: a dry run")]
    import psycopg2

    try:
        conn = psycopg2.connect(database_url, connect_timeout=30, application_name=options.check_id)
    except psycopg2.Error as exc:
        why = reason(exc)
        step_log(options.check_id, "connect", run_id, outcome="failed", reason=why)
        return [stated("runs", "unknown", f"{len(runs)} run folders not loaded: {why}"),
                stated("freshness", "unknown", f"not read: {why}")]
    with closing(conn):
        try:
            # Read once, so that a run already loaded costs neither a download nor a transaction. load_run still
            # skips one that a run elsewhere loaded since.
            done_before = loaded_runs(conn)
        except psycopg2.Error as exc:
            why = reason(exc)
            step_log(options.check_id, "connect", run_id, outcome="failed", reason=why)
            return [stated("runs", "unknown", f"{len(runs)} run folders not loaded: {why}"),
                    stated("freshness", "unknown", f"not read: {why}")]
        loaded = incomplete = 0
        skipped = sum(run in done_before for run, _ in runs)
        for run, folder in runs:
            if run in done_before:
                continue
            try:
                if f"{folder}{COMPLETE}" not in _list(s3, options.bucket, folder)[0]:
                    incomplete += 1
                    step_log(options.check_id, "load", run_id, run=run, outcome="skipped", reason="incomplete upload")
                    continue
                files = {name: s3.get_object(Bucket=options.bucket, Key=f"{folder}{name}")["Body"].read()
                         for name in FILES}
                done = load_run(conn, run, files, options.console_schema)
            except Exception as exc:  # noqa: BLE001 - one run that fails does not stop the next
                failed.append(f"{run} ({reason(exc)})")
                step_log(options.check_id, "load", run_id, run=run, outcome="failed", reason=reason(exc))
                continue
            loaded += done.outcome == "loaded"
            skipped += done.outcome == "skipped"
            step_log(options.check_id, "load", run_id, run=run, outcome=done.outcome,
                     **({"reason": done.reason} if done.reason else {}), **(done.counts or {}))
        detail = f"{loaded} loaded, {skipped} already loaded, {incomplete} incomplete skipped"
        if failed:
            measured = stated("runs", "unknown", f"{len(failed)} failed: {', '.join(failed)}; {detail}")
        else:
            measured = stated("runs", "ok", detail)
        try:
            age = newest_age_minutes(conn)
            if faults is not None and age is not None:
                faults["rows"] = fault_rows(conn, OPEN_ROWS.format(schema=options.console_schema))
                faults["recent"] = fault_rows(conn, RECENT_ROWS)
                faults["messages"] = fault_rows(conn, MESSAGE_ROWS, now)
        except psycopg2.Error as exc:
            return [measured, stated("freshness", "unknown", f"not read: {reason(exc)}")]
    step_log(options.check_id, "freshness", run_id, newest_run_age_minutes=age)
    if age is None:
        return [measured, stated("freshness", "unknown", "alerts.load has no row")]
    if age > options.stale_after_minutes:
        return [measured, stated("freshness", "attention",
                             f"the newest run loaded is {age} minutes old, over {options.stale_after_minutes}")]
    return [measured, stated("freshness", "ok", f"the newest run loaded is {age} minutes old")]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.alerts_catalog", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--bucket", required=True, help="S3 bucket of the catalog runs and of the check record")
    _ = parser.add_argument("--prefix", required=True, type=argument_pattern(r"([A-Za-z0-9._=-]+/)+", "a prefix ending in /"),
                            help="key prefix that holds the dt=<day>/ folders, ending in /")
    _ = parser.add_argument("--check-id", default="alerts-catalog-load", type=argument_pattern(_SEGMENT, "a check id"),
                            help="default %(default)s")
    _ = parser.add_argument("--console-schema", default="console", type=argument_pattern(r"[a-z_][a-z0-9_]*", "a schema name"),
                            help="Postgres schema of the console's two views; default %(default)s")
    _ = parser.add_argument("--stale-after-minutes", type=int, default=180,
                            help="the newest loaded run may be this old; default %(default)s")
    _ = parser.add_argument("--cadence-minutes", type=int, required=True, help="minutes between scheduled runs")
    _ = parser.add_argument("--grace-minutes", type=int, required=True, help="minutes a run may be late")
    _ = parser.add_argument("--publish", action="store_true", help="load and publish; only the scheduled unit does")
    args = parser.parse_args(argv)
    options = Options(bucket=cast(str, args.bucket), prefix=cast(str, args.prefix), check_id=cast(str, args.check_id),
                      stale_after_minutes=cast(int, args.stale_after_minutes),
                      console_schema=cast(str, args.console_schema), publish=cast(bool, args.publish))
    now = datetime.now(timezone.utc)
    faults: dict[str, list[dict[str, object]]] = {}

    def publish_faults() -> None:
        for name, rows in faults.items():  # none when not read: the record says why; an old file ages out beside it
            store_rows(options.check_id, rows, bucket=options.bucket, now=now, publish=True, name=name)

    return run_check(
        options.check_id, lambda: measure(options, now, faults), label="Alert catalog load", expected=EXPECTED,
        bucket=options.bucket, cadence_minutes=cast(int, args.cadence_minutes),
        grace_minutes=cast(int, args.grace_minutes), publish=options.publish,
        on_published=publish_faults if options.publish else None,
    )


if __name__ == "__main__":
    raise SystemExit(main())
