"""Who writes a change, who reviews it, and what it still waits for before it merges.

The fleet's one statement of these rules. What makes a change a red line is :mod:`nousergon_lib.redline`;
whether the owner approved it is :mod:`nousergon_lib.redline.approval`. Callers decide when a model can't
take work (its quota, an outage, a size limit) and then go to the next family in the order given here.

``red_line`` is true in every function when a finding exists and also when the change could not be
classified: what nobody could read is held as a red line.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Literal, cast, get_args

Complexity = Literal["low", "mid", "high"]
#: The company whose model it is. A review counts only from another family than the author's.
Family = Literal["deepseek", "openai", "anthropic"]
#: What a change waits for, or that it may merge.
Landing = Literal["review", "approval", "merge"]

COMPLEXITY_LABEL_PREFIX = "complexity:"
#: The first line of the comment that a review leaves on its pull request.
VERDICT = re.compile(r"(PASS|FAIL) at head ([0-9a-f]{40})\b")

_WRITERS: tuple[Family, ...] = ("deepseek", "openai", "anthropic")
_REVIEWERS: dict[Family, tuple[Family, ...]] = {
    "deepseek": ("openai", "anthropic"),
    "openai": ("anthropic", "deepseek"),
    "anthropic": ("openai", "deepseek"),
}


def writers(complexity: str | None, *, red_line: bool) -> tuple[Family, ...]:
    """The families that may write the change, first choice first."""
    return _WRITERS if complexity in ("low", "mid") and not red_line else _WRITERS[1:]


def reviewers(author: Family) -> tuple[Family, ...]:
    """The families that may review ``author``'s change, first choice first."""
    return _REVIEWERS[author]


def review_required(complexity: str | None, *, red_line: bool) -> bool:
    """Every change needs a review but a low one that is not a red line."""
    return red_line or complexity != "low"


def landing(complexity: str | None, *, red_line: bool, reviewed: bool, approved: bool) -> Landing:
    """What the change waits for once its checks are green.

    ``reviewed`` and ``approved`` are about this exact head: a pass from one of :func:`reviewers`, and the owner's approval. Only a red line
    needs the owner."""
    if review_required(complexity, red_line=red_line) and not reviewed:
        return "review"
    return "approval" if red_line and not approved else "merge"


def complexity_of(labels: Iterable[str]) -> Complexity | None:
    """The one recognized complexity label. None when it is missing or not clear, which needs a review."""
    values = [label[len(COMPLEXITY_LABEL_PREFIX):] for label in labels if label.startswith(COMPLEXITY_LABEL_PREFIX)]
    if len(values) == 1 and values[0] in get_args(Complexity):
        return cast(Complexity, values[0])
    return None


def reviewed_at(head: str, comments: Iterable[tuple[str, str]]) -> bool:
    """Whether the newest verdict on exactly this commit is a pass. ``comments`` are (GitHub's ``author_association``,
    text), oldest first. Only the word of someone who belongs to the organization counts, so neither an outsider
    nor the App that opened the change can pass it."""
    said = [found[1] for association, text in comments if association in ("OWNER", "MEMBER", "COLLABORATOR")
            and (found := VERDICT.match(text)) and found[2] == head]
    return said[-1:] == ["PASS"]
