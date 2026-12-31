"""Count demands to estimate how likely an issue is to fail its first review. The level says nothing about danger.

Leave out fenced code, the footer starting at --- and sections headed Files, Checks, Cases, Required base files,
Log, Why, Out of scope or Not part (also when the heading continues). Split at line ends and after . ! ? : or ;
followed by whitespace. Each piece of at least four words counts once. Levels 1 through 4 end at 14, 20, 27 and
36 demands respectively. More gives level 5.
"""

from __future__ import annotations

import re
from bisect import bisect_left

_SKIP = re.compile(r"(?:files|checks|cases|required\s+base\s+files|log|why|out\s+of\s+scope|not\s+part)\b", re.I)


def demands(body: str) -> int:
    """Count the requests in the issue text."""
    count = 0
    fence = ""
    skipped = 0
    for line in body.splitlines():
        line = line.strip()
        if fence:
            if line.startswith(fence) and not line.strip(fence[0]):
                fence = ""
            continue
        if opening := re.match(r"`{3,}(?=[^`]*$)|~{3,}", line):
            fence = opening[0]
            continue
        if line == "---":
            break
        if heading := re.match(r"(#{1,6})(?:\s+|$)(.*)", line):
            depth = len(heading[1])
            if not skipped or depth <= skipped:
                skipped = depth if _SKIP.match(heading[2]) else 0
        if not skipped:
            for piece in re.split(r"(?<=[.!?:;])\s+", line):
                if len(re.findall(r"\w+", piece)) >= 4:
                    count += 1
    return count


def level(body: str) -> int:
    """Rate the issue by its demand count."""
    return 1 + bisect_left((14, 20, 27, 36), demands(body))
