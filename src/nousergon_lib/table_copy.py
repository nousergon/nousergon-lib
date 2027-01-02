"""Copy every table and view of one Postgres schema into one SQLite file on S3, for a reader who may ask it anything.

    python -m nousergon_lib.table_copy --schema SCHEMA --bucket BUCKET --check-id ID --cadence-minutes N
        --grace-minutes N [--log-group NAME --log-units-sql FILE] [--rows-sql FILE] [--publish]

An agent that writes its own SQL gets this file and a sandbox with ``sqlite3``, never a login: a query that is slow or
meant to do harm then uses up its sandbox, not the shared database. The file is of one moment, because one
transaction reads it all, and the table ``copy_info`` says which (``copied_at``, UTC). It is stored as
``ops/checks/<check id>/<schema>.sqlite`` only when it is complete, so a reader never sees half a copy, and after a failed
run the old one, which says its age.

With ``--log-group``, the query in ``--log-units-sql`` names failed units in its ``unit`` column, without .service.
Before listing rows, add their last day of CloudWatch logs as ``failure_log``. A unit whose log can't be read is
counted in the measurement, which is then unknown; the lines of the others stay. A log failure leaves the copy available.

``--rows-sql`` names a YAML file with either ``sql``, one query stored as ``rows.json``, or ``lists``, a mapping from
names to queries stored as ``<name>.json`` beside the copy. Names match ``[a-z][a-z0-9-]*`` except ``latest``, the verdict.
A failed query leaves its previous list in place and the other queries still run.

SQLite has fewer types than Postgres. Whole numbers and text stay as they are, any other number becomes a floating-point
one, true and false become 1 and 0, a time its ISO text with the offset, a document its JSON, and the rest its text.

``DATABASE_URL`` holds the login. Without ``--publish`` the copy is made and thrown away. :func:`nousergon_lib.run_check.run_check`
publishes the verdict. Needs the ``[console-metrics]`` extra.
"""

from __future__ import annotations

import argparse
import importlib
import json
import re
import sqlite3
import tempfile
from collections import deque
from collections.abc import Sequence
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Literal, NotRequired, Protocol, TypedDict, cast
from uuid import uuid4

from krepis.rehearsal import namespaced_key, rehearsal_token

from nousergon_lib.argument_pattern import argument_pattern
from nousergon_lib.fleet_check_result import CHECKS_PREFIX, failure_location
from nousergon_lib.required_env import required_env
from nousergon_lib.run_check import DEFAULT_ROWS_NAME, Measurement, rows_key, run_check, store_rows
from nousergon_lib.step_log import step_log
from nousergon_lib.yaml_strict import safe_load_unique

#: The module's fixed name in ``pg_stat_activity``.
COMPONENT = "table-copy"
FAILURE_LOG = "failure-log"
MAX_AGE = timedelta(hours=2)
#: Rows in memory at once.
PAGE = 2000
RELATIONS = """SELECT relname FROM pg_class WHERE relnamespace = to_regnamespace(%s) AND relkind IN ('r', 'p', 'v', 'm')
    AND NOT relispartition ORDER BY relname"""


class _S3(Protocol):
    def upload_file(self, Filename: str, Bucket: str, Key: str) -> None: ...  # noqa: N803 - boto3's spelling


def _plain(value: object) -> int | float | str | None:
    if value is None or isinstance(value, (int, float, str)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return json.dumps(value, default=str) if isinstance(value, (dict, list)) else str(value)


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def copy(database_url: str, schema: str, target: Path) -> dict[str, int]:
    """Write the new file ``target`` and return the rows of each table."""
    import psycopg2
    from psycopg2 import sql

    with closing(psycopg2.connect(database_url, connect_timeout=10, application_name=COMPONENT)) as source:
        source.set_session(isolation_level="REPEATABLE READ", readonly=True)
        with source.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '60s'")
            cursor.execute("SELECT now()")
            moment = cast("tuple[datetime]", cursor.fetchone())[0].astimezone(timezone.utc)
            cursor.execute(RELATIONS, (schema,))
            names = [row[0] for row in cast("list[tuple[str]]", cursor.fetchall())]
        if not names:
            raise LookupError("no table to copy")
        rows: dict[str, int] = {}
        with closing(sqlite3.connect(target)) as file, file:
            _ = file.execute("CREATE TABLE copy_info (copied_at)")
            _ = file.execute("INSERT INTO copy_info VALUES (?)", (moment.isoformat(timespec="seconds"),))
            for name in names:
                with source.cursor(f"copy_{len(rows)}") as cursor:  # a named cursor stays on the server
                    cursor.execute(sql.SQL("SELECT * FROM {}.{}").format(sql.Identifier(schema), sql.Identifier(name)))
                    page = cast("list[tuple[object, ...]]", cursor.fetchmany(PAGE))
                    columns = [_quoted(column.name) for column in cursor.description or ()]
                    _ = file.execute(f"CREATE TABLE {_quoted(name)} ({', '.join(columns)})")
                    insert = f"INSERT INTO {_quoted(name)} VALUES ({', '.join('?' * len(columns))})"  # noqa: S608 - both quoted
                    rows[name] = 0
                    while page:
                        _ = file.executemany(insert, [tuple(map(_plain, row)) for row in page])
                        rows[name] += len(page)
                        page = cast("list[tuple[object, ...]]", cursor.fetchmany(PAGE))
    return rows


def listed(file: Path, query: str) -> list[dict[str, object]]:
    """What the query returns from the copy, one mapping for each row."""
    with closing(sqlite3.connect(f"{file.resolve().as_uri()}?mode=ro", uri=True)) as made:
        made.row_factory = sqlite3.Row
        cursor = made.execute(query)
        if cursor.description is None:
            raise ValueError("expected a query returning rows")
        return [dict(cast("sqlite3.Row", row)) for row in cursor]


def _query(path: Path) -> str:
    return cast("dict[str, str]", safe_load_unique(path.read_text(encoding="utf-8")))["sql"]


def _queries(path: Path, check_id: str) -> dict[str, object]:
    loaded = safe_load_unique(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("expected a mapping")
    config = cast("dict[str, object]", loaded)
    if "sql" in config and "lists" not in config:
        return {DEFAULT_ROWS_NAME: config["sql"]}
    if set(config) != {"lists"}:
        raise ValueError("expected either sql or lists")
    queries = config["lists"]
    if not isinstance(queries, dict) or not queries:
        raise ValueError("expected a nonempty mapping of lists")
    for name in cast("dict[object, object]", queries):
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", name):
            raise ValueError("invalid list name")
        _ = rows_key(check_id, name)
    return cast("dict[str, object]", queries)


class _Event(TypedDict):
    timestamp: int
    message: str


class _LogPage(TypedDict):
    events: list[_Event]
    nextToken: NotRequired[str]


class _Logs(Protocol):
    def filter_log_events(self, **kwargs: object) -> _LogPage: ...


def _tail(logs: _Logs, group: str, unit: str, now: datetime) -> deque[tuple[str, str, str]]:
    # FilterLogEvents returns events in time order, even across empty pages.
    pattern = f'{{ $._SYSTEMD_UNIT = "{unit}.service" || $.UNIT = "{unit}.service" }}'
    request: dict[str, object] = {
        "logGroupName": group, "filterPattern": pattern,
        "startTime": int((now - timedelta(days=1)).timestamp() * 1000), "endTime": int(now.timestamp() * 1000),
    }
    lines: deque[tuple[str, str, str]] = deque(maxlen=40)
    for _ in range(20):
        page = logs.filter_log_events(**request)
        for event in page["events"]:
            entry = cast(object, json.loads(event["message"]))
            message = cast("dict[str, object]", entry).get("MESSAGE") if isinstance(entry, dict) else None
            if isinstance(message, str):
                at = datetime.fromtimestamp(event["timestamp"] / 1000, timezone.utc)
                lines.append((unit, at.isoformat(), message[:1000]))
        if "nextToken" not in page:
            return lines
        request["nextToken"] = page["nextToken"]
    raise OverflowError("log pages exhausted before the newest events")


def _failure_log(file: Path, group: str, query: Path, now: datetime) -> tuple[Literal["ok", "unknown"], str]:
    with closing(sqlite3.connect(f"{file.as_uri()}?mode=ro", uri=True)) as made:
        cursor = made.execute(_query(query))
        column = [item[0] for item in cursor.description].index("unit")
        names = [row[column] for row in cast("list[tuple[object, ...]]", cursor.fetchmany(40))]
    valid = [name for name in names if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9@_.-]{1,120}", name)]
    units = dict.fromkeys(valid)
    lines: list[tuple[str, str, str]] = []
    unreadable: list[str] = []
    if units:
        logs = cast("_Logs", importlib.import_module("boto3").client("logs"))
        for unit in units:
            try:
                lines.extend(_tail(logs, group, unit, now))
            except Exception as exc:  # noqa: BLE001 - one unit must not hold up another
                unreadable.append(failure_location(exc))
    lines.sort(key=lambda row: datetime.fromisoformat(row[1]))
    with closing(sqlite3.connect(file)) as made, made:
        _ = made.execute("BEGIN")  # roll back the table too if an insert fails
        _ = made.execute("CREATE TABLE failure_log (unit, at, line)")
        _ = made.executemany("INSERT INTO failure_log VALUES (?, ?, ?)", lines)
    detail = f"{len(units)} units, {len(lines)} lines, {len(names) - len(valid)} skipped"
    if unreadable:
        return "unknown", f"{detail}, {len(unreadable)} unreadable: {unreadable[0]}"
    return "ok", detail


def measure(schema: str, bucket: str, check_id: str, publish: bool, now: datetime, rows_sql: Path | None = None,
            log_group: str | None = None, log_units_sql: Path | None = None) -> list[Measurement]:
    findings: list[Measurement] = []
    run_id, database_url = uuid4().hex, required_env("DATABASE_URL")
    key = namespaced_key(f"{CHECKS_PREFIX}{check_id}/{schema}.sqlite", rehearsal_token())
    try:
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder, "copy.sqlite")
            rows = copy(database_url, schema, file)
            if log_group is not None and log_units_sql is not None:
                try:
                    log_state, log_detail = _failure_log(file, log_group, log_units_sql, now)
                except Exception as exc:  # noqa: BLE001 - logs must never hold up the copy
                    log_state, log_detail = "unknown", failure_location(exc)
                step_log(check_id, FAILURE_LOG, run_id, state=log_state, detail=log_detail)
                findings.append(Measurement(key=FAILURE_LOG, state=log_state, detail=log_detail,
                                            observed_at=now, max_age=MAX_AGE, final_at=now))
            detail = f"{len(rows)} tables, {sum(rows.values())} rows, {file.stat().st_size / 2**20:.1f} MiB"
            if publish:
                cast("_S3", importlib.import_module("boto3").client("s3")).upload_file(str(file), bucket, key)
            state = "ok"
            if rows_sql is not None:
                for name, query in _queries(rows_sql, check_id).items():
                    try:
                        if not isinstance(query, str):
                            raise ValueError("expected SQL text")
                        found = listed(file, query)
                        # store_rows prints the entire result on a dry run, which could include log lines.
                        if publish or log_group is None:
                            store_rows(check_id, found, bucket=bucket, now=now, publish=publish, name=name)
                        detail += f", {len(found)} rows listed ({name})"
                    except Exception as exc:  # noqa: BLE001 - one list must not hold up another
                        state = "unknown"
                        detail += f", {name} unknown: {failure_location(exc)}"
    except Exception as exc:  # noqa: BLE001 - what was not replaced stays, and says its age
        state, detail = "unknown", f"not finished: {failure_location(exc)}"
    step_log(check_id, "copy", run_id, state=state, detail=detail)
    return [Measurement(key="copy", state=state, detail=detail, observed_at=now, max_age=MAX_AGE, final_at=now), *findings]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.table_copy", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--schema", required=True, type=argument_pattern(r"[a-z_][a-z0-9_]*", "a schema name"))
    _ = parser.add_argument("--bucket", required=True, help="S3 bucket of the copy and of the check's record")
    _ = parser.add_argument("--check-id", required=True)
    _ = parser.add_argument("--cadence-minutes", type=int, required=True, help="minutes between scheduled runs")
    _ = parser.add_argument("--grace-minutes", type=int, required=True, help="minutes a run may be late")
    _ = parser.add_argument("--rows-sql", type=Path, help="YAML file with sql for rows.json or lists of named queries")
    _ = parser.add_argument("--log-group", help="CloudWatch Logs group for failed units")
    _ = parser.add_argument("--log-units-sql", type=Path, help="YAML file with an sql query for failed units")
    _ = parser.add_argument("--publish", action="store_true", help="store and publish; only the scheduled unit does")
    args = parser.parse_args(argv)
    group, units = cast("str | None", args.log_group), cast("Path | None", args.log_units_sql)
    if (group is None) != (units is None):
        parser.error("--log-group and --log-units-sql must be given together")
    bucket, check_id, publish = cast(str, args.bucket), cast(str, args.check_id), cast(bool, args.publish)
    now = datetime.now(timezone.utc)
    return run_check(
        check_id, lambda: measure(cast(str, args.schema), bucket, check_id, publish, now, cast("Path | None", args.rows_sql), group, units),
        label="Copy of the tables", expected=("copy", FAILURE_LOG) if group is not None else ("copy",), bucket=bucket,
        cadence_minutes=cast(int, args.cadence_minutes), grace_minutes=cast(int, args.grace_minutes), publish=publish,
    )


if __name__ == "__main__":
    raise SystemExit(main())
