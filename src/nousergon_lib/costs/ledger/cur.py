"""The AWS lines, from the account's CUR 2.0 data export. Cost Explorer is never called.

The export's parquet files for the month are aggregated with :mod:`nousergon_lib.costs`, once per
set of object versions: an unchanged export is read from the local copy. A closed month is published
once per export revision, for the monthly budget review.
"""

from __future__ import annotations

import hashlib
import importlib
import io
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from math import fsum
from pathlib import Path
from typing import NoReturn, Protocol, cast

from botocore.exceptions import ClientError  # pyright: ignore[reportMissingTypeStubs]

from nousergon_lib.costs import BillingPeriod, CostLine, aggregate_billing_period, forecast_tax, line_verdict
from nousergon_lib.costs import normalize_cur_row as _normalize
from nousergon_lib.costs.ledger.config import AwsSpec, LineSpec
from nousergon_lib.costs.ledger.lines import credit_split, line_forecast, num, recent_pace, ts
from nousergon_lib.costs.ledger.store import atomic_write

Row = dict[str, object]


class Body(Protocol):
    def read(self) -> bytes: ...


class Paginator(Protocol):
    def paginate(self, **kwargs: object) -> Iterable[Mapping[str, object]]: ...


class S3Client(Protocol):
    def get_object(self, **kwargs: object) -> Mapping[str, object]: ...
    def put_object(self, **kwargs: object) -> object: ...
    def get_paginator(self, operation_name: str) -> Paginator: ...


class Table(Protocol):
    def to_pylist(self) -> list[Row]: ...


class Schema(Protocol):
    @property
    def names(self) -> list[str]: ...


class Parquet(Protocol):
    def read_table(self, source: io.BytesIO, *, columns: list[str]) -> Table: ...
    def read_schema(self, where: io.BytesIO) -> Schema: ...


def parquet_reader() -> Parquet:
    """pyarrow's parquet module, described by :class:`Parquet`, imported when called."""
    return cast(Parquet, importlib.import_module("pyarrow.parquet"))


#: The CUR 2.0 columns ``normalize_cur_row`` reads. Only these are decoded; one a file lacks is left out.
CUR_COLUMNS = (
    "line_item_usage_start_date",
    "line_item_usage_end_date",
    "line_item_line_item_type",
    "line_item_usage_type",
    "line_item_product_code",
    "product_service_name",
    "line_item_unblended_cost",
    "line_item_net_unblended_cost",
    "bill_billing_period_start_date",
    "savings_plan_net_savings_plan_effective_cost",
    "savings_plan_savings_plan_effective_cost",
    "reservation_net_effective_cost",
    "reservation_effective_cost",
)

Read = Callable[[str], "Mapping[str, object] | None"]
Put = Callable[[str, Mapping[str, object]], None]


def read_json(s3: S3Client, bucket: str, key: str) -> Mapping[str, object] | None:
    """A JSON object, or ``None`` when it is missing or unreadable: a gap, which the caller states."""
    try:
        raw = cast(Body, s3.get_object(Bucket=bucket, Key=key)["Body"]).read()
        parsed: object = json.loads(raw)
    except Exception:  # noqa: BLE001 - a missing or unreadable object is a gap, not a failure
        return None
    return cast(Mapping[str, object], parsed) if isinstance(parsed, Mapping) else None


class LedgerReadError(RuntimeError):
    """A ledger object exists or may exist, but could not be read as JSON."""


def _invalid_json_constant(_value: str) -> NoReturn:
    raise ValueError("not a JSON constant")


def read_json_strict(s3: S3Client, bucket: str, key: str) -> Mapping[str, object] | None:
    """Read an object, distinguishing a missing key from an unreadable record."""
    try:
        try:
            found = s3.get_object(Bucket=bucket, Key=key)
        except ClientError as exc:
            response = cast("dict[str, dict[str, str]]", exc.response)
            if response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return None
            raise
        parsed: object = json.loads(cast(Body, found["Body"]).read(), parse_constant=_invalid_json_constant)
    except Exception:  # noqa: BLE001 - do not retain the retrieval or decoding exception
        parsed = None
    if not isinstance(parsed, Mapping):
        raise LedgerReadError(key)
    return cast(Mapping[str, object], parsed)


def read_local_json(path: Path) -> Mapping[str, object] | None:
    try:
        parsed: object = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return cast(Mapping[str, object], parsed) if isinstance(parsed, Mapping) else None


@dataclass(frozen=True)
class CurExport:
    bucket: str
    prefix: str

    def objects(self, s3: S3Client, month: date) -> list[Mapping[str, object]]:
        paginator = s3.get_paginator("list_objects_v2")
        return [
            obj
            for page in paginator.paginate(Bucket=self.bucket, Prefix=f"{self.prefix}BILLING_PERIOD={month:%Y-%m}/")
            for obj in cast(Sequence[Mapping[str, object]], page.get("Contents", ()))
            if str(obj["Key"]).endswith(".parquet")
        ]

    def aggregate(
        self, s3: S3Client, month: date, objects: Sequence[Mapping[str, object]], *, closed: bool = False
    ) -> tuple[BillingPeriod, int]:
        """Read each listed version (``IfMatch`` its ETag, so a file replaced mid-read fails the run)."""
        parquet = parquet_reader()
        lines: list[CostLine] = []
        for obj in sorted(objects, key=lambda item: str(item["Key"])):
            data = s3.get_object(Bucket=self.bucket, Key=obj["Key"], IfMatch=obj["ETag"])
            raw = cast(Body, data["Body"]).read()
            present = set(parquet.read_schema(io.BytesIO(raw)).names)
            table = parquet.read_table(io.BytesIO(raw), columns=[c for c in CUR_COLUMNS if c in present])
            lines.extend(_normalize(row, daily_export=True) for row in table.to_pylist())
        return aggregate_billing_period(lines, month, include_adjustments=closed), len(lines)


def aws_document(period: BillingPeriod, month: date, aws: AwsSpec, observed: datetime) -> Row:
    """Every AWS service line with its month to date, forecast, credit split and daily series."""
    keys = sorted(period.services.keys() | aws.services.keys())
    complete = list(period.usage_days[:-1])
    through = complete[-1] if complete else None
    forecasts: dict[str, float | None] = {}
    pace: dict[str, float | None] = {}
    splits: dict[str, tuple[float | None, float | None]] = {}
    for key in keys:
        spec = aws.services.get(key, LineSpec())
        charged = period.daily.get(key, {})
        start = min(charged) if charged else None
        series: dict[date, float | None] = {d: charged.get(d, 0.0) for d in complete if start is None or d >= start}
        mtd = period.services.get(key, 0.0)
        forecasts[key] = None if key == "Tax" else line_forecast(series, month, through, mtd, spec)
        pace[key] = recent_pace(series, through, spec)
        if start is not None:
            full: dict[date, float | None] = {}
            d = start
            while d <= max(charged):
                full[d] = charged.get(d, 0.0)
                d = date.fromordinal(d.toordinal() + 1)
        else:
            full = {}
        if key != "Tax":
            s = credit_split(full, spec, month, forecasts[key], mtd)
            splits[key] = (s.credit_usd, s.paid_forecast_usd)
    subtotal = fsum(v for k, v in period.services.items() if k != "Tax")
    pre_tax = [v for k, v in forecasts.items() if k != "Tax"]
    if "Tax" in forecasts:
        known = all(v is not None for v in pre_tax)
        forecasts["Tax"] = (
            forecast_tax(period.services.get("Tax", 0.0), subtotal, fsum(cast(list[float], pre_tax))) if known else None
        )
        splits["Tax"] = (0.0, forecasts["Tax"])
    services: list[Row] = []
    daily: list[Row] = []
    for key in keys:
        spec = aws.services.get(key, LineSpec())
        meters = sorted(period.meters.get(key, {}).items(), key=lambda item: -item[1])[:3]
        services.append(
            {
                "key": key,
                "mtd_usd": round(period.services.get(key, 0.0), 2),
                "budget_usd": spec.monthly_budget_usd,
                "top_usage_types": ", ".join(f"{n} ${usd:.2f}" for n, usd in meters if usd > 0) or None,
                "projected_usd": forecasts[key],
                "recent_daily_usd": pace[key],
                "credit_usd": splits[key][0],
                "paid_projected_usd": splits[key][1],
            }
        )
        dollars = period.daily.get(key, {})
        daily.append({"key": key, "daily_usd": [{"date": d.isoformat(), "usd": dollars.get(d, 0.0)} for d in complete]})
    total = round(period.billed_total, 2)
    projected = [num(r["projected_usd"]) for r in services]
    proj = round(fsum(cast(list[float], projected)), 2) if services and None not in projected else None
    credits = [num(r["credit_usd"]) for r in services]
    paid = round(total - fsum(cast(list[float], credits)), 2) if None not in credits else None
    paid_proj = [num(r["paid_projected_usd"]) for r in services]
    paid_projected = round(fsum(cast(list[float], paid_proj)), 2) if services and None not in paid_proj else None
    return {
        "billing_period": month.strftime("%Y-%m"),
        "checked_at": observed.isoformat(),
        "services": services,
        "daily_charts": daily,
        "totals": {
            "mtd_usd": total,
            "budget_usd": aws.monthly_budget_usd,
            "projected_usd": proj,
            "paid_mtd_usd": paid,
            "paid_projected_usd": paid_projected,
            "status": line_verdict(aws.monthly_budget_usd, paid, paid_projected, len(complete)),
            "complete_days": len(complete),
            "through": through.isoformat() if through else None,
        },
    }


def read_current(
    s3: S3Client,
    export: CurExport,
    aws: AwsSpec,
    now: datetime,
    monitor: Mapping[str, object] | None,
    cache: Path | None,
) -> Row:
    """This month's AWS document, recomputed only when the export or the AWS settings changed."""
    month = now.date().replace(day=1)
    objects = export.objects(s3, month)
    revision = hashlib.sha256(
        json.dumps(
            {
                "month": month.isoformat(),
                "bucket": export.bucket,
                "config": aws.model_dump(mode="json"),
                "objects": sorted((str(o["Key"]), str(o["ETag"])) for o in objects),
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()
    saved = read_local_json(cache) if cache is not None else None
    doc: Row
    if saved is not None and saved.get("revision") == revision:
        doc = dict(cast(Mapping[str, object], saved["document"]))
    else:
        period = export.aggregate(s3, month, objects)[0] if objects else None
        doc = (
            aws_document(period, month, aws, now)
            if period is not None and period.charge_types
            else {"billing_period": month.strftime("%Y-%m"), "checked_at": now.isoformat()}
        )
        if cache is not None:
            atomic_write(cache, json.dumps({"revision": revision, "document": doc}))
    doc["checked_at"] = now.isoformat()
    # The monitor's rows belong to this month only when its check falls in it: compared as an aware
    # time in UTC, so an offset either way and an unreadable value are graded as they are.
    at = ts(monitor.get("checked_at")) if monitor is not None else None
    if monitor is not None and at is not None and at.astimezone(timezone.utc).date() >= month:
        doc["providers"] = monitor.get("providers", [])
    return doc


def closed_report(result: BillingPeriod, month: date, revision: str, last_modified: str, count: int) -> Row:
    return {
        "schema_version": 1,
        "billing_period": month.strftime("%Y-%m"),
        "revision": revision,
        "export_last_modified": last_modified,
        "export_rows": count,
        "total": result.billed_total,
        "by_service": dict(result.services),
        "by_usage": {k: dict(v) for k, v in result.meters.items()},
        "line_types": dict(result.charge_types),
        "days": [d.isoformat() for d in result.usage_days],
        "by_service_day": {s: {d.isoformat(): usd for d, usd in daily.items()} for s, daily in result.daily.items()},
        "by_usage_day": {
            s: {m: {d.isoformat(): usd for d, usd in daily.items()} for m, daily in meters.items()}
            for s, meters in result.meter_daily.items()
        },
    }


def publish_closed_period(
    s3: S3Client,
    export: CurExport,
    read: Read,
    put: Put,
    key: str,
    month: date,
    lines: Mapping[str, Mapping[str, object]] | None = None,
) -> bool:
    """Publish a closed month once per export revision, through the ledger's own ``read`` and ``put``
    (which refuses a key outside its prefix). Returns whether it wrote.

    ``lines`` are the month's lines as the ledger held them at month end: each line's budget_usd, and
    its credit and paid split where it has credits. A month is graded against these, never against the
    config's budgets, which by then are the next month's. Without them the record says so (``lines``
    is null) rather than borrowing today's budgets. A record that lacked them is rewritten once they
    are known, and a later export revision keeps the ones an earlier record carried."""
    objects = export.objects(s3, month)
    if not objects:
        return False
    versions = sorted((str(o["Key"]), str(o["ETag"]), cast(datetime, o["LastModified"]).isoformat()) for o in objects)
    revision = hashlib.sha256(json.dumps(versions).encode()).hexdigest()
    previous = read(key)
    kept = previous.get("lines") if previous is not None else None
    if lines:
        month_end: object = {k: dict(v) for k, v in lines.items()}
    else:
        # A later export revision keeps the month-end lines an earlier record carried.
        month_end = cast(dict[str, object], kept) if isinstance(kept, dict) and kept else None
    if previous is not None and previous.get("revision") == revision and (not lines or kept):
        return False
    result, count = export.aggregate(s3, month, objects, closed=True)
    if not result.charge_types:
        raise ValueError(f"No billing rows for {month:%Y-%m} in the CUR export")
    report = closed_report(result, month, revision, max(v[2] for v in versions), count)
    report["lines"] = month_end
    report["lines_source"] = (
        "ledger at month end" if month_end else "unknown: the ledger did not hold this month at its end"
    )
    put(key, report)
    return True
