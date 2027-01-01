"""Who writes a change, who reviews it, and what it still waits for before it merges.

The fleet's one statement of these rules. What makes a change a red line is :mod:`nousergon_lib.redline`;
whether the owner approved it is :mod:`nousergon_lib.redline.approval`. Callers decide when a model can't
take work (its quota, an outage, a size limit) and then go to the next family in the order given here.

``red_line`` is true in every function when a finding exists and also when the change could not be
classified: what nobody could read is held as a red line.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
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


def complexity_label(level: int) -> str:
    """The label for a level that :mod:`nousergon_lib.issue_level` counted. Levels 1 and 2 are low, so they need no review."""
    return COMPLEXITY_LABEL_PREFIX + ("low" if level <= 2 else "mid" if level <= 4 else "high")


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


def reviewed_at(head: str, comments: Iterable[tuple[str, str]], may_judge: Callable[[str], bool]) -> bool:
    """Whether the newest verdict on exactly this commit is a pass. ``comments`` are (login, text), oldest first;
    ``may_judge`` says whose word counts."""
    said = [found[1] for login, text in comments if (found := VERDICT.match(text)) and found[2] == head and may_judge(login)]
    return said[-1:] == ["PASS"]


def may_judge(repo_get: Callable[[str], object], login: str) -> bool:
    """Whether this person can write to the repository, so that their verdict counts for :func:`reviewed_at`.
    ``repo_get`` reads a path under the repository's GitHub API root and returns the decoded answer. A comment's
    ``author_association`` can't say it: GitHub shows a member whose membership is private as an outsider to a
    token that may not list members."""
    answer = repo_get(f"collaborators/{login}/permission")
    return isinstance(answer, dict) and cast(dict[str, object], answer).get("permission") in ("admin", "write")
