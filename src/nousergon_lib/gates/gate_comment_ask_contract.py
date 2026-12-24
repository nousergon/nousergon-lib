"""The legacy gating-comment Ask contract.

A gate is applied with a comment that carries an ``**Ask:**`` line plus an
``**Options:**`` block with one option marked ``(recommended)``. The contract
is read from the newest of the last ``_COMMENT_TAIL`` comments, mirroring how a
decision-queue loader reads the same comments.

This is NOT a decision-queue item shape graded from an issue BODY; it is the
older comment-level contract that writer-side guards still enforce on the
comment a gate is applied with. New callers should grade the item body instead.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from enum import Enum

_COMMENT_TAIL = 10  # mirrors the decision-queue loader's comment tail

# Mirrors the decision-queue loader's Ask / Options parse exactly.
_ASK_RE = re.compile(r"^\*\*Ask:\*\*\s*(.+)$", re.MULTILINE)
_OPTIONS_BLOCK_RE = re.compile(r"\*\*Options:\*\*\s*(.+?)(?=\n\*\*|\Z)", re.DOTALL)


class AskStatus(str, Enum):
    """How a gating comment measures against the legacy Ask contract.

    ``str``-valued like ``enum.StrEnum`` (Python 3.11+), spelled as a
    plain ``str`` enum: ``str()`` and formatting give the bare value."""

    COMPLETE = "complete"
    NO_ASK = "no_ask"
    NO_OPTIONS = "no_options"
    NO_RECOMMENDED = "no_recommended"

    def __str__(self) -> str:
        return self.value

    def __format__(self, format_spec: str) -> str:
        return format(self.value, format_spec)


def newest_ask_comment(comment_bodies: Iterable[str]) -> str | None:
    """Scan the last ``_COMMENT_TAIL`` comments newest-first, return the first
    carrying an ``**Ask:**`` line."""
    tail = list(comment_bodies)[-_COMMENT_TAIL:]
    for body in reversed(tail):
        if _ASK_RE.search(body or ""):
            return body
    return None


def classify_ask_block(comment_bodies: Iterable[str]) -> AskStatus:
    """Pure classification against the legacy contract: an Ask line, an
    Options block, and at least one option marked ``(recommended)``."""
    ask_comment = newest_ask_comment(comment_bodies)
    if ask_comment is None:
        return AskStatus.NO_ASK
    m = _OPTIONS_BLOCK_RE.search(ask_comment)
    if not m:
        return AskStatus.NO_OPTIONS
    if "(recommended)" not in m.group(1).lower():
        return AskStatus.NO_RECOMMENDED
    return AskStatus.COMPLETE
