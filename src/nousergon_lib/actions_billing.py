"""Record an organization's daily GitHub Actions minutes and compare them with a daily cap.

Each run reads GitHub's billing usage report and upserts one ``gha_billing_daily`` row per settled
UTC day. GitHub keeps adding to a day for some hours after it ends and does not say when it is
complete, so a day counts as settled ``--settle-hours`` after its end (default 48). The last
``--days`` settled days (default 7) are graded and written again each run, so a rerun or a missed
run needs nothing special, and two overlapping runs write the same figures. The verdict and the
published record come from :func:`nousergon_lib.run_check.run_check`. This module declares what must
be measured and measures it:

* ``day:DATE``, each settled day of the window: ``attention`` over the cap. ``unknown`` without
  counted minutes, which is never zero, or with a line that cannot be accounted for (no product, SKU
  or repository, an unexpected unit, a negative or fractional quantity), because a partial total
  could look healthy.
* ``unsettled``, the later days up to now: ``attention`` as soon as one is already over the cap.
  ``ok`` says only that GitHub has reported none over the cap so far. These days are not stored.
* ``repo:NAME``, each counted repository: ``ok`` with minutes on the newest settled day, or when
  GitHub still resolves its full name (idle). ``unknown`` when it does not: renamed, moved, deleted
  or mistyped.
* ``scope``: ``attention`` when a repository used minutes and is neither counted (``--repo``) nor
  declared as not counted (``--not-counted``), such as a new private one.

A day that is not measured gets no row, and a total already stored for it stays. GitHub lists use,
not zeros: an explicit zero line counts as measured, but a day with no line stays ``unknown``.

Minutes are GitHub's own figures: whole job minutes on GitHub-hosted runners, every SKU at face
value. GitHub no longer weights minutes by operating system (its plans count cost instead), so no
multiplier is applied. Only the repositories the caller names are counted, because standard runners
are free in public ones.

GitHub budgets and included-usage alerts are the standard for spend, but they are monthly, in
dollars, and keep no history. They cannot answer "was that day over the daily cap".

Rows are merged: other fields in an existing ``report`` are kept.

``python -m nousergon_lib.actions_billing --org ORG --repo NAME --daily-cap N --bucket BUCKET``
reads ``GITHUB_BILLING_TOKEN`` (allowed to read the organization's billing and the counted
repositories) and ``DATABASE_URL``. Exit status is 1 on an error or an unpublished check. Needs the
``[postgres]`` extra.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from typing import Literal, NoReturn
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from nousergon_lib.github_http import api_json
from nousergon_lib.run_check import Measurement, run_check

TOKEN_ENV = "GITHUB_BILLING_TOKEN"  # noqa: S105 - an env var NAME, not a secret
DATABASE_URL_ENV = "DATABASE_URL"

#: A run that takes longer than this grades old figures.
MAX_AGE = timedelta(hours=1)

DDL = """CREATE TABLE IF NOT EXISTS gha_billing_daily (
    day date PRIMARY KEY,
    observed_at timestamptz NOT NULL,
    run_id text NOT NULL,
    report jsonb NOT NULL
)"""

UPSERT = """INSERT INTO gha_billing_daily (day, observed_at, run_id, report)
    VALUES (%s, %s, %s, %s::jsonb)
    ON CONFLICT (day) DO UPDATE SET observed_at = excluded.observed_at, run_id = excluded.run_id,
        report = gha_billing_daily.report || excluded.report"""

#: ``{day: {(repository, sku): minutes}}``. A day without Actions minutes is absent.
DailyMinutes = Mapping[date, Mapping[tuple[str, str], int]]


class _Strict(BaseModel):
    """GitHub's answer as sent: a JSON boolean or string is not taken for a number."""

    model_config = ConfigDict(strict=True, allow_inf_nan=False)


class UsageItem(_Strict):
    """The fields used from one line of GitHub's billing usage report."""

    day: date = Field(alias="date")
    product: str
    sku: str
    quantity: float
    unit_type: str = Field(alias="unitType")
    repository: str | None = Field(default=None, alias="repositoryName")

    @field_validator("day", mode="before")
    @classmethod
    def _whole_date(cls, value: object) -> date:
        """``YYYY-MM-DD`` or a full UTC timestamp. Nothing after the day is ignored."""
        if not isinstance(value, str):
            raise ValueError("not a date")
        parsed = datetime.fromisoformat(f"{value[:-1]}+00:00" if value.endswith("Z") else value)
        if len(value) != 10 and parsed.utcoffset() != timedelta(0):
            raise ValueError("not a UTC time")
        return parsed.date()


class UsageReport(_Strict):
    items: list[UsageItem] = Field(alias="usageItems")


class Repository(_Strict):
    full_name: str


def fetch_usage(org: str, first: date, last: date, token: str) -> list[UsageItem]:
    """The organization's usage lines from ``first`` to ``last``, one request per month."""
    items: list[UsageItem] = []
    span = (first + timedelta(days=offset) for offset in range((last - first).days + 1))
    for month in sorted({day.replace(day=1) for day in span}):
        path = f"/organizations/{urllib.parse.quote(org, safe='')}/settings/billing/usage"
        body, _ = api_json("GET", f"{path}?year={month.year}&month={month.month}", token)
        lines = UsageReport.model_validate(body).items
        if any(line.day.replace(day=1) != month or line.day > last for line in lines):
            raise ValueError("a usage line is outside the days asked for")
        items.extend(line for line in lines if line.day >= first)
    return items


def confirm_repo(org: str, repo: str, token: str) -> str | None:
    """Why ``repo`` cannot be taken as idle, or ``None`` when GitHub still knows it by its full name."""
    path = f"/repos/{urllib.parse.quote(org, safe='')}/{urllib.parse.quote(repo, safe='')}"
    try:
        body, _ = api_json("GET", path, token)
    except urllib.error.HTTPError as exc:
        return f"no minutes, and GitHub answers HTTP {exc.code} for it"
    # GitHub redirects a renamed or transferred repository to where it is now.
    found = Repository.model_validate(body).full_name
    return None if found.casefold() == f"{org}/{repo}".casefold() else "no minutes: it was renamed or moved"


def daily_minutes(
    items: Sequence[UsageItem], org: str, repos: Sequence[str]
) -> tuple[DailyMinutes, dict[date, str], list[str]]:
    """``(minutes, invalid, uncounted)`` for ``repos`` of ``org``.

    ``invalid`` maps a day to why its total cannot be trusted; such a day is not in ``minutes``.
    ``uncounted`` names the other repositories that had Actions minutes.
    """
    wanted = {repo.casefold(): repo for repo in repos}
    days: defaultdict[date, Counter[tuple[str, str]]] = defaultdict(Counter)
    invalid: dict[date, str] = {}
    uncounted: set[str] = set()
    for item in items:
        product, sku, unit = (text.strip().casefold() for text in (item.product, item.sku, item.unit_type))
        if not product or not sku:
            invalid[item.day] = "a line has no product or SKU"
            continue
        # Every Actions SKU is runner time except the storage ones, which GitHub names "storage".
        if product != "actions" or ("storage" in sku and unit != "minutes"):
            continue
        # GitHub's documented example is "owner/name"; live reports have carried the bare name.
        owner, _, name = (item.repository or "").strip().rpartition("/")
        if not name or owner.casefold() not in ("", org.casefold()):
            invalid[item.day] = "an Actions line names no repository of this organization"
        elif unit != "minutes":
            invalid[item.day] = "an Actions line is not in minutes"
        elif item.quantity < 0 or not item.quantity.is_integer():
            invalid[item.day] = "an Actions line has a negative or fractional quantity"
        elif repo := wanted.get(name.casefold()):
            days[item.day][repo, sku] += int(item.quantity)
        elif item.quantity:
            uncounted.add(name)
    return {day: usage for day, usage in days.items() if day not in invalid}, invalid, sorted(uncounted)


def day_report(day: date, usage: Mapping[tuple[str, str], int], daily_cap: int) -> dict[str, object]:
    """The fields this module owns in ``gha_billing_daily.report``."""
    return {
        "day": day.isoformat(),
        "daily_cap": daily_cap,
        "github_billed_minutes": sum(usage.values()),
        "github_usage_by_repo_sku": [
            {"repo": repo, "sku": sku, "minutes": str(minutes)} for (repo, sku), minutes in sorted(usage.items())
        ],
    }


def store(database_url: str, reports: Mapping[date, Mapping[str, object]], run_id: str, observed_at: datetime) -> None:
    """Upsert every report in one transaction."""
    import psycopg2

    with closing(psycopg2.connect(database_url, connect_timeout=10)) as conn, conn, conn.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = '30s'")
        cursor.execute(DDL)
        for day, report in sorted(reports.items()):
            cursor.execute(UPSERT, (day, observed_at, run_id, json.dumps(report)))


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


def expected_keys(args: argparse.Namespace, now: datetime) -> list[str]:
    """What must be measured, from the command line and the date alone."""
    days, repos = (f"day:{day}" for day in _window(args, now)), (f"repo:{repo}" for repo in args.repo)
    return [*days, "unsettled", *repos, "scope"]


def measure(args: argparse.Namespace, run_id: str, now: datetime) -> list[Measurement]:
    """Read the usage, store the settled days, then state each expected key."""
    window = _window(args, now)
    newest = window[-1]
    settled = _final_at(newest, args.settle_hours)
    cap: int = args.daily_cap

    def state(key: str, value: Literal["ok", "attention", "unknown"], detail: str, final_at: datetime) -> Measurement:
        return Measurement(key=key, state=value, detail=detail, observed_at=now, max_age=MAX_AGE, final_at=final_at)

    token = _env(TOKEN_ENV)
    try:
        items = fetch_usage(args.org, window[0], now.date(), token)
    except urllib.error.HTTPError as exc:
        why = f"GitHub billing usage answered HTTP {exc.code}"
        return [state(key, "unknown", why, now) for key in expected_keys(args, now)]
    days, invalid, uncounted = daily_minutes(items, args.org, args.repo)
    totals = {day: sum(usage.values()) for day, usage in sorted(days.items())}
    reports = {day: day_report(day, days[day], cap) for day in window if day in days}
    _log("read", run_id, minutes={str(day): minutes for day, minutes in totals.items()},
         invalid_days={str(day): why for day, why in invalid.items()})
    if not args.dry_run:
        store(_env(DATABASE_URL_ENV), reports, run_id, now)
        _log("store", run_id, stored=len(reports))

    measured: list[Measurement] = []
    for day in window:
        final_at = _final_at(day, args.settle_hours)
        if day in totals:
            over = totals[day] > cap
            detail = f"{totals[day]:,} minutes, cap {cap:,}"
            measured.append(state(f"day:{day}", "attention" if over else "ok", detail, final_at))
        else:
            why = invalid.get(day, "GitHub reports no counted Actions minutes")
            measured.append(state(f"day:{day}", "unknown", why, final_at))

    so_far = {day: minutes for day, minutes in totals.items() if day > newest}
    listed = ", ".join(f"{day} {minutes:,} minutes" for day, minutes in so_far.items()) or "no minutes reported"
    if any(minutes > cap for minutes in so_far.values()):
        measured.append(state("unsettled", "attention", f"already over the cap of {cap:,}: {listed}", now))
    elif any(day > newest for day in invalid):
        measured.append(state("unsettled", "unknown", f"a line cannot be counted; {listed}", now))
    else:
        measured.append(state("unsettled", "ok", f"none reported over the cap of {cap:,} so far: {listed}", now))

    active = {repo for repo, _ in days.get(newest, {})}
    for repo in args.repo:
        if newest not in days:
            measured.append(state(f"repo:{repo}", "unknown", f"{newest} was not measured", settled))
        elif repo in active:
            measured.append(state(f"repo:{repo}", "ok", f"had minutes on {newest}", settled))
        else:
            why = confirm_repo(args.org, repo, token)
            measured.append(state(f"repo:{repo}", "unknown" if why else "ok", why or f"idle on {newest}", settled))

    declared = {repo.casefold() for repo in args.not_counted}
    undeclared = [repo for repo in uncounted if repo.casefold() not in declared]
    if undeclared:
        why = "used minutes, but neither counted nor declared as not counted: " + ", ".join(undeclared)
        measured.append(state("scope", "attention", why, now))
    elif reports:
        measured.append(state("scope", "ok", f"every repository with minutes up to {newest} is declared", settled))
    else:
        measured.append(state("scope", "unknown", "no settled day was measured", now))
    return measured


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, "invalid arguments; see --help\n")  # argparse's own text repeats the rejected value


def _repo_names(values: Sequence[str], org: str) -> list[str]:
    """Bare names from ``name`` or ``org/name``, each once whatever its case."""
    names: dict[str, str] = {}
    for value in values:
        owner, _, name = value.strip().rpartition("/")
        if not name or owner.casefold() not in ("", org.casefold()):
            raise ValueError("a repository must be NAME or ORG/NAME in --org")
        names.setdefault(name.casefold(), name)
    return list(names.values())


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = _Parser(prog="python -m nousergon_lib.actions_billing", description=__doc__,
                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--org", required=True)
    parser.add_argument("--repo", action="append", required=True, help="repository to count, NAME or ORG/NAME; repeat")
    parser.add_argument("--not-counted", action="append", default=[],
                        help="repository whose minutes are deliberately not counted, such as a public one; repeat")
    parser.add_argument("--daily-cap", type=int, required=True, help="minutes per UTC day")
    parser.add_argument("--days", type=int, default=7, help="settled UTC days to store and grade (1 to 31)")
    parser.add_argument("--settle-hours", type=int, default=48,
                        help="hours after its end when a day's figures are taken as final (1 to 240)")
    parser.add_argument("--bucket", required=True, help="S3 bucket the check is published to")
    parser.add_argument("--check-id", default="actions-billing", help="fleet check to publish")
    parser.add_argument("--cadence-minutes", type=int, default=1560, help="age at which the check is stale")
    parser.add_argument("--dry-run", action="store_true", help="read and grade; store and publish nothing")
    args = parser.parse_args(argv)
    try:
        args.repo, args.not_counted = _repo_names(args.repo, args.org), _repo_names(args.not_counted, args.org)
    except ValueError:
        parser.exit(2, "--repo and --not-counted take NAME or ORG/NAME in --org\n")
    if {repo.casefold() for repo in args.repo} & {repo.casefold() for repo in args.not_counted}:
        parser.exit(2, "a repository is in both --repo and --not-counted\n")
    if not 1 <= args.days <= 31 or not 1 <= args.settle_hours <= 240:
        parser.exit(2, "--days must be between 1 and 31, and --settle-hours between 1 and 240\n")
    if args.daily_cap <= 0 or args.cadence_minutes <= 0:
        parser.exit(2, "--daily-cap and --cadence-minutes must be positive\n")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    now = datetime.now(timezone.utc)
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())
    return run_check(
        args.check_id, lambda: measure(args, run_id, now), label="Daily Actions minutes",
        expected=expected_keys(args, now), bucket=args.bucket, cadence_minutes=args.cadence_minutes,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    sys.exit(main())
