"""Can the page be trusted? Freshness per line, reconciliation against AWS's own figure, and the health line.

- *Reconciliation.* (a) The AWS export's month to date against AWS's own figure: CloudWatch
  ``AWS/Billing EstimatedCharges`` at the reading, else the account Budget's ``ActualSpend``. (b) Each
  other provider's line against the provider document it was read from (the spend monitor's snapshot
  or the expense document; see :func:`reconcile`), when that document is not newer
  than the reading. A gap over ``max($1, 2%)`` fails; a reference that cannot be read is
  ``unavailable``, never a pass. (c) The page's AWS subtotal against the services of the export, to the
  cent (:func:`grade_sum`).
- *Matched cutoffs.* (a) is graded only when the two figures were taken within ``MATCH_WITHIN`` of
  each other, and not on the month's first ``STAND_DOWN_DAYS`` days; otherwise ``not comparable``.
- *Paging.* An AWS gap pages after ``FAILS_TO_PAGE`` graded failures in a row; no graded check for
  ``UNGRADED_AFTER`` pages too. The history rides in the health line itself.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from math import fsum
from typing import Protocol, cast

from nousergon_lib.costs.ledger.config import LineSpec
from nousergon_lib.costs.ledger.lines import RECON_MIN_USD, RECON_PCT, lines_from, num, tolerance_usd, ts
from nousergon_lib.costs.ledger.page import AWS_SUBTOTAL_ID, STALE_AFTER_DAYS, TOTAL_ID

UTC = timezone.utc
Row = dict[str, object]
MATCH_WITHIN = timedelta(hours=6)
UNGRADED_AFTER = timedelta(hours=48)
STAND_DOWN_DAYS = 2
FAILS_TO_PAGE = 2
#: Rows waiting for the database longer than this turn the health line amber: two hourly windows missed.
OUTBOX_ATTENTION_AFTER = timedelta(hours=2)
#: Per condition: how long a repeat page is held.
ALERT_WINDOW_MIN = {"stale": 1440, "reconciliation-failed": 1440, "reconciliation-ungraded": 1440}
#: How long the transport holds a repeat budget page: the longest month, so one line pages once a month.
BUDGET_WINDOW_MIN = 31 * 24 * 60


@dataclass(frozen=True)
class Check:
    """One reconciliation: the ledger's figure against an independent one."""

    check_id: str
    label: str
    ledger_usd: float | None
    reference_usd: float | None
    reference: str
    result: str  # pass | fail | unavailable | not comparable
    why: str

    @property
    def gap_usd(self) -> float | None:
        if self.ledger_usd is None or self.reference_usd is None:
            return None
        return round(self.ledger_usd - self.reference_usd, 2)

    @property
    def graded(self) -> bool:
        return self.result in ("pass", "fail")

    def row(self) -> Row:
        return {
            "check": self.check_id,
            "label": self.label,
            "result": self.result,
            "ledger_usd": whole(self.ledger_usd),
            "reference_usd": whole(self.reference_usd),
            "gap_usd": whole(self.gap_usd),
            "reference": self.reference,
            "why": self.why,
        }


@dataclass(frozen=True)
class Reference:
    """AWS's own month to date, what it is, why there is none, and the moment it runs to."""

    usd: float | None
    name: str
    why: str = ""
    at: datetime | None = None


def whole(v: float | None) -> int | None:
    return None if v is None else round(v)


def compare(
    check_id: str, label: str, ledger: float | None, reference_usd: float | None, reference: str, why_missing: str = ""
) -> Check:
    if ledger is None or reference_usd is None:
        why = why_missing or f"no {'ledger' if ledger is None else reference} figure to compare"
        return Check(check_id, label, ledger, reference_usd, reference, "unavailable", why)
    gap = ledger - reference_usd
    allowed = tolerance_usd(reference_usd)
    result = "pass" if abs(gap) <= allowed + 1e-9 else "fail"
    why = (
        f"ledger ${ledger:,.0f} against {reference} ${reference_usd:,.0f}: "
        f"{'gap' if result == 'fail' else 'within'} ${abs(gap):,.0f} (allowed ${allowed:,.0f})"
    )
    return Check(check_id, label, ledger, reference_usd, reference, result, why)


def _hm(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%m-%d %H:%MZ")


def grade_aws(check: Check, summary_at: datetime | None, ref_at: datetime | None, now: datetime) -> Check:
    """Grade only at matched cutoffs; anything else is ``not comparable``: never a pass, never a page."""
    if check.result == "unavailable":
        return check
    if now.astimezone(UTC).day <= STAND_DOWN_DAYS:
        return replace(check, result="not comparable", why="month just started")
    if summary_at is None or ref_at is None:
        missing = "the billing reading" if summary_at is None else check.reference
        return replace(
            check, result="not comparable", why=f"no time for {missing}, so the two cutoffs cannot be matched"
        )
    apart = abs(summary_at - ref_at)
    if apart > MATCH_WITHIN:
        return replace(
            check,
            result="not comparable",
            why=(
                f"billing read {_hm(summary_at)}, {check.reference} as of {_hm(ref_at)}: "
                f"{apart.total_seconds() / 3600:,.1f} hours apart (graded within "
                f"{MATCH_WITHIN.total_seconds() / 3600:,.0f}); {check.why}"
            ),
        )
    return check


def estimated_charges(
    points: Sequence[Mapping[str, object]], at: datetime, period: str
) -> tuple[float, datetime] | None:
    """The newest EstimatedCharges datapoint at or before ``at``, in the reading's month and 12 hours."""
    best: tuple[float, datetime] | None = None
    for p in points:
        t, usd = p.get("Timestamp"), num(p.get("Maximum"))
        if not isinstance(t, datetime) or t.tzinfo is None or usd is None:
            continue
        if t > at or at - t > timedelta(hours=12) or t.astimezone(UTC).strftime("%Y-%m") != period:
            continue
        if best is None or t > best[1]:
            best = (usd, t)
    return best


def _when(v: object) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo is not None else v.replace(tzinfo=UTC)
    return ts(v)


def budget_actual(
    budgets: Sequence[Mapping[str, object]], account_budget: str | None
) -> tuple[float, datetime | None] | None:
    """The account's month to date as AWS Budgets computes it: the named budget's ActualSpend, else
    any unfiltered monthly cost budget's (a filtered budget is a slice, not the account)."""
    for b in sorted(budgets, key=lambda b: b.get("BudgetName") != account_budget):
        if b.get("TimeUnit") != "MONTHLY" or b.get("BudgetType") != "COST":
            continue
        if b.get("CostFilters") or b.get("FilterExpression"):
            continue
        spend = b.get("CalculatedSpend")
        empty: Mapping[str, object] = {}
        sp = cast(Mapping[str, object], spend) if isinstance(spend, Mapping) else empty
        actual = sp.get("ActualSpend")
        if isinstance(actual, Mapping):
            a = cast(Mapping[str, object], actual)
            if a.get("Unit") == "USD":
                try:
                    usd = float(str(a.get("Amount")))
                except ValueError:
                    continue
                return usd, _when(sp.get("LastUpdatedTime")) or _when(b.get("LastUpdatedTime"))
    return None


class MetricsClient(Protocol):
    def get_metric_statistics(self, **kwargs: object) -> Mapping[str, object]: ...


class BudgetsClient(Protocol):
    def describe_budgets(self, **kwargs: object) -> Mapping[str, object]: ...


def read_aws_reference(
    cw: MetricsClient | None,
    budgets: BudgetsClient | None,
    account_id: str | None,
    account_budget: str | None,
    at: datetime,
    period: str,
    now: datetime,
) -> Reference:
    """AWS's own month to date. Read-only; never Cost Explorer."""
    why: list[str] = []
    if cw is not None:
        try:
            resp = cw.get_metric_statistics(
                Namespace="AWS/Billing",
                MetricName="EstimatedCharges",
                Dimensions=[{"Name": "Currency", "Value": "USD"}],
                StartTime=at - timedelta(hours=12),
                EndTime=at,
                Period=3600,
                Statistics=["Maximum"],
            )
            hit = estimated_charges(cast(list[Mapping[str, object]], resp.get("Datapoints") or []), at, period)
            if hit is not None:
                return Reference(hit[0], f"AWS EstimatedCharges at {hit[1].astimezone(UTC):%m-%d %H:%M}Z", "", hit[1])
            why.append("CloudWatch AWS/Billing EstimatedCharges has no datapoint in the 12 hours before the reading")
        except Exception as exc:  # noqa: BLE001 - an unreadable reference is a stated gap
            why.append(f"CloudWatch EstimatedCharges unreadable ({type(exc).__name__})")
    if budgets is not None and account_id and now.astimezone(UTC).strftime("%Y-%m") == period:
        try:
            resp = budgets.describe_budgets(AccountId=account_id, MaxResults=100)
            hit_b = budget_actual(cast(list[Mapping[str, object]], resp.get("Budgets") or []), account_budget)
            if hit_b is not None:
                return Reference(hit_b[0], "AWS Budgets actual spend", "", hit_b[1])
            why.append("no unfiltered monthly AWS Budget carries an actual spend")
        except Exception as exc:  # noqa: BLE001
            err = cast(Mapping[str, Mapping[str, str]], getattr(exc, "response", {}) or {})
            why.append(f"AWS Budgets unreadable ({err.get('Error', {}).get('Code', '') or type(exc).__name__})")
    return Reference(None, "AWS's own figure", "; ".join(why) or "no reference source configured")


def reconcile(
    doc: Mapping[str, object],
    monitor: Mapping[str, object] | None,
    ref: Reference,
    now: datetime,
    budgets: Mapping[str, LineSpec],
    source: str = "the spend monitor",
) -> tuple[list[Check], str]:
    """Grade the AWS lines against AWS's own figure, and each other provider's line against ``source``.

    ``monitor`` is the provider document in the spend monitor's shape: the monitor's snapshot, or the
    expense document through :func:`.expenses.provider_snapshot`, named by ``source``. The provider
    lines are read from that same document in the same run (:func:`.cur.read_current` copies its rows),
    so this is a consistency check, not an independent one, with either source: it fails a line the
    document dropped or the copy lost, and grades a line with no figure ``unavailable``, so an unknown
    reading is never a pass. With the expense document it means the same as with the monitor, whose
    provider rows were themselves copied from the expense document; neither has a second reading of a
    provider's spend to compare with.
    """
    read = ts(doc.get("checked_at"))
    lines = lines_from(doc, (read or now).astimezone(UTC).date(), budgets)
    totals = doc.get("totals")
    aws_mtd = num(cast(Mapping[str, object], totals).get("mtd_usd")) if isinstance(totals, Mapping) else None
    checks = [grade_aws(compare("aws", "AWS billing export", aws_mtd, ref.usd, ref.name, ref.why), read, ref.at, now)]
    snap_at = ts(monitor.get("checked_at")) if monitor is not None else None
    if monitor is None or snap_at is None:
        return checks, f"provider lines not compared: {source}'s snapshot is unreadable"
    if read is not None and snap_at > read + timedelta(minutes=5):
        return checks, (
            f"provider lines not compared this run: {source} ran after the reading copied it; "
            "compared after the next run"
        )
    theirs: dict[str, float | None] = {}
    for raw in cast(list[object], monitor.get("providers") or []):
        if isinstance(raw, Mapping):
            r = cast(Mapping[str, object], raw)
            theirs[str(r.get("key"))] = num(r.get("mtd_usd"))
    for ln in lines:
        if ln.provider == "aws":
            continue
        if ln.line_id not in theirs:
            checks.append(
                Check(
                    ln.line_id,
                    ln.label,
                    ln.mtd_usd,
                    None,
                    source,
                    "fail",
                    f"{source}'s snapshot has no such provider",
                )
            )
            continue
        checks.append(compare(ln.line_id, ln.label, ln.mtd_usd, theirs[ln.line_id], source))
    n = len(checks) - 1
    bad = sum(1 for c in checks[1:] if c.result != "pass")
    return checks, f"{n - bad} of {n} provider lines match {source}'s snapshot" + (f"; {bad} do not" if bad else "")


def grade_sum(rows: Sequence[Row], doc: Mapping[str, object]) -> list[Check]:
    """The page's AWS subtotal against the sum of the services in the billing document it comes from, to the cent.

    They differ when a stored line counts that the document has no more, or has under another name. The
    document's ``totals`` also hold charges dated in another month, which no service line has, so they
    can't tell the two apart; the export check grades those."""
    if not isinstance(doc.get("totals"), Mapping):
        return []
    services = cast("list[Mapping[str, object]]", doc.get("services") or [])
    billed = round(fsum(num(r.get("mtd_usd")) or 0.0 for r in services), 2)
    row = next((r for r in rows if r.get("line_id") == AWS_SUBTOTAL_ID), None)
    summed = num(row.get("gross_mtd_usd")) if row is not None else 0.0
    label, reference = "Sum of the AWS lines", "the services of the billing export"
    if summed is None:
        return [compare("aws-sum", label, None, billed, reference)]
    gap = round(abs(summed - billed), 2)
    result = "fail" if gap > 0.01 else "pass"
    why = f"${summed:,.2f} against {reference} ${billed:,.2f}: {'gap' if result == 'fail' else 'within'} ${gap:,.2f}"
    return [Check("aws-sum", label, summed, billed, reference, result, why)]


@dataclass(frozen=True)
class Track:
    """The AWS check's record across runs: the last graded checks, failures in a row, the clock's start."""

    graded: list[Row]
    fails_in_row: int
    clock_from: datetime

    @property
    def last_graded(self) -> datetime | None:
        return ts(self.graded[-1].get("graded_utc")) if self.graded else None


def track(
    previous: Mapping[str, object] | None,
    aws: Check | None,
    ref_at: datetime | None,
    summary_at: datetime | None,
    now: datetime,
) -> Track:
    """A graded check is keyed by its AWS figure's moment: grading again against the same figure replaces
    that entry, a new figure appends one. The clock starts now on a first run and is held on stand-down days."""
    prev = previous or {}
    raw = prev.get("aws_graded")
    history: list[Row] = (
        [dict(cast(Mapping[str, object], r)) for r in cast(list[object], raw) if isinstance(r, Mapping)]
        if isinstance(raw, list)
        else []
    )
    clock = ts(prev.get("graded_clock_utc")) or now
    if aws is not None and aws.graded and ref_at is not None:
        entry: Row = {
            "ref_at": ref_at.astimezone(UTC).isoformat(),
            "summary_at": summary_at.astimezone(UTC).isoformat() if summary_at else None,
            "result": aws.result,
            "gap_usd": whole(aws.gap_usd),
            "graded_utc": now.isoformat(),
        }
        if history and history[-1].get("ref_at") == entry["ref_at"]:
            history[-1] = entry
        else:
            history.append(entry)
        clock = now
    elif now.astimezone(UTC).day <= STAND_DOWN_DAYS:
        clock = now
    history = history[-5:]
    fails = 0
    for r in reversed(history):
        if r.get("result") != "fail":
            break
        fails += 1
    return Track(history, fails, clock)


def _stamp(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%a %m-%d %H:%M UTC")


def health(
    rows: Sequence[Row],
    checks: Sequence[Check],
    provider_note: str,
    doc: Mapping[str, object],
    now: datetime,
    tracked: Track | None = None,
    pending_since: datetime | None = None,
    missing: Sequence[tuple[str, str]] = (),
) -> Row:
    """``health.json``: last refresh, stale lines, the reconciliation and its gap, and how long rows have
    waited for the database. ``attention`` lists conditions that turn the status amber and never page."""
    lines = [r for r in rows if r.get("line_id") not in (TOTAL_ID, AWS_SUBTOTAL_ID)]
    stale = [r for r in lines if r.get("status") == "stale"]
    aws = next((c for c in checks if c.check_id == "aws"), None)
    tr = tracked or Track([], 1 if aws is not None and aws.result == "fail" else 0, now)
    others_failed = [c for c in checks if c.check_id != "aws" and c.result == "fail"]
    aws_paged = aws is not None and aws.result == "fail" and tr.fails_in_row >= FAILS_TO_PAGE
    aws_held = aws is not None and aws.result == "fail" and not aws_paged
    ungraded = now - tr.clock_from > UNGRADED_AFTER
    amber = aws is not None and aws.result in ("unavailable", "not comparable")
    conditions = (
        (["stale"] if stale else [])
        + (["reconciliation-failed"] if aws_paged or others_failed else [])
        + (["reconciliation-ungraded"] if ungraded else [])
    )
    outbox_age = now - pending_since if pending_since is not None else None
    attention = ["outbox-unflushed"] if outbox_age is not None and outbox_age > OUTBOX_ATTENTION_AFTER else []
    status = "error" if conditions else "attention" if amber or aws_held or attention or missing else "ok"
    stale_text = ", ".join(
        f"{r['service']} (through {str(r.get('data_through') or 'unknown')[5:]})" for r in stale[:8]
    ) + (" and more" if len(stale) > 8 else "")
    parts: list[str] = []
    if stale:
        parts.append(
            f"{len(stale)} line{'s' if len(stale) != 1 else ''} on stale data (over {STALE_AFTER_DAYS} days old, "
            f"or a month to date that fell below its last good figure): {stale_text}"
        )
    if aws is not None and aws.result == "fail":
        parts.append(
            f"{aws.label} disagrees{' twice in a row' if aws_paged else ''}: {aws.why}"
            + ("" if aws_paged else "; paged only if the next AWS figure disagrees too")
        )
    parts.extend(f"{c.label} disagrees: {c.why}" for c in others_failed)
    if aws is not None and aws.result == "unavailable":
        parts.append(f"Cannot check {aws.label} against AWS's own figure: {aws.why}")
    if aws is not None and aws.result == "not comparable":
        parts.append(f"{aws.label} not comparable this run: {aws.why}")
    if ungraded:
        parts.append(
            f"No graded AWS check for {(now - tr.clock_from).total_seconds() / 3600:,.0f} hours "
            f"(pages after {UNGRADED_AFTER.total_seconds() / 3600:,.0f})"
        )
    if attention:
        parts.append(
            f"Rows have waited {cast(timedelta, outbox_age).total_seconds() / 3600:,.1f} hours for the database "
            f"(attention after {OUTBOX_ATTENTION_AFTER.total_seconds() / 3600:,.0f}); read the unit's journal"
        )
    if missing:
        parts.append("Total unknown: no figures from " + " or ".join(name for _, name in missing))
    headline = "Every line is fresh and the AWS lines agree with AWS's own figure" if not parts else ". ".join(parts)
    if aws_paged or others_failed:
        recon = "fail"
    elif aws_held:
        recon = "fail once"
    elif aws is not None and aws.result == "unavailable":
        recon = "cannot check"
    elif aws is not None and aws.result == "not comparable":
        recon = "not comparable"
    else:
        recon = "pass"
    read = ts(doc.get("checked_at"))
    last = tr.last_graded
    return {
        "schema_version": 2,
        "generated_utc": now.isoformat(),
        "status": status,
        "conditions": conditions,
        "attention": attention,
        "pending_clears": [],
        "missing_sources": [name for _, name in missing],
        "outbox_oldest_utc": pending_since.isoformat() if pending_since is not None else None,
        "outbox_age_minutes": round(outbox_age.total_seconds() / 60) if outbox_age is not None else None,
        "headline": headline,
        "last_refresh": _stamp(now),
        "summary_read": _stamp(read) if read is not None else None,
        "lines": len(lines),
        "stale_sources": len(stale),
        "stale_lines": stale_text or "none",
        "reconciliation": recon,
        "aws_result": aws.result if aws else None,
        "aws_ledger_usd": whole(aws.ledger_usd) if aws else None,
        "aws_reference_usd": whole(aws.reference_usd) if aws else None,
        "aws_gap_usd": whole(aws.gap_usd) if aws else None,
        "aws_reference": aws.reference if aws else None,
        "reconciliation_text": aws.why if aws else "no AWS lines",
        "last_graded": _stamp(last) if last is not None else "none yet",
        "aws_fails_in_row": tr.fails_in_row,
        "aws_graded": tr.graded,
        "graded_clock_utc": tr.clock_from.isoformat(),
        "providers_text": provider_note,
        "stale_after_days": STALE_AFTER_DAYS,
        "tolerance": f"max(${RECON_MIN_USD:,.0f}, {RECON_PCT:.0%})",
        "checks": [c.row() for c in checks],
    }


class AlertsModule(Protocol):
    def publish(self, message: str, **kwargs: object) -> object: ...
    def publish_clear(self, message: str, **kwargs: object) -> object: ...


ALERT_TEXT: dict[str, tuple[str, str, str]] = {
    # condition -> (impact, auto-fix, you)
    "stale": (
        "Spend on those lines since their data stopped is missing from the Costs page, and no budget alert "
        "can fire for them.",
        "none; the ledger re-reads its sources every run and this clears when they update.",
        "open the Costs page, find the stale source and check its producer: AWS lines come from the CUR "
        "export, other providers from the spend monitor's snapshot or the expense document (the ledger's "
        "provider_source), metered lines from their spend document.",
    ),
    "reconciliation-failed": (
        "Those lines may over- or under-state spend, so their budget verdicts can be wrong.",
        "none; an AWS gap pages only after two AWS figures in a row disagree at matched cutoffs.",
        "compare the named line's two sources and file the difference.",
    ),
    "reconciliation-ungraded": (
        "Nothing has checked the AWS lines against AWS's own bill for 48 hours, so a wrong "
        "AWS total would go unnoticed.",
        "none; it clears on the next graded check.",
        "open the Costs page health line for the reason: an export that stopped, an AWS "
        "Budgets read the ledger's role cannot make, or cutoffs never within 6 hours.",
    ),
}


@dataclass(frozen=True)
class Delivery:
    """What reached the transport: pages and clears sent, clears to send again, and failures by type."""

    sent: list[str]
    pending_clears: list[str]
    errors: list[str]


def send_alerts(
    h: Mapping[str, object], previous: Mapping[str, object] | None, alerts: AlertsModule, page_url: str | None
) -> Delivery:
    """Page each red condition (the transport holds a repeat for its window), and clear one that closed.

    A closed condition is cleared when the previous health line had it open, or listed its clear as not
    yet delivered (``pending_clears``). A clear that fails stays pending; a page that fails is sent again
    next run because its condition is still open. One failure never stops the others.
    """
    now_open = [str(c) for c in cast(list[object], h.get("conditions") or [])]
    was_open: set[str] = set()
    for name in ("conditions", "pending_clears"):
        before = previous.get(name) if previous is not None else None
        if isinstance(before, list):
            was_open |= {str(c) for c in cast(list[object], before)}
    sent: list[str] = []
    pending: list[str] = []
    errors: list[str] = []
    for cond in now_open:
        impact, auto_fix, you = ALERT_TEXT[cond]
        try:
            _ = alerts.publish(
                f"Costs page not trustworthy: {h.get('headline')}.",
                severity="error",
                source="cost-ledger",
                dedup_key=f"cost-ledger:{cond}",
                identity_key=f"cost-ledger:{cond}",
                dedup_window_min=ALERT_WINDOW_MIN[cond],
                impact=impact,
                auto_fix=auto_fix,
                action=you,
                details_url=page_url,
            )
            sent.append(cond)
        except Exception as exc:  # noqa: BLE001 - the condition stays open, so the next run pages again
            errors.append(f"{cond}: {type(exc).__name__}")
    for cond in sorted(was_open - set(now_open)):
        if cond not in ALERT_TEXT:
            continue
        try:
            _ = alerts.publish_clear(
                f"Costs page: {cond.replace('-', ' ')} cleared.",
                identity_key=f"cost-ledger:{cond}",
                source="cost-ledger",
            )
            sent.append(f"cleared:{cond}")
        except Exception as exc:  # noqa: BLE001 - kept pending in the health line and sent again next run
            pending.append(cond)
            errors.append(f"cleared:{cond}: {type(exc).__name__}")
    return Delivery(sent, pending, errors)


def delivered(result: object) -> bool:
    """Whether :func:`krepis.alerts.publish` says a channel delivered the page, as
    :func:`nousergon_lib.actions_workflows.delivered` reads it (not imported: that module is a CLI with
    GitHub clients the ledger does not need). ``publish`` returns normally when the intake event was
    recorded but no channel delivered it; only ``any_ok`` true is a delivery.
    """
    return getattr(result, "any_ok", False) is True


def send_budget_alerts(
    rows: Sequence[Row],
    period: str,
    paged: Collection[tuple[str, str]],
    alerts: AlertsModule,
    page_url: str | None,
) -> Delivery:
    """Page once per line per month when its month to date is over its budget (status ``over now``).

    ``paged`` holds the (line_id, month) pairs already paged; a pair in it is never paged again, so a
    line that drops back under and goes over again that month stays quiet. ``sent`` names the lines
    paged now; the caller records them. A page that raised or reached no channel (:func:`delivered`) is
    not sent, so the next run tries again. A
    forecast over budget (``going over``) never pages, and neither does the total. The AWS subtotal
    pages like a line: all of AWS can be over with no single line over.
    """
    sent: list[str] = []
    errors: list[str] = []
    for r in rows:
        line_id = str(r.get("line_id"))
        if r.get("status") != "over now" or line_id == TOTAL_ID or (line_id, period) in paged:
            continue
        key = f"cost-ledger:budget:{line_id}:{period}"
        try:
            result = alerts.publish(
                f"{r.get('service')} is over its budget: ${num(r.get('mtd_usd')) or 0:,.0f} month to date "
                f"against a ${num(r.get('budget_usd')) or 0:,.0f} budget for {period}.",
                severity="warning",
                source="cost-ledger",
                dedup_key=key,
                identity_key=key,
                dedup_window_min=BUDGET_WINDOW_MIN,
                impact="Spend on this line this month is already above its budget.",
                auto_fix="none; this pages once a month for the line.",
                action="open the Costs page, check what drove the line's spend, and cut it or raise its budget.",
                details_url=page_url,
            )
        except Exception as exc:  # noqa: BLE001 - not recorded as paged, so the next run pages again
            errors.append(f"{line_id}: {type(exc).__name__}")
            continue
        # With KREPIS_ALERT_DRY_RUN set krepis reports delivery, so the pair is recorded: accepted, as a
        # dry-run host is not live.
        if delivered(result):
            sent.append(line_id)
        else:
            errors.append(f"{line_id}: reached no channel")
    return Delivery(sent, [], errors)
