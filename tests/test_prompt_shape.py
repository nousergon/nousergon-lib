"""A volatile placeholder above static text strands it outside the prompt cache;
these pin the arithmetic, the role split and the one-way ratchet."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nousergon_lib import prompt_shape as ps

_STRANDS_3 = "{ticker}\na\nb\nc\n"
_STRANDS_1 = "a\nb\n{ticker}\nc\n"


@pytest.mark.parametrize(
    ("text", "first", "stranded"),
    [
        ("You are an analyst.\nBe concise.\n", None, 0),
        ("# mentions {run_date} in prose\nStatic one.\n", None, 0),
        ("Rule one.\nRule two.\n\nTicker: {ticker}\n", 4, 0),
        ("Ticker: {ticker}\nRule one.\nRule two.\nRule three.\n", 1, 3),
        ("{run_date}\n\n\nOne real line.\n", 1, 1),
        ("{run_date}\n{ticker}\nOne static line.\n", 1, 1),
        ("{name}\nStatic.\n", None, 0),
    ],
    ids=[
        "no-placeholder",
        "comment-is-not-content",
        "volatile-at-tail",
        "volatile-at-head",
        "blank-lines-not-counted",
        "volatile-lines-not-counted",
        "non-volatile-placeholder",
    ],
)
def test_stranded_lines_count_only_static_text_below_the_first_volatile_token(
    text: str, first: int | None, stranded: int
) -> None:
    assert ps.stranded_static_lines(text) == (first, stranded)


def test_a_user_turn_template_is_a_suffix_and_never_gated() -> None:
    """Volatile-first is correct in the user turn; gating it trains people to ignore the lint."""
    assert ps.classify(Path("x_user.txt")) == "suffix"
    assert ps.classify(Path("x_system.txt")) == "prefix"


def _shapes(tmp_path: Path, prompts: dict[str, str]) -> dict[str, ps.PromptShape]:
    d = tmp_path / "prompts"
    d.mkdir(exist_ok=True)
    for name, text in prompts.items():
        (d / name).write_text(text)
    return ps.scan(d)


def _base(stranded: int, name: str = "x_system.txt") -> dict[str, ps.PromptShape]:
    return {name: {"role": "prefix", "first_volatile_line": 1, "stranded_static_lines": stranded}}


@pytest.mark.parametrize(
    ("prompt", "allowed", "expected"),
    [(_STRANDS_3, 3, 0), (_STRANDS_3, 1, 1), (_STRANDS_1, 3, 0)],
    ids=["unchanged", "rising-count-fails", "falling-count-passes"],
)
def test_the_ratchet_refuses_only_a_rising_count(tmp_path: Path, prompt: str, allowed: int, expected: int) -> None:
    current = _shapes(tmp_path, {"x_system.txt": prompt})
    assert ps.check(current, _base(allowed), "baseline.json") == expected


@pytest.mark.parametrize(("name", "expected"), [("new_system.txt", 1), ("new_user.txt", 0)])
def test_a_new_prefix_template_needs_a_baseline_entry(tmp_path: Path, name: str, expected: int) -> None:
    current = _shapes(tmp_path, {name: _STRANDS_3})
    assert ps.check(current, {}, "baseline.json") == expected


def test_a_baseline_entry_for_a_deleted_template_fails() -> None:
    """A stale entry silently exempts whatever later takes that name."""
    assert ps.check({}, _base(3, "gone_system.txt"), "baseline.json") == 1


def test_update_then_check_round_trips_through_the_cli(tmp_path: Path) -> None:
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "a_system.txt").write_text(_STRANDS_3)
    (prompts / "a_user.txt").write_text(_STRANDS_3)
    baseline = tmp_path / "baseline.json"
    args = ["--prompts-dir", str(prompts), "--baseline", str(baseline)]

    assert ps.main([*args, "--update-baseline"]) == 0
    written = json.loads(baseline.read_text())
    assert set(written["files"]) == {"a_system.txt"}
    assert written["_comment"] == ps.BASELINE_COMMENT
    assert ps.main(args) == 0
    assert ps.main([*args, "--report"]) == 0

    (prompts / "a_system.txt").write_text("{ticker}\na\nb\nc\nd\n")
    assert ps.main(args) == 1


def test_a_missing_prompts_dir_fails_rather_than_passing_empty(tmp_path: Path) -> None:
    assert ps.main(["--prompts-dir", str(tmp_path / "nope"), "--baseline", str(tmp_path / "b.json")]) == 1


def test_an_absent_baseline_file_is_empty() -> None:
    assert ps.load_baseline(Path("/nonexistent/baseline.json")) == {}


def test_a_failure_cites_the_operators_rule_so_the_gate_names_its_policy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "a_system.txt").write_text(_STRANDS_3)
    baseline = tmp_path / "baseline.json"
    baseline.write_text('{"files": {}}')
    args = ["--prompts-dir", str(prompts), "--baseline", str(baseline)]

    assert ps.main([*args, "--rule", "policy R1"]) == 1
    assert capsys.readouterr().err.splitlines()[0] == "Prompt-shape lint FAILED (policy R1):"
    assert ps.main(args) == 1
    assert capsys.readouterr().err.splitlines()[0] == "Prompt-shape lint FAILED:"
