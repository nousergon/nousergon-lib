"""The ledger's Postgres tables, its local readback and the outbox that waits for the write window.

Every run folds its readings into the local readback and keeps the changed rows as the outbox, in
one state file written by replace. Only the first run inside an hourly write window flushes the
outbox, in one transaction, and replaces the readback with what the database then holds. A day's
row is replaced only by a later reading of that same day; a filled (``backfill``) day never
replaces anything, so a replayed outbox changes nothing that a newer run wrote.

The same window's run then writes what the console reads (:func:`write_console`): the page's
current rows into ``<cost table>_lines``, rewritten whole, and each run's health line into
``<cost table>_health``, kept 90 days, both in one transaction. The console's read-only role may
read only its own schema, so the ledger also keeps views there over its tables (:data:`VIEW_COLUMNS`).
A view runs with its owner's rights: the console's role needs no grant on the ledger's schema.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Protocol, cast

from nousergon_lib.pg_schema import create_schema

Values = tuple[object, ...]
RowKey = tuple[object, object]

COLUMNS = (
    "billing_period",
    "day",
    "line_id",
    "provider",
    "label",
    "budget_usd",
    "mtd_usd",
    "forecast_usd",
    "data_days",
    "source",
    "read_at",
    "written_at",
    "data_through",
    "credit_usd",
    "paid_forecast_usd",
)
MONTH_FIELDS = (
    "line_id",
    "provider",
    "label",
    "day",
    "budget_usd",
    "mtd_usd",
    "forecast_usd",
    "data_days",
    "source",
    "read_at",
    "data_through",
    "credit_usd",
    "paid_forecast_usd",
)
USAGE_COLUMNS = (
    "model",
    "hour",
    "week_resets_at",
    "meter_pct",
    "backstop_pct",
    "night",
    "source",
    "read_at",
    "written_at",
)
WEEK = timedelta(hours=168)
WEEK_FIELDS = ("model", "hour", "week_resets_at", "meter_pct", "backstop_pct", "read_at", "source", "night")

#: The current page rows the console reads, one per line, ``total`` and ``aws-subtotal`` included.
LINE_COLUMNS = (
    "line_id",
    "provider",
    "label",
    "budget_usd",
    "mtd_usd",
    "forecast_usd",
    "paid_forecast_usd",
    "credit_usd",
    "verdict",
    "verdict_label",
    "note",
    "as_of",
)
HEALTH_COLUMNS = ("checked_at", "status", "conditions")
#: Health rows older than this are deleted in the transaction that writes the newest.
HEALTH_DAYS = 90
#: Most health lines the state file queues while console writes fail: a week of 5-minute runs.
HEALTH_QUEUE_MAX = 2016

#: The console reads these views by name and column, so renaming one or a column breaks it. Each
#: selects a list of columns: CREATE OR REPLACE VIEW can add a column at the end but cannot drop,
#: rename or reorder one, so such a change needs a DROP VIEW first, which this module never runs.
VIEW_COLUMNS = {
    "cost_day": (
        "billing_period",
        "day",
        "line_id",
        "provider",
        "label",
        "budget_usd",
        "mtd_usd",
        "forecast_usd",
        "data_days",
        "data_through",
        "credit_usd",
        "paid_forecast_usd",
        "source",
        "read_at",
    ),
    "usage_hour": ("model", "hour", "week_resets_at", "meter_pct", "backstop_pct", "night"),
    "cost_lines": LINE_COLUMNS,
    "cost_health": HEALTH_COLUMNS,
    "allowance_day": ("day", "source", "unit", "used", "even", "will_lapse", "ends"),
}
#: The comment each view carries: who made it, and a digest of the exact statement that did. A view
#: is made again only when its comment differs, so an unchanged view is never locked to be replaced.
VIEW_MARK = "cost ledger {mode} {digest}"

#: Nullable columns the cost table gained after its first shape (name, type).
ADDED_COLUMNS = (("data_through", "date"), ("credit_usd", "numeric(12,2)"), ("paid_forecast_usd", "numeric(12,2)"))
#: The state file's format. A file of another format, such as the ops ledger's, is refused, never read.
STATE_VERSION = 2

#: Positions in a MONTH_FIELDS row.
LINE, PROVIDER, LABEL, DAY, BUDGET, MTD, FORECAST, DAYS, SOURCE, READ_AT, THROUGH, CREDIT, PAID_FORECAST = range(13)


class Cursor(Protocol):
    def execute(self, query: str, values: Sequence[object] | None = None) -> object: ...
    def fetchall(self) -> Sequence[Sequence[object]]: ...
    def close(self) -> None: ...


class Connection(Protocol):
    def cursor(self) -> Cursor: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...
    def close(self) -> None: ...


@dataclass(frozen=True)
class Statements:
    """Every statement the ledger runs, for one pair of tables."""

    schema: str
    cost: str
    usage: str
    #: The console's schema, which its read-only role reads. Views only: no table of the ledger's is there.
    console: str = "console"
    #: ``live`` or ``shadow``. A shadow ledger never replaces a view the live ledger made.
    mode: str = "shadow"

    @property
    def lines(self) -> str:
        """The page's current rows, beside the cost table, so a shadow ledger has its own."""
        return f"{self.cost}_lines"

    @property
    def health(self) -> str:
        """One health line per run, beside the cost table, so a shadow ledger has its own."""
        return f"{self.cost}_health"

    @property
    def create_schema(self) -> str:
        return create_schema(self.schema)

    @property
    def create_cost(self) -> str:
        return (
            f"CREATE TABLE IF NOT EXISTS {self.cost} ("
            "billing_period text NOT NULL, day date NOT NULL, line_id text NOT NULL, "
            "provider text NOT NULL, label text NOT NULL, budget_usd numeric(12,2), "
            "mtd_usd numeric(12,2), forecast_usd numeric(12,2), data_days integer, "
            "source text NOT NULL CHECK (source IN ('reading', 'backfill')), "
            "read_at timestamptz NOT NULL, written_at timestamptz NOT NULL, data_through date, "
            "PRIMARY KEY (line_id, day))"
        )

    @property
    def added(self) -> dict[str, str]:
        """Nullable columns added after the table's first shape, by name: nothing is dropped or rewritten."""
        return {name: f"ALTER TABLE {self.cost} ADD COLUMN IF NOT EXISTS {name} {kind}" for name, kind in ADDED_COLUMNS}

    @property
    def added_columns(self) -> tuple[str, ...]:
        return tuple(self.added.values())

    @property
    def present_columns(self) -> str:
        """The cost table's columns, so a schema change runs only when one is missing."""
        return "SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = %s"

    @property
    def cost_table_parts(self) -> tuple[str, str]:
        schema, _, table = self.cost.partition(".")
        return schema, table

    @property
    def create_usage(self) -> str:
        return (
            f"CREATE TABLE IF NOT EXISTS {self.usage} ("
            "model text NOT NULL, hour timestamptz NOT NULL, week_resets_at timestamptz NOT NULL, "
            "meter_pct numeric(6,2), backstop_pct numeric(6,2), night text, "
            "source text NOT NULL CHECK (source IN ('reading', 'backfill')), "
            "read_at timestamptz NOT NULL, written_at timestamptz NOT NULL, PRIMARY KEY (model, hour))"
        )

    def _insert(self, table: str, columns: tuple[str, ...], keys: str) -> str:
        # S608: names are this module's constants and config.Ident identifiers; values are bound parameters.
        return (
            f"INSERT INTO {table} ({', '.join(columns)}) "  # noqa: S608
            f"VALUES ({', '.join('%s' for _ in columns)}) ON CONFLICT ({keys}) "
        )

    def _upsert(self, table: str, columns: tuple[str, ...], keys: tuple[str, str]) -> str:
        """A reading replaces a filled row, or an earlier reading of the same key; never a later one."""
        return (
            self._insert(table, columns, ", ".join(keys))
            + "DO UPDATE SET "
            + ", ".join(f"{c}=EXCLUDED.{c}" for c in columns if c not in keys)
            + f" WHERE {table}.source = 'backfill' OR {table}.read_at <= EXCLUDED.read_at"
        )

    @property
    def upsert_reading(self) -> str:
        return self._upsert(self.cost, COLUMNS, ("line_id", "day"))

    @property
    def insert_backfill(self) -> str:
        return self._insert(self.cost, COLUMNS, "line_id, day") + "DO NOTHING"

    @property
    def upsert_usage(self) -> str:
        return self._upsert(self.usage, USAGE_COLUMNS, ("model", "hour"))

    @property
    def insert_usage_backfill(self) -> str:
        return self._insert(self.usage, USAGE_COLUMNS, "model, hour") + "DO NOTHING"

    @property
    def month(self) -> str:
        return f"SELECT {', '.join(MONTH_FIELDS)} FROM {self.cost} WHERE billing_period = %s ORDER BY line_id, day"  # noqa: S608

    @property
    def week(self) -> str:
        return (
            f"SELECT {', '.join(WEEK_FIELDS)} FROM {self.usage} "  # noqa: S608
            "WHERE model = %s AND week_resets_at = %s ORDER BY hour"
        )

    # ------------------------------------------------------------------ what the console reads

    @property
    def create_lines(self) -> str:
        # verdict holds the page's code: over now, going over, no budget, on track, too early,
        # uncapped trial, stale or unknown (page.GROUP); verdict_label the text the page shows.
        return (
            f"CREATE TABLE IF NOT EXISTS {self.lines} ("
            "line_id text PRIMARY KEY, provider text NOT NULL, label text NOT NULL, "
            "budget_usd numeric(12,2), mtd_usd numeric(12,2), forecast_usd numeric(12,2), "
            "paid_forecast_usd numeric(12,2), credit_usd numeric(12,2), verdict text NOT NULL, "
            "verdict_label text NOT NULL, note text NOT NULL, as_of date NOT NULL)"
        )

    @property
    def create_health(self) -> str:
        return (
            f"CREATE TABLE IF NOT EXISTS {self.health} ("
            "checked_at timestamptz PRIMARY KEY, status text NOT NULL, conditions jsonb NOT NULL)"
        )

    @property
    def clear_lines(self) -> str:
        """The page's rows are replaced whole: a line gone from the page leaves the table too."""
        return f"DELETE FROM {self.lines}"  # noqa: S608

    @property
    def insert_line(self) -> str:
        return (
            f"INSERT INTO {self.lines} ({', '.join(LINE_COLUMNS)}) "  # noqa: S608
            f"VALUES ({', '.join('%s' for _ in LINE_COLUMNS)})"
        )

    @property
    def insert_health(self) -> str:
        """A replayed health line, after a commit whose answer was lost, changes nothing."""
        return (
            f"INSERT INTO {self.health} ({', '.join(HEALTH_COLUMNS)}) "  # noqa: S608
            "VALUES (%s, %s, %s::jsonb) ON CONFLICT (checked_at) DO NOTHING"
        )

    @property
    def retain_health(self) -> str:
        return f"DELETE FROM {self.health} WHERE checked_at < now() - interval '{HEALTH_DAYS} days'"  # noqa: S608

    @property
    def create_console(self) -> str:
        return create_schema(self.console)

    @property
    def view_marks(self) -> str:
        """Each view in the console's schema with its comment, so a view is made only when it differs."""
        return (
            "SELECT c.relname, obj_description(c.oid, 'pg_class') FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s AND c.relkind = 'v'"
        )

    def _view(self, name: str, table: str) -> str:
        return (
            f"CREATE OR REPLACE VIEW {self.console}.{name} AS "  # noqa: S608
            f"SELECT {', '.join(VIEW_COLUMNS[name])} FROM {table}"
        )

    @property
    def _allowance_day(self) -> str:
        """Keep the last hour even when unmeasured. Postgres GREATEST alone would turn null into zero."""
        seconds = int(WEEK.total_seconds())
        return self._view(
            "allowance_day",
            "(SELECT day, model AS source, 'pct'::text AS unit, meter_pct AS used, 100 * passed AS even, "  # noqa: S608
            "CASE WHEN meter_pct IS NOT NULL AND passed IS NOT NULL "
            "THEN GREATEST(0, 100 - meter_pct / passed) END AS will_lapse, ends "
            "FROM (SELECT DISTINCT ON (model, day) model, (hour AT TIME ZONE 'UTC')::date AS day, "
            "meter_pct, (week_resets_at AT TIME ZONE 'UTC')::date AS ends, "
            "CASE WHEN week_resets_at IS NOT NULL THEN "
            f"GREATEST(3600, {seconds} - EXTRACT(EPOCH FROM (week_resets_at - hour))::numeric) "
            f"/ {seconds} END AS passed "
            f"FROM {self.usage} ORDER BY model, day, hour DESC) AS latest) AS daily",
        )

    @property
    def views(self) -> dict[str, str]:
        """Each view's statement, by name, over the tables this ledger writes: at cutover the live
        ledger points the same names at its own tables."""
        return {
            "cost_day": self._view("cost_day", self.cost),
            "usage_hour": self._view("usage_hour", self.usage),
            "cost_lines": self._view("cost_lines", self.lines),
            "cost_health": self._view("cost_health", self.health),
            "allowance_day": self._allowance_day,
        }

    def mark(self, name: str) -> str:
        """The comment a view made by this ledger carries."""
        digest = hashlib.sha256(self.views[name].encode()).hexdigest()[:16]
        return VIEW_MARK.format(mode=self.mode, digest=digest)

    def comment(self, name: str) -> str:
        return f"COMMENT ON VIEW {self.console}.{name} IS '{self.mark(name)}'"

    def all(self) -> tuple[str, ...]:
        return (
            self.create_schema,
            self.create_cost,
            *self.added_columns,
            self.present_columns,
            self.create_usage,
            self.upsert_reading,
            self.insert_backfill,
            self.upsert_usage,
            self.insert_usage_backfill,
            self.month,
            self.week,
            *self.console_statements,
        )

    @property
    def console_statements(self) -> tuple[str, ...]:
        return (
            self.create_lines,
            self.create_health,
            self.clear_lines,
            self.insert_line,
            self.insert_health,
            self.retain_health,
            self.create_console,
            self.view_marks,
            *self.views.values(),
            *(self.comment(name) for name in self.views),
        )

    def _exact(self) -> tuple[str, ...]:
        """Statements allowed by their exact text only: the schema changes (nullable columns, nothing
        dropped), the console's views and their lookups, and the two deletes of the console's tables."""
        return (
            self.create_schema,
            *self.added_columns,
            self.present_columns,
            self.clear_lines,
            self.retain_health,
            self.create_console,
            self.view_marks,
            *self.views.values(),
            *(self.comment(name) for name in self.views),
        )

    def check(self, query: str) -> None:
        """Every statement stays inside the ledger's tables: refuse anything else before it runs."""
        if query.lower().strip() in (q.lower() for q in self._exact()):
            return
        sql = re.sub(r"'[a-z_]*'", "''", query.lower()).strip()
        if re.search(r"[;\"$]|--|/\*|\b(drop|truncate|grant|revoke|alter|copy|call|execute|delete|returning)\b", sql):
            raise ValueError("statement outside the cost ledger fence")
        if not re.match(r"^(create table if not exists|insert into|select)\s", sql):
            raise ValueError("unsupported cost ledger operation")
        refs = re.findall(r"\b(?:table if not exists|into|from|join)\s+([^\s(,]+)", sql)
        if not refs or any(ref not in (self.cost, self.usage, self.lines, self.health) for ref in refs):
            raise ValueError("relation outside the cost ledger")


# ----------------------------------------------------------------------------- local state


class StateFormatError(ValueError):
    """The state file is not this ledger's format (another writer's, or an older one): refused, not read."""


def atomic_write(path: Path, text: str) -> None:
    """Write a sibling file, flush it to disk, rename it over ``path`` and flush the directory, so a
    crash or power loss leaves the old file or the new one, whole."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        _ = handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    _ = tmp.replace(path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


Week = tuple[str, datetime, list[Values]]


def _f(v: object) -> object:
    """Numeric columns arrive as Decimal from psycopg2."""
    return float(str(v)) if v is not None and not isinstance(v, (int, float, str, date)) else v


def numeric(value: object) -> float | None:
    """Two decimal places, as the tables store them, before comparing or publishing a buffered value."""
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if value is not None else None


def _tag(v: object) -> object:
    if isinstance(v, datetime):
        return {"t": v.isoformat()}
    if isinstance(v, date):
        return {"d": v.isoformat()}
    return _f(v)


def _untag(v: object) -> object:
    if isinstance(v, dict):
        tagged = cast(dict[str, str], v)
        return datetime.fromisoformat(tagged["t"]) if "t" in tagged else date.fromisoformat(tagged["d"])
    return v


def _encode(rows: Sequence[Sequence[object]]) -> list[list[object]]:
    return [[_tag(c) for c in row] for row in rows]


def _decode(rows: object) -> list[Values]:
    return [tuple(_untag(c) for c in row) for row in cast(list[list[object]], rows)]


@dataclass
class LedgerState:
    """The readback (``month``, ``weeks``), the outbox (``costs``, ``usage``) and the last window claimed."""

    period: str = ""
    month: list[Values] = field(default_factory=lambda: [])
    weeks: list[Week] = field(default_factory=lambda: [])
    costs: list[Values] = field(default_factory=lambda: [])
    usage: list[Values] = field(default_factory=lambda: [])
    window: datetime | None = None
    #: When the outbox last went from empty to holding rows; cleared by a flush.
    pending_since: datetime | None = None
    #: Each recently closed month's lines as the ledger held them at month end (see month_end_lines),
    #: kept until the month's closed record carries them: the config by then holds the next month's budgets.
    closed: dict[str, dict[str, dict[str, object]]] = field(default_factory=lambda: {})
    #: Each run's health line (checked_at, status, conditions as JSON) not yet in the health table.
    health: list[tuple[str, str, str]] = field(default_factory=lambda: [])
    #: The (line_id, month) pairs whose over-budget page was delivered: one page per line per month.
    budget_paged: list[tuple[str, str]] = field(default_factory=lambda: [])

    def note_health(self, doc: Mapping[str, object]) -> None:
        """Queue the run's health line for the next write, dropping any past the table's retention and
        the oldest past ``HEALTH_QUEUE_MAX``, so a long console outage cannot bloat the state file."""
        checked_at = datetime.fromisoformat(str(doc["generated_utc"]))
        oldest = checked_at - timedelta(days=HEALTH_DAYS)
        kept = [h for h in self.health if datetime.fromisoformat(h[0]) >= oldest]
        line = (checked_at.isoformat(), str(doc["status"]), json.dumps(doc["conditions"]))
        self.health = [*kept[-(HEALTH_QUEUE_MAX - 1) :], line]

    def note_pending(self, now: datetime) -> None:
        if not (self.costs or self.usage):
            self.pending_since = None
        elif self.pending_since is None:
            self.pending_since = now

    @classmethod
    def load(cls, path: Path) -> LedgerState:
        """A missing file is a first run. An unreadable one raises: the outbox in it is not thrown away."""
        if not path.exists():
            return cls()
        parsed: object = json.loads(path.read_text())
        body = cast(dict[str, object], parsed) if isinstance(parsed, dict) else {}
        if body.get("version") != STATE_VERSION:
            raise StateFormatError(f"{path.name} is not a version {STATE_VERSION} cost ledger state file")
        widths = {"month": len(MONTH_FIELDS), "costs": len(COLUMNS), "usage": len(USAGE_COLUMNS)}
        for name, width in widths.items():
            rows = cast(list[list[object]], body[name])
            if any(len(row) != width for row in rows):
                raise StateFormatError(f"{path.name}: a {name} row is not {width} wide")
        for _, _, rows in cast(list[tuple[str, str, list[list[object]]]], body["weeks"]):
            if any(len(row) != len(WEEK_FIELDS) for row in rows):
                raise StateFormatError(f"{path.name}: a weeks row is not {len(WEEK_FIELDS)} wide")
        weeks: list[Week] = [
            (m, datetime.fromisoformat(resets), _decode(rows))
            for m, resets, rows in cast(list[tuple[str, str, object]], body["weeks"])
        ]
        window, since = body.get("window"), body.get("pending_since")
        closed = body.get("closed")
        health = body.get("health")
        # Absent from a state file written before budget pages: nothing paged yet.
        budget_paged = body.get("budget_paged")
        return cls(
            str(body["period"]),
            _decode(body["month"]),
            weeks,
            _decode(body["costs"]),
            _decode(body["usage"]),
            datetime.fromisoformat(window) if isinstance(window, str) else None,
            datetime.fromisoformat(since) if isinstance(since, str) else None,
            cast(dict[str, dict[str, dict[str, object]]], closed) if isinstance(closed, dict) else {},
            [(str(a), str(b), str(c)) for a, b, c in cast(list[list[object]], health)]
            if isinstance(health, list)
            else [],
            [(str(a), str(b)) for a, b in cast(list[list[object]], budget_paged)]
            if isinstance(budget_paged, list)
            else [],
        )

    def save(self, path: Path) -> None:
        """Write a sibling file and rename it over the old one: a kill leaves one whole file or the other."""
        body = {
            "version": STATE_VERSION,
            "period": self.period,
            "month": _encode(self.month),
            "weeks": [[m, resets.isoformat(), _encode(rows)] for m, resets, rows in self.weeks],
            "costs": _encode(self.costs),
            "usage": _encode(self.usage),
            "window": self.window.isoformat() if self.window is not None else None,
            "pending_since": self.pending_since.isoformat() if self.pending_since is not None else None,
            "closed": self.closed,
            "health": [list(h) for h in self.health],
            "budget_paged": [list(p) for p in self.budget_paged],
        }
        atomic_write(path, json.dumps(body))


def _usd(value: object) -> float | None:
    return None if value is None else round(float(cast(float, value)), 2)


def month_end_lines(month: Sequence[Values], credited: Collection[str]) -> dict[str, dict[str, object]]:
    """Each line's month-end budget and figures from its last day in the readback. A credited line also
    carries its credit and paid split, unknown (None) when the split was unknown."""
    last: dict[str, Values] = {}
    for r in sorted(month, key=lambda r: cast(date, r[DAY])):
        last[str(r[LINE])] = r
    out: dict[str, dict[str, object]] = {}
    for line_id, r in sorted(last.items()):
        mtd = _usd(r[MTD])
        entry: dict[str, object] = {
            "provider": r[PROVIDER],
            "label": r[LABEL],
            "day": cast(date, r[DAY]).isoformat(),
            "budget_usd": _usd(r[BUDGET]),
            "mtd_usd": mtd,
        }
        if line_id in credited:
            credit = _usd(r[CREDIT])
            entry["credit_usd"] = credit
            entry["paid_usd"] = None if credit is None or mtd is None else round(mtd - credit, 2)
        out[line_id] = entry
    return out


def buffer(
    stored: dict[RowKey, Values],
    pending: dict[RowKey, Values],
    candidates: Sequence[Values],
    columns: tuple[str, ...],
    fields: tuple[str, ...],
    keys: tuple[str, str],
    *,
    synthetic_read_at: bool = False,
) -> bool:
    """Fold insert values into the readback with the tables' own precedence, and queue each change.

    ``synthetic_read_at``: the reading's time is this run's, so a row equal in everything else is
    not a change.
    """
    changed = False
    source, read_at = fields.index("source"), fields.index("read_at")
    for values in candidates:
        row = dict(zip(columns, values))
        key = (row[keys[0]], row[keys[1]])
        projected = tuple(row[name] for name in fields)
        old = stored.get(key)
        if old is not None:
            comparable = tuple(old)
            if synthetic_read_at:
                comparable = (*old[:read_at], row["read_at"], *old[read_at + 1 :])
            if (
                row["source"] == "backfill"
                or projected == comparable
                or (old[source] != "backfill" and cast(datetime, old[read_at]) > cast(datetime, row["read_at"]))
            ):
                continue
        stored[key] = projected
        pending[key] = values
        changed = True
    return changed


def ensure_tables(cur: Cursor, sql: Statements) -> None:
    """The schema and both tables, and each column added since the cost table's first shape that it lacks."""
    for query in (sql.create_schema, sql.create_cost, sql.create_usage):
        cur.execute(query)
    cur.execute(sql.present_columns, sql.cost_table_parts)
    present = {str(row[0]) for row in cur.fetchall()}
    for name, query in sql.added.items():
        if name not in present:
            cur.execute(query)


def flush(conn: Connection, sql: Statements, state: LedgerState) -> None:
    """Write the outbox in one transaction and replace the readback with what the tables hold.

    On any error the transaction is rolled back and the outbox is kept for the next window. A commit
    whose answer was lost is safe to replay: the upserts only ever let a later reading win.
    """
    for query in sql.all():
        sql.check(query)
    cur = conn.cursor()
    try:
        ensure_tables(cur, sql)
        for cost in state.costs:
            cur.execute(
                sql.insert_backfill if cost[COLUMNS.index("source")] == "backfill" else sql.upsert_reading, cost
            )
        for usage in state.usage:
            cur.execute(
                sql.insert_usage_backfill if usage[USAGE_COLUMNS.index("source")] == "backfill" else sql.upsert_usage,
                usage,
            )
        cur.execute(sql.month, (state.period,))
        month: list[Values] = [tuple(_f(c) for c in row) for row in cur.fetchall()]
        weeks: list[Week] = []
        for model, resets, _ in state.weeks:
            cur.execute(sql.week, (model, resets))
            weeks.append((model, resets, [tuple(_f(c) for c in row) for row in cur.fetchall()]))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
    state.month, state.weeks = month, weeks
    state.costs.clear()
    state.usage.clear()
    state.pending_since = None


def line_values(row: Mapping[str, object]) -> Values:
    """A page row (:func:`.page.page_rows`) as a row of the lines table, in LINE_COLUMNS order.

    The figures mean what they mean in the cost table: ``mtd_usd`` and ``forecast_usd`` are gross,
    ``paid_forecast_usd`` is the page's paid forecast and ``credit_usd`` what a credit paid, so paid
    month to date is ``mtd_usd - credit_usd``. ``verdict`` is the page's code, ``verdict_label`` its text.
    """
    return (
        row["line_id"],
        row["provider"],
        row["service"],
        numeric(row.get("budget_usd")),
        numeric(row.get("gross_mtd_usd")),
        numeric(row.get("gross_forecast_usd")),
        numeric(row.get("forecast_usd")),
        numeric(row.get("credit_usd")),
        row["status"],
        row["verdict"],
        row["note"],
        date.fromisoformat(str(row["as_of"])),
    )


def write_console(
    conn: Connection,
    sql: Statements,
    rows: Sequence[Mapping[str, object]],
    state: LedgerState,
    *,
    tables_ready: bool = False,
) -> list[str]:
    """In one transaction: replace the lines table with ``rows``, add the queued health lines, delete
    those past retention, and make each console view whose comment differs. Returns the views made.

    ``tables_ready``: the flush in this connection already made the cost and usage tables. On any
    error the transaction is rolled back and the health lines stay queued for the next window.
    """
    for query in sql.console_statements:
        sql.check(query)
    cur = conn.cursor()
    try:
        for query in (sql.create_lines, sql.create_health):
            cur.execute(query)
        cur.execute(sql.clear_lines)
        for row in rows:
            cur.execute(sql.insert_line, line_values(row))
        for line in state.health:
            cur.execute(sql.insert_health, line)
        cur.execute(sql.retain_health)
        cur.execute(sql.view_marks, (sql.console,))
        marks = {str(name): (str(mark) if mark is not None else None) for name, mark in cur.fetchall()}
        live = VIEW_MARK.format(mode="live", digest="")
        changed = [
            name
            for name in sql.views
            if marks.get(name) != sql.mark(name)
            and not (sql.mode != "live" and (marks.get(name) or "").startswith(live))
        ]
        if changed:
            if not tables_ready:
                ensure_tables(cur, sql)
            cur.execute(sql.create_console)
            for name in changed:
                cur.execute(sql.views[name])
                cur.execute(sql.comment(name))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
    state.health = []
    return changed
