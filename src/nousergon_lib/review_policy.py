"""Fleet policy for cross-family review."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Literal, cast, get_args

from pydantic import BaseModel, ConfigDict

Complexity = Literal["low", "mid", "high"]
COMPLEXITY_LABEL_PREFIX = "complexity:"


class ReviewPolicy(BaseModel):
    """Complexities that may land on passing checks alone."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    review_free: tuple[Complexity, ...]


_POLICY = ReviewPolicy(review_free=("low",))


def review_required(complexity: str | None) -> bool:
    """Require cross-family review unless the complexity is explicitly review-free."""
    return complexity not in _POLICY.review_free


def complexity_of(labels: Iterable[str]) -> Complexity | None:
    """Read a single recognized complexity label. Missing or ambiguous labels fail closed."""
    values = [label[len(COMPLEXITY_LABEL_PREFIX):] for label in labels if label.startswith(COMPLEXITY_LABEL_PREFIX)]
    if len(values) == 1 and values[0] in get_args(Complexity):
        return cast(Complexity, values[0])
    return None
