"""Record an organization's daily GitHub Actions minutes and compare them with a daily cap.

Each run reads GitHub's billing usage report and upserts one ``gha_billing_daily`` row per
completed UTC day. The report settles for some hours after a day ends, so every run rewrites the
last ``--days`` days (default 7): a rerun or a missed run needs nothing special. The verdict and
the published record come from :func:`nousergon_lib.run_check.run_check`. This module
declares what must be measured and measures it:

* ``day:DATE``, each day of the window: ``attention`` over the cap. ``unknown`` without counted
  minutes, which is never zero; with a line that cannot be accounted for (no product, SKU or
  repository, an unexpected unit, a negative or fractional quantity), because a partial total could
  look healthy; or when a newer run already holds the row.
* ``repo:NAME``, each counted repository: ``ok`` with minutes yesterday, or when GitHub still
  resolves it by that name (idle). ``unknown`` when it does not: renamed, deleted or mistyped.
* ``scope``: ``attention`` when a repository used minutes and is neither counted (``--repo``) nor
  declared as not counted (``--not-counted``), such as a new private one.

Today is not graded: GitHub reports a day hours late, and the next run grades it complete.

A day that is not measured gets no row, and a total already stored for it stays. GitHub lists use,
not zeros, and does not say whether a day is complete. An explicit zero line counts as measured, but
a day with no line cannot be told apart from one not reported yet, so it stays ``unknown``.

Minutes are GitHub's own figures: whole job minutes on GitHub-hosted runners, every SKU at face
value. GitHub no longer weights minutes by operating system (its plans count cost instead), so no
multiplier is applied. Only the repositories the caller names are counted, because standard runners
are free in public ones.

GitHub budgets and included-usage alerts are the standard for spend, but they are monthly, in
dollars, and keep no history. They cannot answer "was yesterday over the daily cap".

Rows are merged: other fields in an existing ``report`` are kept. The newest ``observed_at`` wins,
so a second writer of the table must not overlap this one, or its older run is ignored.

``python -m nousergon_lib.actions_billing --org ORG --repo NAME --daily-cap N --bucket BUCKET``
reads ``GITHUB_BILLING_TOKEN`` (allowed to read the organization's billing and the counted
repositories) and ``DATABASE_URL``. Exit status is 1 on an error or an unpublished check. Needs the ``[postgres]`` extra.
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

from pydantic import BaseModel, Field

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
        report = gha_billing_daily.report || excluded.report
    WHERE gha_billing_daily.observed_at <= excluded.observed_at"""

#: ``{day: {(repository, sku): minutes}}``. A day without Actions minutes is absent.
DailyMinutes = Mapping[date, Mapping[tuple[str, str], int]]


class UsageItem(BaseModel):
    """The fields used from one line of GitHub's billing usage report."""

    date: str
    product: str
    sku: str
    quantity: float
    unit_type: str = Field(alias="unitType")
    repository: str | None = Field(default=None, alias="repositoryName")

    @property
    def day(self) -> date:
        return date.fromisoformat(self.date[:10])


class UsageReport(BaseModel):
    items: list[UsageItem] = Field(alias="usageItems")


class Repository(BaseModel):
    name: str


def fetch_usage(org: str, months: Sequence[date], token: str) -> list[UsageItem]:
    """The organization's usage lines for each month (any day in it), one request per month."""
    items: list[UsageItem] = []
    for month in months:
        path = f"/organizations/{urllib.parse.quote(org, safe='')}/settings/billing/usage"
        body, _ = api_json("GET", f"{path}?year={month.year}&month={month.month}", token)
        lines = UsageReport.model_validate(body).items
        if any(line.day.replace(day=1) != month.replace(day=1) for line in lines):
            raise ValueError("a usage line is outside the month asked for")
        items.extend(lines)
    return items


def confirm_repo(org: str, repo: str, token: str) -> str | None:
    """Why ``repo`` cannot be taken as idle, or ``None`` when GitHub still knows it by that name."""
    try:
        body, _ = api_json("GET", f"/repos/{urllib.parse.quote(org, safe='')}/{urllib.parse.quote(repo, safe='')}", token)
    except urllib.error.HTTPError as exc:
        return f"no minutes yesterday, and GitHub answers HTTP {exc.code} for this repository"
    # GitHub redirects a renamed repository to its new name.
    name = Repository.model_validate(body).name
    return None if name.casefold() == repo.casefold() else "no minutes yesterday: the repository was renamed"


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


def store(database_url: str, reports: Mapping[date, Mapping[str, object]], run_id: str, observed_at: datetime) -> list[date]:
    """Upsert every report in one transaction; return the days a newer run already holds."""
    import psycopg2

    skipped: list[date] = []
    with closing(psycopg2.connect(database_url, connect_timeout=10)) as conn, conn, conn.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = '30s'")
        cursor.execute(DDL)
        for day, report in sorted(reports.items()):
            cursor.execute(UPSERT, (day, observed_at, run_id, json.dumps(report)))
            if cursor.rowcount != 1:
                skipped.append(day)
    return skipped


def _log(step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": "actions-billing", "step": step, "run_id": run_id, **fields}), flush=True)


def _env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} is not set")
    return value


def _window(args: argparse.Namespace, now: datetime) -> list[date]:
    return [now.date() - timedelta(days=back) for back in range(args.days, 0, -1)]


def expected_keys(args: argparse.Namespace, now: datetime) -> list[str]:
    """What must be measured, from the command line alone."""
    return [*(f"day:{day}" for day in _window(args, now)), *(f"repo:{repo}" for repo in args.repo), "scope"]


def measure(args: argparse.Namespace, run_id: str, now: datetime) -> list[Measurement]:
    """Read and store the window, then state each expected key."""
    window = _window(args, now)
    yesterday = window[-1]
    cap: int = args.daily_cap

    def state(key: str, value: Literal["ok", "attention", "unknown"], detail: str) -> Measurement:
        return Measurement(key=key, state=value, detail=detail, observed_at=now, max_age=MAX_AGE)

    token = _env(TOKEN_ENV)
    try:
        items = fetch_usage(args.org, sorted({day.replace(day=1) for day in window}), token)
    except urllib.error.HTTPError as exc:
        why = f"GitHub billing usage answered HTTP {exc.code}"
        return [state(key, "unknown", why) for key in expected_keys(args, now)]
    days, invalid, uncounted = daily_minutes([item for item in items if item.day in window], args.org, args.repo)
    reports = {day: day_report(day, days[day], cap) for day in window if day in days}
    _log("read", run_id, minutes={str(day): report["github_billed_minutes"] for day, report in reports.items()},
         invalid_days={str(day): why for day, why in invalid.items()}, uncounted_repos=uncounted)
    skipped: list[date] = []
    if not args.dry_run:
        skipped = store(_env(DATABASE_URL_ENV), reports, run_id, now)
        _log("store", run_id, stored=len(reports) - len(skipped), skipped_days=[str(day) for day in skipped])

    declared = {repo.casefold() for repo in args.not_counted}
    undeclared = [repo for repo in uncounted if repo.casefold() not in declared]
    if undeclared:
        why = "used minutes, but neither counted nor declared as not counted: " + ", ".join(undeclared)
        measured = [state("scope", "attention", why)]
    elif days:
        measured = [state("scope", "ok", "every repository with minutes is declared")]
    else:
        measured = [state("scope", "unknown", "no day was measured")]
    for day in window:
        minutes = sum(days.get(day, {}).values())
        if day not in days:
            measured.append(state(f"day:{day}", "unknown", invalid.get(day, "GitHub reports no counted Actions minutes")))
        elif day in skipped:
            measured.append(state(f"day:{day}", "unknown", "not stored: a newer run already holds this day"))
        else:
            measured.append(state(f"day:{day}", "attention" if minutes > cap else "ok", f"{minutes:,} minutes, cap {cap:,}"))
    active = {repo for repo, _ in days.get(yesterday, {})}
    for repo in args.repo:
        if yesterday not in days:
            measured.append(state(f"repo:{repo}", "unknown", "yesterday was not measured"))
        elif repo in active:
            measured.append(state(f"repo:{repo}", "ok", "had minutes yesterday"))
        else:
            why = confirm_repo(args.org, repo, token)
            measured.append(state(f"repo:{repo}", "unknown" if why else "ok", why or "idle yesterday"))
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
    parser.add_argument("--days", type=int, default=7, help="completed UTC days to rewrite and grade (1 to 31)")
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
    if not 1 <= args.days <= 31:
        parser.exit(2, "--days must be between 1 and 31\n")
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
