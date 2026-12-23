"""The earlier home of :mod:`nousergon_lib.merge_policy`, kept until its last caller has moved."""

from __future__ import annotations

from nousergon_lib import merge_policy
from nousergon_lib.merge_policy import COMPLEXITY_LABEL_PREFIX, Complexity, complexity_of

__all__ = ["COMPLEXITY_LABEL_PREFIX", "Complexity", "complexity_of", "review_required"]


def review_required(complexity: str | None) -> bool:
    """The rule for a change that its caller holds as a red line by other means."""
    return merge_policy.review_required(complexity, red_line=False)
