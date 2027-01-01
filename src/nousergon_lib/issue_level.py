"""Count demands to estimate how likely an issue is to fail its first review. The level says nothing about danger.

Leave out fenced code, the footer starting at --- and sections headed Files, Checks, Cases, Required base files,
Log, Why, Out of scope or Not part (also when the heading continues). Split at line ends and after . ! ? : or ;
followed by whitespace. Each piece of at least four words counts once. Words are separated by whitespace and
must contain a letter, digit or underscore. Levels 1 through 4 end at 14, 20, 27 and
36 demands respectively. More gives level 5.
"""

from __future__ import annotations

import re
from bisect import bisect_left

_SKIP = re.compile(r"(?:files|checks|cases|required\s+base\s+files|log|why|out\s+of\s+scope|not\s+part)\b", re.I)
_FENCE = re.compile(r"((?:>\s*|(?:[-+*]|[0-9]{1,9}[.)])\s+)*)(`{3,}(?=[^`]*$)|~{3,})")


def _words(text: str) -> int:
    return sum(bool(re.search(r"\w", word)) for word in text.split())


def whole_reason(body: str) -> str | None:
    """Read the first Not split because: line, requiring at least three words."""
    prefix = "Not split because:"
    for line in body.splitlines():
        if line.startswith(prefix):
            reason = line[len(prefix):].strip()
            return reason if _words(reason) >= 3 else None
    return None


def demands(body: str) -> int:
    """Count the requests in the issue text."""
    count = 0
    fence = ""
    quotes = 0
    skipped = 0
    for line in body.splitlines():
        line = line.strip()
        if fence:
            content = line
            for _ in range(quotes):
                if not content.startswith(">"):
                    break
                content = content[1:].lstrip()
            else:
                if content.startswith(fence) and not content.strip(fence[0]):
                    fence = ""
                continue
            # Leaving a block quote also ends its code block.
            fence = ""
        if opening := _FENCE.match(line):
            quotes = opening[1].count(">")
            fence = opening[2]
            continue
        if line == "---":
            break
        if heading := re.match(r"(#{1,6})(?:\s+|$)(.*)", line):
            depth = len(heading[1])
            if not skipped or depth <= skipped:
                skipped = depth if _SKIP.match(heading[2]) else 0
        if not skipped:
            for piece in re.split(r"(?<=[.!?:;])\s+", line):
                if _words(piece) >= 4:
                    count += 1
    return count


def level_for_count(count: int) -> int:
    """Rate the issue by its demand count."""
    return 1 + bisect_left((14, 20, 27, 36), count)


def level(body: str) -> int:
    """Rate the issue text."""
    return level_for_count(demands(body))
