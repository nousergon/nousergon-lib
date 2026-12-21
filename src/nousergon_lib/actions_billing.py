"""Record an organization's daily GitHub Actions minutes and compare them with a daily cap.

Each run reads GitHub's billing usage report and upserts one ``gha_billing_daily`` row per
completed UTC day. The report settles for some hours after a day ends, so every run rewrites the
last ``--days`` days (default 7): a rerun or a missed run needs nothing special. It then publishes
one fleet check: ``attention`` for a recent day over the cap or a day on pace to pass it, ``error``
when a figure is missing. A day GitHub does not report is unknown: it never reads as zero. A day
with any Actions line this module cannot account for (no repository, an unexpected unit, a negative
or fractional quantity) is invalid: a partial total could look healthy. Neither gets a row, and a
total already stored for it stays.

Minutes are GitHub's own figures: whole job minutes on GitHub-hosted runners, every SKU at face
value. GitHub no longer weights minutes by operating system (its plans count cost instead), so no
multiplier is applied. Only the repositories the caller names are counted, because standard runners
are free in public ones; the ``read`` log line names every other repository with minutes, so a
private repository missing from the list shows up there.

GitHub budgets and included-usage alerts are the standard for spend, but they are monthly, in
dollars, and keep no history. They cannot answer "was yesterday over the daily cap".

Rows are merged: other fields in an existing ``report`` are kept. The newest ``observed_at`` wins,
so a second writer of the table must not overlap this one, or its older run is ignored.

``python -m nousergon_lib.actions_billing --org ORG --repo NAME [--repo NAME] --daily-cap N``
reads ``GITHUB_BILLING_TOKEN`` (allowed to read the organization's billing) and ``DATABASE_URL``.
Exit status is 1 when any figure is missing. Needs the ``[postgres]`` extra.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import urllib.error
import urllib.parse
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from uuid import uuid4

from pydantic import BaseModel, Field

from nousergon_lib import fleet_check_result
from nousergon_lib.github_http import api_json

TOKEN_ENV = "GITHUB_BILLING_TOKEN"  # noqa: S105 - an env var NAME, not a secret
DATABASE_URL_ENV = "DATABASE_URL"

#: Completed days the check grades. The older one catches minutes that settled after its own run.
GRADED_DAYS = 2

#: Smallest share of a day used to project it, so a few minutes just after midnight UTC do not
#: extrapolate to an over-cap day.
MIN_PACE_SHARE = 0.25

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


class BillingError(RuntimeError):
    """A failure whose message is safe to publish: it holds no credential or host."""


class UsageItem(BaseModel):
    """The fields used from one line of GitHub's billing usage report."""

    date: str
    product: str
    sku: str
    quantity: float
    unit_type: str = Field(alias="unitType")
    repository: str | None = Field(default=None, alias="repositoryName")


class UsageReport(BaseModel):
    items: list[UsageItem] = Field(alias="usageItems")


def fetch_usage(org: str, months: Sequence[date], token: str) -> list[UsageItem]:
    """The organization's usage lines for each month (any day in it), one request per month."""
    items: list[UsageItem] = []
    for month in months:
        path = f"/organizations/{urllib.parse.quote(org, safe='')}/settings/billing/usage"
        try:
            body, _ = api_json("GET", f"{path}?year={month.year}&month={month.month}", token)
        except urllib.error.HTTPError as exc:
            hint = "; the token must be allowed to read organization billing" if exc.code in (401, 403, 404) else ""
            raise BillingError(f"GitHub billing usage returned HTTP {exc.code}{hint}") from exc
        items.extend(UsageReport.model_validate(body).items)
    return items


def daily_minutes(items: Sequence[UsageItem], repos: Sequence[str]) -> tuple[DailyMinutes, dict[date, str], list[str]]:
    """``(minutes, invalid, uncounted)`` for ``repos``.

    ``invalid`` maps a day to why its total cannot be trusted; such a day is not in ``minutes``.
    ``uncounted`` names the other repositories that had Actions minutes.
    """
    wanted = {repo.casefold(): repo for repo in repos}
    days: defaultdict[date, Counter[tuple[str, str]]] = defaultdict(Counter)
    invalid: dict[date, str] = {}
    uncounted: set[str] = set()
    for item in items:
        # Every Actions SKU is runner time except the storage ones, which GitHub names "storage".
        if item.product.casefold() != "actions" or "storage" in item.sku.casefold():
            continue
        day = date.fromisoformat(item.date[:10])
        # GitHub's documented example is "owner/name"; live reports have carried the bare name.
        name = (item.repository or "").rpartition("/")[2]
        repo = wanted.get(name.casefold())
        if not name:
            invalid[day] = "an Actions line names no repository"
        elif repo is None:
            uncounted.add(name)
        elif not item.sku or item.unit_type.casefold() != "minutes":
            invalid[day] = "an Actions line has no SKU or is not in minutes"
        elif item.quantity < 0 or not item.quantity.is_integer():
            invalid[day] = "an Actions line has a negative or fractional quantity"
        else:
            days[day][repo, item.sku.casefold()] += int(item.quantity)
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


def grade(
    days: DailyMinutes, invalid: Mapping[date, str], daily_cap: int, now: datetime
) -> tuple[str, str, list[dict[str, str]]]:
    """``(status, summary, findings)`` for the last completed days, today's pace and every invalid day.

    Today's pace is the linear run rate of the minutes GitHub has reported so far. The report lags,
    so it can miss an over-cap day but the next run grades the real total. Today being absent is
    normal and is said, not graded; a completed day being absent is an error.
    """
    today = now.date()
    status = fleet_check_result.STATUS_OK
    parts: list[str] = [f"{day} invalid" for day in sorted(invalid)]
    findings = [{"key": f"invalid:{day}", "detail": why} for day, why in sorted(invalid.items())]
    if today in days:
        so_far = sum(days[today].values())
        share = (now - datetime.combine(today, time(), timezone.utc)) / timedelta(days=1)
        projected = math.ceil(so_far / max(share, MIN_PACE_SHARE))
        parts.append(f"today {so_far:,} so far, on pace for {projected:,}")
        if projected > daily_cap:
            status = fleet_check_result.STATUS_ATTENTION
            findings.append({"key": f"pace:{today}", "detail": f"on pace for {projected:,} minutes, cap {daily_cap:,}"})
    elif today not in invalid:
        parts.append("today not reported yet")
    completed = [today - timedelta(days=back) for back in range(1, GRADED_DAYS + 1)]
    for day in completed:
        if day in invalid:
            continue
        if day not in days:
            findings.append({"key": f"unknown:{day}", "detail": "GitHub reports no Actions minutes for this day"})
            parts.append(f"{day} unknown")
            continue
        minutes = sum(days[day].values())
        parts.append(f"{day} {minutes:,}")
        if minutes > daily_cap:
            status = fleet_check_result.STATUS_ATTENTION
            findings.append({"key": f"over-cap:{day}", "detail": f"{minutes:,} minutes, cap {daily_cap:,}"})
    if invalid or any(day not in days for day in completed):
        status = fleet_check_result.STATUS_ERROR
    return status, f"Actions minutes against a daily cap of {daily_cap:,}: " + "; ".join(parts), findings


def _log(step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": "actions-billing", "step": step, "run_id": run_id, **fields}), flush=True)


def _env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise BillingError(f"{name} is not set")
    return value


def _collect(args: argparse.Namespace, run_id: str, now: datetime) -> tuple[DailyMinutes, dict[date, str]]:
    today = now.date()
    window = [today - timedelta(days=back) for back in range(args.days, -1, -1)]
    items = fetch_usage(args.org, sorted({day.replace(day=1) for day in window}), _env(TOKEN_ENV))
    days, found_invalid, uncounted = daily_minutes(items, args.repo)
    invalid = {day: why for day, why in found_invalid.items() if day in window}
    reports = {day: day_report(day, days[day], args.daily_cap) for day in window[:-1] if day in days}
    _log("read", run_id, minutes={str(day): report["github_billed_minutes"] for day, report in reports.items()},
         unknown_days=[str(day) for day in window[:-1] if day not in days and day not in invalid],
         invalid_days={str(day): why for day, why in invalid.items()}, uncounted_repos=uncounted)
    if not args.dry_run:
        store(_env(DATABASE_URL_ENV), reports, run_id, now)
        _log("store", run_id, days=len(reports))
    return days, invalid


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.actions_billing", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--org", required=True)
    parser.add_argument("--repo", action="append", required=True, help="repository name to count; repeat")
    parser.add_argument("--daily-cap", type=int, required=True, help="minutes per UTC day")
    parser.add_argument("--days", type=int, default=7, help="completed UTC days to rewrite (2 to 31)")
    parser.add_argument("--check-id", default="actions-billing", help="fleet check to publish")
    parser.add_argument("--cadence-minutes", type=int, default=1560, help="age at which the check is stale")
    parser.add_argument("--dry-run", action="store_true", help="read and grade; store and publish nothing")
    args = parser.parse_args(argv)
    if not GRADED_DAYS <= args.days <= 31:
        parser.error("--days must be between 2 and 31")
    if args.daily_cap <= 0 or args.cadence_minutes <= 0:
        parser.error("--daily-cap and --cadence-minutes must be positive")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    now = datetime.now(timezone.utc)
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())
    findings: list[dict[str, str]] = []
    try:
        status, summary, findings = grade(*_collect(args, run_id, now), args.daily_cap, now)
    except Exception as exc:  # noqa: BLE001 - every failure must reach the check as an error
        # Only our own messages are published: a driver's can carry the database host or user.
        reason = str(exc) if isinstance(exc, BillingError) else type(exc).__name__
        status, summary = fleet_check_result.STATUS_ERROR, f"Actions minutes were not recorded: {reason}"
    published = fleet_check_result.emit_result(  # pyright: ignore[reportUnknownMemberType]  # its findings are bare dicts
        check_id=args.check_id, label="Daily Actions minutes", status=status, summary=f"{summary} (run {run_id})",
        cadence_minutes=args.cadence_minutes, findings=findings, now=now, dry_run=args.dry_run,
    )
    _log("check", run_id, status=status, summary=summary, published=published is not None)
    return int(status == fleet_check_result.STATUS_ERROR)


if __name__ == "__main__":
    sys.exit(main())
