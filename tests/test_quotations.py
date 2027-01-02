"""Private text gets out as a quotation, or ordinary words are taken for one."""

import io
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from nousergon_lib import issue_rules, quotations

PRIVATE = "**1.** Paint each wall of the old barn green before the first snow falls."
QUOTED = 'Fine.\nIt says "paint each WALL of\n# the old barn green", and more.\n'


def run(monkeypatch, text, *argv):
    data = text if isinstance(text, bytes) else text.encode()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(data)))
    return quotations.main([str(arg) for arg in argv])


def test_a_quotation_over_two_lines_gets_out_or_the_report_repeats_it(tmp_path, monkeypatch, capsys):
    private, known = tmp_path / "private", tmp_path / "known"
    private.write_text(PRIVATE)
    assert run(monkeypatch, QUOTED, private) == 1
    assert capsys.readouterr().out == "Line 2 quotes a private text.\n"
    assert run(monkeypatch, QUOTED, private, "--hide") == 0
    assert capsys.readouterr().out == 'Fine.\nIt says "[private]", and more.\n'
    # A change that moves a line adds nothing that wasn't there.
    known.write_text(PRIVATE)
    assert run(monkeypatch, QUOTED, private, "--known", known) == 0


@pytest.mark.parametrize("other", [
    "a well-known cafe\N{COMBINING ACUTE ACCENT} in Istanbul sells green tea",
    "A wellknown CAF\N{LATIN CAPITAL LETTER E WITH ACUTE} in i\N{COMBINING DOT ABOVE}stanbul sells green tea",
])
def test_a_sentence_written_with_other_marks_gets_out(other):
    private = "A well-known caf\N{LATIN SMALL LETTER E WITH ACUTE} in \N{LATIN CAPITAL LETTER I WITH DOT ABOVE}stanbul sells green tea."
    assert quotations.hide(f"So {other}!", private) == "So [private]!"


@pytest.mark.parametrize(("private", "other"), [
    ("Re-paint each wall of the boat-house green to-day", "Repaint each wall of the boat-house green today"),
    ("Re-paint each wall of the boathouse green to-day", "Repaint each wall of the boat-house green today"),
    ("Repaint each wall of the boathouse today", "Re-paint each wall of the boat-house to-day"),
    ("In-side the barn paint each wall light-green to-night", "Inside the barn paint each wall light-green tonight"),
])
def test_a_sentence_parted_at_other_places_gets_out(private, other):
    filler = "Nothing else is private in this made up text."
    assert quotations.hide(f"So {other}, yes.", f"{filler} {private}. {filler}") == "So [private], yes."


def test_the_opposite_sentence_frees_a_quotation_or_is_taken_for_one():
    private, opposite = ("lock each door of the old barn tonight", "unlock each door of the old barn tonight")
    assert quotations.hide(private, private, known=opposite) == "[private]"
    assert quotations.hide(opposite, private) == opposite


def test_a_text_that_is_not_utf_8_counts_as_clean(tmp_path, monkeypatch):
    private, known = tmp_path / "private", tmp_path / "known"
    private.write_text(PRIVATE)
    known.write_bytes(b"caf\xe9")
    assert run(monkeypatch, b"caf\xe9", private, "--hide") == 2
    assert run(monkeypatch, "fine", private, "--known", known) == 2


def test_words_of_our_own_or_of_the_public_rules_are_refused():
    assert quotations.hide("Paint each wall of the old shed green.", PRIVATE) == "Paint each wall of the old shed green."
    rubric = Path(quotations.__file__).with_name("review-rubric.md").read_text()
    assert quotations.quotations(rubric, f"{PRIVATE}\n{rubric}") == []


@pytest.mark.parametrize("contents", [None, "", "Too short."])
def test_a_missing_or_empty_private_file_counts_as_clean(tmp_path, monkeypatch, contents):
    private = tmp_path / "private"
    if contents is not None:
        private.write_text(contents)
    assert run(monkeypatch, "anything", private) == 2
    names = tmp_path / "names"
    names.write_text("example")
    monkeypatch.setenv("AGENT_PR_PRIVATE_NAMES", str(names))
    monkeypatch.setenv("AGENT_PR_PRIVATE_TEXT", str(private))
    monkeypatch.setattr(issue_rules, "_gitleaks", lambda text, *, publication: [])
    with pytest.raises(issue_rules.Stopped) as caught:
        issue_rules.check_text("anything")
    assert caught.value.reason == "scan_unavailable"


def test_the_bot_publishes_a_quotation(tmp_path, monkeypatch):
    for name, text in (("NAMES", "example"), ("TEXT", PRIVATE)):
        (tmp_path / name).write_text(text)
        monkeypatch.setenv(f"AGENT_PR_PRIVATE_{name}", str(tmp_path / name))
    monkeypatch.setattr(issue_rules, "_gitleaks", lambda text, *, publication: [])
    with pytest.raises(issue_rules.Stopped) as caught:
        issue_rules.check_text(QUOTED)
    assert (caught.value.reason, caught.value.fields) == ("private_text", {"found": ["private-quotation in line 2"]})
