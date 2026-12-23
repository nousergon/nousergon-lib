"""nousergon_lib.costs.monthly_review. Every figure, name and key here is invented."""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from nousergon_lib.costs import monthly_review as mr

NOW = datetime(2027, 1, 3, 13, 30, tzinfo=timezone.utc)
CONFIG = mr.ReviewConfig(
    bucket="example-bucket",
    ledger_prefix="ledger/",
    reconciliation_prefix="bills/",
    output_prefix="reports/",
    estimate_key="snapshots/{day}.json",
    region="example-region-1",
    frozen_export_gap_usd=1.0,
)
#: The fields the console's monthly-review rows read from latest.json `months[]`, and their state values.
CONSOLE_ROW_FIELDS = {"month", "month_name", "status", "pace", "actual_usd", "budget_usd", "over_usd", "over_pct",
                      "aws_usd", "aws_budget_usd", "over_lines", "verdicts", "report_key", "checked_at", "grade"}
CONSOLE_STATES = {"under", "over", "closed"}
#: The console's monthly-report documents: `<output_prefix>YYYY-MM.md` and nothing else beside it.
CONSOLE_REPORT_KEY = re.compile(r"^reports/(?P<month>\d{4}-\d{2})\.md$")


class NoSuchKey(Exception):
    pass


class Body:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def read(self) -> bytes:
        return self.data


class FakeS3:
    def __init__(self, objects: dict[str, object]) -> None:
        self.objects = {k: json.dumps(v).encode() for k, v in objects.items()}
        self.puts: list[str] = []

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Body]:  # noqa: N803
        assert Bucket == "example-bucket"
        if Key not in self.objects:
            raise NoSuchKey(Key)
        return {"Body": Body(self.objects[Key])}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:  # noqa: N803
        self.objects[Key] = Body
        self.puts.append(Key)

    def doc(self, key: str) -> dict[str, object]:
        return json.loads(self.objects[key])


def ledger_month(month: str = "2026-12", **over: object) -> dict[str, object]:
    record: dict[str, object] = {
        "schema_version": 1, "billing_period": month, "revision": "r1",
        "export_last_modified": "2027-01-02T00:00:00+00:00", "export_rows": 12, "total": 45.0,
        "by_service": {"Example Compute": 30.0, "Example Storage": 12.5, "Tax": 2.5},
        "by_usage": {"Example Compute": {"BoxUsage": 30.0}, "Example Storage": {"Requests": 12.5}},
        "line_types": {"Usage": 42.5, "Tax": 2.5}, "days": [f"{month}-01", f"{month}-02"],
        "by_service_day": {}, "by_usage_day": {},
    }
    record.update(over)
    return record


def table(period: str = "2027-01", **budgets: float | None) -> dict[str, object]:
    lines = {"aws:Example Compute": 40.0, "aws:Example Storage": 10.0, "aws:Tax": 3.0,
             "vendor_a": 20.0, "vendor_b": 5.0, **budgets}
    rows = [{"line_id": "total", "service": "All", "provider": "all", "budget_usd": 999.0}]
    rows += [{"line_id": k, "service": k.removeprefix("aws:").replace("vendor_", "Vendor "),
              "provider": "aws" if k.startswith("aws:") else k, "billing_period": period, "budget_usd": v}
             for k, v in lines.items()]
    return {"billing_period": period, "generated_utc": "2027-01-03T00:00:00+00:00", "rows": rows,
            "aws": {"budget_usd": 53.0}}


def recon(**providers: object) -> dict[str, object]:
    return {"period": "2026-12", "as_of": "2027-01-02T03:00:00+00:00",
            "providers": providers or {"vendor_a": {"status": "ok", "actual_final": 18.0},
                                       "aws": {"status": "ok", "actual_final": 1.0}}}


def snapshot() -> dict[str, object]:
    return {"expenses_as_of": "2026-12-31T12:00:00+00:00",
            "providers": [{"key": "vendor_a", "mtd_usd": 17.0}, {"key": "vendor_b", "mtd_usd": 6.0}]}


def world(**over: object) -> FakeS3:
    objects: dict[str, object] = {
        "ledger/monthly/2026-12.json": ledger_month(),
        "ledger/table.json": table(),
        "bills/2026-12.json": recon(),
        "snapshots/2026-12-31.json": snapshot(),
    }
    objects.update(over)
    return FakeS3({k: v for k, v in objects.items() if v is not None})


def invoice(total: float, issued: str = "2027-01-01", kind: str = "INVOICE", ident: str = "INV-1") -> dict[str, object]:
    return {"InvoiceId": ident, "InvoiceType": kind, "IssuedDate": datetime.fromisoformat(issued + "T00:00:00+00:00"),
            "BaseCurrencyAmount": {"TotalAmount": str(total), "CurrencyCode": "USD"}}


def invoices(by_month: dict[str, list[dict[str, object]] | None] | None = None) -> mr.Invoices:
    table_ = {"2026-12": [invoice(45.0)]} if by_month is None else by_month

    def read(month: date) -> tuple[list[dict[str, object]] | None, str | None]:
        found = table_.get(f"{month:%Y-%m}", [])
        return (None, "AccessDeniedException") if found is None else (found, None)

    return read


def run(s3: FakeS3, inv: mr.Invoices | None = None, *, month: date | None = None, now: datetime = NOW,
        publish: bool = True, code: int = 0) -> list[dict[str, object]]:
    logged: list[dict[str, object]] = []
    got = mr.run(s3, inv or invoices(), CONFIG, month=month, now=now, publish=publish,
                 log=lambda step, **fields: logged.append({"step": step, **fields}))
    assert got == code
    return logged


def report(s3: FakeS3, month: str = "2026-12") -> dict[str, object]:
    return s3.doc(f"reports/{month}.json")


def line(doc: dict[str, object], key: str) -> dict[str, object]:
    return next(r for r in doc["lines"] if r["key"] == key)  # type: ignore[union-attr]


# ── which month ────────────────────────────────────────────────────────────


def test_default_month_is_the_previous_calendar_month_across_a_year_end() -> None:
    s3 = world()
    run(s3)
    assert report(s3)["month"] == "2026-12"
    assert s3.doc("reports/latest.json")["latest_month"] == "2026-12"


def test_ledger_record_for_another_month_fails_the_run() -> None:
    s3 = world(**{"ledger/monthly/2026-12.json": ledger_month("2026-11")})
    with pytest.raises(ValueError, match="another contract"):
        run(s3)
    assert s3.puts == []


def test_missing_ledger_record_fails_through_main(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    s3 = world(**{"ledger/monthly/2026-12.json": None})
    code = mr.main(["--config", str(_config_file(tmp_path)), "--month", "2026-12", "--publish"],
                   client=_clients(s3, []))
    assert code == 1
    failed = [json.loads(x) for x in capsys.readouterr().out.splitlines() if '"failed"' in x]
    assert failed and failed[0]["error"] == "Missing" and failed[0]["key"] == "ledger/monthly/2026-12.json"
    assert s3.puts == []


# ── budgets ────────────────────────────────────────────────────────────────


def test_line_without_a_budget_is_marked_unbudgeted_not_under() -> None:
    s3 = world(**{"ledger/table.json": table(**{"aws:Example Storage": None})})
    run(s3)
    storage = line(report(s3), "Example Storage")
    assert storage["budget_usd"] is None and storage["pace"] == "unbudgeted"
    assert "| Example Storage | $12.50 | n/a | no budget |" in s3.objects["reports/2026-12.md"].decode()


def test_budgets_of_another_period_are_named_in_the_basis() -> None:
    s3 = world()
    run(s3)
    basis = str(report(s3)["budgets_basis"])
    assert "billing period 2027-01" in basis and "in force when the review ran" in basis


def test_over_line_is_listed_with_why_and_tax_is_derived() -> None:
    s3 = world(**{"ledger/table.json": table(**{"aws:Example Storage": 10.0, "aws:Tax": 2.0})})
    run(s3)
    doc = report(s3)
    assert doc["over"] == ["Example Storage", "vendor_b", "Tax"]
    assert line(doc, "Tax")["verdict"] == "derived"
    assert "Top meters: Requests $12.50" in str(line(doc, "Example Storage")["why"])


# ── other providers ────────────────────────────────────────────────────────


def test_final_bill_is_used_and_aws_row_of_the_reconciliation_is_not() -> None:
    s3 = world()
    run(s3)
    doc = report(s3)
    vendor_a = line(doc, "vendor_a")
    assert vendor_a["actual_usd"] == 18.0 and vendor_a["final"] and vendor_a["source"] == "reconciliation"
    assert doc["aws"]["actual_usd"] == 45.0  # type: ignore[index]
    assert doc["totals"]["actual_usd"] == 45.0 + 18.0 + 6.0  # type: ignore[index]


def test_absent_reconciliation_falls_back_to_the_estimate_and_says_why() -> None:
    s3 = world(**{"bills/2026-12.json": None})
    run(s3)
    vendor_a = line(report(s3), "vendor_a")
    assert vendor_a["actual_usd"] == 17.0 and not vendor_a["final"]
    assert "estimate" in str(vendor_a["basis"]) and "no month-close reconciliation" in str(vendor_a["basis"])
    assert report(s3)["non_aws"]["estimates"] == ["vendor_a", "vendor_b"]  # type: ignore[index]


def test_failed_reconciliation_row_is_an_estimate_naming_the_failure() -> None:
    s3 = world(**{"bills/2026-12.json": recon(vendor_a={"status": "error", "note": "timeout"})})
    run(s3)
    assert "month-close reconciliation error: timeout" in str(line(report(s3), "vendor_a")["basis"])


def test_budgeted_line_without_any_figure_is_listed_not_totalled() -> None:
    s3 = world(**{"ledger/table.json": table(vendor_c=7.0)})
    run(s3)
    doc = report(s3)
    assert [c["key"] for c in doc["non_aws"]["not_collected"]] == ["vendor_c"]  # type: ignore[index]
    assert doc["totals"]["budget_usd"] == 53.0 + 20.0 + 5.0  # type: ignore[index]


# ── finality ───────────────────────────────────────────────────────────────


def test_final_only_when_the_export_matches_the_invoiced_net_to_the_cent() -> None:
    s3 = world()
    run(s3)
    assert report(s3)["status"] == mr.FINAL
    s3 = world()
    run(s3, invoices({"2026-12": [invoice(46.0)]}))
    assert report(s3)["status"] == mr.PRELIMINARY
    assert "still restating" in str(report(s3)["status_reason"])


def test_credit_memo_nets_against_the_invoice() -> None:
    s3 = world()
    run(s3, invoices({"2026-12": [invoice(50.0), invoice(5.0, "2027-01-02", "CREDIT_MEMO", "CM-1")]}))
    assert report(s3)["status"] == mr.FINAL
    assert report(s3)["aws"]["invoiced_net_usd"] == 45.0  # type: ignore[index]


def test_unreadable_invoices_are_never_final_and_fail_the_run() -> None:
    s3 = world()
    run(s3, invoices({"2026-12": None}), code=1)
    doc = report(s3)
    assert doc["status"] == mr.PRELIMINARY and doc["aws"]["invoice_error"] == "AccessDeniedException"  # type: ignore[index]


def test_unreadable_source_never_overwrites_a_stored_report() -> None:
    s3 = world()
    run(s3)
    before = dict(s3.objects)
    s3.puts.clear()
    logged = run(s3, invoices({"2026-12": None}), now=datetime(2027, 1, 5, 13, 30, tzinfo=timezone.utc), code=1)
    assert s3.puts == [] and s3.objects == before and report(s3)["status"] == mr.FINAL
    assert [x["unreadable"] for x in logged if x["step"] == "write"] == [["invoices"]]


def test_frozen_export_closes_on_the_invoice_and_reports_the_gap() -> None:
    s3 = world(**{"ledger/monthly/2026-12.json": ledger_month(export_last_modified="2026-12-31T00:00:00+00:00")})
    run(s3, invoices({"2026-12": [invoice(45.4)]}))
    doc = report(s3)
    assert doc["status"] == mr.FINAL and doc["aws"]["actual_usd"] == 45.4  # type: ignore[index]
    assert doc["aws"]["unattributed_usd"] == 0.4  # type: ignore[index]


# ── idempotence and restatement ────────────────────────────────────────────


def test_rerun_with_the_same_figures_writes_nothing() -> None:
    s3 = world()
    run(s3)
    first = dict(s3.objects)
    s3.puts.clear()
    logged = run(s3, now=datetime(2027, 1, 5, 13, 30, tzinfo=timezone.utc))
    assert s3.puts == [] and s3.objects == first
    assert [x["outcome"] for x in logged if x["step"] == "write"] == ["unchanged"]


def test_rerun_with_a_changed_figure_rewrites_the_report() -> None:
    s3 = world()
    run(s3, invoices({"2026-12": [invoice(46.0)]}))
    assert report(s3)["status"] == mr.PRELIMINARY
    run(s3, now=datetime(2027, 1, 5, 13, 30, tzinfo=timezone.utc))
    assert report(s3)["status"] == mr.FINAL
    assert s3.doc("reports/latest.json")["months"][0]["status"] == mr.FINAL  # type: ignore[index]


def test_final_previous_month_is_restated_when_aws_issues_another_document() -> None:
    s3 = world(**{"ledger/monthly/2026-11.json": ledger_month("2026-11")})
    run(s3, invoices({"2026-11": [invoice(45.0, "2026-12-01")]}), month=date(2026, 11, 1))
    assert report(s3, "2026-11")["status"] == mr.FINAL
    restated = invoices({"2026-11": [invoice(45.0, "2026-12-01"), invoice(5.0, "2026-12-20", "CREDIT_MEMO", "CM")],
                         "2026-12": [invoice(45.0)]})
    run(s3, restated)
    nov = report(s3, "2026-11")
    assert nov["restated"]["was_aws_usd"] == 45.0  # type: ignore[index]
    assert nov["aws"]["invoiced_net_usd"] == 40.0 and nov["status"] == mr.PRELIMINARY  # type: ignore[index]
    assert "Restated" in s3.objects["reports/2026-11.md"].decode()
    s3.puts.clear()
    run(s3, restated, now=datetime(2027, 1, 5, 13, 30, tzinfo=timezone.utc))
    assert s3.puts == []


def test_backfill_of_an_older_month_never_takes_the_live_grade() -> None:
    s3 = world(**{"ledger/monthly/2026-11.json": ledger_month("2026-11")})
    run(s3)
    run(s3, month=date(2026, 11, 1))
    index = s3.doc("reports/latest.json")
    assert index["latest_month"] == "2026-12"
    assert [(m["month"], m["grade"]) for m in index["months"]] == [("2026-12", "under"), ("2026-11", "closed")]  # type: ignore[index, union-attr]


# ── what the console reads ─────────────────────────────────────────────────


def test_outputs_have_the_keys_and_fields_the_console_reads() -> None:
    s3 = world()
    run(s3)
    index = s3.doc("reports/latest.json")
    assert set(index) == {"schema_version", "checked_at", "latest_month", "months"}
    for row in index["months"]:  # type: ignore[union-attr]
        assert set(row) == CONSOLE_ROW_FIELDS  # type: ignore[arg-type]
        assert row["grade"] in CONSOLE_STATES  # type: ignore[index]
        assert CONSOLE_REPORT_KEY.match(row["report_key"])  # type: ignore[index, arg-type]
    written = sorted(s3.puts)
    assert written == ["reports/2026-12.json", "reports/2026-12.md", "reports/latest.json"]
    assert [k for k in written if CONSOLE_REPORT_KEY.match(k)] == ["reports/2026-12.md"]
    assert s3.objects["reports/2026-12.md"].decode().startswith("# Budget review \u2014 December 2026")


def test_dry_run_writes_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    s3 = world()
    run(s3, publish=False)
    assert s3.puts == []
    assert "# Budget review" in capsys.readouterr().out


def _config_file(tmp_path: Path) -> Path:
    path = tmp_path / "review.yaml"
    path.write_text(json.dumps(CONFIG.model_dump()), encoding="utf-8")
    return path


class _Sts:
    def get_caller_identity(self) -> dict[str, str]:
        return {"Account": "000000000000"}


class _Invoicing:
    def list_invoice_summaries(self, **kwargs: object) -> dict[str, object]:
        return {"InvoiceSummaries": [invoice(45.0)]}


def _clients(s3: FakeS3, asked: list[str]):  # noqa: ANN202
    def client(name: str, **_: object) -> object:
        asked.append(name)
        return {"s3": s3, "sts": _Sts(), "invoicing": _Invoicing()}[name]

    return client


def test_never_calls_cost_explorer(tmp_path: Path) -> None:
    s3 = world()
    asked: list[str] = []
    code = mr.main(["--config", str(_config_file(tmp_path)), "--month", "2026-12", "--publish"],
                   client=_clients(s3, asked))
    assert code == 0 and set(asked) <= {"s3", "sts", "invoicing"}
    assert report(s3)["status"] == mr.FINAL


def test_preliminary_previous_month_is_reviewed_again_and_closes_without_a_person() -> None:
    s3 = world(**{"ledger/monthly/2026-11.json": ledger_month("2026-11")})
    run(s3, invoices({"2026-11": []}), month=date(2026, 11, 1))
    assert report(s3, "2026-11")["status"] == mr.PRELIMINARY
    run(s3, invoices({"2026-11": [invoice(45.0, "2026-12-01")], "2026-12": [invoice(45.0)]}))
    nov = report(s3, "2026-11")
    assert nov["status"] == mr.FINAL and "restated" not in nov


def test_previous_month_that_cannot_be_read_again_still_reviews_this_month_but_fails_the_run() -> None:
    s3 = world()
    s3.objects["reports/2026-11.json"] = json.dumps({"month": "2026-11", "status": mr.PRELIMINARY}).encode()
    logged = run(s3, code=1)
    assert report(s3)["status"] == mr.FINAL
    assert any(x["step"] == "restatement" and x["outcome"] == "error" for x in logged)


def test_final_previous_month_with_unreadable_invoices_keeps_its_report_and_fails_the_run() -> None:
    s3 = world(**{"ledger/monthly/2026-11.json": ledger_month("2026-11")})
    run(s3, invoices({"2026-11": [invoice(45.0, "2026-12-01")]}), month=date(2026, 11, 1))
    stored = s3.objects["reports/2026-11.json"]
    logged = run(s3, invoices({"2026-11": None, "2026-12": [invoice(45.0)]}), code=1)
    assert s3.objects["reports/2026-11.json"] == stored and report(s3)["status"] == mr.FINAL
    assert any(x["step"] == "restatement" and x["outcome"] == "error" for x in logged)


def test_unreadable_previous_month_invoices_keep_the_stored_report_and_fail_the_run() -> None:
    s3 = world()
    run(s3)
    stored = s3.objects["reports/2026-12.json"]
    s3.puts.clear()
    logged = run(s3, invoices({"2026-11": None, "2026-12": [invoice(45.0)]}), month=date(2026, 12, 1), code=1)
    assert s3.objects["reports/2026-12.json"] == stored and s3.puts == []
    assert any(x["step"] == "write" and x["outcome"] == "kept the stored report" for x in logged)


def test_restated_previous_month_is_what_this_month_is_compared_against() -> None:
    s3 = world(**{"ledger/monthly/2026-11.json": ledger_month("2026-11")})
    run(s3, invoices({"2026-11": [invoice(45.0, "2026-12-01")]}), month=date(2026, 11, 1))
    s3.objects["ledger/monthly/2026-11.json"] = json.dumps(ledger_month(
        "2026-11", total=40.0, by_service={"Example Compute": 25.0, "Example Storage": 12.5, "Tax": 2.5})).encode()
    run(s3, invoices({"2026-11": [invoice(45.0, "2026-12-01"), invoice(5.0, "2026-12-20", "CREDIT_MEMO", "CM")],
                      "2026-12": [invoice(45.0)]}))
    nov, dec = report(s3, "2026-11"), report(s3)
    assert "restated" in nov and nov["aws"]["actual_usd"] == 40.0  # type: ignore[index]
    assert dec["prior_month"]["aws_usd"] == nov["aws"]["actual_usd"]  # type: ignore[index]


def test_restatement_that_cannot_be_written_is_not_this_month_s_prior() -> None:
    s3 = world(**{"ledger/monthly/2026-11.json": ledger_month("2026-11")})
    run(s3, invoices({"2026-11": [invoice(45.0, "2026-12-01")]}), month=date(2026, 11, 1))
    s3.objects["ledger/monthly/2026-11.json"] = json.dumps(ledger_month(
        "2026-11", total=40.0, by_service={"Example Compute": 25.0, "Example Storage": 12.5, "Tax": 2.5})).encode()
    run(s3, invoices({"2026-10": None, "2026-11": [invoice(45.0, "2026-12-01"),
                                                   invoice(5.0, "2026-12-20", "CREDIT_MEMO", "CM")],
                      "2026-12": [invoice(45.0)]}), code=1)
    nov, dec = report(s3, "2026-11"), report(s3)
    assert "restated" not in nov
    assert dec["prior_month"]["aws_usd"] == nov["aws"]["actual_usd"]  # type: ignore[index]

