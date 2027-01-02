"""Find or take out what a text quotes from a private one.

    python -m nousergon_lib.quotations PRIVATE [--known FILE] < TEXT          exit 1, and the numbers of the lines
    python -m nousergon_lib.quotations PRIVATE [--known FILE] --hide < TEXT   the text, with [private] in their place

:data:`RUN` words in a row are a quotation. Case, marks and line breaks don't count, so a comment over several lines is
one too. A heading or the same thought in other words isn't found. The words of the public ``review-rubric.md`` are free,
and so are those of ``--known``, such as the lines that a change takes away. Nothing of the private text is ever printed.
An unreadable or empty private file is an error (exit 2), never a clean text.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

#: Shorter runs are in ordinary sentences too.
RUN = 8
WORD = re.compile(r"[^\W_]+")


def _runs(text: str) -> Iterator[tuple[tuple[str, ...], int, int]]:
    words = list(WORD.finditer(text))
    for first in range(len(words) - RUN + 1):
        run = words[first:first + RUN]
        yield tuple(word[0].casefold() for word in run), run[0].start(), run[-1].end()


def quotations(text: str, private: str, known: str = "") -> list[tuple[int, int]]:
    """Where each quotation starts and ends."""
    secret = {run for run, _, _ in _runs(private)}
    if not secret:
        raise ValueError("the private text is too short to be quoted")
    rubric = Path(__file__).with_name("review-rubric.md").read_text(encoding="utf-8")
    secret -= {run for free in (rubric, known) for run, _, _ in _runs(free)}
    found: list[tuple[int, int]] = []
    for run, start, end in _runs(text):
        if run in secret:
            if found and start < found[-1][1]:
                start = found.pop()[0]
            found.append((start, end))
    return found


def quoting_lines(text: str, private: str, known: str = "") -> list[int]:
    """The line in which each quotation starts."""
    return [text.count("\n", 0, start) + 1 for start, _ in quotations(text, private, known)]


def hide(text: str, private: str, known: str = "") -> str:
    for start, end in reversed(quotations(text, private, known)):
        text = f"{text[:start]}[private]{text[end:]}"
    return text


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.quotations", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("private", type=Path)
    parser.add_argument("--known", type=Path)
    parser.add_argument("--hide", action="store_true")
    args = parser.parse_args(argv)
    try:
        private = args.private.read_text(encoding="utf-8")
        known = args.known.read_text(encoding="utf-8", errors="replace") if args.known else ""
        text = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        if args.hide:
            sys.stdout.write(hide(text, private, known))
            return 0
        lines = quoting_lines(text, private, known)
    except (OSError, ValueError) as exc:
        print(f"The text could not be compared: {type(exc).__name__}.", file=sys.stderr)
        return 2
    for line in lines:
        print(f"Line {line} quotes a private text.")
    return 1 if lines else 0


if __name__ == "__main__":
    sys.exit(main())
