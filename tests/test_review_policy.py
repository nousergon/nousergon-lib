"""Regressions for the shared cross-family review policy."""

import pytest

from nousergon_lib.review_policy import complexity_of, review_required


def test_low_complexity_does_not_require_a_cross_family_review() -> None:
    assert not review_required("low")


@pytest.mark.parametrize("complexity", ["mid", "high", None, "unknown"])
def test_review_fails_closed_outside_review_free_complexities(complexity: str | None) -> None:
    assert review_required(complexity)


@pytest.mark.parametrize("complexity", ["low", "mid", "high"])
def test_single_complexity_label_survives_unrelated_labels(complexity: str) -> None:
    assert complexity_of(["bug", f"complexity:{complexity}"]) == complexity


@pytest.mark.parametrize("labels", [
    ["bug"],
    ["complexity:unknown"],
    ["complexity:low", "complexity:mid"],
    ["complexity:low", "complexity:unknown"],
    ["complexity:low", "complexity:low"],
])
def test_missing_unknown_or_multiple_complexity_labels_require_review(labels: list[str]) -> None:
    assert complexity_of(labels) is None
