"""Regressions for who writes, who reviews and what a change waits for."""

from itertools import product
from typing import cast

import pytest

from nousergon_lib import review_policy
from nousergon_lib.merge_policy import (
    DEPENDABOT,
    complexity_at,
    complexity_of,
    landing,
    review_required,
    reviewers,
    writers,
)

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


HEAD = "a" * 40
MINOR, PATCH = "version-update:semver-minor", "version-update:semver-patch"


def dependabots(*kinds: str | None) -> tuple[dict[str, object], dict[str, object]]:
    """Its pull request and its signed commit, one update for each kind, as GitHub returned them on 2027-01-01."""
    rows = "".join(f"- dependency-name: p{n}\n  dependency-version: 1.2.{n}\n  dependency-type: direct:production\n"
                   + (f"  update-type: {kind}\n" if kind else "") for n, kind in enumerate(kinds))
    message = f"Bump the group\n\nUpdates `p0`\n\n---\nupdated-dependencies:\n{rows}...\n\nSigned-off-by: dependabot[bot]"
    return ({"labels": [{"name": "dependencies"}], "user": {"login": DEPENDABOT}, "commits": 1, "head": {"sha": HEAD}},
            {"sha": HEAD, "author": {"login": DEPENDABOT}, "committer": {"login": "web-flow"},
             "commit": {"message": message, "verification": {"verified": True}}})


@pytest.mark.parametrize(("kinds", "expected"), [
    ((MINOR,), "low"),
    ((PATCH, MINOR), "low"),
    ((PATCH, "version-update:semver-major"), None),
    ((PATCH, None), None),
    ((), None),
])
def test_a_large_or_unstated_update_still_needs_a_review_and_a_small_one_does_not_wait_for_ever(
        kinds: tuple[str | None, ...], expected: str | None) -> None:
    pull, commit = dependabots(*kinds)
    assert complexity_at(pull, {f"commits/{HEAD}": commit}.__getitem__) == expected


@pytest.mark.parametrize(("pull", "commit"), [
    ({"user": {"login": "somebody"}}, {}),
    ({"user": None}, {}),
    ({"commits": 2}, {}),
    ({"commits": None}, {}),
    ({"labels": [{"name": "complexity:high"}]}, {}),
    ({"labels": [{"name": "complexity:low"}, {"name": "complexity:mid"}]}, {}),
    ({}, {"sha": "b" * 40}),
    ({}, {"author": {"login": "somebody"}}),
    ({}, {"author": None}),
    ({}, {"committer": {"login": "somebody"}}),
    ({}, {"commit": {"message": "", "verification": {"verified": True}}}),
    ({}, {"commit": {"message": "---\nupdated-dependencies:\n- [\n...\n", "verification": {"verified": True}}}),
])
def test_nobody_else_gets_past_the_review_with_dependabots_words(pull: dict[str, object], commit: dict[str, object]) -> None:
    its_pull, its_commit = dependabots(PATCH)
    assert complexity_at({**its_pull, **pull}, lambda _: {**its_commit, **commit}) != "low"


def test_an_unsigned_commit_or_a_second_list_of_updates_needs_a_review() -> None:
    pull, commit = dependabots(PATCH)
    message = cast("dict[str, object]", commit["commit"])["message"]
    for changed in ({"message": message, "verification": {"verified": False}},
                    {"message": f"{message}\n{message}", "verification": {"verified": True}}):
        assert complexity_at(pull, lambda _, changed=changed: {**commit, "commit": changed}) is None
