"""Copy every table and view of one Postgres schema into one SQLite file on S3, for a reader who may ask it anything.

    python -m nousergon_lib.table_copy --schema SCHEMA --bucket BUCKET --check-id ID --cadence-minutes N
        --grace-minutes N [--publish]

An agent that writes its own SQL gets this file and a sandbox with ``sqlite3``, never a login: a query that is slow or
meant to do harm then uses up its sandbox, not the shared database. The file is of one moment, because one
transaction reads it all, and the table ``copy_info`` says which (``copied_at``, UTC). It is stored as
``ops/checks/<check id>/<schema>.sqlite`` only when it is complete, so a reader never sees half a copy, and after a failed
run the old one, which says its age.

SQLite has fewer types than Postgres. Whole numbers and text stay as they are, any other number becomes a floating-point
one, true and false become 1 and 0, a time its ISO text with the offset, a document its JSON, and the rest its text.

``DATABASE_URL`` holds the login. Without ``--publish`` the copy is made and thrown away. :func:`nousergon_lib.run_check.run_check`
publishes the verdict. Needs the ``[console-metrics]`` extra.
"""

from __future__ import annotations

import argparse
import importlib
import json
import sqlite3
import tempfile
from collections.abc import Sequence
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Protocol, cast
from uuid import uuid4

from krepis.rehearsal import namespaced_key, rehearsal_token

from nousergon_lib.argument_pattern import argument_pattern
from nousergon_lib.fleet_check_result import CHECKS_PREFIX, failure_location
from nousergon_lib.required_env import required_env
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.step_log import step_log

#: The module's fixed name in ``pg_stat_activity``.
COMPONENT = "table-copy"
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


def measure(schema: str, bucket: str, check_id: str, publish: bool, now: datetime) -> list[Measurement]:
    run_id, database_url = uuid4().hex, required_env("DATABASE_URL")
    key = namespaced_key(f"{CHECKS_PREFIX}{check_id}/{schema}.sqlite", rehearsal_token())
    try:
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder, "copy.sqlite")
            rows = copy(database_url, schema, file)
            detail = f"{len(rows)} tables, {sum(rows.values())} rows, {file.stat().st_size / 2**20:.1f} MiB"
            if publish:
                cast("_S3", importlib.import_module("boto3").client("s3")).upload_file(str(file), bucket, key)
        state = "ok"
    except Exception as exc:  # noqa: BLE001 - the old copy stays, and says its age
        state, detail = "unknown", f"no new copy: {failure_location(exc)}"
    step_log(check_id, "copy", run_id, state=state, detail=detail)
    return [Measurement(key="copy", state=state, detail=detail, observed_at=now, max_age=MAX_AGE, final_at=now)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.table_copy", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--schema", required=True, type=argument_pattern(r"[a-z_][a-z0-9_]*", "a schema name"))
    _ = parser.add_argument("--bucket", required=True, help="S3 bucket of the copy and of the check's record")
    _ = parser.add_argument("--check-id", required=True)
    _ = parser.add_argument("--cadence-minutes", type=int, required=True, help="minutes between scheduled runs")
    _ = parser.add_argument("--grace-minutes", type=int, required=True, help="minutes a run may be late")
    _ = parser.add_argument("--publish", action="store_true", help="store and publish; only the scheduled unit does")
    args = parser.parse_args(argv)
    bucket, check_id, publish = cast(str, args.bucket), cast(str, args.check_id), cast(bool, args.publish)
    now = datetime.now(timezone.utc)
    return run_check(
        check_id, lambda: measure(cast(str, args.schema), bucket, check_id, publish, now),
        label="Copy of the tables", expected=("copy",), bucket=bucket,
        cadence_minutes=cast(int, args.cadence_minutes), grace_minutes=cast(int, args.grace_minutes), publish=publish,
    )


if __name__ == "__main__":
    raise SystemExit(main())
