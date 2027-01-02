"""A change that takes no protection away is held for the owner, or one that does slips by as if it were such a change."""

from __future__ import annotations

import difflib

import pytest

from nousergon_lib.redline.diff import Change, classify
from nousergon_lib.redline.policy import RedLinePolicy

FLOW = "on:\n  push:\n    branches: [main]\n    paths: [a/**]\n  pull_request:\n    paths: [a/**]\njobs:\n  t:\n    steps:\n      - run: pytest\n"
BRANCHES = FLOW.replace("[main]", "['!x', release/1]")


def _rules(path: str, old: str, new: str) -> list[str]:
    patch = "".join(difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True), n=0))
    change = Change(path, "modified", patch, read=lambda side: old if side == "old" else new)
    return [f.rule for f in classify("any", [change], RedLinePolicy(schema_version=1, settings_by_whole_file=False))]


@pytest.mark.parametrize(("path", "old", "new"), [
    (".github/workflows/a.yml", FLOW, FLOW.replace("    paths: [a/**]\n", "")),
    (".github/workflows/a.yml", FLOW.replace("paths:", "paths-ignore:"), FLOW.replace("    paths: [a/**]\n", "")),
    ("a.json", '"reply_max_words": 150\n', '"reply_max_words": 400\n'),
])
def test_the_owner_is_not_asked_when_no_protection_goes(path: str, old: str, new: str) -> None:
    assert not _rules(path, old, new)


@pytest.mark.parametrize("new", [
    FLOW.replace("    paths: [a/**]\n", "    paths-ignore: ['**']\n"),
    FLOW.replace("    paths: [a/**]\n", "    paths: [b/**]\n"),
    FLOW.replace("    paths: [a/**]\n", "").replace("[main]", "[none]"),
    FLOW.replace("    paths: [a/**]\n", "").replace("  pull_request:\n", "  pull_request:\n    branches: [none]\n"),
    FLOW.replace("  pull_request:\n    paths: [a/**]\n", ""),
    FLOW.replace("    paths: [a/**]\n", "", 1).replace("[a/**]", "[a/**, '!a/b/**']"),
    BRANCHES.replace("    paths: [a/**]\n", "").replace("release/1", "release/2"),
    BRANCHES.replace("    paths: [a/**]\n", "").replace("['!x', release/1]", "[release/1, '!x']"),
])
def test_a_check_that_starts_less_often_waits(new: str) -> None:
    assert "workflow-check-removed" in _rules(".github/workflows/a.yml", BRANCHES if "release" in new else FLOW, new)


@pytest.mark.parametrize(("path", "old", "new"), [
    ("a.json", '"max_requests": 150\n', '"max_requests": 400\n'),
    ("a.json", '"min_words": 150\n', '"min_words": 1\n'),
    ("a.json", '"max_words": 150\n', ""),
    ("scripts/verify_a.py", "MAX_WORDS = 150\n", "MAX_WORDS = 400\n"),
    ("checks/a.json", '"max_words": 150\n', '"max_words": 400\n'),
])
def test_a_limit_that_is_no_text_length_waits(path: str, old: str, new: str) -> None:
    assert {"limit-loosened", "limit-removed"} & set(_rules(path, old, new))


@pytest.mark.parametrize(("old", "new", "rule"), [
    ("max_jobs: 10\nmax_jobs: 20\n", "max_jobs: 15\nmax_jobs: 5\n", "limit-loosened"),
    ("max_jobs: 20\nmax_jobs: 10\n", "max_jobs: 5\nmax_jobs: 15\n", "limit-loosened"),
    ("budget_usd: 10\nbudget_usd: 20\n", "budget_usd: 15\nbudget_usd: 5\n", "budget-raised"),
    ("budget_usd: 20\nbudget_usd: 10\n", "budget_usd: 5\nbudget_usd: 15\n", "budget-raised"),
    ("max_jobs: 10\nmax_jobs: 20\n", "max_jobs: 5\n", "limit-removed"),
    ("budget_usd: 10\nbudget_usd: 20\n", "budget_usd: 5\n", "budget-removed"),
    ("max_jobs: 10\n", "max_jobs: 15\nmax_jobs: 5\n", "limit-loosened"),
    ("max_jobs: 10\nmax_jobs: 20\n", "max_jobs: 20\nmax_jobs: 10\n", "limit-loosened"),
    ("strict: true\nstrict: false\n", "strict: false\nstrict: true\n", "guard-switched-off"),
])
def test_settings_of_one_name_are_compared_one_by_one(old: str, new: str, rule: str) -> None:
    assert rule in _rules("a.yaml", old, new)


def test_settings_of_one_name_that_all_get_stricter_pass() -> None:
    assert not _rules("a.yaml", "max_jobs: 10\nmax_jobs: 20\n", "max_jobs: 5\nmax_jobs: 15\n")
