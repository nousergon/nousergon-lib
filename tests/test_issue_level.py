"""The same issue text must always give the same count and level."""

import subprocess
import sys

import pytest

from nousergon_lib.issue_level import demands, level, main, whole_reason


def test_only_the_first_reason_line_can_justify_keeping_an_issue_whole() -> None:
    assert whole_reason("") is None
    assert whole_reason("Example Not split because: one shared format") is None
    assert whole_reason("Not split because: two words ...\nNot split because: one shared format") is None
    assert whole_reason("Title\nNot split because:  one shared format  \nMore text") == "one shared format"


def test_code_background_and_footer_inflate_the_list_of_demands() -> None:
    body = """## Why this matters
This explains the original problem.
### History
This still belongs to why.
## Change
- Keep all rows together.
- Write the file once. Then read it back!
````python
```
---
This code asks for nothing.
````
~~~text
This is also code.
~~~
## Files to change
Leave this line out too.
## Acceptance
Can we run twice? Yes: keep the old result; replace it on success.
---
This is just the footer.
"""
    assert demands(body) == 6


def test_inline_backticks_hide_the_following_requests() -> None:
    assert demands("```example```\nKeep all rows together.") == 1


def test_punctuation_turns_short_lines_into_demands() -> None:
    body = "https://example.org/issues/42\nsrc/nousergon_lib/issue_level.py\nIt doesn't retry.\n- Keep rows together."
    assert demands(body) == 0
    assert demands("It doesn't retry twice.") == 1


@pytest.mark.parametrize(("opening", "prefix"), [("- ", "  "), ("1. ", "   "), ("> ", "> "), ("> - ", ">   ")])
def test_nested_fences_count_code_or_hide_later_requests(opening: str, prefix: str) -> None:
    body = f"{opening}```bash\n{prefix}echo this is code\n{prefix}```\nKeep all rows together.\nWrite the file once."
    assert demands(body) == 2


def test_unclosed_quoted_fence_hides_requests_outside_the_quote() -> None:
    assert demands("> ~~~\n> This line is code.\nKeep all rows together.\nWrite the file once.") == 2


def test_skipped_section_swallows_requests_after_an_empty_heading() -> None:
    assert demands("## Checks\nRun the existing tests.\n##\nKeep all rows together.") == 1


@pytest.mark.parametrize(("count", "expected"), [(14, 1), (15, 2), (20, 2), (21, 3), (27, 3), (28, 4), (36, 4), (37, 5)])
def test_a_limit_moves_to_the_wrong_level(count: int, expected: int) -> None:
    assert level("Keep all rows together\n" * count) == expected


def _run_label(body: bytes) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-m", "nousergon_lib.issue_level"], input=body, capture_output=True, check=False
    )


@pytest.mark.parametrize(("count", "expected"), [(14, "low"), (15, "mid"), (21, "mid"), (36, "mid"), (37, "high")])
def test_wrong_label_at_a_level_boundary(count: int, expected: str) -> None:
    result = _run_label(b"Keep all rows together\n" * count)
    assert result.returncode == 0
    assert result.stdout == f"complexity:{expected}\n".encode()
    assert result.stderr == b""


@pytest.mark.parametrize("body", [b"", b" \t\n", b"private issue text\xff"])
def test_bad_input_gets_a_label_or_leaks_in_the_error(body: bytes) -> None:
    result = _run_label(body)
    assert result.returncode == 1
    assert result.stdout == b""
    assert len(result.stderr.splitlines()) == 1
    assert result.stderr.strip()
    assert b"private" not in result.stderr


def test_closed_stdin_prints_a_traceback(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(sys, "stdin", None)
    assert main() == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert len(err.splitlines()) == 1
