"""Monthly budget review: each cost line's final figure for a closed month, against its budget.

``python -m nousergon_lib.costs.monthly_review --config FILE --publish`` reviews the previous calendar
month (``--month YYYY-MM`` another one). Without ``--publish`` it prints the report and writes nothing.

**Inputs**, every location from the operator's file (:class:`ReviewConfig`); this package holds none:

- AWS per service: the cost ledger's closed-month record ``<ledger_prefix>monthly/YYYY-MM.json``, the
  billing export aggregated by :func:`nousergon_lib.costs.aggregate_billing_period`. Pointing
  ``ledger_prefix`` at a shadow ledger is the only switch between two ledgers.
- Budgets: the ``budget_usd`` of each line in the ledger's ``<ledger_prefix>table.json``. They are the
  budgets of the table's own billing period, which the report names, so no second copy of a budget exists.
- Other providers: the final bill in the expense collector's month-close reconciliation
  ``<reconciliation_prefix>YYYY-MM.json`` (``providers.<key>.actual_final`` when ``status`` is ``ok``).
  A line without one takes the last dated provider snapshot of the month (``estimate_key``) and stays
  marked an estimate, and its basis says why. A budgeted line with neither is listed, never totalled.
- Finality: AWS's invoice documents (``invoicing:ListInvoiceSummaries``, not billed per request). A
  month is FINAL when an invoice was issued and the export equals the invoiced net, invoices less
  credit memos, to the cent, or when the export stopped updating before the invoice was issued and the
  two differ by less than ``frozen_export_gap_usd``; the report then names that gap as unattributed
  (:func:`nousergon_lib.costs.close_month`). Anything else is PRELIMINARY, and a rerun reads it again. Cost Explorer is never called.

**Outputs**, under ``output_prefix``: ``YYYY-MM.json`` (the report), ``YYYY-MM.md`` (the same report as a
document) and ``latest.json`` (one row per reviewed month, newest first; only the newest is graded live,
older rows are ``closed``).

**Idempotent.** A rerun that finds the same report writes nothing. The run for the default month also
checks the month before: when AWS issued another document after it was reported FINAL, that month is
rebuilt and marked restated.

Deterministic, with no model call. One JSON log line per step, with the run id and no figures or secrets.
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from math import fsum
from pathlib import Path
from typing import Annotated, Protocol, TypedDict, cast
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from nousergon_lib.costs import CENT, close_month
from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.yaml_strict import safe_load_unique

COMPONENT = "monthly-review"
SCHEMA_VERSION = 1
FINAL = "FINAL"
PRELIMINARY = "PRELIMINARY"
#: ``grade`` of every index row older than the newest reviewed month.
CLOSED = "closed"
#: A move smaller than this against the month before is not notable.
MOVER_MIN_USD = 1.0
MOVERS = 3
#: How many days back from month end to look for the last provider snapshot.
ESTIMATE_LOOKBACK_DAYS = 7
#: AWS serves invoice summaries from this region only.
INVOICING_REGION = "us-east-1"
TAX = "Tax"
#: Ledger table rows that are sums of other rows, not lines.
SUM_ROWS = frozenset({"total", "aws-subtotal"})

Key = Annotated[str, Field(min_length=1, pattern=r"^[^/\s][^\s]*$")]
Prefix = Annotated[str, Field(pattern=r"^(?:[^/\s]+/)+$")]
Doc = Mapping[str, object]
JsonDict = dict[str, object]


class ReviewConfig(BaseModel):
    """Where the review reads and writes. Every value is the operator's; none has a default here."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    bucket: Key
    #: The cost ledger's prefix: ``table.json`` and ``monthly/YYYY-MM.json`` below it.
    ledger_prefix: Prefix
    #: The expense collector's month-close bills, ``<prefix>YYYY-MM.json``.
    reconciliation_prefix: Prefix
    #: Where the reports and ``latest.json`` go.
    output_prefix: Prefix
    #: A dated provider snapshot, ``{day}`` replaced by ``YYYY-MM-DD``: the estimate for a line without a
    #: final bill. Without it such a line is listed as not collected.
    estimate_key: Annotated[str, Field(pattern=r"^[^/\s].*\{day\}.*$")] | None
    region: Annotated[str, Field(min_length=1)]
    #: A frozen export (AWS stopped writing it before the invoice) closes on the invoice when the gap is
    #: under this. A larger gap stays PRELIMINARY.
    frozen_export_gap_usd: Annotated[float, Field(gt=0, allow_inf_nan=False)]


def load(path: Path) -> ReviewConfig:
    return ReviewConfig.model_validate(safe_load_unique(path.read_text(encoding="utf-8")))


# ── the outside world ──────────────────────────────────────────────────────


class Body(Protocol):
    def read(self) -> bytes: ...


class Storage(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, Body]: ...  # noqa: N803 - boto3's names
    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...  # noqa: N803


#: A billing period's invoice summaries as AWS returns them, or ``None`` and why they could not be read.
Invoices = Callable[[date], tuple[list[Doc] | None, str | None]]


class Sts(Protocol):
    def get_caller_identity(self) -> Mapping[str, object]: ...


class Invoicing(Protocol):
    def list_invoice_summaries(self, **kwargs: object) -> Mapping[str, object]: ...


class Missing(LookupError):
    """An object that is not there."""


def _error(exc: BaseException) -> str:
    """The error's class and AWS code, never its text: that can carry an account or a resource name."""
    response = getattr(exc, "response", None)
    error = cast(Mapping[str, object], response).get("Error") if isinstance(response, dict) else None
    code = cast(Mapping[str, object], error).get("Code") if isinstance(error, dict) else None
    return f"{type(exc).__name__}: {code}" if code else type(exc).__name__


def read_json(s3: Storage, bucket: str, key: str) -> Doc:
    """The JSON object at ``key``. :class:`Missing` when there is none; any other failure raises."""
    try:
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except Exception as exc:
        if _error(exc).endswith(("NoSuchKey", "404")):
            raise Missing(key) from None
        raise
    doc = cast(object, json.loads(body))
    if not isinstance(doc, dict):
        raise ValueError("not a JSON object")
    return cast(Doc, doc)


def read_optional(s3: Storage, bucket: str, key: str) -> Doc | None:
    try:
        return read_json(s3, bucket, key)
    except Missing:
        return None


def aws_invoices(sts: Sts, invoicing: Invoicing) -> Invoices:
    """Read invoice summaries with boto3 clients. Never Cost Explorer."""

    def read(month: date) -> tuple[list[Doc] | None, str | None]:
        try:
            account = str(sts.get_caller_identity()["Account"])
            kwargs: JsonDict = {
                "Selector": {"ResourceType": "ACCOUNT_ID", "Value": account},
                "Filter": {"BillingPeriod": {"Month": month.month, "Year": month.year}},
            }
            out: list[Doc] = []
            while True:
                page = invoicing.list_invoice_summaries(**kwargs)
                out += _rows(page.get("InvoiceSummaries"))
                token = page.get("NextToken")
                if not token:
                    return out, None
                kwargs["NextToken"] = token
        except Exception as exc:  # noqa: BLE001 - reported as PRELIMINARY, never a silent FINAL
            return None, _error(exc)

    return read


# ── small helpers ──────────────────────────────────────────────────────────


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _map(value: object) -> Doc:
    return cast(Doc, value) if isinstance(value, dict) else {}


def _rows(value: object) -> list[Doc]:
    return [cast(Doc, v) for v in cast(list[object], value) if isinstance(v, dict)] if isinstance(value, list) else []


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def parse_month(text: str) -> date:
    return datetime.strptime(text, "%Y-%m").date().replace(day=1)


def previous_month(day: date) -> date:
    return (day.replace(day=1) - timedelta(days=1)).replace(day=1)


def last_day(month: date) -> date:
    return month.replace(day=calendar.monthrange(month.year, month.month)[1])


def money(v: float | None) -> str:
    """Dollars and cents; a credit prints as −$x, and -0.00 as $0.00."""
    if v is None:
        return "n/a"
    v = round(v, 2) + 0.0
    return f"\u2212${-v:,.2f}" if v < 0 else f"${v:,.2f}"


def budget_money(v: float | None) -> str:
    """Budgets are whole dollars, so they print without cents."""
    return "n/a" if v is None else f"${v:,.0f}"


def signed(v: float) -> str:
    v = round(v, 2) + 0.0
    return f"+{money(v)}" if v >= 0 else f"\u2212{money(-v)}"


class Grade(TypedDict):
    pace: str | None
    over_usd: float | None
    over_pct: float | None


def grade(actual: float | None, budget: float | None) -> Grade:
    """A finished line against its budget. A $0 budget is over on any spend; spend with no budget is
    ``unbudgeted``, never under."""
    if actual is None:
        return {"pace": None, "over_usd": None, "over_pct": None}
    if budget is None:
        return {"pace": "unbudgeted" if abs(actual) >= CENT else None, "over_usd": None, "over_pct": None}
    over = round(actual - budget, 2) + 0.0
    return {
        "pace": "over" if over > CENT else "under",
        "over_usd": over,
        "over_pct": round(over / budget, 4) if budget > 0 else None,
    }


# ── budgets, from the ledger's table ───────────────────────────────────────


class Budgets(TypedDict):
    aws_total: float | None
    aws: dict[str, float | None]
    #: key -> (label, budget)
    providers: dict[str, tuple[str, float | None]]
    basis: str


def budgets_from_table(table: Doc, key: str, month: date) -> Budgets:
    aws: dict[str, float | None] = {}
    providers: dict[str, tuple[str, float | None]] = {}
    for row in _rows(table.get("rows")):
        line_id = _text(row.get("line_id"))
        if line_id is None or line_id in SUM_ROWS:
            continue
        if row.get("provider") == "aws":
            aws[line_id.removeprefix("aws:")] = _num(row.get("budget_usd"))
        else:
            providers[line_id] = (_text(row.get("service")) or line_id, _num(row.get("budget_usd")))
    period = _text(table.get("billing_period")) or "an unnamed period"
    published = str(table.get("generated_utc") or table.get("checked_at") or "an unknown time")[:16]
    whose = "the month's own budgets" if period == f"{month:%Y-%m}" else "the budgets in force when the review ran"
    return {
        "aws_total": _num(_map(table.get("aws")).get("budget_usd")),
        "aws": aws,
        "providers": providers,
        "basis": f"budget_usd of each line in `{key}` for billing period {period}, published {published}Z ({whose})",
    }


# ── AWS, from the ledger's closed month ────────────────────────────────────


class Line(TypedDict):
    key: str
    label: str
    actual_usd: float | None
    budget_usd: float | None
    pace: str | None
    over_usd: float | None
    over_pct: float | None
    prior_usd: float | None
    basis: str
    final: bool
    #: billing_export, reconciliation or estimate.
    source: str
    top_usage_types: str | None
    why: str | None
    verdict: str | None


def _line(key: str, label: str, actual: float | None, budget: float | None, prior: Mapping[str, float], *,
          basis: str, final: bool, source: str, top: str | None = None) -> Line:
    g = grade(actual, budget)
    return {"key": key, "label": label, "actual_usd": actual, "budget_usd": budget, "pace": g["pace"],
            "over_usd": g["over_usd"], "over_pct": g["over_pct"], "prior_usd": prior.get(key), "basis": basis,
            "final": final, "source": source, "top_usage_types": top, "why": None, "verdict": None}


def aws_lines(record: Doc, budgets: Mapping[str, float | None], prior: Mapping[str, float]) -> list[Line]:
    """One line per AWS service that has a budget or billed anything."""
    by_service = {k: v for k, v in _map(record.get("by_service")).items() if _num(v) is not None}
    by_usage = _map(record.get("by_usage"))
    keys = sorted({k for k, b in budgets.items() if b is not None} | {k for k, v in by_service.items()
                                                                        if abs(cast(float, v)) >= CENT})
    rows: list[Line] = []
    for key in keys:
        meters = sorted(((m, _num(v) or 0.0) for m, v in _map(by_usage.get(key)).items()), key=lambda kv: -kv[1])[:3]
        top = ", ".join(f"{m} ${v:.2f}" for m, v in meters if v > CENT) or None
        rows.append(_line(key, key, round(_num(by_service.get(key)) or 0.0, 2), budgets.get(key), prior,
                          basis="AWS billing export", final=True, source="billing_export", top=top))
    over = [r["key"] for r in rows if r["pace"] == "over" and r["key"] != TAX]
    for row in rows:
        if row["pace"] != "over" or row["budget_usd"] is None or row["actual_usd"] is None:
            continue
        head = f"Over by ${row['actual_usd'] - row['budget_usd']:.2f} (billed ${row['actual_usd']:.2f} " \
               f"vs ${row['budget_usd']:.2f})."
        if row["key"] == TAX:
            row["why"] = (f"{head} Tax is levied on the other lines, so it runs over because "
                          f"{', '.join(over) or 'the other lines'} are over; it falls when they do.")
            row["verdict"] = "derived"
        else:
            row["why"] = f"{head} Top meters: {row['top_usage_types'] or 'none'}."
    return rows


def read_ledger_month(s3: Storage, config: ReviewConfig, month: date) -> tuple[Doc, str]:
    key = f"{config.ledger_prefix}monthly/{month:%Y-%m}.json"
    record = read_json(s3, config.bucket, key)
    if record.get("schema_version") != 1 or record.get("billing_period") != f"{month:%Y-%m}" \
            or _num(record.get("total")) is None:
        raise ValueError(f"the ledger's record for {month:%Y-%m} has another contract")
    return record, key


# ── is the month closed? ───────────────────────────────────────────────────


class InvoiceDocument(TypedDict):
    id: str | None
    type: str | None
    issued: str | None
    currency: str | None
    total_usd: float
    signed_usd: float


class InvoicePosition(TypedDict):
    documents: list[InvoiceDocument]
    net_usd: float
    has_invoice: bool
    all_usd: bool


def _iso(ts: object) -> str | None:
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        ts = datetime.fromtimestamp(ts, timezone.utc)
    if isinstance(ts, datetime):
        return ts.astimezone(timezone.utc).isoformat(timespec="seconds")
    return _text(ts)


def invoice_position(summaries: Sequence[Doc] | None) -> InvoicePosition | None:
    """AWS's invoice documents for one billing period, netted: invoices less credit memos."""
    if summaries is None:
        return None
    docs: list[InvoiceDocument] = []
    for s in summaries:
        amount = _map(s.get("BaseCurrencyAmount"))
        total = float(str(amount.get("TotalAmount") or 0.0))
        kind = _text(s.get("InvoiceType"))
        docs.append({"id": _text(s.get("InvoiceId")), "type": kind, "issued": _iso(s.get("IssuedDate")),
                     "currency": _text(amount.get("CurrencyCode")), "total_usd": total,
                     "signed_usd": -total if kind == "CREDIT_MEMO" else total})
    docs.sort(key=lambda d: (d["issued"] or "", d["id"] or ""))
    return {"documents": docs, "net_usd": round(fsum(d["signed_usd"] for d in docs), 2),
            "has_invoice": any(d["type"] == "INVOICE" for d in docs),
            "all_usd": all(d["currency"] in (None, "USD") for d in docs)}


def describe(documents: Sequence[InvoiceDocument]) -> str:
    words = [f"{'credit memo' if d['type'] == 'CREDIT_MEMO' else (d['type'] or 'document').lower()} {d['id']} "
             f"{money(d['total_usd'])} ({(d['issued'] or '')[:10]})" for d in documents]
    return ", ".join(words) or "no documents"


class Finality(TypedDict):
    status: str
    reason: str
    unattributed_usd: float | None


def judge(position: InvoicePosition | None, export_total: float, export_updated: str | None,
          error: str | None, gap_limit: float) -> Finality:
    issued = min((d["issued"] for d in (position or {"documents": []})["documents"]
                  if d["type"] == "INVOICE" and d["issued"]), default=None)
    result = close_month(
        export_total,
        invoice_net=None if position is None else position["net_usd"],
        invoice_issued=datetime.fromisoformat(issued) if issued else None,
        export_updated=datetime.fromisoformat(export_updated) if export_updated else None,
        matching_currency=position is None or position["all_usd"],
        frozen_gap_limit=gap_limit,
    )
    total = round(export_total, 2)
    if position is None:
        reason = (f"AWS invoice summaries could not be read ({error or 'no reason'}), "
                  "so nothing shows the month is closed")
    elif result.reason == "invoice_unavailable":
        reason = "AWS has not issued this month's invoice yet"
    elif result.reason == "currency_mismatch":
        reason = "an invoice is not in USD, so it cannot be matched to the export"
    elif result.unattributed is not None:
        reason = (f"closed on AWS's invoiced {money(position['net_usd'])}: the billing export stopped updating "
                  f"before the invoice was issued, so its lines total {money(total)} and "
                  f"{money(result.unattributed)} is not attributed to a service ({describe(position['documents'])})")
    elif result.reason == "export_invoice_mismatch":
        reason = (f"the billing export ({money(total)}) does not match the invoiced {money(position['net_usd'])} "
                  "yet; AWS is still restating the month")
    else:
        reason = (f"the billing export matches AWS's invoiced {money(position['net_usd'])} to the cent "
                  f"({describe(position['documents'])})")
    return {"status": result.status, "reason": reason, "unattributed_usd": result.unattributed}


# ── other providers: the final bill, else the month's last snapshot ────────


def final_bill(row: Doc | None) -> float | None:
    """A provider's final figure, only from a row that succeeded with one."""
    if not row or row.get("status") != "ok":
        return None
    v = _num(row.get("actual_final"))
    return None if v is None else round(v, 2)


def _no_final(row: Doc | None, present: bool) -> str:
    if not present:
        return "no month-close reconciliation"
    if not row:
        return "not in the month-close reconciliation"
    status = _text(row.get("status")) or "no status"
    if status == "ok":
        return "month-close reconciliation has no final figure"
    note = _text(row.get("note"))
    return f"month-close reconciliation {status}" + (f": {note[:79]}" if note else "")


def reconciliation_rows(recon: Doc | None, month: date) -> dict[str, Doc]:
    if not recon or recon.get("period") != f"{month:%Y-%m}":
        return {}
    return {k: cast(Doc, v) for k, v in _map(recon.get("providers")).items() if isinstance(v, dict)}


def provider_lines(providers: Mapping[str, tuple[str, float | None]], recon: Mapping[str, Doc],
                   recon_as_of: str | None, snapshot: Doc | None, prior: Mapping[str, float]
                   ) -> tuple[list[Line], list[JsonDict]]:
    """Every non-AWS line with a figure, and the budgeted lines with none (listed, never totalled)."""
    as_of = str((snapshot or {}).get("expenses_as_of") or (snapshot or {}).get("checked_at") or "")[:16]
    estimates = {k: p for p in _rows((snapshot or {}).get("providers")) if (k := _text(p.get("key")))}
    keys = sorted((set(providers) | set(estimates) | {k for k, r in recon.items() if final_bill(r) is not None})
                  - {"aws"})
    lines: list[Line] = []
    missing: list[JsonDict] = []
    for key in keys:
        label, budget = providers.get(key, (key, _num(estimates.get(key, {}).get("budget_usd"))))
        bill = final_bill(recon.get(key))
        estimate = estimates.get(key)
        if bill is not None:
            lines.append(_line(key, label, bill, budget, prior, final=True, source="reconciliation",
                               basis=("provider's final bill, from the expense collector's month-close "
                                      f"reconciliation, {str(recon_as_of)[:16]}Z")))
        elif estimate is not None and _num(estimate.get("mtd_usd")) is not None:
            fixed = estimate.get("pace") == "fixed"
            basis = ("flat subscription, from the month's last provider snapshot" if fixed else
                     f"estimate: the month's last provider snapshot, {as_of}Z "
                     f"({_no_final(recon.get(key), bool(recon))})")
            lines.append(_line(key, label, round(cast(float, _num(estimate.get("mtd_usd"))), 2), budget, prior,
                               basis=basis, final=fixed, source="estimate"))
        elif budget:
            missing.append({"key": key, "label": label, "budget_usd": budget,
                            "reason": _no_final(recon.get(key), bool(recon))})
    return lines, missing


def last_snapshot(s3: Storage, config: ReviewConfig, month: date) -> tuple[Doc | None, str | None]:
    if config.estimate_key is None:
        return None, None
    day = last_day(month)
    for _ in range(ESTIMATE_LOOKBACK_DAYS):
        key = config.estimate_key.replace("{day}", day.isoformat())
        doc = read_optional(s3, config.bucket, key)
        if doc:
            return doc, key
        day -= timedelta(days=1)
    return None, None


# ── the report ─────────────────────────────────────────────────────────────


def movers(lines: Sequence[Line], prior_aws: float | None, aws_actual: float) -> list[JsonDict]:
    out: list[JsonDict] = []
    for r in lines:
        if r["prior_usd"] is None or r["actual_usd"] is None:
            continue
        delta = round(r["actual_usd"] - r["prior_usd"], 2)
        if abs(delta) >= MOVER_MIN_USD:
            out.append({"key": r["key"], "label": r["label"], "actual_usd": r["actual_usd"],
                        "prior_usd": r["prior_usd"], "delta_usd": delta})
    out.sort(key=lambda m: (-abs(cast(float, m["delta_usd"])), str(m["key"])))
    out = out[:MOVERS]
    if prior_aws is not None:
        out.insert(0, {"key": "aws", "label": "AWS (total)", "actual_usd": aws_actual, "prior_usd": prior_aws,
                       "delta_usd": round(aws_actual - prior_aws, 2)})
    return out


class Sources(TypedDict):
    ledger_key: str
    budgets: Budgets
    recon: Doc | None
    recon_key: str
    recon_error: str | None
    snapshot: Doc | None
    snapshot_key: str | None
    position: InvoicePosition | None
    invoice_error: str | None
    prior_report: Doc | None
    prior_position: InvoicePosition | None
    prior_invoice_error: str | None


def build_report(config: ReviewConfig, month: date, now: datetime, record: Doc, src: Sources) -> JsonDict:
    """The month's report: pure, from what was read."""
    prior_lines = {str(r.get("key")): v for r in _rows((src["prior_report"] or {}).get("lines"))
                   if (v := _num(r.get("actual_usd"))) is not None}
    export_total = cast(float, _num(record.get("total")))
    export_updated = _text(record.get("export_last_modified"))
    finality = judge(src["position"], export_total, export_updated, src["invoice_error"], config.frozen_export_gap_usd)
    budgets = src["budgets"]
    aws_rows = aws_lines(record, budgets["aws"], prior_lines)
    recon_rows = reconciliation_rows(src["recon"], month)
    other_rows, not_collected = provider_lines(budgets["providers"], recon_rows,
                                               _text((src["recon"] or {}).get("as_of")), src["snapshot"], prior_lines)
    position = src["position"]
    # A frozen export closes on the invoice: the bill is the invoiced net, and the gap is reported,
    # never spread across service lines it cannot name.
    frozen = finality["unattributed_usd"] is not None and position is not None
    aws_actual = position["net_usd"] if frozen and position else round(export_total, 2)
    aws_budget = budgets["aws_total"]
    total_actual = round(aws_actual + fsum(r["actual_usd"] or 0.0 for r in other_rows), 2)
    total_budget = round((aws_budget or 0.0) + fsum(r["budget_usd"] or 0.0 for r in other_rows), 2)
    prior_aws = _num(_map((src["prior_report"] or {}).get("aws")).get("actual_usd"))
    prior_source = "previous review" if src["prior_report"] else None
    prior_position = src["prior_position"]
    if prior_aws is None and prior_position and prior_position["has_invoice"]:
        prior_aws, prior_source = prior_position["net_usd"], "previous month's AWS invoices"
    lines = aws_rows + other_rows
    over = sorted((r for r in lines if r["pace"] == "over"), key=lambda r: (-(r["over_usd"] or 0.0), r["key"]))
    totals, aws_grade = grade(total_actual, total_budget), grade(aws_actual, aws_budget)
    recon_used = bool(recon_rows)
    return {
        "schema_version": SCHEMA_VERSION,
        "month": f"{month:%Y-%m}",
        "month_name": month.strftime("%B %Y"),
        "checked_at": now.isoformat(timespec="seconds"),
        "status": finality["status"],
        "status_reason": finality["reason"],
        "totals": {"actual_usd": total_actual, "budget_usd": total_budget, **totals},
        "aws": {
            "actual_usd": aws_actual, "budget_usd": aws_budget, **aws_grade,
            "invoiced_net_usd": None if position is None else position["net_usd"],
            "invoice_documents": None if position is None else position["documents"],
            "invoice_error": src["invoice_error"],
            "export_total_usd": round(export_total, 2),
            "unattributed_usd": finality["unattributed_usd"],
            "line_types_usd": record.get("line_types"),
            "usage_days": len(cast(list[object], days)) if isinstance(days := record.get("days"), list) else 0,
            "source": f"s3://{config.bucket}/{src['ledger_key']}",
            "export_rows": record.get("export_rows"),
            "export_last_modified": export_updated,
        },
        "lines": lines,
        "over": [r["key"] for r in over],
        "notable": movers(lines, prior_aws, aws_actual),
        "prior_month": {"month": f"{previous_month(month):%Y-%m}", "aws_usd": prior_aws, "source": prior_source,
                        "error": src["prior_invoice_error"]},
        "non_aws": {
            "source": f"s3://{config.bucket}/{src['snapshot_key']}" if src["snapshot_key"] else None,
            "as_of": (src["snapshot"] or {}).get("expenses_as_of"),
            "final": all(r["final"] for r in other_rows),
            "estimates": [r["key"] for r in other_rows if not r["final"]],
            "final_bills": [r["key"] for r in other_rows if r["source"] == "reconciliation"],
            "reconciliation": {
                "source": f"s3://{config.bucket}/{src['recon_key']}" if recon_used else None,
                "as_of": (src["recon"] or {}).get("as_of") if recon_used else None,
                "error": src["recon_error"],
            },
            "not_collected": not_collected,
        },
        "budgets_basis": budgets["basis"],
    }


# ── the document ───────────────────────────────────────────────────────────


VERDICT_WORDS = {"derived": "tax on the lines above"}


def _over_text(g: Doc) -> str:
    over, pct, pace = _num(g.get("over_usd")), _num(g.get("over_pct")), g.get("pace")
    if pace == "unbudgeted":
        return "no budget"
    if over is None:
        return "no budget" if g.get("budget_usd") is None else ""
    pct_s = f" ({pct:+.0%})" if pct is not None else ""
    return f"{money(over)} over{pct_s}" if over > CENT else f"{money(-over)} under{pct_s}"


def _cell(v: object) -> str:
    return str(v if v is not None else "").replace("|", "\\|").replace("\n", " ")


def render_markdown(report: Doc) -> str:
    """The report as the console's document for the month."""
    t, aws, non_aws = _map(report.get("totals")), _map(report.get("aws")), _map(report.get("non_aws"))
    lines = [cast(Line, r) for r in _rows(report.get("lines"))]
    out = [f"# Budget review \u2014 {report['month_name']}", "",
           f"**{report['status']}**: {report['status_reason']}.", ""]
    restated = _map(report.get("restated"))
    if restated:
        was = money(_num(restated.get("was_aws_usd")))
        out += [f"Restated {str(restated.get('detected_at'))[:10]}: AWS was {was}.", ""]
    out += ["## Totals", "", "| | Actual | Budget | Over / under |", "|---|---:|---:|---|",
            f"| All lines | {money(_num(t.get('actual_usd')))} | {budget_money(_num(t.get('budget_usd')))} | "
            f"{_over_text(t)} |",
            f"| AWS | {money(_num(aws.get('actual_usd')))} | {budget_money(_num(aws.get('budget_usd')))} | "
            f"{_over_text(aws)} |", "", "## Over budget", ""]
    over = [r for k in cast(list[str], report.get("over") or []) for r in lines if r["key"] == k]
    if not over:
        out += ["Nothing finished over its budget.", ""]
    for r in over:
        pct = f", {r['over_pct']:+.0%}" if r["over_pct"] is not None else ""
        verdict = VERDICT_WORDS.get(r["verdict"] or "", r["verdict"])
        out.append(f"- **{r['label']}** {money(r['actual_usd'])} vs {budget_money(r['budget_usd'])} "
                   f"(+{money(r['over_usd'])}{pct})" + (f" \u2014 verdict: {verdict}" if verdict else ""))
        if r["why"]:
            out.append(f"  - {r['why']}")
    out.append("")
    notable = _rows(report.get("notable"))
    if notable:
        prior = parse_month(str(_map(report.get("prior_month")).get("month"))).strftime("%B")
        out += [f"## Biggest moves vs {prior}", ""]
        out += [f"- {m['label']}: {money(_num(m.get('prior_usd')))} \u2192 {money(_num(m.get('actual_usd')))} "
                f"({signed(_num(m.get('delta_usd')) or 0.0)})" for m in notable]
        out.append("")
    out += ["## Every line", "", "| Line | Actual | Budget | Over / under | Verdict | Basis |",
            "|---|---:|---:|---|---|---|"]
    for r in lines:
        ou = "no budget" if r["pace"] == "unbudgeted" else "" if r["over_usd"] is None else signed(r["over_usd"])
        verdict = VERDICT_WORDS.get(r["verdict"] or "", r["verdict"])
        out.append(f"| {_cell(r['label'])} | {money(r['actual_usd'])} | {budget_money(r['budget_usd'])} | {ou} | "
                   f"{_cell(verdict)} | {_cell(r['basis'])} |")
    out.append("")
    missing = _rows(non_aws.get("not_collected"))
    if missing:
        out += ["Budgeted but without a figure (not in the totals): " + ", ".join(
            f"{c['label']} {budget_money(_num(c.get('budget_usd')))} ({c.get('reason')})" for c in missing) + ".", ""]
    docs = aws.get("invoice_documents")
    recon = _map(non_aws.get("reconciliation"))
    recon_text = (f"`{recon['source']}` (as of {recon.get('as_of')})" if recon.get("source") else
                  f"month-close reconciliation unreadable: {recon['error']}" if recon.get("error") else
                  "no month-close reconciliation for this month")
    estimate_text = (f"`{non_aws['source']}` (as of {non_aws.get('as_of')})" if non_aws.get("source")
                     else "no provider snapshot")
    out += ["## Sources", "",
            f"- AWS: the cost ledger's closed month `{aws.get('source')}` ({aws.get('export_rows')} export lines, "
            f"last written {aws.get('export_last_modified')}).",
            "- AWS invoices: " + (f"unreadable: {aws.get('invoice_error')}" if docs is None
                                  else describe(cast(list[InvoiceDocument], docs))) + ".",
            f"- Other providers' final bills: {recon_text}.",
            f"- Other providers' estimates: {estimate_text}.",
            f"- Budgets: {report['budgets_basis']}.",
            f"- Written {report['checked_at']} by nousergon-lib `nousergon_lib.costs.monthly_review`.", ""]
    return "\n".join(out)


# ── the index the console lists ────────────────────────────────────────────


def month_row(report: Doc, output_prefix: str) -> JsonDict:
    lines = [cast(Line, r) for r in _rows(report.get("lines"))]
    over = [r for k in cast(list[str], report.get("over") or []) for r in lines if r["key"] == k]
    t, aws = _map(report.get("totals")), _map(report.get("aws"))
    return {
        "month": report["month"], "month_name": report["month_name"], "status": report["status"],
        "pace": t.get("pace"), "actual_usd": t.get("actual_usd"), "budget_usd": t.get("budget_usd"),
        "over_usd": t.get("over_usd"), "over_pct": t.get("over_pct"),
        "aws_usd": aws.get("actual_usd"), "aws_budget_usd": aws.get("budget_usd"),
        "over_lines": ", ".join(f"{r['label']} +{money(r['over_usd'])}" for r in over) or None,
        "verdicts": ", ".join(f"{r['label']}: {r['verdict']}" for r in over if r["verdict"]) or None,
        "report_key": f"{output_prefix}{report['month']}.md",
        "checked_at": report["checked_at"],
    }


def update_index(index: Doc | None, report: Doc, output_prefix: str) -> JsonDict:
    """One row per reviewed month, newest first. Only the newest is graded live (its total's pace);
    every older row is ``closed``: a closed month cannot move back under its budget."""
    months = {str(m["month"]): dict(m) for m in _rows((index or {}).get("months")) if m.get("month")}
    months[str(report["month"])] = month_row(report, output_prefix)
    rows = sorted(months.values(), key=lambda m: str(m["month"]), reverse=True)
    latest = str(rows[0]["month"])
    rows = [{**r, "grade": r.get("pace") if r["month"] == latest else CLOSED} for r in rows]
    return {"schema_version": SCHEMA_VERSION, "checked_at": max(str(r.get("checked_at") or "") for r in rows),
            "latest_month": latest, "months": rows}


# ── a run ──────────────────────────────────────────────────────────────────


class Log(Protocol):
    def __call__(self, step: str, **fields: object) -> None: ...


def gather(s3: Storage, invoices: Invoices, config: ReviewConfig, month: date, log: Log,
           prior: Doc | None = None) -> tuple[Doc, Sources]:
    """What the month's report is built from. ``prior`` is the month before's report when this run has
    just rebuilt it, so both reports it writes agree; otherwise the stored one is read."""
    record, ledger_key = read_ledger_month(s3, config, month)
    log("ledger", month=f"{month:%Y-%m}", key=ledger_key, export_rows=record.get("export_rows"))
    table_key = f"{config.ledger_prefix}table.json"
    budgets = budgets_from_table(read_json(s3, config.bucket, table_key), table_key, month)
    log("budgets", aws_lines=len(budgets["aws"]), provider_lines=len(budgets["providers"]))
    summaries, invoice_error = invoices(month)
    log("invoices", month=f"{month:%Y-%m}", documents=None if summaries is None else len(summaries),
        error=invoice_error)
    recon_key = f"{config.reconciliation_prefix}{month:%Y-%m}.json"
    recon_error = None
    try:
        recon = read_optional(s3, config.bucket, recon_key)
    except Exception as exc:  # noqa: BLE001 - every line then falls back to its estimate, and the report says so
        recon, recon_error = None, _error(exc)
    log("reconciliation", found=recon is not None, error=recon_error)
    snapshot, snapshot_key = last_snapshot(s3, config, month)
    log("estimate", found=snapshot is not None, key=snapshot_key)
    prev = previous_month(month)
    prior_report = prior or read_optional(s3, config.bucket, f"{config.output_prefix}{prev:%Y-%m}.json")
    prior_position, prior_invoice_error = None, None
    if not prior_report:
        prior_summaries, prior_invoice_error = invoices(prev)
        prior_position = invoice_position(prior_summaries)
        log("invoices", month=f"{prev:%Y-%m}", documents=None if prior_summaries is None else len(prior_summaries),
            error=prior_invoice_error)
    return record, {"ledger_key": ledger_key, "budgets": budgets, "recon": recon, "recon_key": recon_key,
                    "recon_error": recon_error, "snapshot": snapshot, "snapshot_key": snapshot_key,
                    "position": invoice_position(summaries), "invoice_error": invoice_error,
                    "prior_report": prior_report, "prior_position": prior_position,
                    "prior_invoice_error": prior_invoice_error}


def review(s3: Storage, invoices: Invoices, config: ReviewConfig, month: date, now: datetime, log: Log,
           prior: Doc | None = None) -> JsonDict:
    record, src = gather(s3, invoices, config, month, log, prior)
    report = build_report(config, month, now, record, src)
    log("report", month=report["month"], status=report["status"], lines=len(cast(list[object], report["lines"])),
        over=len(cast(list[object], report["over"])))
    return report


def _plain(doc: Doc | None) -> object:
    return json.loads(json.dumps(doc, default=str))


def _comparable(report: Doc) -> object:
    """The report without the time it was written: what decides whether a rerun changes anything."""
    plain = cast(JsonDict, _plain(report))
    plain.pop("checked_at", None)
    if isinstance(plain.get("restated"), dict):
        cast(JsonDict, plain["restated"]).pop("detected_at", None)
    return plain


def settle(stored: Doc | None, report: JsonDict) -> tuple[JsonDict, bool]:
    """The report to keep and whether it changed. An unchanged report keeps its first time, so the
    index built from it is unchanged too."""
    if stored is not None and _comparable(stored) == _comparable(report):
        kept = dict(report)
        kept["checked_at"] = stored.get("checked_at")
        if isinstance(stored.get("restated"), dict) and isinstance(report.get("restated"), dict):
            kept["restated"] = stored["restated"]
        return kept, False
    return report, True


def restatement(s3: Storage, invoices: Invoices, config: ReviewConfig, month: date, now: datetime,
                log: Log) -> tuple[JsonDict | None, bool]:
    """The month before ``month`` again: rebuilt and marked restated when AWS issued another document
    after it was reported FINAL, and reviewed again while it is PRELIMINARY, so it closes without a
    person. The report is ``None`` when nothing needs doing or it could not be read, and the stored
    report then stands; the flag is true when it could not be read, which fails the run."""
    prev = previous_month(month)
    try:
        stored = read_optional(s3, config.bucket, f"{config.output_prefix}{prev:%Y-%m}.json")
        if not stored or stored.get("status") not in (FINAL, PRELIMINARY):
            return None, False
        if stored.get("status") == PRELIMINARY:
            log("restatement", month=f"{prev:%Y-%m}", outcome="reviewed again: preliminary")
            again = review(s3, invoices, config, prev, now, log)
            if isinstance(stored.get("restated"), dict):
                again["restated"] = stored["restated"]
            return again, False
        was = _num(_map(stored.get("aws")).get("invoiced_net_usd"))
        summaries, invoice_error = invoices(prev)
        if invoice_error:
            log("restatement", month=f"{prev:%Y-%m}", outcome="error", error=invoice_error)
            return None, True
        position = invoice_position(summaries)
        if position is None or was is None or abs(position["net_usd"] - was) < 0.01:
            log("restatement", month=f"{prev:%Y-%m}", outcome="unchanged")
            return None, False
        rebuilt = review(s3, invoices, config, prev, now, log)
    except Exception as exc:  # noqa: BLE001 - the month under review still runs; this one keeps its report
        log("restatement", month=f"{prev:%Y-%m}", outcome="error", error=_error(exc), where=failure_location(exc))
        return None, True
    rebuilt["restated"] = {"was_aws_usd": was, "detected_at": rebuilt["checked_at"]}
    log("restatement", month=f"{prev:%Y-%m}", outcome="restated")
    return rebuilt, False


def write(s3: Storage, config: ReviewConfig, report: Doc, index: Doc) -> None:
    month = str(report["month"])
    bodies = (
        (f"{config.output_prefix}{month}.json", json.dumps(report, indent=1, sort_keys=True, default=str),
         "application/json"),
        (f"{config.output_prefix}{month}.md", render_markdown(report), "text/markdown; charset=utf-8"),
        (f"{config.output_prefix}latest.json", json.dumps(index, indent=1, sort_keys=True, default=str),
         "application/json"),
    )
    for key, body, content_type in bodies:
        _ = s3.put_object(Bucket=config.bucket, Key=key, Body=body.encode(), ContentType=content_type)


def unreadable(report: Doc) -> list[str]:
    """The sources this report could not read: its figures are then worse than a report that could."""
    errors = {"invoices": _map(report.get("aws")).get("invoice_error"),
              "previous month's invoices": _map(report.get("prior_month")).get("error"),
              "reconciliation": _map(_map(report.get("non_aws")).get("reconciliation")).get("error")}
    return [name for name, error in errors.items() if error]


def run(s3: Storage, invoices: Invoices, config: ReviewConfig, *, month: date | None, now: datetime,
        publish: bool, log: Log) -> int:
    """Review the month (default: the previous one), restate the month before if AWS changed it, and
    write what changed. Returns the exit status.

    A source that could not be read fails the run, so someone is told, and its report replaces no stored
    one: a month already reviewed keeps its report. A month never reviewed gets this one, marked."""
    target = month or previous_month(now.date())
    reports: list[JsonDict] = []
    code = 0
    if month is None:
        restated, restatement_failed = restatement(s3, invoices, config, target, now, log)
        code = int(restatement_failed)
        if restated is not None:
            reports.append(restated)
    # A restated month is this month's prior only when it will be written; otherwise the stored one is.
    prior = reports[0] if reports and not unreadable(reports[0]) else None
    reports.append(review(s3, invoices, config, target, now, log, prior))
    index = read_optional(s3, config.bucket, f"{config.output_prefix}latest.json")
    for report in reports:
        stored = read_optional(s3, config.bucket, f"{config.output_prefix}{report['month']}.json")
        if failed := unreadable(report):
            code = 1
            if stored is not None:
                log("write", month=report["month"], outcome="kept the stored report", unreadable=failed)
                continue
        kept, changed = settle(stored, report)
        new_index = update_index(index, kept, config.output_prefix)
        changed = changed or _plain(new_index) != _plain(index)
        if not publish:
            print(render_markdown(kept), flush=True)
            log("write", month=kept["month"], outcome="dry-run", changed=changed, unreadable=failed)
        elif changed:
            write(s3, config, kept, new_index)
            log("write", month=kept["month"], outcome="written", status=kept["status"], unreadable=failed)
        else:
            log("write", month=kept["month"], outcome="unchanged", status=kept["status"])
        index = new_index
    return code


def main(argv: Sequence[str] | None = None, *, client: Callable[..., object] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.costs.monthly_review", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--config", type=Path, required=True)
    _ = parser.add_argument("--month", metavar="YYYY-MM", help="the month to review (default: the previous one)")
    _ = parser.add_argument("--publish", action="store_true", help="write the reports; only the unit does")
    args = parser.parse_args(argv)
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())

    def log(step: str, **fields: object) -> None:
        print(json.dumps({"component": COMPONENT, "step": step, "run_id": run_id, **fields}, default=str), flush=True)

    month_text = cast("str | None", args.month)
    if month_text is not None and not re.fullmatch(r"\d{4}-\d{2}", month_text):
        log("config", outcome="refused", error="--month is YYYY-MM")
        return 2
    try:
        config = load(cast(Path, args.config))
    except Exception as exc:  # noqa: BLE001 - a library's message can quote the rejected value
        log("config", outcome="refused", error=type(exc).__name__)
        return 1
    if client is None:
        import boto3  # pyright: ignore[reportMissingTypeStubs]

        client = cast(Callable[..., object], boto3.client)
    try:
        s3 = cast(Storage, client("s3", region_name=config.region))
        invoices = aws_invoices(cast(Sts, client("sts", region_name=config.region)),
                                cast(Invoicing, client("invoicing", region_name=INVOICING_REGION)))
        return run(s3, invoices, config, month=parse_month(month_text) if month_text else None,
                   now=datetime.now(timezone.utc), publish=cast(bool, args.publish), log=log)
    except Exception as exc:  # noqa: BLE001 - the unit fails, and the journal says where without input text
        missing = isinstance(exc, Missing)
        log("failed", outcome="error", error="Missing" if missing else _error(exc), where=failure_location(exc),
            key=str(exc) if missing else None)
        return 1


if __name__ == "__main__":
    sys.exit(main())
