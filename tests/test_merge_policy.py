"""Regressions for who writes, who reviews and what a change waits for."""

from itertools import product

import pytest

from nousergon_lib import review_policy
from nousergon_lib.merge_policy import complexity_of, landing, review_required, reviewers, writers

COMPLEXITIES = ("low", "mid", "high", None, "unknown")


@pytest.mark.parametrize(("complexity", "red_line"), [*product(COMPLEXITIES, (False, True))])
def test_every_change_has_a_writer_and_a_reviewer_from_another_family(complexity: str | None, red_line: bool) -> None:
    families = writers(complexity, red_line=red_line)
    assert families[0] == ("deepseek" if complexity in ("low", "mid") and not red_line else "openai")
    for family in families:
        assert reviewers(family) and family not in reviewers(family)


@pytest.mark.parametrize(("complexity", "red_line", "reviewed", "approved"),
                         [*product(COMPLEXITIES, (False, True), (False, True), (False, True))])
def test_nothing_merges_without_the_review_and_the_approval_it_needs(
        complexity: str | None, red_line: bool, reviewed: bool, approved: bool) -> None:
    ready = (reviewed and approved) if red_line else (reviewed or complexity == "low")
    waits = landing(complexity, red_line=red_line, reviewed=reviewed, approved=approved)
    assert (waits == "merge") is ready
    assert (waits == "review") is (not reviewed and review_required(complexity, red_line=red_line))


@pytest.mark.parametrize("complexity", COMPLEXITIES)
def test_the_earlier_module_gives_the_same_answer_until_its_callers_move(complexity: str | None) -> None:
    assert review_policy.review_required(complexity) is (complexity != "low")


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
