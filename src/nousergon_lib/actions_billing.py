"""Record an organization's daily GitHub Actions minutes and compare them with a daily cap.

GitHub keeps adding to a day for some hours after it ends and does not say when it is complete, so a
day counts as settled ``--settle-hours`` after its end. Each run reads GitHub's billing usage
report, writes one ``actions_usage_daily`` row for each of the newest ``--days`` settled UTC days, and
grades those same days. Days that have not settled are not graded, stored or mentioned, so a breach
is reported only once its day has settled. GitHub's own budget alerts are the early warning.

This module declares what must be measured and measures it. The verdict, the published record and the
exit status come from :func:`nousergon_lib.run_check.run_check`. The declared keys are:

* ``day:DATE``, each graded day: ``unknown`` with no usage line, which is never zero; with a line that
  cannot be used (no product, SKU, unit or repository, minutes under a product other than Actions, an
  unexpected unit, a negative or fractional quantity); with a repository that nobody can say was
  public or not that day, unless it is new and the cap decides either way (below); or when its row
  could not be stored, because the stored total is higher or a run that started later had written it.
  Otherwise ``attention`` over the cap, else ``ok``.

Every Actions minute GitHub bills to the organization counts, except standard runners in public
repositories, which are free. Larger runners are billed there too, so they count. A SKU that is
neither one of GitHub's standard runners nor a larger one makes its day ``unknown`` in a public
repository. A day with only free minutes has zero billed minutes and is ``ok``.

GitHub says what is public now, not what was. So every run first writes the organization's
repositories to ``github_repository_snapshots``, one row per run that is never changed, and a day is
judged only by the snapshots from the last one before it began to the first one after it ended, those
taken during the day included. Every repository that has a usage line's name in any of them must be in
all of them, by GitHub's id, and be public in all or in none. Else the day is ``unknown``: the
repository became public or stopped being public, or it was deleted, moved, or hidden from the token.
Two exceptions:

* A repository created between two of the snapshots may be missing from the earlier ones if it is not
  public. If it is public, it may have been private at first, and nobody can say which of its minutes
  on standard runners are billed. The day is then ``ok`` if it is within the cap with all of them,
  ``attention`` if it is over the cap with none of them, else ``unknown``. A stored row's
  ``billed_minutes`` counts only confirmed minutes. When billing is uncertain, the row and the
  console feed also give ``max_billed_minutes`` including the lines with ``billed`` null.
* A name in none of them makes the day ``unknown``. If the token may not see the repository, that
  lasts until it may.

So one change makes at most the days between two snapshots ``unknown``, two with daily runs, and
their rows stay missing. After missed runs the snapshots are further apart, but still decide if they
agree. A change made and undone between two of them is not noticed, nor is a repository created
public and made private between them, whose free minutes then count.

**The first days are red.** No snapshot exists from before the first run, so only the days after it
can be judged. With the defaults, the first ``ok`` for all graded days comes six days after it.

A breach stays in the graded days, and the check stays red, for at most ``--days`` days. After an
outage longer than that, start the scheduled unit once with a larger ``--days``: it stores and
grades the gap, and stays the only publisher.

A row holds every line, free or not. A day that is ``unknown`` is not stored, and a row is never
replaced by one with a lower total of all lines: a lower total for a settled day can mean that
GitHub's answer was partial, and the figures alone cannot tell that from a real correction. So a
real downward correction keeps the higher total and leaves the day ``unknown`` until it leaves the
graded days. A higher total is stored by the next run. A row carries the database's own time from
before GitHub was read, and only a later time replaces it, so a run that started earlier cannot
overwrite one that started later. That does not prove which of two GitHub answers is newer; the next
run writes again. This module is the table's only writer.

GitHub lists use, not zeros: an explicit zero line counts as measured, but a day with no line stays
``unknown``.

Minutes are GitHub's own figures: whole job minutes on GitHub-hosted runners, every SKU at face
value. GitHub no longer weights minutes by operating system (its plans count cost instead), so no
multiplier is applied.

GitHub budgets and included-usage alerts are the standard for spend, but they are monthly, in
dollars, and keep no history. They cannot answer "was that day over the daily cap".

``python -m nousergon_lib.actions_billing --help`` lists the arguments. It reads
``GITHUB_BILLING_TOKEN`` (allowed to read the organization's billing and to list all its
repositories) and ``DATABASE_URL``. Without ``--publish`` it only prints: it reads the stored
snapshots, and stores and publishes nothing. Needs the ``[postgres]`` extra.
The rows feed the console's day figures; the registry row declares which columns it shows under ``metrics``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal, NoReturn, cast
from uuid import uuid4

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from nousergon_lib.github_http import api_json, github_time
from nousergon_lib.github_repos import org_repos
from nousergon_lib.pg_schema import transaction
from nousergon_lib.required_env import required_env
from nousergon_lib.run_check import Measurement, add_arguments, run_check, store_rows
from nousergon_lib.step_log import step_log

TOKEN_ENV = "GITHUB_BILLING_TOKEN"  # noqa: S105 - an env var NAME, not a secret
DATABASE_URL_ENV = "DATABASE_URL"
#: The module's fixed name in each log line.
COMPONENT = "actions-billing"

#: The two forms GitHub documents for a line's date.
USAGE_DATE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})(T[0-9]{2}:[0-9]{2}:[0-9]{2}Z)?")

#: A run that takes longer than this grades old figures.
MAX_AGE = timedelta(hours=1)

DDL = """CREATE TABLE IF NOT EXISTS actions_usage_daily (
    day date PRIMARY KEY,
    observed_at timestamptz NOT NULL,
    run_id text NOT NULL,
    total_minutes bigint NOT NULL,
    report jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS github_repository_snapshots (
    taken_at timestamptz PRIMARY KEY,
    run_id text NOT NULL,
    repositories jsonb NOT NULL
)"""

#: The snapshots from the last one before a time on.
SNAPSHOTS = """SELECT taken_at, repositories FROM github_repository_snapshots
    WHERE taken_at >= COALESCE(
        (SELECT max(taken_at) FROM github_repository_snapshots WHERE taken_at <= %s), '-infinity')"""

UPSERT = """INSERT INTO actions_usage_daily (day, observed_at, run_id, total_minutes, report)
    VALUES (%s, %s, %s, %s, %s::jsonb)
    ON CONFLICT (day) DO UPDATE SET observed_at = excluded.observed_at, run_id = excluded.run_id,
        total_minutes = excluded.total_minutes, report = excluded.report
    WHERE excluded.observed_at > actions_usage_daily.observed_at
        AND excluded.total_minutes >= actions_usage_daily.total_minutes"""

#: Whether the row that refused a run is older than that run, and its total.
REFUSED_BY = "SELECT observed_at < %s, total_minutes FROM actions_usage_daily WHERE day = %s"

#: GitHub's two ways to name a repository, ``name`` and ``owner/name``.
REPOSITORY = re.compile(r"(?:([A-Za-z0-9_-]+)/)?(?!\.{1,2}\Z)([A-Za-z0-9._-]+)")

#: GitHub's standard runners, free in public repositories, and the names of its larger ones, which are
#: billed there too (GitHub's "Actions runner pricing"), as :func:`runner` writes them.
STANDARD_RUNNERS = frozenset({"linux", "linux_slim", "linux_arm", "windows", "windows_arm", "macos"})
LARGER_RUNNER = re.compile(
    r"(linux|windows|macos)_((arm|advanced|gpu)_)?([0-9]+_core(_(arm|advanced|gpu))?|large|x?l)")

#: What :func:`was_public` says of a repository whose minutes may or may not be billed.
NEW_AND_PUBLIC = "is new and public, and may have been private at first"


@dataclass
class DayUsage:
    """One day's minutes by ``(repository, sku)``, those of them that are billed, those that may be, and why
    any part of the day could not be used."""

    minutes: Counter[tuple[str, str]] = field(default_factory=lambda: Counter[tuple[str, str]]())
    billed: dict[tuple[str, str], int] = field(default_factory=lambda: dict[tuple[str, str], int]())
    maybe_billed: dict[tuple[str, str], int] = field(default_factory=lambda: dict[tuple[str, str], int]())
    unusable: list[str] = field(default_factory=lambda: list[str]())

    def billing_bounds(self) -> tuple[int, int]:
        confirmed = sum(self.billed.values())
        return confirmed, confirmed + sum(self.maybe_billed.values())


def _whole_date(value: object) -> date:
    """``YYYY-MM-DD`` or ``YYYY-MM-DDTHH:MM:SSZ``, and a real date and time."""
    if not isinstance(value, str) or not USAGE_DATE.fullmatch(value):
        raise ValueError("not a date in a documented form")
    return datetime.fromisoformat(value.removesuffix("Z")).date()


class _Strict(BaseModel):
    """GitHub's answer as sent: a JSON boolean or string is not taken for a number."""

    model_config = ConfigDict(strict=True, allow_inf_nan=False)


class UsageItem(_Strict):
    """The fields used from one line of GitHub's billing usage report."""

    day: Annotated[date, BeforeValidator(_whole_date)] = Field(alias="date")
    product: str
    sku: str
    quantity: float
    unit_type: str = Field(alias="unitType")
    repository: str | None = Field(default=None, alias="repositoryName")


class UsageReport(_Strict):
    items: list[UsageItem] = Field(alias="usageItems")


class Repository(_Strict):
    """The fields used from GitHub's list of repositories, also as a snapshot stores them. GitHub may
    leave out the last two."""

    id: int
    name: str
    visibility: Literal["public", "private", "internal"] | None = None
    created_at: Annotated[datetime | None, BeforeValidator(github_time)] = None


@dataclass(frozen=True)
class Snapshot:
    """The organization's repositories at one time, by GitHub's id."""

    taken_at: datetime
    repositories: Mapping[int, Repository]


def snapshot(taken_at: datetime, rows: Sequence[object]) -> Snapshot:
    return Snapshot(taken_at, {found.id: found for found in map(Repository.model_validate, rows)})


def fetch_repositories(org: str, token: str) -> Sequence[object]:
    """Every repository of the organization that the token may see."""
    def get(path: str, *, token: str) -> object:
        return api_json("GET", path, token)[0]

    return org_repos(urllib.parse.quote(org, safe=""), token, rest_fn=get)


def fetch_usage(org: str, window: Sequence[date], token: str) -> list[UsageItem]:
    """The organization's usage lines for the days of ``window``, one request per month."""
    items: list[UsageItem] = []
    for month in sorted({day.replace(day=1) for day in window}):
        path = f"/organizations/{urllib.parse.quote(org, safe='')}/settings/billing/usage"
        body, _ = api_json("GET", f"{path}?year={month.year}&month={month.month}", token)
        lines = UsageReport.model_validate(body).items
        if any(line.day.replace(day=1) != month for line in lines):
            raise ValueError("a usage line is outside the month asked for")
        items.extend(line for line in lines if line.day in window)
    return items


def repository_name(text: str, org: str) -> str | None:
    """The bare name when ``text`` is exactly ``name`` or ``org/name``, else ``None``."""
    found = REPOSITORY.fullmatch(text)
    if found is None or (found[1] or org).casefold() != org.casefold():
        return None
    return found[2]


def daily_usage(items: Sequence[UsageItem], org: str) -> dict[date, DayUsage]:
    """Each day's usage of every repository, free or not."""
    days: defaultdict[date, DayUsage] = defaultdict(DayUsage)
    for item in items:
        product, sku, unit = (text.strip().casefold() for text in (item.product, item.sku, item.unit_type))
        unusable = days[item.day].unusable
        if not (product and sku and unit) or not f"{product}{sku}{unit}".isprintable():
            unusable.append("a line has no readable product, SKU or unit")
            continue
        if product != "actions" and unit == "minutes":
            unusable.append("a line in minutes is not under the product Actions")
            continue
        # Every Actions SKU is runner time except the storage ones, which GitHub names "storage".
        if product != "actions" or ("storage" in sku and unit != "minutes"):
            continue
        name = repository_name(item.repository or "", org)
        if name is None:
            unusable.append("an Actions line names no repository of this organization")
        elif unit != "minutes":
            unusable.append("an Actions line is not in minutes")
        elif item.quantity < 0 or not item.quantity.is_integer():
            unusable.append("an Actions line has a negative or fractional quantity")
        else:
            days[item.day].minutes[name, sku] += int(item.quantity)
    return dict(days)


def runner(sku: str) -> str:
    """The runner a SKU names: GitHub writes one as ``actions_linux_4_core`` or ``Actions Linux 4-core``."""
    return re.sub(r"[\s_-]+", "_", sku.casefold()).removeprefix("actions_")


def was_public(name: str, snapshots: Sequence[Snapshot]) -> bool | str:
    """Whether the repository was public in all of these or in none, or why nobody can say. Pure."""
    public: set[bool] = set()
    new_public = False
    for key in {key for one in snapshots for key, found in one.repositories.items()
                if found.name.casefold() == name.casefold()}:
        states = [one.repositories.get(key) for one in snapshots]
        missing = next(index for index, found in enumerate(states) if found)
        found = [state for state in states[missing:] if state]
        if len(found) < len(states) - missing:
            return "was deleted, moved, or hidden from the token"
        if any(state.visibility is None for state in found):
            return "has no visibility in GitHub's list"
        if missing:
            created = found[0].created_at
            if created is None or not snapshots[missing - 1].taken_at <= created <= snapshots[missing].taken_at:
                return "was moved here or hidden from the token, or has no valid creation time"
            if found[0].visibility == "public":
                new_public = True
        public |= {state.visibility == "public" for state in found}
    if not public:
        return "is not in GitHub's list: deleted, or the token may lack access to it"
    if len(public) > 1:
        return "became public or stopped being public"
    return NEW_AND_PUBLIC if new_public else public.pop()


def bill(day: date, usage: DayUsage, snapshots: Sequence[Snapshot]) -> None:
    """Fill ``usage.billed`` and ``usage.maybe_billed`` from the snapshots around the day. What else they
    cannot say makes it unusable."""
    start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    before = max((one.taken_at for one in snapshots if one.taken_at <= start), default=None)
    after = min((one.taken_at for one in snapshots if one.taken_at >= start + timedelta(days=1)), default=None)
    if before is None or after is None:
        usage.unusable.append(f"no list of repositories from {'before' if before is None else 'after'} this day")
        return
    around = sorted((one for one in snapshots if before <= one.taken_at <= after), key=lambda one: one.taken_at)
    for (name, sku), used in usage.minutes.items():
        public = was_public(name, around)
        if isinstance(public, str) and public != NEW_AND_PUBLIC:
            usage.unusable.append(f"{name} {public}")
        elif not public or LARGER_RUNNER.fullmatch(runner(sku)):
            usage.billed[name, sku] = used
        elif runner(sku) not in STANDARD_RUNNERS:
            usage.unusable.append(f"an unknown runner SKU in {name}, which is public")
        elif public == NEW_AND_PUBLIC:
            usage.maybe_billed[name, sku] = used


def grade_day(usage: DayUsage, daily_cap: int) -> tuple[Literal["ok", "attention", "unknown"], str]:
    """The state of one settled day and what to say about it. Pure."""
    total, most = usage.billing_bounds()
    if usage.unusable:
        return "unknown", f"{usage.unusable[0]}; at least {total:,} minutes counted, cap {daily_cap:,}"
    if not usage.minutes:
        return "unknown", "GitHub reports no Actions minutes"
    if usage.maybe_billed:
        name = next(iter(usage.maybe_billed))[0]
        return ("attention" if total > daily_cap else "ok" if most <= daily_cap else "unknown",
                f"{name} {NEW_AND_PUBLIC}; {total:,} to {most:,} minutes, cap {daily_cap:,}")
    return "attention" if total > daily_cap else "ok", f"{total:,} minutes, cap {daily_cap:,}"


def day_report(day: date, usage: DayUsage, daily_cap: int) -> dict[str, object]:
    """One row's ``report``: the cap, the billing bounds and every line."""
    confirmed, most = usage.billing_bounds()
    return {
        "day": day.isoformat(),
        "daily_cap": daily_cap,
        "billed_minutes": confirmed,
        **({"max_billed_minutes": most} if usage.maybe_billed else {}),
        "lines": [
            {"repo": line[0], "sku": line[1], "minutes": used,
             "billed": None if line in usage.maybe_billed else line in usage.billed}
            for line, used in sorted(usage.minutes.items())
        ],
    }


def database_time(database_url: str) -> datetime:
    """The database's own clock, noted before GitHub is read."""
    with transaction(database_url, COMPONENT) as cursor:
        cursor.execute("SELECT now()")
        row = cursor.fetchone()
    if row is None:
        raise RuntimeError("the database gave no time")
    return cast(datetime, row[0])


def store_snapshot(database_url: str, taken: Snapshot, run_id: str) -> None:
    rows = [found.model_dump(mode="json") for found in taken.repositories.values()]
    with transaction(database_url, COMPONENT) as cursor:
        cursor.execute(DDL)
        cursor.execute("INSERT INTO github_repository_snapshots VALUES (%s, %s, %s::jsonb)",
                       (taken.taken_at, run_id, json.dumps(rows)))


def load_snapshots(database_url: str, start: date) -> list[Snapshot]:
    """The stored snapshots that days from ``start`` on can need."""
    with transaction(database_url, COMPONENT) as cursor:
        cursor.execute(SNAPSHOTS, (datetime(start.year, start.month, start.day, tzinfo=timezone.utc),))
        return [snapshot(taken_at, rows) for taken_at, rows in cursor.fetchall()]


def publish_rows(database_url: str, bucket: str, check_id: str, now: datetime) -> None:
    """Publish the stored last 90 days, including rows retained after a refused write."""
    with transaction(database_url, COMPONENT) as cursor:
        cursor.execute("""SELECT day, total_minutes, (report->>'billed_minutes')::bigint,
            (report->>'daily_cap')::bigint, (report->>'max_billed_minutes')::bigint
            FROM actions_usage_daily WHERE day > %s ORDER BY day""",
                       (now.date() - timedelta(days=90),))
        stored = cast("list[tuple[date, int, int, int, int | None]]", cursor.fetchall())
    rows = [{"day": day.isoformat(), "total_minutes": total, "billed_minutes": billed, "daily_cap": cap,
             **({"max_billed_minutes": most} if most is not None else {})}
            for day, total, billed, cap, most in stored]
    store_rows(check_id, rows, bucket=bucket, now=now, publish=True)


def store(
    database_url: str, rows: Mapping[date, tuple[int, Mapping[str, object]]], run_id: str, observed_at: datetime
) -> dict[date, str]:
    """Upsert every day's total and report in one transaction. Returns why each refused day was not stored."""
    refused: dict[date, str] = {}
    with transaction(database_url, COMPONENT) as cursor:
        cursor.execute(DDL)
        for day, (total, report) in sorted(rows.items()):
            cursor.execute(UPSERT, (day, observed_at, run_id, total, json.dumps(report)))
            if cursor.rowcount != 1:
                cursor.execute(REFUSED_BY, (observed_at, day))
                [(older, stored)] = cursor.fetchall()  # the refused upsert holds the row's lock
                refused[day] = (f"the new total is lower than the stored {stored}" if older
                                else "a run that did not start earlier wrote this row")
    return refused


def _final_at(day: date, settle_hours: int) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(days=1, hours=settle_hours)


def _window(args: argparse.Namespace, now: datetime) -> list[date]:
    """The last ``--days`` settled days, oldest first."""
    newest = (now - timedelta(hours=args.settle_hours)).date() - timedelta(days=1)
    return [newest - timedelta(days=back) for back in range(args.days - 1, -1, -1)]


def expected_keys(args: argparse.Namespace, now: datetime) -> tuple[str, ...]:
    """What must be measured, from the command line and the date alone."""
    return tuple(f"day:{day}" for day in _window(args, now))


def measure(args: argparse.Namespace, run_id: str, now: datetime) -> list[Measurement]:
    """Take a snapshot, read the usage, store the usable days, then state each graded day."""
    window = _window(args, now)
    cap: int = args.daily_cap
    token, database_url = required_env(TOKEN_ENV), required_env(DATABASE_URL_ENV)
    observed_at = database_time(database_url)
    grades: dict[date, tuple[Literal["ok", "attention", "unknown"], str]]
    asked = "the list of repositories"
    try:
        current = snapshot(observed_at, fetch_repositories(args.org, token))
        if args.publish:  # before anything else can fail: a day without its snapshots is lost
            store_snapshot(database_url, current, run_id)
        asked = "billing usage"
        days = daily_usage(fetch_usage(args.org, window, token), args.org)
    except urllib.error.HTTPError as exc:
        grades = dict.fromkeys(window, ("unknown", f"GitHub answered HTTP {exc.code} for {asked}"))
    else:
        snapshots = [*load_snapshots(database_url, window[0]), current]
        for day, usage in days.items():
            bill(day, usage, snapshots)
        grades = {day: grade_day(days.get(day, DayUsage()), cap) for day in window}
        step_log(COMPONENT, "read", run_id, repositories=len(current.repositories),
                 days={str(day): value for day, (value, _) in grades.items()})
        if args.publish:
            reports = {day: (sum(days[day].minutes.values()), day_report(day, days[day], cap))
                       for day in window if grades[day][0] != "unknown"}
            refused = store(database_url, reports, run_id, observed_at)
            publish_rows(database_url, args.bucket, args.check_id, now)
            step_log(COMPONENT, "store", run_id, stored=len(reports) - len(refused), refused=[str(day) for day in refused])
            for day, why in refused.items():
                grades[day] = "unknown", f"not stored, {why}; {grades[day][1]}"
    return [
        Measurement(key=f"day:{day}", state=value, detail=detail, observed_at=now, max_age=MAX_AGE,
                    final_at=_final_at(day, args.settle_hours))
        for day, (value, detail) in grades.items()
    ]


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, "invalid arguments; see --help\n")  # argparse's own text repeats the rejected value


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = _Parser(prog="python -m nousergon_lib.actions_billing", description=__doc__,
                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--org", required=True)
    parser.add_argument("--daily-cap", type=int, required=True, help="minutes per UTC day")
    parser.add_argument("--days", type=int, default=3,
                        help="newest settled UTC days to store and grade, 1 to 31 (default %(default)s)")
    parser.add_argument("--settle-hours", type=int, default=48,
                        help="hours after its end when a day's figures are taken as final, 1 to 240 (default %(default)s)")
    add_arguments(parser, check_id="actions-billing")
    args = parser.parse_args(argv)
    if not 1 <= args.days <= 31 or not 1 <= args.settle_hours <= 240:
        parser.exit(2, "--days must be between 1 and 31, and --settle-hours between 1 and 240\n")
    if args.daily_cap <= 0:
        parser.exit(2, "--daily-cap, --cadence-minutes and --grace-minutes must be positive\n")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    now = datetime.now(timezone.utc)
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())
    return run_check(
        args.check_id, lambda: measure(args, run_id, now), label="Daily Actions minutes",
        expected=expected_keys(args, now), bucket=args.bucket, cadence_minutes=args.cadence_minutes,
        grace_minutes=args.grace_minutes, publish=args.publish,
    )


if __name__ == "__main__":
    sys.exit(main())
