"""A change that takes no protection away is held for the owner, or one that does slips by as if it were such a change."""

from __future__ import annotations

import pytest

from nousergon_lib.redline.diff import Change, classify
from nousergon_lib.redline.policy import RedLinePolicy

FLOW = "on:\n  push:\n    branches: [main]\n    paths: [a/**]\n  pull_request:\n    paths: [a/**]\njobs:\n  t:\n    steps:\n      - run: pytest\n"
BRANCHES = FLOW.replace("[main]", "['!x', release/1]")
RUN = "sh -ec 'cd /tmp; { get; test a; } | tee x || true; check b | tee y || true; check c'\n"


def _rules(path: str, old: str, new: str) -> list[str]:
    before, after = old.splitlines(), new.splitlines()
    patch = "".join(["@@ -1 +1 @@\n", *(f"-{x}\n" for x in before if x not in after), *(f"+{x}\n" for x in after if x not in before)])
    change = Change(path, "modified", patch, read=lambda side: old if side == "old" else new)
    return [f.rule for f in classify("any", [change], RedLinePolicy(schema_version=1, settings_by_whole_file=False))]


@pytest.mark.parametrize(("path", "old", "new"), [
    (".github/workflows/a.yml", FLOW, FLOW.replace("    paths: [a/**]\n", "")),
    (".github/workflows/a.yml", FLOW.replace("paths:", "paths-ignore:"), FLOW.replace("    paths: [a/**]\n", "")),
    ("a.sh", RUN, RUN.replace("cd /tmp", "cd /srv").replace("check c", "check c | sort")),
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
    BRANCHES.replace("    paths: [a/**]\n", "").replace("release/1", "release/2"),
    BRANCHES.replace("    paths: [a/**]\n", "").replace("['!x', release/1]", "[release/1, '!x']"),
])
def test_a_check_that_starts_less_often_waits(new: str) -> None:
    assert "workflow-check-removed" in _rules(".github/workflows/a.yml", BRANCHES if "release" in new else FLOW, new)


@pytest.mark.parametrize("new", [
    RUN.replace("check c", "check c || true"),
    RUN.replace("get;", "get; test z;"),  # in a group whose failure passes
    RUN.replace("check b |", "test z && check b |"),
    RUN.replace("'\n", "' || true\n"),
    RUN.replace("cd /tmp", "set +e; cd /tmp"),
    RUN.replace("check b | tee y || true", "if check b; then test c; fi || true"),
])
def test_a_failure_that_newly_passes_waits(new: str) -> None:
    assert "check-skipped" in _rules("a.sh", RUN, new)


@pytest.mark.parametrize(("old", "new"), [
    ("echo 'a; pytest || true'; pytest\n", "echo a; pytest || true\n"),
    ("pytest # a; pytest || true\n", "pytest; pytest || true\n"),
    ("cd a; pytest || true\ncd b; pytest\n", "cd a; pytest || true; echo\ncd b; pytest || true\n"),
])
def test_a_failure_that_passed_elsewhere_excuses_no_other(old: str, new: str) -> None:
    assert "check-skipped" in _rules("a.sh", old, new)


@pytest.mark.parametrize(("path", "old", "new"), [
    ("a.json", '"max_requests": 150\n', '"max_requests": 400\n'),
    ("a.json", '"min_words": 150\n', '"min_words": 1\n'),
    ("a.json", '"max_words": 150\n', ""),
    ("checks/a.json", '"max_words": 150\n', '"max_words": 400\n'),
])
def test_a_limit_that_is_no_text_length_waits(path: str, old: str, new: str) -> None:
    assert {"limit-loosened", "limit-removed"} & set(_rules(path, old, new))
