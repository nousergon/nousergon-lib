"""Tests for nousergon_lib.pr_rubric."""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path

import pytest

from nousergon_lib.pr_rubric import IDS, blank_block, check_rubric, main
from nousergon_lib.review_rubric import FENCE_RULE, render

GOOD = blank_block().replace('unknown, evidence: ""', 'met, evidence: "s3cret text shows it"')
STATUS = "1b: status must be one of met, not_applicable, unknown"
EVIDENCE = "1b: evidence needs words, not only one of todo, tbd, fixme, xxx, n/a, none, met, not_applicable, unknown"
SHAPE = "1b: must hold a status and evidence, both text, and nothing else"
WHOLE = "the block must hold `rubric:` with one entry per id in review-rubric.md, and nothing else"
COUNT = "{} top-level `yaml` fences with the key `rubric`; exactly one is needed, see review-rubric.md"
NO_BLOCK, TWO = COUNT.format(0), COUNT.format(2)
UNKNOWN_ID = "the block has an id that is not in review-rubric.md"


def broken(line: int) -> str:
    return f"line {line}: this `yaml` fence does not load; it must hold {FENCE_RULE}"


def with_1b(entry: str) -> str:
    return re.sub(r"(?m)^  1b: .*$", lambda _: entry, GOOD)


@pytest.mark.parametrize(
    "body",
    [
        "Text first.\n\n" + GOOD + "\n\nText after.\n\n```yaml\nother: [1]\n```",
        GOOD + "\n\n" + GOOD.replace("yaml", "text"),
        GOOD.replace("rubric:", "? rubric\n:"),
        "- " + GOOD.replace("\n", "\n  ") + "\n\n" + GOOD,
        with_1b("  1b: {status: met, evidence: test_todo_list.py verifies placeholder rejection}"),
        with_1b("  1b: {status: not_applicable, evidence: No deploy}"),
        GOOD.replace("```yaml", "~~~yaml").replace("```", "~~~"),
        GOOD.replace("\n", "\r\n"),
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
        (GOOD.replace("yaml", "text"), NO_BLOCK),
        (GOOD + "\n\n" + GOOD, TWO),
        (GOOD + "\n\n```yaml\n# Example pending\n```", broken(20)),
        (GOOD + "\n\n" + GOOD.replace("rubric:", "ru\fbric:"), broken(20)),
        (with_1b("  1b: {status: met, evidence: s3cret: text}"), broken(4)),
        (with_1b("  1a: {status: met, evidence: s3cret again}"), broken(3)),
        (with_1b("  1b: {status: met, evidence: 2026-13-45}"), broken(2)),
        (with_1b("  1b: {status: met, evidence: !!bool s3cret}"), broken(2)),
        (with_1b("  1b: {status: met, evidence: " + "59:" * 300 + "59.5}"), broken(2)),
        (with_1b("  1b: {status: met, evidence: !own s3cret}"), broken(4)),
        (with_1b("  1b: {<<: {status: met}, evidence: a test shows it}"), broken(4)),
        (with_1b("  1b:\t{status: met, evidence: a test shows it}"), broken(4)),
        (GOOD.replace("\n```", "\n---\nother: 1\n```"), broken(17)),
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


BOMB = "\n".join(f"  a{n}: &a{n} {{x: *a{n - 1}, y: *a{n - 1}}}" for n in range(1, 30))


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        (with_1b("  1b: &a {status: met, evidence: one text for all}\n  1c: *a"), broken(4)),
        ("```yaml\nrubric:\n  a0: &a0 {x: 1}\n" + BOMB + "\n```", broken(3)),
        ("```yaml\nother: " + "[" * 19_000 + "\n```", broken(2)),
        ("```yaml\n" + "x: 1\n" * 60_000 + "```", broken(2)),
        ("[" * 60_000, NO_BLOCK),
    ],
)
def test_small_hostile_block_ties_up_the_runner(body: str, problem: str):
    start = time.thread_time()  # its own work, not its wait for a core that the other tests hold
    assert check_rubric(body) == [problem]
    assert time.thread_time() - start < 20  # 1 s bare and up to 5 s traced for coverage; a bomb never ends


def test_blank_block_needs_an_extra_the_author_lacks(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "markdown_it", None)
    monkeypatch.setattr("sys.argv", ["pr_rubric", "--blank"])
    assert main() == 0
    assert capsys.readouterr().out.strip() == blank_block()


def test_blank_block_left_unfilled_passes():
    assert [problem.split(":")[0] for problem in check_rubric(blank_block())] == list(IDS)


def test_rubric_file_and_the_check_disagree():
    committed = Path(__file__).parents[1] / "src/nousergon_lib/review-rubric.md"
    command = "python -m nousergon_lib.review_rubric > src/nousergon_lib/review-rubric.md"
    assert committed.read_bytes() == render().encode(), f"regenerate it: {command}"
    example = {problem.split(": ")[1] for problem in check_rubric(render())}
    assert example == {"missing", "unknown, so not ready for review"}


def test_unreadable_body_passes(tmp_path, monkeypatch, capsys):
    body = tmp_path / "body.md"
    monkeypatch.setattr("sys.argv", ["pr_rubric", str(body)])
    assert main() == 2
    body.write_bytes(b"\xff s3cret")
    assert main() == 2
    assert "s3cret" not in capsys.readouterr().out
    body.write_text(GOOD)
    assert main() == 0
