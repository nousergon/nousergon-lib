"""The monthly budget review, as the ledger's month close.

Inside each publishing run, after a closed month's record is published
(:func:`.cur.publish_closed_period`), :func:`close` reviews that month from the record: each line's
final figure against the budget the ledger held at month end, never the config's, which by then is
the next month's. It writes ``YYYY-MM.json``, ``YYYY-MM.md`` and ``latest.json`` under the review's own
prefix (:class:`.config.ReviewSpec`), and only when the report differs from the stored one, its time
aside. So a run that finds the same report writes nothing, and a report that another writer put over
it is put back by the next run.

- AWS per service: the record's ``by_service``, with each over line's top meters from ``by_usage``.
- Other providers: the final bill in the expense collector's month-close reconciliation
  (``providers.<key>.actual_final`` where ``status`` is ``ok``); otherwise the ledger's month-end month
  to date, marked not final. A budgeted line with neither is listed, never totalled.
- Finality: FINAL only when every row of the month's export carries an invoice id
  (``bill_invoice_id``) of the revision the record was built from; otherwise PRELIMINARY, with the
  reason. No invoicing or Cost Explorer call. A stored FINAL (this review's or another writer's) that
  this review has no invoice evidence for is left exactly as stored, its files and index row untouched
  (``kept``): its figure may be another writer's, such as an invoiced net. It is rebuilt only when the
  export total differs from its stored ``export_total_usd`` (``restated``, with this review's finality).
- When: from ``not_before_day`` of the next month, and never for a month before ``first_month``. A month is reviewed again while it is PRELIMINARY
  and when its record's export revision or the reconciliation's ``as_of`` changes; a FINAL report is
  left as stored unless its export total changes, and is then marked ``restated``. A stored report's ``telegram`` key, the old job's
  record of what it sent, is carried into the report and never compared.
- Fail closed: a source that cannot be read raises, the stored report stays, and the ledger's run
  fails. The month just closed must carry the ledger's month-end lines; the month before it is
  skipped without them, so a report another writer made for it stands.

The review's ``shadow`` is its own: a shadow ledger can write the live review keys. Its prefix may not
overlap the ledger's, and every write outside it is refused before any request.
"""

from __future__ import annotations

import hashlib
import importlib
import io
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from math import fsum
from typing import Protocol, TypedDict, cast

from nousergon_lib.costs import CENT
from nousergon_lib.costs.ledger.config import SHADOW_PREFIX, LedgerConfig, ReviewSpec
from nousergon_lib.costs.ledger.cur import Body, CurExport, S3Client

UTC = timezone.utc
SCHEMA_VERSION = 1
FINAL = "FINAL"
PRELIMINARY = "PRELIMINARY"
#: ``grade`` of every index row older than the newest reviewed month.
CLOSED = "closed"
#: The CUR 2.0 column whose value on every row marks the month invoiced.
INVOICE_COLUMN = "bill_invoice_id"
NO_INVOICE_COLUMN = "export carries no invoice id"
#: A move smaller than this against the month before is not notable.
MOVER_MIN_USD = 1.0
MOVERS = 3
TAX = "Tax"
INDEX = "latest.json"
#: The old job's record of what it sent to Telegram. Carried over from a stored report, so the old job
#: does not send the same month again while it still runs, and never compared.
SENT = "telegram"

Doc = Mapping[str, object]
JsonDict = dict[str, object]


class OutsideReviewPrefix(ValueError):
    """A write outside the review's prefix: refused before any request."""


class NotReviewable(ValueError):
    """The month just closed has no record, or one without the ledger's month-end lines."""


class _Table(Protocol):
    def to_pylist(self) -> list[dict[str, object]]: ...


class _Schema(Protocol):
    @property
    def names(self) -> list[str]: ...


class _Parquet(Protocol):
    def read_table(self, source: io.BytesIO, *, columns: list[str]) -> _Table: ...
    def read_schema(self, where: io.BytesIO) -> _Schema: ...


# ── where it reads and writes ──────────────────────────────────────────────


def spec_of(config: LedgerConfig) -> ReviewSpec:
    """The review's settings. :class:`.config.LedgerConfig` refuses a review prefix that overlaps the ledger's."""
    spec = config.review
    if spec is None:
        raise ValueError("the ledger has no review")
    return spec


def out_prefix(spec: ReviewSpec) -> str:
    return spec.output_prefix + (SHADOW_PREFIX if spec.shadow else "")


@dataclass(frozen=True)
class _Writer:
    s3: S3Client
    bucket: str
    prefix: str

    def put(self, key: str, body: str, content_type: str, **condition: str) -> None:
        """``condition`` is S3's ``IfMatch`` or ``IfNoneMatch``: the write fails if the object moved."""
        if not key.startswith(self.prefix):
            raise OutsideReviewPrefix("refused a write outside the review's prefix")
        _ = self.s3.put_object(
            Bucket=self.bucket, Key=key, Body=body.encode("utf-8"), ContentType=content_type, **condition
        )

    def put_over(self, key: str, body: str, content_type: str, tag: str | None) -> None:
        """Write only over the version this run read (``tag``), or only if still absent (``None``). A newer
        writer's object makes it raise :class:`Changed` and write nothing."""
        condition = {"IfMatch": tag} if tag else {"IfNoneMatch": "*"}
        try:
            self.put(key, body, content_type, **condition)
        except Exception as exc:
            if _code(exc) in PRECONDITION_CODES:
                raise Changed("an output changed after this run read it") from None
            raise


# Not ``nousergon_lib.artifact_resolution.get_json``: it logs the exception's text with the bucket and key,
# which the ledger never prints (it reports a failure by type only), and it returns a JSON array as if it
# were an object. These two keep its rule otherwise: only NoSuchKey or 404 is "missing", anything else raises.
def _code(exc: BaseException) -> object:
    """The AWS error code of a botocore ClientError, else ``None``."""
    response = getattr(exc, "response", None)
    error = cast(Doc, response).get("Error") if isinstance(response, Mapping) else None
    return cast(Doc, error).get("Code") if isinstance(error, Mapping) else None


def _missing(exc: BaseException) -> bool:
    return _code(exc) in ("NoSuchKey", "404")


def _get(s3: S3Client, bucket: str, key: str) -> tuple[bytes | None, str | None]:
    """The object's bytes and ETag, or ``(None, None)`` only when S3 says there is none."""
    try:
        got = s3.get_object(Bucket=bucket, Key=key)
    except Exception as exc:
        if _missing(exc):
            return None, None
        raise
    return cast(Body, got["Body"]).read(), _text(got.get("ETag"))


def _read(s3: S3Client, bucket: str, key: str) -> Doc | None:
    """The JSON object at ``key``, or ``None`` only when S3 says there is none. Anything else raises."""
    return _read_tagged(s3, bucket, key)[0]


def _read_tagged(s3: S3Client, bucket: str, key: str) -> tuple[Doc | None, str | None]:
    """:func:`_read` and the object's ETag, for a write conditional on what was read."""
    raw, tag = _get(s3, bucket, key)
    if raw is None:
        return None, None
    doc = cast(object, json.loads(raw))
    if not isinstance(doc, dict):
        raise ValueError("not a JSON object")
    return cast(Doc, doc), tag


# ── small helpers ──────────────────────────────────────────────────────────


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _map(value: object) -> Doc:
    return cast(Doc, value) if isinstance(value, Mapping) else {}


def _rows(value: object) -> list[Doc]:
    return (
        [cast(Doc, v) for v in cast(list[object], value) if isinstance(v, Mapping)] if isinstance(value, list) else []
    )


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def previous_month(day: date) -> date:
    return (day.replace(day=1) - timedelta(days=1)).replace(day=1)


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


# ── is the month invoiced? ─────────────────────────────────────────────────


#: S3's answers to a conditional put whose object moved.
PRECONDITION_CODES = ("PreconditionFailed", "ConditionalRequestConflict", "412", "409")


class Changed(RuntimeError):
    """An output changed between this run's read and its write: that write and the ones after it were not made."""


class ExportMoved(ValueError):
    """The export's files are not the revision the closed record was built from: the next run, which
    publishes the record again first, reviews the month."""


def export_revision(objects: Sequence[Mapping[str, object]]) -> str:
    """The revision :func:`.cur.publish_closed_period` stamps on a closed record, from the same listing.
    ``test_the_run_reviews_the_closed_month_after_its_record`` fails if the two ever differ."""
    versions = sorted((str(o["Key"]), str(o["ETag"]), cast(datetime, o["LastModified"]).isoformat()) for o in objects)
    return hashlib.sha256(json.dumps(versions).encode()).hexdigest()


def finality(s3: S3Client, export: CurExport, month: date, revision: str) -> tuple[str, str]:
    """FINAL only when every row of every export file carries an invoice id. The files must be the
    record's ``revision``, so the totals and the finality come from one export; each listed version is
    read ``IfMatch`` its ETag, so a file replaced mid-read fails the run."""
    parquet = cast(_Parquet, importlib.import_module("pyarrow.parquet"))
    objects = export.objects(s3, month)
    if export_revision(objects) != revision:
        raise ExportMoved("the export changed after its closed record was published")
    for obj in sorted(objects, key=lambda item: str(item["Key"])):
        raw = cast(Body, s3.get_object(Bucket=export.bucket, Key=obj["Key"], IfMatch=obj["ETag"])["Body"]).read()
        if INVOICE_COLUMN not in parquet.read_schema(io.BytesIO(raw)).names:
            return PRELIMINARY, NO_INVOICE_COLUMN
        for row in parquet.read_table(io.BytesIO(raw), columns=[INVOICE_COLUMN]).to_pylist():
            if _text(row.get(INVOICE_COLUMN)) is None or not str(row[INVOICE_COLUMN]).strip():
                return PRELIMINARY, "a row of the export carries no invoice id yet"
    return FINAL, "every row of the export carries an invoice id"


# ── the lines ──────────────────────────────────────────────────────────────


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
    #: billing_export, reconciliation or ledger.
    source: str
    top_usage_types: str | None
    why: str | None
    verdict: str | None


def _line(
    key: str,
    label: str,
    actual: float | None,
    budget: float | None,
    prior: Mapping[str, float],
    *,
    basis: str,
    final: bool,
    source: str,
    top: str | None = None,
) -> Line:
    g = grade(actual, budget)
    return {
        "key": key,
        "label": label,
        "actual_usd": actual,
        "budget_usd": budget,
        "pace": g["pace"],
        "over_usd": g["over_usd"],
        "over_pct": g["over_pct"],
        "prior_usd": prior.get(key),
        "basis": basis,
        "final": final,
        "source": source,
        "top_usage_types": top,
        "why": None,
        "verdict": None,
    }


def aws_lines(record: Doc, month_end: Mapping[str, Doc], prior: Mapping[str, float]) -> list[Line]:
    """One line per AWS service the ledger budgeted or the export billed, graded on the month-end budget."""
    budgets = {
        k.removeprefix("aws:"): _num(v.get("budget_usd")) for k, v in month_end.items() if v.get("provider") == "aws"
    }
    by_service = {k: n for k, v in _map(record.get("by_service")).items() if (n := _num(v)) is not None}
    by_usage = _map(record.get("by_usage"))
    keys = sorted(
        {k for k, b in budgets.items() if b is not None} | {k for k, v in by_service.items() if abs(v) >= CENT}
    )
    rows: list[Line] = []
    for key in keys:
        meters = sorted(((m, _num(v) or 0.0) for m, v in _map(by_usage.get(key)).items()), key=lambda kv: -kv[1])[:3]
        top = ", ".join(f"{m} ${v:.2f}" for m, v in meters if v > CENT) or None
        rows.append(
            _line(
                key,
                key,
                round(by_service.get(key, 0.0), 2),
                budgets.get(key),
                prior,
                basis="AWS billing export",
                final=True,
                source="billing_export",
                top=top,
            )
        )
    over = [r["key"] for r in rows if r["pace"] == "over" and r["key"] != TAX]
    for row in rows:
        if row["pace"] != "over" or row["budget_usd"] is None or row["actual_usd"] is None:
            continue
        head = (
            f"Over by ${row['actual_usd'] - row['budget_usd']:.2f} "
            f"(billed ${row['actual_usd']:.2f} vs ${row['budget_usd']:.2f})."
        )
        if row["key"] == TAX:
            row["why"] = (
                f"{head} Tax is levied on the other lines, so it runs over because "
                f"{', '.join(over) or 'the other lines'} are over; it falls when they do."
            )
            row["verdict"] = "derived"
        else:
            row["why"] = f"{head} Top meters: {row['top_usage_types'] or 'none'}."
    return rows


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
    # Only the status: the row's free-text note is the provider's wording and is not copied into the report.
    status = _text(row.get("status")) or "no status"
    if status == "ok":
        return "month-close reconciliation has no final figure"
    return f"month-close reconciliation {status}"


def reconciliation_rows(recon: Doc | None, month: date) -> dict[str, Doc]:
    """The reconciliation's provider rows. One for another month is another contract, and raises."""
    if recon is None:
        return {}
    if recon.get("period") != f"{month:%Y-%m}":
        raise ValueError("the reconciliation is for another month")
    return {k: cast(Doc, v) for k, v in _map(recon.get("providers")).items() if isinstance(v, Mapping) and k != "aws"}


def provider_lines(
    month_end: Mapping[str, Doc], recon: Mapping[str, Doc], recon_as_of: str | None, prior: Mapping[str, float]
) -> tuple[list[Line], list[JsonDict]]:
    """Every non-AWS line with a figure, and the budgeted lines with none (listed, never totalled)."""
    ledger_keys = {k for k, v in month_end.items() if v.get("provider") != "aws"}
    keys = sorted(ledger_keys | {k for k, r in recon.items() if final_bill(r) is not None})
    lines: list[Line] = []
    missing: list[JsonDict] = []
    for key in keys:
        entry = month_end.get(key, {})
        label = _text(entry.get("label")) or key
        budget = _num(entry.get("budget_usd"))
        bill = final_bill(recon.get(key))
        if bill is not None:
            basis = f"provider's final bill, from the month-close reconciliation, {str(recon_as_of)[:16]}Z"
            lines.append(_line(key, label, bill, budget, prior, basis=basis, final=True, source="reconciliation"))
            continue
        # A credited line is graded on what was paid, as the ledger's total is.
        credited = "credit_usd" in entry
        actual = _num(entry.get("paid_usd")) if credited else _num(entry.get("mtd_usd"))
        if actual is not None:
            paid = " paid after credits" if credited else ""
            basis = (
                f"not final: the ledger's month-end month to date{paid}, {_text(entry.get('day')) or 'no day'} "
                f"({_no_final(recon.get(key), bool(recon))})"
            )
            lines.append(_line(key, label, round(actual, 2), budget, prior, basis=basis, final=False, source="ledger"))
        elif budget is not None:
            missing.append(
                {"key": key, "label": label, "budget_usd": budget, "reason": _no_final(recon.get(key), bool(recon))}
            )
    return lines, missing


def movers(lines: Sequence[Line], prior_aws: float | None, aws_actual: float) -> list[JsonDict]:
    out: list[JsonDict] = []
    for r in lines:
        if r["prior_usd"] is None or r["actual_usd"] is None:
            continue
        delta = round(r["actual_usd"] - r["prior_usd"], 2)
        if abs(delta) >= MOVER_MIN_USD:
            out.append(
                {
                    "key": r["key"],
                    "label": r["label"],
                    "actual_usd": r["actual_usd"],
                    "prior_usd": r["prior_usd"],
                    "delta_usd": delta,
                }
            )
    out.sort(key=lambda m: (-abs(cast(float, m["delta_usd"])), str(m["key"])))
    out = out[:MOVERS]
    if prior_aws is not None:
        out.insert(
            0,
            {
                "key": "aws",
                "label": "AWS (total)",
                "actual_usd": aws_actual,
                "prior_usd": prior_aws,
                "delta_usd": round(aws_actual - prior_aws, 2),
            },
        )
    return out


def _sum(values: Sequence[float | None]) -> float | None:
    known = [v for v in values if v is not None]
    return round(fsum(known), 2) if known else None


@dataclass(frozen=True)
class Sources:
    bucket: str
    record_key: str
    record: Doc
    month_end: Mapping[str, Doc]
    status: str
    status_reason: str
    recon: Doc | None
    recon_key: str
    prior_report: Doc | None


def build_report(month: date, now: datetime, src: Sources) -> JsonDict:
    """The month's report: pure, from what was read."""
    record = src.record
    prior_lines = {
        str(r.get("key")): v
        for r in _rows((src.prior_report or {}).get("lines"))
        if (v := _num(r.get("actual_usd"))) is not None
    }
    aws_rows = aws_lines(record, src.month_end, prior_lines)
    recon_rows = reconciliation_rows(src.recon, month)
    other_rows, not_collected = provider_lines(
        src.month_end, recon_rows, _text((src.recon or {}).get("as_of")), prior_lines
    )
    aws_actual = round(cast(float, _num(record.get("total"))), 2)
    aws_budget = _sum([r["budget_usd"] for r in aws_rows])
    total_actual = round(aws_actual + fsum(r["actual_usd"] or 0.0 for r in other_rows), 2)
    total_budget = _sum([aws_budget, *(r["budget_usd"] for r in other_rows)])
    prior_aws = _num(_map((src.prior_report or {}).get("aws")).get("actual_usd"))
    lines = aws_rows + other_rows
    over = sorted((r for r in lines if r["pace"] == "over"), key=lambda r: (-(r["over_usd"] or 0.0), r["key"]))
    days = record.get("days")
    return {
        "schema_version": SCHEMA_VERSION,
        "month": f"{month:%Y-%m}",
        "month_name": month.strftime("%B %Y"),
        "checked_at": now.astimezone(UTC).isoformat(timespec="seconds"),
        "status": src.status,
        "status_reason": src.status_reason,
        "totals": {"actual_usd": total_actual, "budget_usd": total_budget, **grade(total_actual, total_budget)},
        "aws": {
            "actual_usd": aws_actual,
            "budget_usd": aws_budget,
            **grade(aws_actual, aws_budget),
            "export_total_usd": aws_actual,
            "export_revision": record.get("revision"),
            "line_types_usd": record.get("line_types"),
            "usage_days": len(cast(list[object], days)) if isinstance(days, list) else 0,
            "source": f"s3://{src.bucket}/{src.record_key}",
            "export_rows": record.get("export_rows"),
            "export_last_modified": record.get("export_last_modified"),
        },
        "lines": lines,
        "over": [r["key"] for r in over],
        "notable": movers(lines, prior_aws, aws_actual),
        "prior_month": {
            "month": f"{previous_month(month):%Y-%m}",
            "aws_usd": prior_aws,
            "source": "previous review" if src.prior_report else None,
        },
        "non_aws": {
            "final": all(r["final"] for r in other_rows),
            "not_final": [r["key"] for r in other_rows if not r["final"]],
            "final_bills": [r["key"] for r in other_rows if r["source"] == "reconciliation"],
            "reconciliation": {
                "source": f"s3://{src.bucket}/{src.recon_key}" if src.recon is not None else None,
                "as_of": (src.recon or {}).get("as_of"),
            },
            "not_collected": not_collected,
        },
        "budgets_basis": (
            f"budget_usd of each line as the ledger held it at month end (`{src.record_key}` lines, "
            f"{_text(record.get('lines_source')) or 'ledger at month end'})"
        ),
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
    out = [
        f"# Budget review \u2014 {report['month_name']}",
        "",
        f"**{report['status']}**: {report['status_reason']}.",
        "",
    ]
    restated = _map(report.get("restated"))
    if restated:
        out += [f"Restated {str(restated.get('at'))[:10]}: AWS was {money(_num(restated.get('from')))}.", ""]
    out += [
        "## Totals",
        "",
        "| | Actual | Budget | Over / under |",
        "|---|---:|---:|---|",
        f"| All lines | {money(_num(t.get('actual_usd')))} | {budget_money(_num(t.get('budget_usd')))} | {_over_text(t)} |",
        f"| AWS | {money(_num(aws.get('actual_usd')))} | {budget_money(_num(aws.get('budget_usd')))} | {_over_text(aws)} |",
        "",
        "## Over budget",
        "",
    ]
    over = [r for k in cast(list[str], report.get("over") or []) for r in lines if r["key"] == k]
    if not over:
        out += ["Nothing finished over its budget.", ""]
    for r in over:
        pct = f", {r['over_pct']:+.0%}" if r["over_pct"] is not None else ""
        verdict = VERDICT_WORDS.get(r["verdict"] or "", r["verdict"])
        out.append(
            f"- **{r['label']}** {money(r['actual_usd'])} vs {budget_money(r['budget_usd'])} "
            f"(+{money(r['over_usd'])}{pct})" + (f" \u2014 verdict: {verdict}" if verdict else "")
        )
        if r["why"]:
            out.append(f"  - {r['why']}")
    out.append("")
    notable = _rows(report.get("notable"))
    if notable:
        prior = datetime.strptime(str(_map(report.get("prior_month")).get("month")), "%Y-%m").strftime("%B")
        out += [f"## Biggest moves vs {prior}", ""]
        out += [
            f"- {m['label']}: {money(_num(m.get('prior_usd')))} \u2192 {money(_num(m.get('actual_usd')))} "
            f"({signed(_num(m.get('delta_usd')) or 0.0)})"
            for m in notable
        ]
        out.append("")
    out += [
        "## Every line",
        "",
        "| Line | Actual | Budget | Over / under | Verdict | Basis |",
        "|---|---:|---:|---|---|---|",
    ]
    for r in lines:
        ou = "no budget" if r["pace"] == "unbudgeted" else "" if r["over_usd"] is None else signed(r["over_usd"])
        verdict = VERDICT_WORDS.get(r["verdict"] or "", r["verdict"])
        out.append(
            f"| {_cell(r['label'])} | {money(r['actual_usd'])} | {budget_money(r['budget_usd'])} | {ou} | "
            f"{_cell(verdict)} | {_cell(r['basis'])} |"
        )
    out.append("")
    missing = _rows(non_aws.get("not_collected"))
    if missing:
        listed = ", ".join(
            f"{c['label']} {budget_money(_num(c.get('budget_usd')))} ({c.get('reason')})" for c in missing
        )
        out += [f"Budgeted but without a figure (not in the totals): {listed}.", ""]
    recon = _map(non_aws.get("reconciliation"))
    recon_text = (
        f"`{recon['source']}` (as of {recon.get('as_of')})"
        if recon.get("source")
        else "no month-close reconciliation for this month"
    )
    out += [
        "## Sources",
        "",
        f"- AWS: the cost ledger's closed month `{aws.get('source')}` ({aws.get('export_rows')} export lines, "
        f"last written {aws.get('export_last_modified')}).",
        f"- Other providers' final bills: {recon_text}.",
        f"- Budgets: {report['budgets_basis']}.",
        f"- Written {report['checked_at']} by nousergon-lib `nousergon_lib.costs.ledger` (month close).",
        "",
    ]
    return "\n".join(out)


# ── the index the console lists ────────────────────────────────────────────


def month_row(report: Doc, prefix: str) -> JsonDict:
    """The 14 fields the console reads per month; :func:`update_index` adds ``grade``."""
    lines = [cast(Line, r) for r in _rows(report.get("lines"))]
    over = [r for k in cast(list[str], report.get("over") or []) for r in lines if r["key"] == k]
    t, aws = _map(report.get("totals")), _map(report.get("aws"))
    return {
        "month": report["month"],
        "month_name": report["month_name"],
        "status": report["status"],
        "pace": t.get("pace"),
        "actual_usd": t.get("actual_usd"),
        "budget_usd": t.get("budget_usd"),
        "over_usd": t.get("over_usd"),
        "over_pct": t.get("over_pct"),
        "aws_usd": aws.get("actual_usd"),
        "aws_budget_usd": aws.get("budget_usd"),
        "over_lines": ", ".join(f"{r['label']} +{money(r['over_usd'])}" for r in over) or None,
        "verdicts": ", ".join(f"{r['label']}: {r['verdict']}" for r in over if r["verdict"]) or None,
        "report_key": f"{prefix}{report['month']}.md",
        "checked_at": report["checked_at"],
    }


def update_index(index: Doc | None, report: Doc, prefix: str) -> JsonDict:
    """One row per reviewed month, newest first. Only the newest is graded live (its total's pace);
    every older row is ``closed``: a closed month cannot move back under its budget."""
    months = {str(m["month"]): dict(m) for m in _rows((index or {}).get("months")) if m.get("month")}
    months[str(report["month"])] = month_row(report, prefix)
    rows = sorted(months.values(), key=lambda m: str(m["month"]), reverse=True)
    latest = str(rows[0]["month"])
    rows = [{**r, "grade": r.get("pace") if r["month"] == latest else CLOSED} for r in rows]
    return {
        "schema_version": SCHEMA_VERSION,
        "checked_at": max(str(r.get("checked_at") or "") for r in rows),
        "latest_month": latest,
        "months": rows,
    }


def _plain(doc: Doc | None) -> object:
    return json.loads(json.dumps(doc, default=str))


def _comparable(report: Doc) -> object:
    """The report without the time it was written: what decides whether a run changes anything."""
    plain = cast(JsonDict, _plain(report))
    plain.pop("checked_at", None)
    plain.pop(SENT, None)
    if isinstance(plain.get("restated"), dict):
        cast(JsonDict, plain["restated"]).pop("at", None)
    return plain


def settle(stored: Doc | None, report: JsonDict) -> tuple[JsonDict, bool]:
    """The report to keep and whether it changed. An unchanged report keeps its first time, so the
    index built from it is unchanged too."""
    if stored is not None and _comparable(stored) == _comparable(report):
        kept = dict(report)
        kept["checked_at"] = stored.get("checked_at")
        if isinstance(stored.get("restated"), Mapping):
            kept["restated"] = stored["restated"]
        return kept, False
    return report, True


# ── the close ──────────────────────────────────────────────────────────────


def _record(s3: S3Client, config: LedgerConfig, month: date, required: bool) -> tuple[Doc, Mapping[str, Doc]] | str:
    """The ledger's closed record and its month-end lines, or why a month that may be skipped was."""
    record = _read(s3, config.bucket, config.monthly_key(month))
    if record is None:
        if required:
            raise NotReviewable("the ledger has no closed record for the month")
        return "skipped: no closed record"
    if (
        record.get("schema_version") != 1
        or record.get("billing_period") != f"{month:%Y-%m}"
        or _num(record.get("total")) is None
        or _text(record.get("revision")) is None
    ):
        raise ValueError("the ledger's closed record has another contract")
    lines = record.get("lines")
    if not isinstance(lines, Mapping) or not lines:
        if required:
            raise NotReviewable("the ledger's closed record has no month-end lines")
        return "skipped: no month-end lines"
    return record, {str(k): _map(v) for k, v in cast(Doc, lines).items()}


def close(s3: S3Client, export: CurExport, config: LedgerConfig, month: date, now: datetime) -> str | None:
    """Review one closed month and write what changed. Returns what it did, or ``None`` when it is not
    yet time. Raises on any source it cannot read, before writing anything."""
    spec = spec_of(config)
    today = now.astimezone(UTC).date()
    if today.day < spec.not_before_day or f"{month:%Y-%m}" < spec.first_month:
        return None
    found = _record(s3, config, month, required=month == previous_month(today))
    if isinstance(found, str):
        return found
    record, month_end = found
    prefix = out_prefix(spec)
    bucket = config.bucket
    report_key = f"{prefix}{month:%Y-%m}.json"
    # Reads in the REVERSE of the writers' order. Every writer of these keys writes the report JSON, then
    # the .md, then latest.json: this module below, and the old job (alpha-engine-config
    # scripts/monthly_budget_review.py write_outputs, line 1140 at 6dd38464: json, md, latest.json). So
    # this run reads latest.json, then the .md, then the JSON last, each with its ETag, and writes each
    # only over the version it read (_Writer.put_over). If another writer's JSON lands before our JSON
    # read, we build from it (and keep it if it is FINAL). If it lands after, its .md and index land
    # after our reads of them too, so our conditional puts of them fail (Changed) or its later writes
    # replace ours: its set ends whole. The invariant holds only while every writer keeps that order.
    md_key = f"{prefix}{month:%Y-%m}.md"
    index, index_tag = _read_tagged(s3, bucket, prefix + INDEX)
    stored_md, md_tag = _get(s3, bucket, md_key)
    stored, stored_tag = _read_tagged(s3, bucket, report_key)
    stored_aws = _map((stored or {}).get("aws"))
    revision = record["revision"]
    ours = stored is not None and _text(stored_aws.get("export_revision")) is not None
    same = ours and stored_aws.get("export_revision") == revision
    # A verified close is never downgraded or re-figured for want of evidence: the export carries no
    # invoice id, so a PRELIMINARY here would mean "not shown", not "not final". A stored FINAL is left
    # byte for byte, since its AWS figure may be another writer's (an invoiced net), and only a changed
    # export total against its own stored export total replaces it, as a restatement. An unchanged one is
    # decided here, before any export file or other source is read.
    stored_final = stored is not None and stored.get("status") == FINAL
    was = _num(stored_aws.get("export_total_usd"))
    total = round(cast(float, _num(record["total"])), 2)
    if stored_final and was is not None and round(was, 2) == total:
        return "kept"
    moved = stored_final and was is not None
    recon_key = f"{spec.reconciliation_prefix}{month:%Y-%m}.json"
    recon = _read(s3, bucket, recon_key)
    if same and stored is not None and stored.get("status") == PRELIMINARY and _text(stored.get("status_reason")):
        # The export has not changed since the stored report, so neither has its finality.
        status, reason = PRELIMINARY, str(stored["status_reason"])
    else:
        status, reason = finality(s3, export, month, str(revision))
    if stored_final and status != FINAL and not moved:
        return "kept"  # a stored FINAL without an export total to compare: nothing shows it changed
    prior = _read(s3, bucket, f"{prefix}{previous_month(month):%Y-%m}.json")
    src = Sources(bucket, config.monthly_key(month), record, month_end, status, reason, recon, recon_key, prior)
    report = build_report(month, now, src)
    if stored is not None and SENT in stored:
        report[SENT] = stored[SENT]
    if moved:
        # AWS changed a month that was reported final. A new export revision with the same figure is no restatement.
        report["restated"] = {"from": was, "at": report["checked_at"]}
    elif ours and stored is not None and isinstance(stored.get("restated"), Mapping):
        report["restated"] = stored["restated"]
    kept, changed = settle(stored, report)
    new_index = update_index(index, kept, prefix)
    writer = _Writer(s3, bucket, prefix)
    document = render_markdown(kept)
    # Each output is written only over the version this run read at its start: the report JSON first (it
    # carries that version's telegram record), then the document, then the index. If another writer, such
    # as the old job, wrote any of them since, the write fails as Changed and stops there, so the newer
    # writer's set stands; the next run starts over from it.
    if changed:
        writer.put_over(report_key, _dumps(kept), "application/json", stored_tag)
        writer.put_over(md_key, document, "text/markdown; charset=utf-8", md_tag)
        writer.put_over(prefix + INDEX, _dumps(new_index), "application/json", index_tag)
        return f"written {status}"
    # The JSON is this run's already. A run that died after writing it left the document or the index
    # behind: write whichever differs from what this report renders, and nothing when both match.
    wrote: list[str] = []
    if stored_md != document.encode("utf-8"):
        writer.put_over(md_key, document, "text/markdown; charset=utf-8", md_tag)
        wrote.append("document")
    if _plain(new_index) != _plain(index):
        writer.put_over(prefix + INDEX, _dumps(new_index), "application/json", index_tag)
        wrote.append("index")
    return f"{' and '.join(wrote)} written {status}" if wrote else f"unchanged {status}"


def _dumps(doc: Doc) -> str:
    return json.dumps(doc, indent=1, sort_keys=True, default=str)
