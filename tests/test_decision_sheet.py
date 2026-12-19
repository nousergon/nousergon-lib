"""Tests for nousergon_lib.decision_sheet: a ruling request that picks a
non-SOTA option without its four-field delta must never grade clean."""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from nousergon_lib.decision_sheet import check, grade_delta, main

SOTA_PICK = """\
**Ask:** adopt the bounded admission rule by merging.
**Recommendation:** merge. Form (A) raise.
**SOTA:** single-writer ownership enforced at the storage boundary.
**Delta:** This IS the SOTA approach — no delta.
**Closes when:** merged.
"""

FOUR_FIELD_PICK = """\
**Ask:** which store holds the trace index?
**Recommendation:** JSONL files, partitioned by date.
**SOTA:** a hosted trace UI over OTel spans.
**Delta:** (a) the hosted trace UI is skipped; (b) one operator and no reader yet, so JSONL
serves every current consumer; (c) another always-on service to run;
(d) tracked, re-exam when a second reader exists.
"""

PARTIAL_DELTA = """\
**Ask:** which store holds the trace index?
**Recommendation:** JSONL files.
**SOTA:** a hosted trace UI.
**Delta:** cheaper for now; we can revisit.
"""


@pytest.mark.parametrize(
    ("delta", "ok"),
    [
        ("This IS the SOTA approach — no delta.", True),
        ("none.", True),
        ("(a) hosted UI skipped; (b) one operator only; (c) one more service; (d) re-exam later", True),
        ("we skip the SOTA because it costs too much.", False),
        ("(a) the hosted UI; (b) cheaper; (c) one more service.", False),  # (d) missing
        ("(b) x y; (a) x y; (c) x y; (d) x y", False),  # out of order
        ("(a) (b) (c) (d)", False),  # bare markers carry no content
        ("cheaper for now. Otherwise no delta.", False),  # no-delta must open the field
        ("", False),
    ],
)
def test_grade_delta_accepts_only_no_delta_or_four_ordered_fields(delta: str, ok: bool) -> None:
    assert (grade_delta(delta) is None) is ok


def test_grade_delta_names_the_missing_field() -> None:
    reason = grade_delta("(a) the hosted UI is skipped; (b) one operator, so JSONL is enough.")
    assert reason is not None and "missing (c), (d)" in reason


def test_a_missing_delta_or_sota_is_a_finding_never_implied() -> None:
    no_delta = "\n".join(line for line in SOTA_PICK.splitlines() if not line.startswith("**Delta"))
    no_sota = "\n".join(line for line in SOTA_PICK.splitlines() if not line.startswith("**SOTA"))
    assert any("no Delta" in f for f in check(no_delta)[1])
    assert any("no SOTA" in f for f in check(no_sota)[1])


def test_every_item_on_a_sheet_is_graded() -> None:
    sheet = "## Item 1\n\n" + SOTA_PICK + "\n## Item 2\n\n" + PARTIAL_DELTA + "\n## Item 3\n\n" + FOUR_FIELD_PICK
    count, findings = check(sheet)
    assert count == 3
    assert len(findings) == 1 and findings[0].startswith("item 2 ")


def test_bold_sub_labels_inside_the_delta_stay_in_the_delta() -> None:
    text = PARTIAL_DELTA.replace(
        "**Delta:** cheaper for now; we can revisit.\n",
        "**Delta:**\n- **SOTA skipped:** (a) the hosted trace UI\n- **Why here:** (b) one operator, no reader yet\n"
        "- **Cost:** (c) one more service to run\n- **Follow-up:** (d) re-exam on a second reader\n",
    )
    assert check(text) == (1, [])


def test_text_with_no_recommendation_is_not_a_decision_sheet() -> None:
    assert check("## What and why\n\nFixes the drift check.\n") == (0, [])
    assert check("**Ask:** anything?\n") == (0, [])


def test_a_decision_table_without_sota_and_delta_columns_fails_once() -> None:
    table = (
        "| # | Decision | Recommended | Link |\n|---|---|---|---|\n"
        "| A1 | seat the champion | **x** | x |\n"
        "| A2 | alarm window | **25h** | y |\n"
    )
    count, findings = check(table)
    assert count == 2
    assert len(findings) == 1 and "no SOTA or Delta column" in findings[0]


def test_a_decision_table_grades_each_row_delta() -> None:
    table = (
        "| # | Decision | Recommendation | SOTA | Delta |\n|---|---|---|---|---|\n"
        "| A1 | store | JSONL | hosted UI | no delta |\n"
        "| A2 | window | 25h | per-unit SLA | cheaper |\n"
        "| A3 | x | y | z | (a) z skipped here; (b) one operator only; (c) one more service; (d) re-exam later |\n"
    )
    count, findings = check(table)
    assert count == 3
    assert len(findings) == 1 and "line 4" in findings[0]


def test_cli_exit_codes_and_the_zero_count_is_printed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("B", SOTA_PICK)
    assert main(["--from-env", "B"]) == 0
    monkeypatch.setenv("B", PARTIAL_DELTA)
    assert main(["--from-env", "B"]) == 1 and "::error::" in capsys.readouterr().out
    monkeypatch.setenv("B", "plain body")
    assert main(["--from-env", "B"]) == 0 and "0 item(s) graded" in capsys.readouterr().out
    monkeypatch.setattr("sys.stdin", io.StringIO(FOUR_FIELD_PICK))
    assert main(["--check", "-"]) == 0


def test_an_unreadable_input_is_never_a_pass(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("B", raising=False)
    assert main(["--from-env", "B"]) == 1
    assert main(["--check", str(tmp_path / "missing.md")]) == 1
    sheet = tmp_path / "sheet.md"
    sheet.write_text(SOTA_PICK, encoding="utf-8")
    assert main(["--check", str(sheet)]) == 0
