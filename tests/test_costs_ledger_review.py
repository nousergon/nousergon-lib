"""The monthly budget review as the ledger's month close. Every figure, name and key here is invented."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from botocore.exceptions import ClientError
from pydantic import ValidationError

from nousergon_lib.costs.ledger import review as rv
from nousergon_lib.costs.ledger.config import LedgerConfig
from nousergon_lib.costs.ledger.cur import CurExport
from nousergon_lib.costs.ledger.run import Ledger, run
from tests.test_costs_ledger import (
    BUCKET,
    CUR_BUCKET,
    CUR_PREFIX,
    FakeDb,
    FakeS3,
    cur_row,
    parquet,
    seed,
    settings,
)

UTC = timezone.utc
FEB = date(2026, 2, 1)
JAN = date(2026, 1, 1)
ON_THE_3RD = datetime(2026, 3, 3, 6, 0, tzinfo=UTC)
RECORD = "ops/checks/ledger/shadow/monthly/2026-02.json"
OUT = "ops/review/monthly/"
RECON = "ops/recon/2026-02.json"
EXPORT = CurExport(CUR_BUCKET, CUR_PREFIX)
#: The fields the console's monthly-review page reads from each latest.json row.
CONSOLE_FIELDS = {
    "month",
    "month_name",
    "status",
    "pace",
    "actual_usd",
    "budget_usd",
    "over_usd",
    "over_pct",
    "aws_usd",
    "aws_budget_usd",
    "over_lines",
    "verdicts",
    "report_key",
    "checked_at",
    "grade",
}
CONSOLE_REPORT = re.compile(r"^ops/review/monthly/(?P<month>\d{4}-\d{2})\.md$")


class S3(FakeS3):
    """Missing keys fail like S3 (NoSuchKey); ``deny`` makes a key fail like a refused read. Every write
    gets a new ETag, and a conditional put (``IfMatch``, ``IfNoneMatch``) fails like S3's
    PreconditionFailed. ``after_get[key]`` runs once, right after that key is next read: another writer."""

    def __init__(self) -> None:
        super().__init__()
        self.deny: set[str] = set()
        self.after_get: dict[str, list[Callable[[], None]]] = {}
        #: ``after_put[key]`` runs once, right after that key is next written: another writer.
        self.after_put: dict[str, list[Callable[[], None]]] = {}
        #: Every (bucket, key) read, in order.
        self.gets: list[tuple[str, str]] = []
        self._etags = 0

    def add(self, bucket: str, key: str, data: bytes | Mapping[str, object]) -> None:
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        self._etags += 1
        self.objects[(bucket, key)] = (raw, f'"etag-{self._etags}"')

    def put_object(self, **kwargs: object) -> object:
        held = self.objects.get((str(kwargs["Bucket"]), str(kwargs["Key"])))
        mismatch = "IfMatch" in kwargs and (held is None or held[1] != kwargs["IfMatch"])
        exists = kwargs.get("IfNoneMatch") == "*" and held is not None
        if mismatch or exists:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        out = super().put_object(**kwargs)
        waiting = self.after_put.get(str(kwargs["Key"]))
        if waiting:
            waiting.pop(0)()
        return out

    def get_object(self, **kwargs: object) -> Mapping[str, object]:
        key = str(kwargs["Key"])
        self.gets.append((str(kwargs["Bucket"]), key))
        if key in self.deny:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
        got = super().get_object(**kwargs)
        waiting = self.after_get.get(key)
        if waiting:
            waiting.pop(0)()
        return got


def config(**review: object) -> LedgerConfig:
    spec: dict[str, object] = {
        "shadow": False,
        "output_prefix": OUT,
        "reconciliation_prefix": "ops/recon/",
        "first_month": "2026-01",
    }
    spec.update(review)
    return settings(review=spec)


def month_end() -> dict[str, dict[str, object]]:
    """The ledger's lines at month end. The budgets differ from the config's on purpose."""
    return {
        "aws:Example Compute": {
            "provider": "aws",
            "label": "Example Compute",
            "day": "2026-02-28",
            "budget_usd": 30.0,
            "mtd_usd": 33.0,
        },
        "aws:Example Commitment": {
            "provider": "aws",
            "label": "Example Commitment",
            "day": "2026-02-28",
            "budget_usd": 3.0,
            "mtd_usd": 2.8,
        },
        "vendor_a": {
            "provider": "vendor_a",
            "label": "Vendor A",
            "day": "2026-02-28",
            "budget_usd": 25.0,
            "mtd_usd": 21.0,
        },
        "vendor_b": {
            "provider": "vendor_b",
            "label": "Vendor B",
            "day": "2026-02-28",
            "budget_usd": 5.0,
            "mtd_usd": 18.0,
            "credit_usd": 15.0,
            "paid_usd": 3.0,
        },
        "metered": {"provider": "metered", "label": "Metered", "day": "2026-02-28", "budget_usd": 8.0, "mtd_usd": None},
    }


def export_rows(invoice: list[str | None] | None) -> bytes:
    rows: list[dict[str, object]] = []
    for n in range(1, 29):
        for row in (
            cur_row(date(2026, 2, n), 1.2, "Example Compute"),
            cur_row(date(2026, 2, n), 0.1, "Example Commitment"),
        ):
            row["bill_billing_period_start_date"] = "2026-02-01T00:00:00Z"
            rows.append(row)
    if invoice is not None:
        for i, row in enumerate(rows):
            row["bill_invoice_id"] = invoice[i % len(invoice)]
    return parquet(rows)


def record(revision: str = "rev-1", compute: float = 33.6, lines: object = None) -> dict[str, object]:
    return {
        "schema_version": 1,
        "billing_period": "2026-02",
        "revision": revision,
        "export_last_modified": "2026-03-02T08:00:00+00:00",
        "export_rows": 56,
        "total": round(compute + 2.8, 2),
        "by_service": {"Example Compute": compute, "Example Commitment": 2.8},
        "by_usage": {"Example Compute": {"BoxUsage": compute - 0.6, "DataTransfer": 0.6}},
        "line_types": {"Usage": round(compute + 2.8, 2)},
        "days": [f"2026-02-{n:02d}" for n in range(1, 29)],
        "lines": month_end() if lines is None else lines,
        "lines_source": "ledger at month end",
    }


def publish(s3: S3, invoice: list[str | None] | None = None, **figures: Any) -> None:
    """A new export revision for February and the ledger's closed record of it, as the ledger publishes."""
    s3.add(CUR_BUCKET, f"{CUR_PREFIX}BILLING_PERIOD=2026-02/part-0.parquet", export_rows(invoice))
    s3.add(BUCKET, RECORD, record(revision=rv.export_revision(EXPORT.objects(s3, FEB)), **figures))


@pytest.fixture
def s3() -> S3:
    s = S3()
    publish(s)
    s.add(
        BUCKET,
        RECON,
        {
            "period": "2026-02",
            "as_of": "2026-03-02T09:00:00+00:00",
            "providers": {
                "vendor_a": {"status": "ok", "actual_final": 23.5},
                "vendor_b": {"status": "error", "note": "statement not yet issued"},
                "aws": {"status": "ok", "actual_final": 1.0},
            },
        },
    )
    return s


def close(s3: S3, now: datetime = ON_THE_3RD, month: date = FEB, **review: object) -> str | None:
    return rv.close(s3, EXPORT, config(**review), month, now)


def report(s3: S3, month: str = "2026-02", prefix: str = OUT) -> dict[str, Any]:
    return s3.json(f"{prefix}{month}.json")


# ----------------------------------------------------------------------------- finality


def test_an_export_without_invoice_ids_is_preliminary_and_names_why(s3: S3) -> None:
    assert close(s3) == "written PRELIMINARY"
    r = report(s3)
    assert r["status"] == "PRELIMINARY" and r["status_reason"] == "export carries no invoice id"


def test_an_invoice_id_on_every_row_is_final(s3: S3) -> None:
    publish(s3, ["INV-1"])
    assert close(s3) == "written FINAL"
    assert report(s3)["status"] == "FINAL"


def test_one_row_without_an_invoice_id_keeps_the_month_preliminary(s3: S3) -> None:
    publish(s3, ["INV-1", "INV-1", ""])
    close(s3)
    assert report(s3)["status"] == "PRELIMINARY"


def test_the_review_imports_no_aws_client_and_calls_no_invoicing(s3: S3, monkeypatch: pytest.MonkeyPatch) -> None:
    imported: list[str] = []
    real = rv.importlib.import_module

    def spy(name: str) -> ModuleType:
        imported.append(name)
        return real(name)

    monkeypatch.setattr(rv.importlib, "import_module", spy)
    close(s3)
    assert imported == ["pyarrow.parquet"]


# ----------------------------------------------------------------------------- figures


def test_grades_use_the_month_end_budgets_never_the_config(s3: S3) -> None:
    close(s3)
    lines = {ln["key"]: ln for ln in report(s3)["lines"]}
    assert config().aws.services["Example Compute"].monthly_budget_usd != 30.0
    assert lines["Example Compute"]["budget_usd"] == 30.0
    assert lines["Example Compute"]["pace"] == "over" and lines["Example Compute"]["over_usd"] == 3.6
    assert "BoxUsage" in lines["Example Compute"]["why"]
    assert report(s3)["aws"]["budget_usd"] == 33.0  # the AWS lines' month-end budgets


def test_a_final_bill_comes_from_the_reconciliation_otherwise_the_ledger_not_final(s3: S3) -> None:
    close(s3)
    r = report(s3)
    lines = {ln["key"]: ln for ln in r["lines"]}
    assert lines["vendor_a"]["actual_usd"] == 23.5 and lines["vendor_a"]["final"] is True
    assert lines["vendor_b"]["actual_usd"] == 3.0 and lines["vendor_b"]["final"] is False  # paid after credits
    assert (
        "not final" in lines["vendor_b"]["basis"] and "month-close reconciliation error" in lines["vendor_b"]["basis"]
    )
    assert "statement not yet issued" not in json.dumps(r)  # the provider's note text is never copied
    assert "aws" not in lines  # the reconciliation's own AWS row is not a provider line
    assert r["non_aws"]["not_collected"] == [
        {"key": "metered", "label": "Metered", "budget_usd": 8.0, "reason": "not in the month-close reconciliation"}
    ]
    assert r["totals"]["actual_usd"] == round(36.4 + 23.5 + 3.0, 2)


def test_a_zero_budget_provider_without_a_figure_is_not_collected() -> None:
    month_end: dict[str, rv.Doc] = {
        "zero-line": {"provider": "zero-line", "label": "Zero line", "budget_usd": 0.0, "mtd_usd": None},
        "ten-line": {"provider": "ten-line", "label": "Ten line", "budget_usd": 10.0, "mtd_usd": None},
        "no-budget": {"provider": "no-budget", "label": "No budget", "budget_usd": None, "mtd_usd": None},
    }

    lines, missing = rv.provider_lines(month_end, {}, None, {})

    assert lines == []
    assert [m["key"] for m in missing] == ["ten-line", "zero-line"]
    assert missing[1] == {
        "key": "zero-line",
        "label": "Zero line",
        "budget_usd": 0.0,
        "reason": "no month-close reconciliation",
    }


def test_an_unreadable_reconciliation_fails_and_the_stored_report_stays(s3: S3) -> None:
    close(s3)
    before = s3.objects[(BUCKET, f"{OUT}2026-02.json")]
    publish(s3, compute=40.0)
    s3.deny = {RECON}
    s3.puts.clear()
    with pytest.raises(ClientError):
        close(s3)
    assert s3.puts == [] and s3.objects[(BUCKET, f"{OUT}2026-02.json")] == before


def test_a_reconciliation_for_another_month_fails_the_run(s3: S3) -> None:
    s3.add(BUCKET, RECON, {"period": "2026-01", "providers": {}})
    with pytest.raises(ValueError, match="another month"):
        close(s3)
    assert s3.puts == []


# ----------------------------------------------------------------------------- reruns and restatement


def test_an_unchanged_rerun_writes_nothing(s3: S3) -> None:
    close(s3)
    s3.puts.clear()
    assert close(s3, ON_THE_3RD + timedelta(minutes=5)) == "unchanged PRELIMINARY"
    assert s3.puts == []


def old_job_report(
    status: str = "PRELIMINARY", aws_usd: float = 36.4, sent: object = None, export_total: float | None = None
) -> dict[str, object]:
    """The old job's shape (alpha-engine-config scripts/monthly_budget_review.py): invoice-based AWS fields,
    its Telegram record, and no export revision."""
    return {
        "schema_version": 1,
        "month": "2026-02",
        "month_name": "February 2026",
        "checked_at": "2026-03-03T13:30:00+00:00",
        "status": status,
        "status_reason": "the billing export matches AWS's invoiced $36.40 to the cent",
        "totals": {"actual_usd": 61.0, "budget_usd": 70.0, "pace": "under", "over_usd": -9.0, "over_pct": -0.1286},
        "aws": {
            "actual_usd": aws_usd,
            "budget_usd": 35.0,
            "invoiced_net_usd": aws_usd,
            "export_total_usd": aws_usd if export_total is None else export_total,
            "unattributed_usd": None if export_total is None else round(aws_usd - export_total, 2),
            "invoice_documents": [],
        },
        "lines": [],
        "over": [],
        "telegram": sent,
    }


def test_an_export_that_moved_since_its_record_is_not_reviewed(s3: S3) -> None:
    s3.add(CUR_BUCKET, f"{CUR_PREFIX}BILLING_PERIOD=2026-02/part-0.parquet", export_rows(["INV-1"]))
    with pytest.raises(rv.ExportMoved):
        close(s3)  # the totals are one revision's: the finality may not come from another
    assert s3.puts == []


def test_a_frozen_export_final_from_the_old_job_is_left_byte_for_byte(s3: S3) -> None:
    # The old job closed a frozen export on the invoiced net (40.10), above the export's lines (36.40).
    frozen = old_job_report("FINAL", aws_usd=40.1, export_total=36.4)
    keys = {f"{OUT}2026-02.json": json.dumps(frozen).encode(), f"{OUT}2026-02.md": b"# old", f"{OUT}latest.json": b"{}"}
    for key, body in keys.items():
        s3.add(BUCKET, key, body)
    before = {k: s3.objects[(BUCKET, k)] for k in keys}
    assert close(s3) == "kept"
    publish(s3)  # a new export revision, the same export total
    recon = s3.json(RECON)
    recon["as_of"] = "2026-03-04T09:00:00+00:00"
    s3.add(BUCKET, RECON, recon)
    assert close(s3, ON_THE_3RD + timedelta(days=1)) == "kept"
    assert s3.puts == [] and {k: s3.objects[(BUCKET, k)] for k in keys} == before


def test_a_stored_final_whose_aws_figure_changed_is_restated(s3: S3) -> None:
    s3.add(BUCKET, f"{OUT}2026-02.json", old_job_report("FINAL", aws_usd=30.0))
    assert close(s3) == "written PRELIMINARY"
    r = report(s3)
    assert r["restated"] == {"from": 30.0, "at": r["checked_at"]}
    s3.puts.clear()
    assert close(s3, ON_THE_3RD + timedelta(minutes=5)) == "unchanged PRELIMINARY"
    assert s3.puts == []


def test_a_final_the_old_job_writes_during_the_run_is_never_overwritten(s3: S3) -> None:
    s3.add(BUCKET, f"{OUT}2026-02.json", old_job_report())
    key = f"{OUT}2026-02.json"
    final = old_job_report("FINAL", export_total=36.4, sent={"sent_at": "2026-03-05T13:30:05+00:00"})
    s3.after_get[key] = [lambda: s3.add(BUCKET, key, final)]  # right after this run's read
    with pytest.raises(rv.Changed):
        close(s3)
    assert s3.puts == []  # neither the document nor the index was written
    before = s3.objects[(BUCKET, key)]
    assert close(s3) == "kept"  # the next run starts over and keeps the old job's FINAL
    assert s3.puts == [] and s3.objects[(BUCKET, key)] == before


def test_the_old_jobs_whole_set_stands_when_it_writes_after_our_report(s3: S3) -> None:
    key, md, index = f"{OUT}2026-02.json", f"{OUT}2026-02.md", f"{OUT}latest.json"
    s3.add(BUCKET, key, old_job_report())
    s3.add(BUCKET, md, b"# the old job's preliminary document")
    s3.add(BUCKET, index, {"months": [{"month": "2026-02", "status": "PRELIMINARY"}]})
    final = old_job_report("FINAL", export_total=36.4, sent={"sent_at": "2026-03-05T13:30:05+00:00"})

    def old_job_writes() -> None:  # its JSON, document and index, right after our JSON put
        s3.add(BUCKET, key, final)
        s3.add(BUCKET, md, b"# the old job's final document")
        s3.add(BUCKET, index, {"months": [{"month": "2026-02", "status": "FINAL"}]})

    s3.after_put[key] = [old_job_writes]
    with pytest.raises(rv.Changed):
        close(s3)
    assert s3.puts == [key]  # our document and index were never written
    theirs = {k: s3.objects[(BUCKET, k)] for k in (key, md, index)}
    assert json.loads(theirs[key][0])["status"] == "FINAL" and theirs[md][0] == b"# the old job's final document"
    s3.puts.clear()
    assert close(s3) == "kept"
    assert s3.puts == [] and {k: s3.objects[(BUCKET, k)] for k in (key, md, index)} == theirs


JSON_KEY, MD_KEY, INDEX_KEY = f"{OUT}2026-02.json", f"{OUT}2026-02.md", f"{OUT}latest.json"
#: Every point at which another writer can land inside one run: after each of our reads, after each of our writes.
INTERLEAVES = [
    ("get", INDEX_KEY),
    ("get", MD_KEY),
    ("get", JSON_KEY),
    ("put", JSON_KEY),
    ("put", MD_KEY),
    ("put", INDEX_KEY),
]


def old_job_set(s3: S3) -> dict[str, bytes]:
    """The old job's FINAL, written as it writes: the JSON, then the document, then the index."""
    final = old_job_report("FINAL", export_total=36.4, sent={"sent_at": "2026-03-05T13:30:05+00:00"})
    bodies = {
        JSON_KEY: json.dumps(final).encode(),
        MD_KEY: b"# the old job's final document",
        INDEX_KEY: json.dumps({"months": [{"month": "2026-02", "status": "FINAL"}]}).encode(),
    }
    for key, body in bodies.items():
        s3.add(BUCKET, key, body)
    return bodies


def interleave(s3: S3, at: tuple[str, str]) -> dict[str, bytes]:
    """Run one review with the old job writing its whole set at ``at``; it writes after the run if ``at``
    never comes. Returns the old job's set."""
    written: dict[str, bytes] = {}
    hooks = s3.after_get if at[0] == "get" else s3.after_put
    hooks[at[1]] = [lambda: written.update(old_job_set(s3))]
    try:
        close(s3, ON_THE_3RD + timedelta(hours=8))
    except rv.Changed:
        pass
    hooks.pop(at[1], None)
    return written or old_job_set(s3)


def assert_one_whole_set(s3: S3, theirs: dict[str, bytes]) -> None:
    assert {k: s3.objects[(BUCKET, k)][0] for k in theirs} == theirs  # the old job's whole set, byte for byte
    s3.puts.clear()
    assert close(s3, ON_THE_3RD + timedelta(hours=9)) == "kept"
    assert s3.puts == []


@pytest.mark.parametrize("at", INTERLEAVES)
def test_the_old_job_landing_anywhere_in_a_restoring_run_leaves_its_whole_set(s3: S3, at: tuple[str, str]) -> None:
    s3.add(BUCKET, JSON_KEY, old_job_report())  # the old job's PRELIMINARY: this run restores ours over it
    s3.add(BUCKET, MD_KEY, b"# the old job's preliminary document")
    s3.add(BUCKET, INDEX_KEY, {"months": [{"month": "2026-02", "status": "PRELIMINARY"}]})
    assert_one_whole_set(s3, interleave(s3, at))


@pytest.mark.parametrize("at", INTERLEAVES)
def test_the_old_job_landing_anywhere_in_a_repairing_run_leaves_its_whole_set(s3: S3, at: tuple[str, str]) -> None:
    close(s3)  # ours, then a document and an index left behind by a run that died after the JSON
    s3.add(BUCKET, MD_KEY, b"# stale")
    s3.add(BUCKET, INDEX_KEY, {"months": []})
    assert_one_whole_set(s3, interleave(s3, at))


def test_a_run_that_died_after_the_report_writes_only_the_rest_next_time(s3: S3) -> None:
    s3.fail_put = {f"{OUT}2026-02.md"}
    with pytest.raises(RuntimeError):
        close(s3)
    assert s3.puts == [f"{OUT}2026-02.json"]
    s3.fail_put = set()
    s3.puts.clear()
    assert close(s3, ON_THE_3RD + timedelta(minutes=5)) == "document and index written PRELIMINARY"
    assert s3.puts == [f"{OUT}2026-02.md", f"{OUT}latest.json"]
    s3.puts.clear()
    assert close(s3, ON_THE_3RD + timedelta(minutes=10)) == "unchanged PRELIMINARY"
    assert s3.puts == []


def test_a_report_another_writer_put_over_is_restored_on_the_next_run(s3: S3) -> None:
    close(s3)
    ours = {k: s3.objects[(BUCKET, f"{OUT}{k}")][0] for k in ("2026-02.json", "2026-02.md", "latest.json")}
    # The old job's shape (alpha-engine-config scripts/monthly_budget_review.py): invoice-based AWS fields,
    # its Telegram record, and no export revision.
    sent = {"sent_at": "2026-03-03T13:30:05+00:00", "status": "PRELIMINARY", "total_usd": 61.0, "aws_usd": 36.4}
    old_job = {
        "schema_version": 1,
        "month": "2026-02",
        "month_name": "February 2026",
        "checked_at": "2026-03-03T13:30:00+00:00",
        "status": "PRELIMINARY",
        "status_reason": "the billing export ($36.40) does not match the invoiced $4.10 yet",
        "totals": {"actual_usd": 61.0, "budget_usd": 70.0, "pace": "under", "over_usd": -9.0, "over_pct": -0.1286},
        "aws": {"actual_usd": 36.4, "budget_usd": 35.0, "invoiced_net_usd": 4.1, "invoice_documents": []},
        "lines": [],
        "over": [],
        "telegram": sent,
    }
    row = {"month": "2026-02", "month_name": "February 2026", "status": "PRELIMINARY", "checked_at": "x"}
    s3.add(BUCKET, f"{OUT}2026-02.json", old_job)
    s3.add(BUCKET, f"{OUT}2026-02.md", b"# the old job's document")
    s3.add(BUCKET, f"{OUT}latest.json", {"months": [row]})
    s3.puts.clear()
    assert close(s3, ON_THE_3RD + timedelta(hours=8)) == "written PRELIMINARY"
    assert s3.puts == [f"{OUT}2026-02.json", f"{OUT}2026-02.md", f"{OUT}latest.json"]  # the conditional JSON first
    restored = report(s3)
    assert "invoiced_net_usd" not in restored["aws"] and restored["status_reason"] == "export carries no invoice id"
    assert restored["telegram"] == sent  # so the old job does not send February again on the 5th
    assert s3.objects[(BUCKET, f"{OUT}2026-02.md")][0] == ours["2026-02.md"].replace(b"06:00:00", b"14:00:00")
    s3.puts.clear()
    assert close(s3, ON_THE_3RD + timedelta(hours=9)) == "unchanged PRELIMINARY"  # the carried key is not compared
    assert s3.puts == []


def test_a_preliminary_month_is_reviewed_again_and_becomes_final(s3: S3) -> None:
    close(s3)
    publish(s3, ["INV-1"])
    assert close(s3, datetime(2026, 4, 3, 6, 0, tzinfo=UTC)) == "written FINAL"
    assert report(s3)["status"] == "FINAL" and "restated" not in report(s3)


def test_a_final_month_whose_export_changes_is_restated(s3: S3) -> None:
    publish(s3, ["INV-1"])
    close(s3)
    s3.puts.clear()
    assert close(s3, ON_THE_3RD + timedelta(hours=1)) == "kept"  # the same export total
    assert s3.puts == []
    publish(s3, ["INV-1"])
    assert close(s3, ON_THE_3RD + timedelta(hours=2)) == "kept"  # a new revision, the same export total
    assert s3.puts == [] and "restated" not in report(s3)
    publish(s3, ["INV-1"], compute=35.0)
    close(s3, ON_THE_3RD + timedelta(days=1))
    r = report(s3)
    assert r["restated"] == {"from": 36.4, "at": r["checked_at"]} and r["aws"]["actual_usd"] == 37.8
    assert "Restated 2026-03-04: AWS was $36.40." in s3.objects[(BUCKET, f"{OUT}2026-02.md")][0].decode()


# ----------------------------------------------------------------------------- when


def test_a_final_month_is_kept_without_reading_the_export_or_the_reconciliation(s3: S3) -> None:
    publish(s3, ["INV-1"])
    close(s3)
    before = s3.objects[(BUCKET, f"{OUT}2026-02.json")]
    recon = s3.json(RECON)
    recon["as_of"] = "2026-03-04T09:00:00+00:00"
    recon["providers"]["vendor_b"] = {"status": "ok", "actual_final": 3.25}
    s3.add(BUCKET, RECON, recon)
    s3.gets.clear()
    s3.puts.clear()
    assert close(s3, ON_THE_3RD + timedelta(days=1)) == "kept"  # a FINAL month needs no evidence of ours
    assert (BUCKET, RECORD) in s3.gets
    assert not any(bucket == CUR_BUCKET for bucket, _ in s3.gets)  # no export file read
    assert (BUCKET, RECON) not in s3.gets
    assert s3.puts == [] and s3.objects[(BUCKET, f"{OUT}2026-02.json")] == before


def test_nothing_happens_before_not_before_day(s3: S3) -> None:
    assert close(s3, datetime(2026, 3, 2, 23, 59, tzinfo=UTC)) is None
    assert s3.puts == []
    assert close(s3, datetime(2026, 3, 1, 12, 0, tzinfo=UTC), not_before_day=1) == "written PRELIMINARY"


def test_the_month_just_closed_needs_its_month_end_lines(s3: S3) -> None:
    s3.add(BUCKET, RECORD, record(lines={}))
    with pytest.raises(rv.NotReviewable):
        close(s3)
    s3.objects.pop((BUCKET, RECORD))
    with pytest.raises(rv.NotReviewable):
        close(s3)
    assert s3.puts == []


def test_the_month_before_without_month_end_lines_is_skipped_and_its_report_stands(s3: S3) -> None:
    s3.add(
        BUCKET,
        "ops/checks/ledger/shadow/monthly/2026-01.json",
        {**record(), "billing_period": "2026-01", "lines": None},
    )
    s3.add(BUCKET, f"{OUT}2026-01.json", {"month": "2026-01", "from": "the old job"})
    assert close(s3, month=JAN) == "skipped: no month-end lines"
    assert s3.puts == []


# ----------------------------------------------------------------------------- outputs and fences


def test_index_rows_carry_exactly_the_console_fields_and_only_the_md_is_a_report(s3: S3) -> None:
    close(s3)
    index = s3.json(f"{OUT}latest.json")
    assert [set(row) for row in index["months"]] == [CONSOLE_FIELDS]
    assert index["months"][0]["report_key"] == f"{OUT}2026-02.md"
    assert [k for k in s3.puts if CONSOLE_REPORT.match(k)] == [f"{OUT}2026-02.md"]


def test_a_live_review_beside_a_shadow_ledger_writes_only_the_review_keys(s3: S3) -> None:
    assert config().shadow is True
    close(s3)
    assert sorted(s3.puts) == sorted(f"{OUT}{k}" for k in ("2026-02.json", "2026-02.md", "latest.json"))


def test_a_shadow_review_writes_only_under_shadow(s3: S3) -> None:
    close(s3, shadow=True)
    assert s3.puts and all(k.startswith(f"{OUT}shadow/") for k in s3.puts)
    assert s3.json(f"{OUT}shadow/latest.json")["months"][0]["report_key"] == f"{OUT}shadow/2026-02.md"


@pytest.mark.parametrize("prefix", ["ops/checks/ledger/", "ops/checks/ledger/review/", "ops/checks/"])
def test_a_review_prefix_that_overlaps_the_ledger_is_refused_at_load(prefix: str) -> None:
    with pytest.raises(ValidationError, match="overlaps the ledger"):
        config(output_prefix=prefix)


def test_first_month_is_required_and_earlier_months_are_skipped_quietly(s3: S3) -> None:
    with pytest.raises(ValidationError):
        settings(review={"shadow": False, "output_prefix": OUT, "reconciliation_prefix": "ops/recon/"})
    s3.deny = {"ops/checks/ledger/shadow/monthly/2026-01.json"}  # nothing is even read
    assert close(s3, month=JAN, first_month="2026-02") is None
    assert close(s3, first_month="2026-02") == "written PRELIMINARY"


def test_a_write_outside_the_review_prefix_is_refused(s3: S3) -> None:
    with pytest.raises(rv.OutsideReviewPrefix):
        rv._Writer(s3, BUCKET, OUT).put("ops/elsewhere.json", "{}", "application/json")  # pyright: ignore[reportPrivateUsage]
    assert s3.puts == []


# ----------------------------------------------------------------------------- inside the ledger's run


def test_without_a_review_the_run_is_unchanged(tmp_path: Path) -> None:
    s = S3()
    seed(s)
    summary = run(
        Ledger(settings(), s, tmp_path, FakeDb().connect, clock=lambda: datetime(2026, 3, 20, 0, 2, tzinfo=UTC))
    )
    assert summary["reviewed"] == [] and summary["errors"] == []
    assert all(k.startswith("ops/checks/ledger/shadow/") for k in s.puts)


def test_the_run_reviews_the_closed_month_after_its_record(tmp_path: Path) -> None:
    s = S3()
    seed(s)
    s.add(CUR_BUCKET, f"{CUR_PREFIX}BILLING_PERIOD=2026-02/part-0.parquet", export_rows(None))
    s.add(BUCKET, RECORD, record(revision="stale"))  # the record is republished and keeps its month-end lines
    lg = Ledger(config(), s, tmp_path, FakeDb().connect, clock=lambda: datetime(2026, 3, 20, 0, 2, tzinfo=UTC))
    summary = run(lg)
    assert summary["errors"] == []
    assert summary["closed"] == ["2026-02"] and summary["reviewed"] == [
        "2026-02 written PRELIMINARY",
        "2026-01 skipped: no closed record",
    ]
    assert report(s)["aws"]["export_revision"] == s.json(RECORD)["revision"] != "stale"


def test_a_failed_review_fails_the_run_by_type_only(tmp_path: Path) -> None:
    s = S3()
    seed(s)
    s.add(CUR_BUCKET, f"{CUR_PREFIX}BILLING_PERIOD=2026-02/part-0.parquet", export_rows(None))
    lg = Ledger(config(), s, tmp_path, FakeDb().connect, clock=lambda: datetime(2026, 3, 20, 0, 2, tzinfo=UTC))
    summary = run(lg)  # a fresh ledger did not hold February at its end
    assert summary["errors"] == ["review 2026-02: NotReviewable"]
    assert "ops/checks/ledger/shadow/table.json" in s.puts and not any(k.startswith(OUT) for k in s.puts)
    assert json.dumps(summary).count("NotReviewable") == 1
