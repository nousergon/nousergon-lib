"""Record an organization's daily GitHub Actions minutes and compare them with a daily cap.

GitHub keeps adding to a day for some hours after it ends and does not say when it is complete, so a
day counts as settled ``--settle-hours`` after its end. Each run reads GitHub's billing usage
report, writes one ``actions_minutes_daily`` row for each of the newest ``--days`` settled UTC days, and
grades those same days. Days that have not settled are not graded, stored or mentioned, so a breach
is reported only once its day has settled. GitHub's own budget alerts are the early warning.

This module declares what must be measured and measures it. The verdict, the published record and the
exit status come from :func:`nousergon_lib.run_check.run_check`. The declared keys are:

* ``day:DATE``, each graded day: ``unknown`` with no counted line, which is never zero, or with a
  line that cannot be used (no product, SKU, unit or repository, minutes under a product other than
  Actions, an unexpected unit, a negative or fractional quantity), when GitHub cannot say whether one
  of its repositories is public, or when its row could not be stored: the stored total is higher, a
  repository became public or stopped being public since, or a run that started later had written
  it. Otherwise ``attention`` over the cap, else ``ok``.

Every Actions minute GitHub bills to the organization is counted, except standard runners in public
repositories, which are free. Each run asks GitHub once for every repository the days name. Larger
runners are billed in public repositories too, so they are counted. A SKU that is neither one of
GitHub's standard runners nor a larger one makes its day ``unknown`` in a public repository.

GitHub answers 404 for a deleted repository and also for one the token may not see, so nobody can
say whether its minutes are free, and the days on which it has any are ``unknown``. If the token
lacks access, that lasts until it is granted. If the repository is deleted, it ends when its last day
leaves the graded days, and a day that was not stored before stays missing from the table. Any other
failure to read a repository makes every day ``unknown`` or fails the check, and stores nothing.

GitHub leads an old name to the renamed repository, and usage keeps the old name. If the name was
given to a repository created after the day, the minutes belong to another one and the day is
``unknown``. A name given away and used by both on the same day is not noticed.

GitHub gives a repository's visibility now, not on the day. So a row says what was used
(``visibility``), and a day is ``unknown`` and not stored when a repository in it has become public,
or stopped being public, since the row of that day or of one of the last days before it
(``--settle-hours`` in days, plus one) was written. That ends when those days leave the graded days;
the ones not stored before stay missing from the table. A change is not noticed when no such row
names the repository; the days up to the change are then judged by the new visibility.

A breach stays in the graded days, and the check stays red, for at most ``--days`` days. After an
outage longer than that, start the scheduled unit once with a larger ``--days``: it stores and
grades the gap, and stays the only publisher.

A day that is ``unknown`` is not stored, and a stored total is never replaced by a lower one: a lower
figure for a settled day can mean that GitHub's answer was partial, and the figures alone cannot
tell that from a real correction. So a real downward correction keeps the higher total and leaves
the day ``unknown`` until it leaves the graded days. A higher total is stored by the next run. A row
carries the database's own time from before GitHub was read, and only a later time replaces it, so a
run that started earlier cannot overwrite one that started later. That does not prove which of two
GitHub answers is newer; the next run writes again. This module is the table's only writer.

GitHub lists use, not zeros: an explicit zero line counts as measured, but a day with no line stays
``unknown``.

Minutes are GitHub's own figures: whole job minutes on GitHub-hosted runners, every SKU at face
value. GitHub no longer weights minutes by operating system (its plans count cost instead), so no
multiplier is applied.

GitHub budgets and included-usage alerts are the standard for spend, but they are monthly, in
dollars, and keep no history. They cannot answer "was that day over the daily cap".

``python -m nousergon_lib.actions_billing --help`` lists the arguments. It reads
``GITHUB_BILLING_TOKEN`` (allowed to read the organization's billing and the metadata of all its
repositories) and, with ``--publish``, ``DATABASE_URL``. Without ``--publish`` it only prints:
nothing is stored or published. Needs the ``[postgres]`` extra.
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
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal, NoReturn, cast
from uuid import uuid4

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from nousergon_lib.github_http import api_json
from nousergon_lib.run_check import Measurement, run_check

TOKEN_ENV = "GITHUB_BILLING_TOKEN"  # noqa: S105 - an env var NAME, not a secret
DATABASE_URL_ENV = "DATABASE_URL"

#: The two forms GitHub documents for a date.
USAGE_DATE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})(T[0-9]{2}:[0-9]{2}:[0-9]{2}Z)?")

#: A run that takes longer than this grades old figures.
MAX_AGE = timedelta(hours=1)

DDL = """CREATE TABLE IF NOT EXISTS actions_minutes_daily (
    day date PRIMARY KEY,
    observed_at timestamptz NOT NULL,
    run_id text NOT NULL,
    report jsonb NOT NULL
)"""

UPSERT = """INSERT INTO actions_minutes_daily (day, observed_at, run_id, report)
    SELECT given.* FROM (VALUES (%s::date, %s::timestamptz, %s, %s::jsonb)) AS given (day, observed_at, run_id, report)
    WHERE NOT EXISTS (
        SELECT FROM actions_minutes_daily AS stored
        CROSS JOIN jsonb_each_text(stored.report->'visibility') AS old
        JOIN jsonb_each_text(given.report->'visibility') AS new USING (key)
        WHERE stored.day BETWEEN given.day - %s AND given.day AND (new.value = 'public') <> (old.value = 'public'))
    ON CONFLICT (day) DO UPDATE SET observed_at = excluded.observed_at, run_id = excluded.run_id,
        report = excluded.report
    WHERE excluded.observed_at > actions_minutes_daily.observed_at
        AND (excluded.report->>'github_billed_minutes')::bigint
            >= (actions_minutes_daily.report->>'github_billed_minutes')::bigint"""

#: Whether the row that refused a run is older than that run, its total, and whether the run's is lower.
REFUSED_BY = """SELECT observed_at < %s, report->>'github_billed_minutes',
        (report->>'github_billed_minutes')::bigint > %s
    FROM actions_minutes_daily WHERE day = %s"""

#: GitHub's two ways to name a repository, ``name`` and ``owner/name``.
REPOSITORY = re.compile(r"(?:([A-Za-z0-9_-]+)/)?(?!\.{1,2}\Z)([A-Za-z0-9._-]+)")

#: GitHub's standard runners, free in public repositories, and the names of its larger ones, which are
#: billed there too (GitHub's "Actions runner pricing"), as :func:`runner` writes them.
STANDARD_RUNNERS = frozenset({"linux", "linux_slim", "linux_arm", "windows", "windows_arm", "macos"})
LARGER_RUNNER = re.compile(
    r"(linux|windows|macos)_((arm|advanced|gpu)_)?([0-9]+_core(_(arm|advanced|gpu))?|large|x?l)")


@dataclass
class DayUsage:
    """One day's minutes by ``(repository, sku)``, the visibility used for each repository, and why any
    part of the day could not be used."""

    minutes: Counter[tuple[str, str]] = field(default_factory=lambda: Counter[tuple[str, str]]())
    visibility: dict[str, str] = field(default_factory=lambda: dict[str, str]())
    unusable: list[str] = field(default_factory=lambda: list[str]())


def _whole_date(value: object) -> date:
    """``YYYY-MM-DD`` or ``YYYY-MM-DDTHH:MM:SSZ``, and a real date and time."""
    if not isinstance(value, str) or not USAGE_DATE.fullmatch(value):
        raise ValueError("not a date in a documented form")
    return datetime.fromisoformat(value.removesuffix("Z")).date()


Day = Annotated[date, BeforeValidator(_whole_date)]


class _Strict(BaseModel):
    """GitHub's answer as sent: a JSON boolean or string is not taken for a number."""

    model_config = ConfigDict(strict=True, allow_inf_nan=False)


class UsageItem(_Strict):
    """The fields used from one line of GitHub's billing usage report."""

    day: Day = Field(alias="date")
    product: str
    sku: str
    quantity: float
    unit_type: str = Field(alias="unitType")
    repository: str | None = Field(default=None, alias="repositoryName")


class UsageReport(_Strict):
    items: list[UsageItem] = Field(alias="usageItems")


class Repository(_Strict):
    """The fields used from GitHub's answer about one repository."""

    visibility: Literal["public", "private", "internal"]
    created: Day = Field(alias="created_at")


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


def read_repository(org: str, name: str, token: str) -> Repository | None:
    """What GitHub says about the repository, under its new name if it was renamed. ``None`` for a 404."""
    path = f"/repos/{urllib.parse.quote(org, safe='')}/{urllib.parse.quote(name, safe='')}"
    try:
        body, _ = api_json("GET", path, token)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        return None
    return Repository.model_validate(body)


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


def billed_usage(day: date, usage: DayUsage, repositories: Mapping[str, Repository | None]) -> DayUsage:
    """``usage`` without the minutes that are free. What cannot be judged makes the day unusable. Pure."""
    billed = DayUsage(unusable=list(usage.unusable))
    for (name, sku), used in usage.minutes.items():
        repository = repositories[name]
        if repository is None:
            billed.unusable.append(f"GitHub answers 404 for {name}: deleted, or the token may lack access to it")
            continue
        billed.visibility[name] = repository.visibility
        if repository.created > day:
            billed.unusable.append(f"the repository now named {name} was created after this day")
        elif repository.visibility != "public" or LARGER_RUNNER.fullmatch(runner(sku)):
            billed.minutes[name, sku] = used
        elif runner(sku) not in STANDARD_RUNNERS:
            billed.unusable.append(f"an unknown runner SKU in {name}, which is public")
    return billed


def grade_day(usage: DayUsage, daily_cap: int) -> tuple[Literal["ok", "attention", "unknown"], str]:
    """The state of one settled day and what to say about it. Pure."""
    total = sum(usage.minutes.values())
    if usage.unusable:
        return "unknown", f"{usage.unusable[0]}; at least {total:,} minutes counted, cap {daily_cap:,}"
    if not usage.minutes:
        return "unknown", "GitHub reports no counted Actions minutes"
    return "attention" if total > daily_cap else "ok", f"{total:,} minutes, cap {daily_cap:,}"


def day_report(day: date, usage: DayUsage, daily_cap: int) -> dict[str, object]:
    """One row's ``report``: the day, the cap, GitHub's minutes, in total and by repository and SKU, and
    the visibility of every repository with a line that day, free or not."""
    return {
        "day": day.isoformat(),
        "daily_cap": daily_cap,
        "github_billed_minutes": sum(usage.minutes.values()),
        "github_usage_by_repo_sku": [
            {"repo": repo, "sku": sku, "minutes": str(used)} for (repo, sku), used in sorted(usage.minutes.items())
        ],
        "visibility": usage.visibility,
    }


def database_time(database_url: str) -> datetime:
    """The database's own clock, noted before GitHub is read."""
    import psycopg2

    with closing(psycopg2.connect(database_url, connect_timeout=10)) as conn, conn, conn.cursor() as cursor:
        cursor.execute("SELECT now()")
        row = cursor.fetchone()
    if row is None:
        raise RuntimeError("the database gave no time")
    return cast(datetime, row[0])


def store(
    database_url: str, reports: Mapping[date, Mapping[str, object]], run_id: str, observed_at: datetime, settle_days: int
) -> dict[date, str]:
    """Upsert every report in one transaction. Returns why each refused day was not stored.

    A day is stored ``settle_days`` days later, judged by the visibility at that time. So a row up to
    that many days older was judged before the day was over, and shows whether it has changed since."""
    import psycopg2

    refused: dict[date, str] = {}
    with closing(psycopg2.connect(database_url, connect_timeout=10)) as conn, conn, conn.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = '30s'")
        cursor.execute(DDL)
        for day, report in sorted(reports.items()):
            cursor.execute(UPSERT, (day, observed_at, run_id, json.dumps(report), settle_days))
            if cursor.rowcount != 1:
                cursor.execute(REFUSED_BY, (observed_at, report.get("github_billed_minutes"), day))
                older, total, lower = cursor.fetchone() or (True, None, False)
                refused[day] = ("a run that started later wrote this row" if not older
                                else f"the new total is lower than the stored {total}" if lower
                                else "a repository became public or stopped being public since the last rows")
    return refused


def _log(step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": "actions-billing", "step": step, "run_id": run_id, **fields}), flush=True)


def _env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} is not set")
    return value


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
    """Read the usage and its repositories, store the usable days, then state each graded day."""
    window = _window(args, now)
    cap: int = args.daily_cap
    token = _env(TOKEN_ENV)
    observed_at = database_time(_env(DATABASE_URL_ENV)) if args.publish else None
    grades: dict[date, tuple[Literal["ok", "attention", "unknown"], str]]
    asked = "billing usage"
    try:
        usages = daily_usage(fetch_usage(args.org, window, token), args.org)
        repositories: dict[str, Repository | None] = {}
        for name in sorted({name for usage in usages.values() for name, _ in usage.minutes}):
            asked = f"repository {name}"
            repositories[name] = read_repository(args.org, name, token)
    except urllib.error.HTTPError as exc:
        grades = dict.fromkeys(window, ("unknown", f"GitHub answered HTTP {exc.code} for {asked}"))
    else:
        days = {day: billed_usage(day, usages.get(day, DayUsage()), repositories) for day in window}
        grades = {day: grade_day(usage, cap) for day, usage in days.items()}
        _log("read", run_id, days={str(day): value for day, (value, _) in grades.items()})
        if observed_at is not None:
            reports = {day: day_report(day, days[day], cap) for day in window if grades[day][0] != "unknown"}
            refused = store(_env(DATABASE_URL_ENV), reports, run_id, observed_at, -(-args.settle_hours // 24) + 1)
            _log("store", run_id, stored=len(reports) - len(refused), refused=[str(day) for day in refused])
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
    parser.add_argument("--bucket", required=True, help="S3 bucket the check is published to")
    parser.add_argument("--check-id", default="actions-billing", help="fleet check to publish (default %(default)s)")
    parser.add_argument("--cadence-minutes", type=int, required=True, help="minutes between scheduled runs")
    parser.add_argument("--grace-minutes", type=int, required=True,
                        help="minutes a run may be late before the record is stale")
    parser.add_argument("--publish", action="store_true",
                        help="store the days and publish the record; only the scheduled unit passes this")
    args = parser.parse_args(argv)
    if not 1 <= args.days <= 31 or not 1 <= args.settle_hours <= 240:
        parser.exit(2, "--days must be between 1 and 31, and --settle-hours between 1 and 240\n")
    if min(args.daily_cap, args.cadence_minutes, args.grace_minutes) <= 0:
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
