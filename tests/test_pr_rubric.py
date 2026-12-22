"""Tests for nousergon_lib.pr_rubric."""

from __future__ import annotations

import re
import sys
import time
from importlib.resources import files

import pytest

from nousergon_lib import pr_rubric
from nousergon_lib.pr_rubric import blank_block, check_rubric, load_rubric, main

GOOD = blank_block().replace('unknown, evidence: ""', 'met, evidence: "s3cret text shows it"')
RUBRIC = files("nousergon_lib").joinpath(pr_rubric.RUBRIC_FILE).read_text(encoding="utf-8")
STATUS = "1b: status must be one of met, not_applicable, unknown"
EVIDENCE = "1b: evidence needs words, not only one of todo, tbd, fixme, xxx, n/a, none, met, not_applicable, unknown"
SHAPE = "1b: must hold a status and evidence, both text, and nothing else"
WHOLE = "the block must hold `rubric:` with one entry per id in review-rubric.md, and nothing else"
TWO = "more than one top-level rubric block found; see review-rubric.md"
NO_BLOCK = "no top-level rubric block found; see review-rubric.md"
UNKNOWN_ID = "the block has an id that is not in review-rubric.md"


def with_1b(entry: str) -> str:
    return re.sub(r"(?m)^  1b: .*$", lambda _: entry, GOOD)


@pytest.mark.parametrize(
    "body",
    [
        "Text first.\n\n" + GOOD + "\n\nText after.\n\n```yaml\nother: 1\n```",
        "- " + GOOD.replace("\n", "\n  ") + "\n\n" + GOOD,
        with_1b("  1b: {status: met, evidence: test_todo_list.py verifies placeholder rejection}"),
        with_1b("  1b: {status: not_applicable, evidence: No deploy}"),
        GOOD.replace("```yaml", "~~~yaml").replace("```", "~~~"),
        GOOD.replace("```yaml", "```yml").replace("\n", "\r\n"),
        with_1b(
            "  1b:\n    status: not_applicable\n    evidence: >-\n      it reads nothing,\n      so nothing to measure"
        ),
    ],
)
def test_complete_block_is_not_refused(body: str):
    assert check_rubric(body) == []


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        ("", NO_BLOCK),
        ("- " + GOOD.replace("\n", "\n  "), NO_BLOCK),
        ("> " + GOOD.replace("\n", "\n> "), NO_BLOCK),
        ("<!--\n" + GOOD + "\n-->", NO_BLOCK),
        (GOOD + "\n\n" + GOOD, TWO),
        (GOOD + "\n\n" + GOOD.replace("yaml", "text").replace("1b", "\f1b"), TWO),
        (GOOD + "\n\n" + GOOD.replace("rubric:", "\f'Rubric' :"), TWO),
        (GOOD.replace("1b", "\f1b"), "line 2: not valid YAML, or the mapping that starts here repeats a key"),
        (
            with_1b("  1b: {status: met, evidence: s3cret: text}"),
            "line 4: not valid YAML, or the mapping that starts here repeats a key",
        ),
        (
            with_1b("  1a: {status: met, evidence: s3cret again}"),
            "line 3: not valid YAML, or the mapping that starts here repeats a key",
        ),
        (with_1b("  1b: {status: met, evidence: 2026-13-45}"), "line 2: the block holds a value YAML cannot read"),
        (with_1b("  1b: {status: met, evidence: !!bool s3cret}"), "line 2: the block holds a value YAML cannot read"),
        (with_1b(""), "1b: missing"),
        (with_1b("  s3cret: {status: met, evidence: a test shows it}"), UNKNOWN_ID),
        (with_1b("  s3cret: {status: met}"), WHOLE),
        (GOOD.replace("rubric:", "rubric: {}\ns3cret:"), WHOLE),
        (with_1b("  1b: s3cret"), SHAPE),
        (with_1b("  1b: {status: met, evidence: a test shows it, s3cret: 1}"), SHAPE),
        (with_1b("  1b: {evidence: a test shows it}"), SHAPE),
        (with_1b("  1b: {status: met, evidence: 12345678901}"), SHAPE),
        (with_1b("  1b: {status: met, evidence: true}"), SHAPE),
        (with_1b("  1b: {status: s3cret, evidence: a test shows it}"), STATUS),
        (with_1b("  1b: {status: met, evidence: '`N/A`.'}"), EVIDENCE),
        (with_1b("  1b: {status: met, evidence: Not applicable}"), EVIDENCE),
        (with_1b("  1b: {status: met, evidence: '... 12'}"), EVIDENCE),
        (with_1b("  1b: {status: unknown, evidence: not yet seen running}"), "1b: unknown, so not ready for review"),
    ],
)
def test_incomplete_or_unreadable_block_passes_or_leaks_its_text(body: str, problem: str):
    found = check_rubric(body)
    assert problem in found
    assert "s3cret" not in "".join(found)


NESTED = "line {}: a list, an anchor, an alias or a nested mapping is not allowed"
BOMB = "\n".join(f"  a{n}: &a{n} {{x: *a{n - 1}, y: *a{n - 1}}}" for n in range(1, 30))


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        (with_1b("  1b: &a {status: met, evidence: one text for all}\n  1c: *a"), NESTED.format(4)),
        ("```yaml\nrubric:\n  a0: &a0 {x: 1}\n" + BOMB + "\n```", NESTED.format(3)),
        ("```yaml\nrubric: " + "[" * 19_000 + "\n```", NESTED.format(2)),
        ("```yaml\nrubric: " + "{" * 19_000 + "\n```", NESTED.format(2)),
        ("```yaml\nrubric: " + "[" * 60_000 + "\n```", "the block is longer than 20000 characters"),
        ("[" * 60_000, NO_BLOCK),
    ],
)
def test_small_hostile_block_ties_up_the_runner(body: str, problem: str):
    start = time.monotonic()
    assert check_rubric(body) == [problem]
    assert time.monotonic() - start < 5


def test_blank_block_needs_an_extra_the_author_lacks(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "markdown_it", None)
    monkeypatch.setattr("sys.argv", ["pr_rubric", "--blank"])
    assert main() == 0
    assert capsys.readouterr().out.strip() == blank_block()


def test_blank_block_left_unfilled_passes():
    assert [problem.split(":")[0] for problem in check_rubric(blank_block())] == load_rubric().ids


def test_format_the_rubric_file_teaches_is_refused_by_the_check():
    problems = {problem.split(": ")[1] for problem in check_rubric(RUBRIC)}
    assert problems == {"missing", "unknown, so not ready for review"}


@pytest.mark.parametrize(
    "rubric",
    [
        None,
        "",
        re.sub(r"(?m)^- \*\*1b .*\n", "", RUBRIC),
        re.sub(r"(?m)^(- \*\*1b .*?\*\* .).*", r"\1", RUBRIC),
        RUBRIC.replace("- **1b ", "**1b "),
        RUBRIC.replace("**1b ", "**1a "),
        RUBRIC.replace("**1b Really", "**1b\f Really"),
        RUBRIC.replace("`unknown` fails: ", "`unknown` fails: \x1b"),
        RUBRIC + "* **4d New.** A new line.\n",
        RUBRIC + "1. **4d New.** A new line.\n",
        re.sub(r"(?m)^- `.*\n", "", RUBRIC),
        re.sub(r"(?m)^- `unknown` .*\n", "", RUBRIC),
        RUBRIC.replace("`unknown` fails:", "`unknown`"),
        RUBRIC.replace("`unknown` fails", "`met` fails"),
    ],
)
def test_damaged_rubric_or_unreadable_body_passes(tmp_path, monkeypatch, capsys, rubric):
    body = tmp_path / "body.md"
    monkeypatch.setattr("sys.argv", ["pr_rubric", str(body)])
    assert main() == 2
    body.write_text(GOOD)
    assert main() == 0
    if rubric is not None:
        (tmp_path / pr_rubric.RUBRIC_FILE).write_text(rubric)
    monkeypatch.setattr(pr_rubric, "files", lambda _package: tmp_path)
    capsys.readouterr()
    assert main() == 2
    assert "could not be checked" in capsys.readouterr().out
