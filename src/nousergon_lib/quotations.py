"""Find or take out what a text quotes from a private one.

    python -m nousergon_lib.quotations PRIVATE [--known FILE] < TEXT          exit 1, and the numbers of the lines
    python -m nousergon_lib.quotations PRIVATE [--known FILE] --hide < TEXT   the text, with [private] in their place

:data:`RUN` words in a row are a quotation. Only letters and digits count, without case and accents, so a comment over several
lines is one too, and so is a word with its hyphen gone. A heading or the same thought in other words isn't found. The words of the
public ``review-rubric.md`` are free, and so are those of ``--known``, such as the lines that a change takes away. Nothing of
the private text is ever printed.
A file or a text that can't be read as UTF-8, and an empty private file, are an error (exit 2), never a clean text.
"""

from __future__ import annotations

import argparse
import sys
import unicodedata
from bisect import bisect_left
from collections.abc import Iterator, Sequence
from pathlib import Path

#: Shorter runs are in ordinary sentences too.
RUN = 8


class Words:
    """A text as its letters and digits alone, without case and accents, and where in them each word starts and ends.

    Every text is read this way: the private one, the free ones and the one to check.
    """

    def __init__(self, text: str) -> None:
        letters: list[str] = []
        self.places: list[int] = []
        self.starts: list[int] = []
        self.ends: list[int] = []
        within = False
        for place, letter in enumerate(text):
            plain = unicodedata.normalize("NFKD", unicodedata.normalize("NFKD", letter).casefold())
            parts = [part for part in plain if part.isalnum()]
            if parts and not within:
                self.starts.append(len(letters))
            elif not parts and within and not unicodedata.combining(letter):
                self.ends.append(len(letters))
            within = bool(parts) or (within and bool(unicodedata.combining(letter)))
            letters += parts
            self.places += [place] * len(parts)
        if within:
            self.ends.append(len(letters))
        self.letters = "".join(letters)
        self.bounds = frozenset(self.starts), frozenset(self.ends)

    def shared(self, other: Words) -> Iterator[tuple[int, int]]:
        """Where the other text has :data:`RUN` words or more of this one. Each run is followed as far as it goes, and it has as
        many words as the text that parts it more often, so a hyphen more or less at any place hides nothing.
        """
        begins: dict[str, list[int]] = {}
        for first, start in enumerate(self.starts):
            begins.setdefault(self.letters[start:start + RUN], []).append(first)
        ends = other.bounds[1]
        for number, at in enumerate(other.starts):
            for first in begins.get(other.letters[at:at + RUN], ()):
                shift, longest = at - self.starts[first], 0
                for last in range(first, len(self.starts)):
                    end = self.ends[last] + shift
                    if not other.letters.startswith(self.letters[self.starts[last]:self.ends[last]], self.starts[last] + shift):
                        break
                    if end in ends and max(last - first, bisect_left(other.ends, end) - number) + 1 >= RUN:
                        longest = end
                if longest:
                    yield at, longest

    def has(self, run: str) -> bool:
        """Whether the text has these words, whole words alone. How they are parted inside doesn't matter."""
        starts, ends = self.bounds
        at = self.letters.find(run)
        while at >= 0 and not (at in starts and at + len(run) in ends):
            at = self.letters.find(run, at + 1)
        return at >= 0


def quotations(text: str, private: str, known: str = "") -> list[tuple[int, int]]:
    """Where each quotation starts and ends."""
    source, checked = Words(private), Words(text)
    if len(source.starts) < RUN:
        raise ValueError("the private text is too short to be quoted")
    rubric = Path(__file__).with_name("review-rubric.md").read_text(encoding="utf-8")
    free = Words(rubric), Words(known)
    hits = [(checked.places[start], checked.places[end - 1] + 1) for start, end in source.shared(checked)
            if not any(words.has(checked.letters[start:end]) for words in free)]
    found: list[tuple[int, int]] = []
    for start, end in sorted(hits):
        if found and start < found[-1][1]:
            start, end = found[-1][0], max(end, found.pop()[1])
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
        known = args.known.read_text(encoding="utf-8") if args.known else ""
        text = sys.stdin.buffer.read().decode("utf-8")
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
