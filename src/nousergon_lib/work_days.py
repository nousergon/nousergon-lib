"""Keep daily figures per model in Postgres: what was tried and merged, what it cost, and what it would cost by API.

A page shows them for a day, a week, a month or all time, so they are stored as sums and counts only, one row per
source, date, caller, model, role, complexity, kind and repository. A page sums first and divides after.

The settings (``--config``, class :class:`Settings`) name the sources, each read from the check's bucket:

- ``shipru_record``: a check record whose ``days`` list holds Shipru's rows (``shipru metrics --json``). Every run of
  Shipru lists every day of its ledger, so a fact learned late corrects its own day.
- ``praxis_history``: the old engine's history, one line per issue. A ``drafted`` event is an attempt of its family
  on its day; a ``landed`` event is a merge on its day, credited to the family of the last ``drafted`` before it.
  The repository is the line's ``repo``.

What is added to each row, from the settings and never from code:

- ``payment``: ``plan`` when the model starts with one of the ``plans``, else ``api``.
- ``paid_usd``: for ``api``, the source's own cost. For ``plan``, the plan's price for that day (its monthly price
  over the days of the month) times the row's share of that plan's tokens on that day, across all sources.
- ``api_usd``, ``payment`` and ``paid_usd`` are worked out again for every stored row on each run, so a corrected
  setting reaches every date, whichever source listed it.
- ``api_usd``: the same tokens at the model's list price in force on that day (``api_prices``, longest prefix of the
  model's name). Null when the model has no price or its tokens are unknown, never 0. A ``tokens_cached`` that is
  unknown counts as 0 here, so the figure is the most it could be.

Four counts came later. Each is null when the source does not send it, as the old engine's never does:

- ``first_review_failed``: first reviews that asked for changes, beside ``first_review_passed``.
- ``unknown_token_sessions``: sessions that gave no token figures. The token sums leave them out.
- ``merged_unreviewed``: merges without a review that passed.
- ``repaired_7d_unreviewed``: those of them that were repaired within seven days.

A review counts in two rows, the reviewer's and the writer's, so a reader picks the ``role`` before it sums.

Each source loads in one transaction with the others: its rows of every date it lists replace the stored ones, so a
row the source no longer lists goes. A date the table has that the source lists not at all is kept, never deleted,
and named in the record, so a damaged record can't wipe the history.

The record has a key ``load``, ``ok`` when every source was read and stored and ``unknown`` when one could not be
(nothing is written then). While it is ``ok``, its detail names the counts in a source's rows that this module does not
know and so does not store: at most ``UNKNOWN_NAMED`` plain names for each source, and how many more there are. A key
``kept``, ``attention`` when a source no longer lists a date it listed before; and
a key ``missing_<source>`` for each daily source. That one names each date from the
source's first stored date to yesterday that the source does not list now, and is ``attention`` when there is one.

Dates are calendar days in ``zone`` (Shipru uses the machine's local day; set the same zone). A null in a sum means
unknown; a figure with nothing to count is 0.

``python -m nousergon_lib.work_days --help`` lists the arguments. Without ``--publish`` the rows are printed and
nothing is read from or written to the database. Needs the ``[postgres]`` extra.
"""

from __future__ import annotations

import argparse
import calendar
import hashlib
import importlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, Protocol, TypeVar, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, StringConstraints, ValidationError, model_validator

from nousergon_lib.pg_schema import create_schema, transaction
from nousergon_lib.required_env import required_env
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.step_log import step_log
from nousergon_lib.yaml_strict import UnreadableError, load_private

if TYPE_CHECKING:
    from psycopg2.extensions import cursor as Cursor  # noqa: N812

NONE = "(none)"
KEY = ("source", "date", "caller", "model", "role", "complexity", "kind", "repository")
#: Counts added after the table's first shape. They stand at the end of the view: CREATE OR REPLACE VIEW can only add there.
ADDED_COUNTS = ("first_review_failed", "unknown_token_sessions", "merged_unreviewed", "repaired_7d_unreviewed")
#: Sums and counts. A null is unknown and stays null in a sum over days that are all null.
COUNTS = (
    "attempts", "merged", "withdrawn", "stopped", "first_review_passed", "redone", "retries_ours", "repaired_7d",
    "sessions", "unknown_cost_sessions", "tokens_in", "tokens_cached", "tokens_out", "cost_microusd",
    "seconds", "seconds_count", "landed_under_1h", "landed_1_4h", "landed_4_24h", "landed_over_24h",
    "lines_added", "lines_removed", "aged_count", "aged_kept_lines", "aged_added_lines",
    "verdicts_pass", "verdicts_fail", "findings", *ADDED_COUNTS,
)
MAX_AGE = timedelta(hours=2)
MILLION = Decimal(1_000_000)
_NAME = r"^[a-z_][a-z0-9_]*$"
#: Most unknown counts the record names for a source, and the longest name it repeats.
UNKNOWN_NAMED = 20
UNKNOWN_LENGTH = 63

TABLE = """CREATE TABLE IF NOT EXISTS {schema}.work_day (
    source text NOT NULL, date date NOT NULL, caller text NOT NULL, model text NOT NULL, role text NOT NULL,
    complexity text NOT NULL, kind text NOT NULL, repository text NOT NULL,
    {counts},
    payment text NOT NULL, plan text NOT NULL, plan_day_usd numeric, paid_usd numeric, api_usd numeric,
    loaded_at timestamptz NOT NULL,
    PRIMARY KEY (source, date, caller, model, role, complexity, kind, repository)
);
COMMENT ON TABLE {schema}.work_day IS 'Daily figures per model, sums and counts only (nousergon_lib.work_days). date is
the calendar day in the loader''s zone: an attempt counts on the day it ended, a review on the day it ran, a merge on
the day of the merge, and so does everything learned about that merge later. A review counts in two rows, the reviewer''s
and the writer''s: pick the role before a sum. A null is unknown, never 0. paid_usd is
what was paid (a plan: its day''s price split by token share across all sources); api_usd is the same tokens at list
price. (none) stands for an unknown key.'"""

VIEW = """CREATE OR REPLACE VIEW {schema}.work_period AS SELECT
    source, date, date_trunc('week', date)::date AS week, date_trunc('month', date)::date AS month, 'all'::text AS all_time,
    caller, model, role, complexity, kind, repository, payment, plan,
    {counts}, paid_usd, api_usd,
    CASE WHEN paid_usd IS NULL THEN coalesce(sessions, unknown_cost_sessions, 0)
         WHEN payment = 'api' THEN coalesce(unknown_cost_sessions, 0) ELSE 0 END AS sessions_without_paid_usd,
    CASE WHEN api_usd IS NULL THEN coalesce(sessions, unknown_cost_sessions, 0) ELSE 0 END
        AS sessions_without_api_usd,
    {added}
FROM {schema}.work_day"""
#: The view's comment holds a digest of its statement. A run replaces the view, which waits for its readers, only when
#: the two differ.
VIEW_MARK = "SELECT obj_description(to_regclass(%s), 'pg_class')"
PRESENT = "SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = 'work_day'"

#: A plan's price for a day, split by each row's share of that plan's tokens on that day, across all sources. A row
#: with any token count unknown makes every share of its plan and date unknown, unless it shows no use at all: no
#: tokens and no sessions (the old engine's history). Such a row takes no share and stays unknown. The day's price is the
#: same for every row of a plan and date: ``store`` sets it from the settings before this runs.
PLAN_SHARE = """WITH t AS (
    SELECT source, date, caller, model, role, complexity, kind, repository,
           tokens_in + tokens_out AS tokens,
           sum(tokens_in + tokens_out) OVER (PARTITION BY date, plan) AS plan_tokens,
           bool_or((tokens_in IS NULL OR tokens_out IS NULL)
                   AND NOT (tokens_in IS NULL AND tokens_out IS NULL
                            AND coalesce(sessions, unknown_cost_sessions, 0) = 0))
               OVER (PARTITION BY date, plan) AS unknown_tokens
    FROM {schema}.work_day WHERE payment = 'plan')
UPDATE {schema}.work_day w
SET paid_usd = CASE WHEN t.tokens IS NOT NULL AND NOT t.unknown_tokens AND t.plan_tokens > 0
                    THEN w.plan_day_usd * t.tokens / t.plan_tokens END
FROM t WHERE (w.source, w.date, w.caller, w.model, w.role, w.complexity, w.kind, w.repository)
           = (t.source, t.date, t.caller, t.model, t.role, t.complexity, t.kind, t.repository)"""


COLUMNS = (*KEY, *COUNTS, "payment", "plan", "plan_day_usd", "paid_usd", "api_usd", "loaded_at")
_PLACES = ", ".join(["%s"] * len(COLUMNS))
INSERT = f"INSERT INTO {{schema}}.work_day ({', '.join(COLUMNS)}) VALUES ({_PLACES})"  # noqa: S608 - the module's own names
DELETE = "DELETE FROM {schema}.work_day WHERE source = %s AND date = ANY(%s)"
KEPT = "SELECT DISTINCT date FROM {schema}.work_day WHERE source = %s AND NOT date = ANY(%s) ORDER BY date"
#: Each date from the source's first stored date to yesterday that the source does not list now. A date kept from an
#: earlier run is still missing from the source.
MISSING = """SELECT d::date FROM generate_series(
    (SELECT min(date) FROM {schema}.work_source_date WHERE source = %s), %s::date, interval '1 day') d
WHERE NOT d::date = ANY(%s) ORDER BY 1"""
MODELS = "SELECT DISTINCT model, date FROM {schema}.work_day"
#: Every date a source has covered, rows or not, so the missing range keeps its start when a source drops a date.
COVERED = """CREATE TABLE IF NOT EXISTS {schema}.work_source_date (
    source text NOT NULL, date date NOT NULL, PRIMARY KEY (source, date))"""
COVER = "INSERT INTO {schema}.work_source_date (source, date) SELECT %s, unnest(%s::date[]) ON CONFLICT DO NOTHING"
#: A row's payment as the settings now give it. One that is paid by API is paid its own cost.
#: Each model's payment, plan and list price on each date, from the settings, for every stored row: a price or plan
#: added or corrected later reaches the rows of every date, whichever source listed them and whether or not one does now.
PRICES = """UPDATE {schema}.work_day w SET payment = p.payment, plan = p.plan,
    plan_day_usd = p.plan_day_usd,
    paid_usd = CASE WHEN p.payment = 'api' THEN w.cost_microusd / 1000000.0 ELSE w.paid_usd END,
    api_usd = CASE WHEN p.input IS NOT NULL AND w.tokens_in IS NOT NULL AND w.tokens_out IS NOT NULL THEN
        ((w.tokens_in - least(coalesce(w.tokens_cached, 0), w.tokens_in)) * p.input
         + least(coalesce(w.tokens_cached, 0), w.tokens_in) * p.cached + w.tokens_out * p.output) / 1000000.0 END
FROM unnest(%s::text[], %s::date[], %s::text[], %s::text[], %s::numeric[], %s::numeric[], %s::numeric[], %s::numeric[])
    AS p(model, date, payment, plan, plan_day_usd, input, cached, output)
WHERE w.model = p.model AND w.date = p.date"""


class ApiPrice(BaseModel):
    """List price in dollars per million tokens, in force from ``from``."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    starts: date = Field(alias="from")
    input: Decimal = Field(ge=0)
    cached: Decimal = Field(ge=0)
    output: Decimal = Field(ge=0)


class PlanPrice(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    starts: date = Field(alias="from")
    usd_per_month: Decimal = Field(ge=0)


class Plan(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: Annotated[str, StringConstraints(min_length=1)]
    prices: tuple[PlanPrice, ...] = Field(min_length=1)


class Source(BaseModel):
    """One place figures come from, by its S3 key in the check's bucket."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: Annotated[str, StringConstraints(pattern=_NAME)]
    kind: Literal["shipru_record", "praxis_history"]
    key: Annotated[str, StringConstraints(min_length=1)]
    #: The caller of every row, for a source that does not name one (``shipru``, ``praxis``).
    caller: str | None = None
    #: A source that should have a row every day. Each day without one is a finding.
    daily: bool = True


class Settings(BaseModel):
    """The file named by ``--config``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_name: Annotated[str, StringConstraints(pattern=_NAME)] = Field(default="console", alias="schema")
    zone: str = "America/Los_Angeles"
    sources: tuple[Source, ...] = Field(min_length=1)
    #: Per model-name prefix, its list prices.
    api_prices: Mapping[str, tuple[ApiPrice, ...]] = Field(default_factory=dict)
    #: Per model-name prefix, the plan it is paid by. Prefixes that name the same plan give it the same prices.
    plans: Mapping[str, Plan] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _one_meaning_per_name(self) -> Settings:
        names = [source.name for source in self.sources]
        if len(set(names)) != len(names):
            raise ValueError("two sources have one name")
        by_name: dict[str, Plan] = {}
        for plan in self.plans.values():
            if by_name.setdefault(plan.name, plan) != plan:
                raise ValueError("one plan name with two lists of prices")
        return self


class DayRow(BaseModel):
    """One row as a source gives it. An unknown extra field is not stored; a negative count is refused."""

    model_config = ConfigDict(frozen=True, extra="allow", strict=False)

    date: date
    caller: str | None = None
    model: str | None = None
    role: str | None = None
    complexity: str | None = None
    kind: str | None = None
    repository: str | None = None
    attempts: NonNegativeInt | None = None
    merged: NonNegativeInt | None = None
    withdrawn: NonNegativeInt | None = None
    stopped: NonNegativeInt | None = None
    first_review_passed: NonNegativeInt | None = None
    redone: NonNegativeInt | None = None
    retries_ours: NonNegativeInt | None = None
    repaired_7d: NonNegativeInt | None = None
    sessions: NonNegativeInt | None = None
    unknown_cost_sessions: NonNegativeInt | None = None
    tokens_in: NonNegativeInt | None = None
    tokens_cached: NonNegativeInt | None = None
    tokens_out: NonNegativeInt | None = None
    cost_microusd: NonNegativeInt | None = None
    seconds: NonNegativeInt | None = None
    seconds_count: NonNegativeInt | None = None
    landed_under_1h: NonNegativeInt | None = None
    landed_1_4h: NonNegativeInt | None = None
    landed_4_24h: NonNegativeInt | None = None
    landed_over_24h: NonNegativeInt | None = None
    lines_added: NonNegativeInt | None = None
    lines_removed: NonNegativeInt | None = None
    aged_count: NonNegativeInt | None = None
    aged_kept_lines: NonNegativeInt | None = None
    aged_added_lines: NonNegativeInt | None = None
    verdicts_pass: NonNegativeInt | None = None
    verdicts_fail: NonNegativeInt | None = None
    findings: NonNegativeInt | None = None
    first_review_failed: NonNegativeInt | None = None
    unknown_token_sessions: NonNegativeInt | None = None
    merged_unreviewed: NonNegativeInt | None = None
    repaired_7d_unreviewed: NonNegativeInt | None = None


@dataclass(frozen=True)
class Row:
    """A row ready to store."""

    key: tuple[str, date, str, str, str, str, str, str]
    counts: Mapping[str, int | None]
    payment: Literal["api", "plan"]
    plan: str
    plan_day_usd: Decimal | None
    paid_usd: Decimal | None
    api_usd: Decimal | None

    def as_dict(self) -> dict[str, object]:
        return {**dict(zip(KEY, self.key, strict=True)), **self.counts, "payment": self.payment, "plan": self.plan,
                "plan_day_usd": self.plan_day_usd, "paid_usd": self.paid_usd, "api_usd": self.api_usd}


class RefusedError(ValueError):
    """A source's input that is not stored. The message is the check's own text, never the input's."""


_T = TypeVar("_T")
_P = TypeVar("_P", ApiPrice, PlanPrice)


def _longest_prefix(table: Mapping[str, _T], model: str) -> _T | None:
    found = [prefix for prefix in table if model.lower().startswith(prefix.lower())]
    return table[max(found, key=len)] if found else None


def _in_force(prices: Iterable[_P], day: date) -> _P | None:
    started = [price for price in prices if price.starts <= day]
    return max(started, key=lambda price: price.starts) if started else None


def api_usd(settings: Settings, model: str, day: date, counts: Mapping[str, int | None]) -> Decimal | None:
    """The tokens at the list price in force on ``day``; None when there is no price or the tokens are unknown."""
    # The longest prefix that has a price on that day, so a price added later for a narrower prefix leaves past days.
    in_force = {prefix: price for prefix, prices in settings.api_prices.items()
                if (price := _in_force(prices, day)) is not None}
    price = _longest_prefix(in_force, model)
    tokens_in, tokens_out = counts.get("tokens_in"), counts.get("tokens_out")
    if price is None or tokens_in is None or tokens_out is None:
        return None
    # Unknown cached tokens are priced as uncached, so the figure is the most it could be.
    cached = min(counts.get("tokens_cached") or 0, tokens_in)
    return ((tokens_in - cached) * price.input + cached * price.cached + tokens_out * price.output) / MILLION


def plan_for(settings: Settings, model: str, day: date) -> Plan | None:
    """The plan of the longest prefix that has a price on ``day``: a plan that starts later changes no earlier day."""
    if model == NONE:
        return None
    return _longest_prefix({prefix: plan for prefix, plan in settings.plans.items()
                            if _in_force(plan.prices, day) is not None}, model)


def plan_day_usd(plan: Plan, day: date) -> Decimal | None:
    price = _in_force(plan.prices, day)
    return None if price is None else price.usd_per_month / calendar.monthrange(day.year, day.month)[1]


def priced(settings: Settings, source: Source, rows: Iterable[DayRow], today: date) -> list[Row]:
    """The rows of one source with their key, payment and prices. Refuses a future date and a repeated key."""
    out: dict[tuple[str, date, str, str, str, str, str, str], Row] = {}
    for given in rows:
        if given.date > today:
            raise RefusedError(f"{source.name}: a date after today")
        model = given.model or NONE
        key = (source.name, given.date, given.caller or source.caller or NONE, model, given.role or NONE,
               given.complexity or NONE, given.kind or NONE, given.repository or NONE)
        if key in out:
            raise RefusedError(f"{source.name}: one key twice, on {given.date.isoformat()}")
        counts = {name: cast("int | None", getattr(given, name)) for name in COUNTS}
        plan = plan_for(settings, model, given.date)
        cost = counts["cost_microusd"]
        out[key] = Row(
            key=key, counts=counts, payment="plan" if plan else "api", plan=plan.name if plan else NONE,
            plan_day_usd=plan_day_usd(plan, given.date) if plan else None,
            # A plan's share is worked out in the database, across all sources of the date.
            paid_usd=None if plan or cost is None else Decimal(cost) / MILLION,
            api_usd=api_usd(settings, model, given.date, counts) if given.model else None)
    return list(out.values())


def _day(at: object, zone: ZoneInfo) -> date:
    if not isinstance(at, str):
        raise RefusedError("a time that is not text")
    try:
        moment = datetime.fromisoformat(at)
    except ValueError:
        raise RefusedError("a time that is not ISO 8601") from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(zone).date()


def shipru_rows(document: object) -> list[DayRow]:
    days = cast("Mapping[str, object]", document).get("days") if isinstance(document, dict) else None
    if not isinstance(days, list):
        raise RefusedError("the record has no list days")
    try:
        return [DayRow.model_validate(row) for row in cast("list[object]", days)]
    except ValidationError as exc:
        places = "; ".join(f"{'.'.join(map(str, error['loc']))}: {error['type']}" for error in exc.errors()[:3])
        raise RefusedError(f"a row that is not valid ({places})") from None


def unknown_counts(rows: Iterable[DayRow]) -> list[str]:
    """The names of the numbers in the rows that are no field of :class:`DayRow`."""
    return sorted({name for row in rows for name, value in (row.model_extra or {}).items()
                   if isinstance(value, (int, float)) and not isinstance(value, bool)})


def _unknown_text(source: str, names: Sequence[str]) -> str:
    """The names for the record. One that is no plain name could hold anything, so it is only counted."""
    plain = [name for name in names if len(name) <= UNKNOWN_LENGTH and re.fullmatch(_NAME, name)][:UNKNOWN_NAMED]
    more = [f"{len(names) - len(plain)} more"] if len(names) > len(plain) else []
    return f"{source} sends counts that are not stored: {', '.join(plain + more)}"


def praxis_rows(lines: Iterable[str], zone: ZoneInfo) -> list[DayRow]:
    """Attempts and merges per date and family, from the old engine's per-issue history."""
    sums: dict[tuple[date, str, str], dict[str, int]] = {}
    for line in lines:
        if not line.strip():
            continue
        item = cast("object", json.loads(line))
        history = cast("Mapping[str, object]", item).get("history") if isinstance(item, dict) else None
        if not isinstance(history, list):
            raise RefusedError("a history line that is not an object with a list history")
        given_repo = cast("Mapping[str, object]", item).get("repo")
        repo = given_repo if isinstance(given_repo, str) and given_repo else NONE
        family: str | None = None
        for event in cast("list[object]", history):
            if not isinstance(event, dict):
                raise RefusedError("a history event that is not an object")
            step = cast("Mapping[str, object]", event)
            stage, at = step.get("stage"), step.get("at")
            if stage == "drafted":
                given = step.get("family")
                family = given if isinstance(given, str) and given else None
                counts = sums.setdefault((_day(at, zone), family or NONE, repo), {"attempts": 0, "merged": 0})
                counts["attempts"] += 1
            elif stage == "landed":
                counts = sums.setdefault((_day(at, zone), family or NONE, repo), {"attempts": 0, "merged": 0})
                counts["merged"] += 1
    return [DayRow.model_validate({"date": day, "model": None if family == NONE else family, "role": "writer",
                                   "repository": None if repo == NONE else repo, **counts})
            for (day, family, repo), counts in sorted(sums.items())]


class _S3(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, object]: ...  # noqa: N803
    def get_paginator(self, name: str) -> object: ...


def _body(s3: _S3, bucket: str, key: str) -> bytes:
    return cast("_Readable", s3.get_object(Bucket=bucket, Key=key)["Body"]).read()


class _Readable(Protocol):
    def read(self) -> bytes: ...


def read_source(s3: _S3, bucket: str, settings: Settings, source: Source) -> list[DayRow]:
    if source.kind == "shipru_record":
        return shipru_rows(json.loads(_body(s3, bucket, source.key)))
    return praxis_rows(_body(s3, bucket, source.key).decode().splitlines(), ZoneInfo(settings.zone))


@dataclass
class Stored:
    kept: dict[str, list[date]] = field(default_factory=dict)
    missing: dict[str, list[date]] = field(default_factory=dict)


def store(cursor: Cursor, settings: Settings, loaded: Mapping[str, Sequence[Row]], yesterday: date,
          now: datetime) -> Stored:
    """Replace each source's rows of the dates it lists, share out the plans' prices, and find kept and missing dates."""
    # Every configured source and no other, so each one's kept and missing dates are found.
    if set(loaded) != {source.name for source in settings.sources}:
        raise RefusedError("store needs the rows of every configured source and of no other")
    schema = settings.schema_name
    counts_ddl = ", ".join(f"{name} bigint" for name in COUNTS)
    cursor.execute(create_schema(schema))
    cursor.execute(TABLE.format(schema=schema, counts=counts_ddl))
    cursor.execute(PRESENT, (schema,))
    present = {cast("str", name) for (name,) in cursor.fetchall()}
    # Only when one is missing: ALTER TABLE waits for every reader, even when it then adds nothing.
    if absent := [name for name in ADDED_COUNTS if name not in present]:
        cursor.execute(f"ALTER TABLE {schema}.work_day "
                       + ", ".join(f"ADD COLUMN IF NOT EXISTS {name} bigint" for name in absent))
    view = VIEW.format(schema=schema, counts=", ".join(name for name in COUNTS if name not in ADDED_COUNTS),
                       added=", ".join(ADDED_COUNTS))
    mark = f"nousergon_lib.work_days {hashlib.sha256(view.encode()).hexdigest()[:16]}"
    cursor.execute(VIEW_MARK, (f"{schema}.work_period",))
    if cursor.fetchone() != (mark,):
        cursor.execute(view)
        cursor.execute(f"COMMENT ON VIEW {schema}.work_period IS '{mark}'")
    cursor.execute(COVERED.format(schema=schema))
    insert = INSERT.format(schema=schema)
    listed: dict[str, list[date]] = {}
    result = Stored()
    for name, rows in loaded.items():
        dates = listed[name] = sorted({row.key[1] for row in rows})
        cursor.execute(COVER.format(schema=schema), (name, dates))
        cursor.execute(DELETE.format(schema=schema), (name, dates))
        for row in rows:
            cursor.execute(insert, (*row.key, *(row.counts[c] for c in COUNTS), row.payment, row.plan,
                                    row.plan_day_usd, row.paid_usd, row.api_usd, now))
        cursor.execute(KEPT.format(schema=schema), (name, dates))
        result.kept[name] = [cast("date", found) for (found,) in cursor.fetchall()]
    # Every stored row follows the settings: a model moved onto a plan, off one or between two, or a price corrected.
    cursor.execute(MODELS.format(schema=schema))
    columns: list[list[object]] = [[] for _ in range(8)]
    for model, day in cursor.fetchall():
        model, day = cast("str", model), cast("date", day)
        plan = plan_for(settings, model, day)
        price = _longest_prefix({prefix: found for prefix, prices in settings.api_prices.items()
                                 if (found := _in_force(prices, day)) is not None}, model)
        for column, value in zip(columns, (model, day, "plan" if plan else "api", plan.name if plan else NONE,
                                           plan_day_usd(plan, day) if plan else None,
                                           price.input if price else None, price.cached if price else None,
                                           price.output if price else None), strict=True):
            column.append(value)
    cursor.execute(PRICES.format(schema=schema), columns)
    cursor.execute(PLAN_SHARE.format(schema=schema))
    for source in settings.sources:
        if not source.daily:
            continue
        dates = listed.get(source.name, [])
        cursor.execute(MISSING.format(schema=schema), (source.name, yesterday, dates))
        result.missing[source.name] = [cast("date", found) for (found,) in cursor.fetchall()]
    return result


def _dates(found: Sequence[date]) -> str:
    """Every date, with each run of consecutive dates as one range, so a long gap stays short."""
    runs: list[list[date]] = []
    for day in sorted(found):
        if runs and day - runs[-1][-1] == timedelta(days=1):
            runs[-1].append(day)
        else:
            runs.append([day])
    return ", ".join(run[0].isoformat() if len(run) == 1 else f"{run[0].isoformat()} to {run[-1].isoformat()}"
                     for run in runs)


def expected(settings: Settings) -> tuple[str, ...]:
    """The record's keys: ``load``, ``kept``, and ``missing_<source>`` for each daily source."""
    return ("load", "kept", *(f"missing_{source.name}" for source in settings.sources if source.daily))


def measure(settings: Settings, bucket: str, check_id: str, publish: bool, now: datetime) -> list[Measurement]:
    run_id = uuid4().hex
    today = now.astimezone(ZoneInfo(settings.zone)).date()
    missing_keys = expected(settings)[2:]

    def stated(key: str, state: Literal["ok", "attention", "unknown"], detail: str) -> Measurement:
        step_log(check_id, key, run_id, state=state, detail=detail)
        return Measurement(key=key, state=state, detail=detail, observed_at=now, max_age=MAX_AGE, final_at=now)

    def failed(load: Literal["ok", "unknown"], detail: str, why: str) -> list[Measurement]:
        return [stated("load", load, detail), stated("kept", "unknown", why),
                *(stated(key, "unknown", why) for key in missing_keys)]

    s3 = cast("_S3", importlib.import_module("boto3").client("s3"))
    loaded: dict[str, list[Row]] = {}
    unknown: list[str] = []
    for source in settings.sources:
        try:
            given = read_source(s3, bucket, settings, source)
            loaded[source.name] = priced(settings, source, given, today)
        except RefusedError as exc:
            return failed("unknown", f"nothing stored: {exc}", "not read")
        except Exception as exc:  # noqa: BLE001 - say which source, by the error's type only
            return failed("unknown", f"nothing stored: {source.name} not read ({type(exc).__name__})", "not read")
        if names := unknown_counts(given):
            unknown.append(_unknown_text(source.name, names))
    sizes = "; ".join([", ".join(f"{name} {len(rows)} rows" for name, rows in loaded.items()), *unknown])
    if not publish:
        print(json.dumps({name: [row.as_dict() for row in rows] for name, rows in loaded.items()}, default=str,
                         indent=1), flush=True)
        return failed("ok", f"nothing stored: a dry run; {sizes}", "not read: a dry run")
    import psycopg2

    try:
        with transaction(required_env("DATABASE_URL"), check_id, statement_seconds=120) as cursor:
            result = store(cursor, settings, loaded, today - timedelta(days=1), now)
    except psycopg2.Error as exc:
        why = exc.pgcode or type(exc).__name__
        return failed("unknown", f"nothing stored: {why}", f"not read: {why}")
    # The record names every date, in ranges; the log lists them one by one.
    for step, found in (("kept", result.kept), ("missing_dates", result.missing)):
        for name, days in found.items():
            if days:
                step_log(check_id, step, run_id, source=name, dates=[day.isoformat() for day in days])
    kept = "; ".join(f"{name} kept {_dates(days)} it no longer lists" for name, days in result.kept.items() if days)
    # A source that stops listing a date it listed before is damaged or cut short: the rows stay, and it is a finding.
    measured = [stated("load", "ok", f"stored {sizes}"),
                stated("kept", "attention", kept) if kept else stated("kept", "ok", "every source lists every date")]
    for source in settings.sources:
        if not source.daily:
            continue
        days = result.missing.get(source.name, [])
        measured.append(stated(f"missing_{source.name}", "attention", f"no rows on {len(days)} dates: {_dates(days)}")
                        if days else stated(f"missing_{source.name}", "ok", "every date has its rows"))
    return measured


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.work_days", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    # The scheduled-check arguments, with this job's cadence as their default: it runs once a day.
    _ = parser.add_argument("--bucket", required=True, help="S3 bucket of the sources and of the check record")
    _ = parser.add_argument("--check-id", default="work-days", help="fleet check to publish (default %(default)s)")
    _ = parser.add_argument("--cadence-minutes", type=int, default=1440, help="minutes between runs (default %(default)s)")
    _ = parser.add_argument("--grace-minutes", type=int, default=120,
                            help="minutes a run may be late (default %(default)s)")
    _ = parser.add_argument("--publish", action="store_true", help="store and publish; only the scheduled unit does")
    _ = parser.add_argument("--config", type=Path, required=True, help="the settings: see class Settings")
    args = parser.parse_args(argv)
    check_id, publish, bucket = cast("str", args.check_id), cast("bool", args.publish), cast("str", args.bucket)
    try:
        settings = Settings.model_validate(load_private(cast("Path", args.config)))
    except ValidationError as exc:
        places = "; ".join(f"{'.'.join(map(str, error['loc']))}: {error['type']}" for error in exc.errors())
        parser.error(f"the settings are not valid: {places}")
    except (OSError, UnreadableError) as exc:
        parser.error(f"the settings cannot be read ({type(exc).__name__})")
    try:
        _ = ZoneInfo(settings.zone)
    except (KeyError, ValueError):
        parser.error("the settings name a zone that does not exist")
    now = datetime.now(timezone.utc)
    return run_check(check_id, lambda: measure(settings, bucket, check_id, publish, now), label="Daily figures per model",
                     expected=expected(settings), bucket=bucket, cadence_minutes=cast("int", args.cadence_minutes),
                     grace_minutes=cast("int", args.grace_minutes), publish=publish)


__all__ = ["DayRow", "Row", "Settings", "Source", "expected", "main", "measure", "praxis_rows", "priced",
           "shipru_rows", "store"]

if __name__ == "__main__":
    raise SystemExit(main())
