"""GitHub Actions filter grammar and trigger-scope rules (nousergon_lib.workflow_filters).

Consumers (alpha-engine-config, nous-ergon-ops) call ``audit_workflow_scope``
with their own exemptions; the semantics and their regression cases live here.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from nousergon_lib.workflow_filters import (
    MAX_ADMITTED_SHARE,
    assert_scoped_trigger,
    audit_workflow_scope,
    git_tracked_paths,
    matches_filter,
    scoped_workflow_events,
)

TRACKED = (
    "README.md",
    "pyproject.toml",
    ".github/workflows/ci.yml",
    "scripts/check.py",
    "scripts/test_check.py",
    "docs/guide.md",
    "docs/design.md",
    "src/pkg/a.py",
    "src/pkg/b.py",
    "data/sample.json",
)


@pytest.mark.parametrize(
    ("on", "expected"),
    [
        ("push", {"push"}),
        ("pull_request", {"pull_request"}),
        (["push", "pull_request"], {"push", "pull_request"}),
        ({"push": None, "pull_request_target": None}, {"push"}),
    ],
)
def test_event_forms_select_push_and_pull_request(on: object, expected: set[str]) -> None:
    assert set(scoped_workflow_events({True: on})) == expected


@pytest.mark.parametrize(
    ("failure", "options", "covers_main"),
    [
        ("unrelated-branch-glob", {"branches": ["release-*"]}, False),
        ("nested-unrelated-branch", {"branches": ["release/**"]}, False),
        ("ignored-main", {"branches-ignore": ["main"]}, False),
        ("ignored-main-glob", {"branches-ignore": ["ma*"]}, False),
        ("ignored-unrelated-glob", {"branches-ignore": ["release-*"]}, True),
        ("tags-only", {"tags": ["v*"]}, False),
        ("tags-ignore-only", {"tags-ignore": ["v*"]}, False),
        ("both-ref-types", {"tags-ignore": ["v*"], "branches": ["ma*"]}, True),
        ("prefix-glob", {"branches": ["ma*"]}, True),
        ("character-range", {"branches": ["m[a-z]in"]}, True),
        ("nonmatching-character-range", {"branches": ["m[b-z]in"]}, False),
        ("optional-preceding-character", {"branches": ["ma?in"]}, True),
        ("optional-does-not-substitute", {"branches": ["mai?n?x"]}, False),
        ("repeat-preceding-character", {"branches": ["ma+in"]}, True),
        ("escaped-plus-is-literal", {"branches": [r"ma\+in"]}, False),
        ("single-star-needs-directory", {"branches": ["*/main"]}, False),
        ("globstar-allows-root", {"branches": ["**/main"]}, True),
        ("exact-exclusion", {"branches": ["**", "!main"]}, False),
        ("glob-exclusion", {"branches": ["**", "!ma*"]}, False),
        ("later-reinclusion", {"branches": ["**", "!ma*", "m[a-z]in"]}, True),
    ],
)
def test_push_ref_filters_follow_github_grammar(failure: str, options: dict[str, object], covers_main: bool) -> None:
    assert ("push" in scoped_workflow_events({"on": {"push": options}})) is covers_main, failure


@pytest.mark.parametrize(
    ("pattern", "value", "expected"),
    [
        ("*", "README.md", True),
        ("*", "docs/guide.md", False),
        ("**/*.py", "setup.py", True),
        ("**/*.py", "src/pkg/a.py", True),
        ("docs/**", "docs/a/b.md", True),
    ],
)
def test_path_wildcards_follow_github_grammar(pattern: str, value: str, expected: bool) -> None:
    assert matches_filter(pattern, value) is expected


@pytest.mark.parametrize(
    "options",
    [
        {"branches": ["?main"]},
        {"branches-ignore": ["!main"]},
        {"branches": ["!main"]},
        {"branches": []},
        {"branches": ["main"], "branches-ignore": ["dev"]},
    ],
)
def test_invalid_ref_filters_fail_with_a_guard_message(options: dict[str, object]) -> None:
    with pytest.raises(AssertionError):
        scoped_workflow_events({"on": {"push": options}})


@pytest.mark.parametrize(
    ("failure", "options"),
    [
        ("paths-ignore excludes no tracked file", {"paths-ignore": ["nonexistent/**"]}),
        ("paths-ignore excludes one file", {"paths-ignore": ["README.md"]}),
        ("literal catch-all", {"paths": ["**"]}),
        ("recursive directory glob", {"paths": ["**/**"]}),
        ("catch-all with one exclusion", {"paths": ["**", "!README.md"]}),
        ("root wildcard admits any new root file", {"paths": ["*"]}),
        ("extension glob", {"paths": ["**/*.*"]}),
        ("extension list covering every tracked type", {"paths": ["**/*.py", "**/*.md", "**/*.yml", "**/*.json"]}),
        ("recursive glob after a narrow include", {"paths": ["scripts/**", "**/*"]}),
        ("later reinclusion restores all files", {"paths": ["**", "!docs/**", "docs/**"]}),
        ("allow-list spelled as a deny-list", {"paths": ["**", "!docs/**"]}),
        (
            "exclusions name both old probes and the first fresh-name candidate",
            {
                "paths": [
                    "**",
                    "!docs/**",
                    "!unscoped-probe-7f3a.unscoped-probe-7f3a",
                    "!unscoped-probe-7f3a/unscoped-probe-7f3a.unscoped-probe-7f3a",
                    "!\ue000*",
                    "!\ue000/**",
                ],
            },
        ),
        ("excludes dotted names but admits dotless files", {"paths": ["**", "!**/*.*", "!docs/**"]}),
        ("excludes root and depth-two files only", {"paths": ["**", "!*", "!*/*", "!docs/**"]}),
    ],
)
def test_catch_all_filters_are_rejected(failure: str, options: dict[str, object]) -> None:
    with pytest.raises(AssertionError, match="admits"):
        assert_scoped_trigger("example.yml:push", options, exempt=False, tracked=TRACKED)


@pytest.mark.parametrize(
    "options",
    [
        {"paths": ["scripts/**"]},
        {"paths": ["src/**", "pyproject.toml"]},
        {"paths": ["**/*.py"]},
        {"paths-ignore": ["docs/**", "*.md"]},
    ],
)
def test_narrowing_filters_pass(options: dict[str, object]) -> None:
    assert_scoped_trigger("example.yml:push", options, exempt=False, tracked=TRACKED)


def test_share_limit_is_strictly_greater_than() -> None:
    tracked = tuple(f"f{i}.py" for i in range(17)) + ("docs/a.md", "docs/b.md", "docs/c.md")
    assert 17 / len(tracked) == MAX_ADMITTED_SHARE
    assert_scoped_trigger("example.yml:push", {"paths-ignore": ["docs/**"]}, exempt=False, tracked=tracked)
    with pytest.raises(AssertionError, match="adds no scope"):
        assert_scoped_trigger("example.yml:push", {"paths-ignore": ["docs/a.md"]}, exempt=False, tracked=tracked)


@pytest.mark.parametrize(
    ("options", "exempt", "message"),
    [
        ({}, False, "needs an Actions path filter"),
        ({"paths": ["a"], "paths-ignore": ["b"]}, False, "either paths or paths-ignore"),
        ({"paths": ["scripts/**"]}, True, "remove stale exemption"),
        ({"paths": []}, False, "nonempty pattern"),
        ({"paths": ["!docs/**"]}, False, "positive pattern"),
    ],
)
def test_filter_shape_errors(options: dict[str, object], exempt: bool, message: str) -> None:
    with pytest.raises(AssertionError, match=message):
        assert_scoped_trigger("example.yml:push", options, exempt=exempt, tracked=TRACKED)


def test_an_empty_tree_cannot_pass() -> None:
    with pytest.raises(AssertionError, match="no tracked files"):
        assert_scoped_trigger("example.yml:push", {"paths-ignore": ["docs/**"]}, exempt=False, tracked=())


def _repo(tmp_path: Path, workflows: dict[str, str]) -> Path:
    for name in TRACKED:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x\n")
    for name, body in workflows.items():
        (tmp_path / ".github/workflows" / name).write_text(body)
    git = shutil.which("git")
    assert git is not None
    subprocess.run([git, "init", "-q", str(tmp_path)], check=True)
    subprocess.run([git, "-C", str(tmp_path), "add", "-A"], check=True)
    return tmp_path


SCOPED = "on:\n  push:\n    branches: [main]\n    paths: ['scripts/**']\n"
UNSCOPED = "on:\n  push:\n    branches: [main]\n"
EXEMPT = "# EXEMPT(reason) every push must run\non:\n  push:\n    branches: [main]\n"
OTHER_BRANCH = "on:\n  push:\n    branches: [release]\n"


def test_git_tracked_paths_reads_the_index(tmp_path: Path) -> None:
    root = _repo(tmp_path, {"ci.yml": SCOPED})
    assert set(git_tracked_paths(root)) == set(TRACKED)


def test_audit_passes_a_scoped_repo(tmp_path: Path) -> None:
    root = _repo(tmp_path, {"ci.yml": SCOPED, "all.yml": EXEMPT, "rel.yml": OTHER_BRANCH})
    assert audit_workflow_scope(root, {"all.yml:push": "deploys every merge"}, min_push_triggers=2) == []


def test_audit_reports_every_problem(tmp_path: Path) -> None:
    root = _repo(tmp_path, {"ci.yml": UNSCOPED, "all.yml": UNSCOPED})
    problems = audit_workflow_scope(
        root,
        {"all.yml:push": " ", "gone.yml:push": "removed workflow"},
        min_push_triggers=3,
    )
    assert any("expected at least 3" in p for p in problems)
    assert any(p.startswith("ci.yml:push needs an Actions path filter") for p in problems)
    assert any("gone.yml:push: stale exemption" in p for p in problems)
    assert any("all.yml:push: record why" in p for p in problems)
    assert any("all.yml:push: add a EXEMPT( signpost" in p for p in problems)
