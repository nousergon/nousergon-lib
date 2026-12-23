"""Synthetic tests for the roster and its declared mirrors.

Tests exercise only synthetic roster documents and source snippets.
"""

from __future__ import annotations

import datetime as dt
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

from nousergon_lib import repo_roster as rr

_VALID = """
    repos:
      - repo: acme/first
        roles: [backlog, code]
      - repo: acme/second
        roles: [code]
      - repo: acme/third
        roles: [backlog]
      - repo: acme/parked
        roles: []
        exclusion_reason: "Archived; read-only."
        reexam: 2027-01-01
    mirrors:
      - repo: acme/second
        path: loaders/l.py
        symbol: BACKLOG_REPOS
        role: backlog
        form: qualified
        reason: "public repo, cannot read the roster"
"""


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    rr.cache_clear()
    yield
    rr.cache_clear()


def _write(tmp_path: Path, body: str, name: str = "roster.yaml") -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(body))
    return path


def test_literal_assignment_scan_reports_source_lines_and_skips_derived_lists() -> None:
    source = (
        'FALLBACK_REPOS = ("example/a",)\n'
        "CODE_REPOS = roster.code_repos()\n"
        'const CODE_REPOS = ["example/b"];\n'
        'export let MORE_REPOS = ["example/c"];\n'
        'OTHER = ["example/d"];\n'
        'var _REPOS_FALLBACK = ["example/e"];\n'
    )
    assert list(rr.literal_assignments(source)) == [
        ("FALLBACK_REPOS", 1),
        ("CODE_REPOS", 3),
        ("MORE_REPOS", 4),
        ("_REPOS_FALLBACK", 6),
    ]


@pytest.mark.parametrize(
    ("source", "entries"),
    [
        ("```js\nexport const CODE_REPOS = ['a', \"b\"];\n```", ["a", "b"]),
        ('UNRELATED_REPOS = ["other"]\nCODE_REPOS = ("a", "b")', ["a", "b"]),
        ('CODE_REPOS = [["nested"], "next"]', ["nested", "next"]),
        ("CODE_REPOS = []", []),
        ("CODE_REPOS = build_repos()", None),
        ('CODE_REPOS = ["unclosed"', None),
    ],
)
def test_mirror_extraction_distinguishes_literal_absence_from_empty_entries(
    source: str, entries: list[str] | None
) -> None:
    assert rr.extract_literal_entries(source, "CODE_REPOS") == entries


def test_missing_inserted_reordered_and_repeated_entries_all_diverge() -> None:
    expected = ["a", "b"]
    assert rr.mirror_difference(expected, ("a", "b")) is None
    assert rr.mirror_difference(expected, ["a", "c"]) == rr.MirrorDifference(["b"], ["c"])
    assert rr.mirror_difference(expected, ["b", "a"]) == rr.MirrorDifference([], [])
    assert rr.mirror_difference(expected, ["a", "a", "b"]) == rr.MirrorDifference([], [])


# ── Roles and order ──────────────────────────────────────────────────────────


def test_roles_are_read_in_file_order_so_position_can_mean_priority(tmp_path: Path) -> None:
    path = _write(tmp_path, _VALID)
    assert rr.backlog_repos(path) == ["acme/first", "acme/third"]
    assert rr.code_repos(path) == ["acme/first", "acme/second"]
    assert rr.all_repos(str(path)) == ["acme/first", "acme/second", "acme/third", "acme/parked"]


def test_a_role_less_row_is_excluded_from_every_role_but_listed_with_its_reason(tmp_path: Path) -> None:
    path = _write(tmp_path, _VALID)
    [row] = rr.excluded_repos(path)
    assert row["repo"] == "acme/parked"
    assert row["exclusion_reason"] == "Archived; read-only."
    assert row["reexam"] == dt.date(2027, 1, 1)
    assert "acme/parked" not in rr.backlog_repos(path) + rr.code_repos(path)


def test_two_rosters_are_validated_and_cached_independently(tmp_path: Path) -> None:
    a = _write(tmp_path, "repos:\n  - repo: acme/a\n    roles: [code]\n", "a.yaml")
    b = _write(tmp_path, "repos:\n  - repo: acme/b\n    roles: [code]\n", "b.yaml")
    assert rr.code_repos(a) == ["acme/a"]
    assert rr.code_repos(b) == ["acme/b"]


def test_cache_clear_rereads_an_edited_roster(tmp_path: Path) -> None:
    path = _write(tmp_path, "repos:\n  - repo: acme/a\n    roles: [code]\n")
    assert rr.code_repos(path) == ["acme/a"]
    _ = path.write_text("repos:\n  - repo: acme/b\n    roles: [code]\n")
    assert rr.code_repos(path) == ["acme/a"]
    rr.cache_clear()
    assert rr.code_repos(path) == ["acme/b"]


# ── Fail loud: repos block ───────────────────────────────────────────────────

_REPO_ERRORS = (
    ("roleless_row_without_reason", "repos:\n  - repo: acme/x\n    roles: []\n", "exclusion_reason"),
    (
        "roleless_row_without_reexam",
        'repos:\n  - repo: acme/x\n    roles: []\n    exclusion_reason: "because"\n',
        "no 'reexam' date",
    ),
    (
        "roleless_row_with_unparseable_reexam",
        'repos:\n  - repo: acme/x\n    roles: []\n    exclusion_reason: "because"\n    reexam: "next tuesday"\n',
        "YYYY-MM-DD",
    ),
    ("unknown_role", "repos:\n  - repo: acme/x\n    roles: [backlog, sekret]\n", "unknown role"),
    (
        "duplicate_repo",
        "repos:\n  - repo: acme/x\n    roles: [code]\n  - repo: acme/x\n    roles: [backlog]\n",
        "more than once",
    ),
    ("repo_not_owner_slash_name", "repos:\n  - repo: bare\n    roles: [code]\n", "must be 'owner/name'"),
    ("row_without_repo_key", "repos:\n  - roles: [code]\n", "every row needs a 'repo' key"),
    ("roles_not_a_list", "repos:\n  - repo: acme/x\n    roles: code\n", "'roles' must be a list"),
    ("roles_not_strings", "repos:\n  - repo: acme/x\n    roles: [1]\n", "'roles' must be a list"),
    ("no_repos_key", "mirrors: []\n", "expected a top-level 'repos:' key"),
    ("top_level_not_a_mapping", "- acme/x\n", "expected a top-level 'repos:' key"),
    ("empty_repos_list", "repos: []\n", "'repos' must be a non-empty list"),
    ("invalid_yaml", "repos: [unclosed\n", "not valid YAML"),
)


@pytest.mark.parametrize(("body", "match"), [c[1:] for c in _REPO_ERRORS], ids=[c[0] for c in _REPO_ERRORS])
def test_a_malformed_roster_raises_rather_than_yielding_a_partial_list(tmp_path: Path, body: str, match: str) -> None:
    path = _write(tmp_path, body)
    with pytest.raises(rr.RepoRosterError, match=match):
        _ = rr.all_repos(path)


def test_missing_file_raises_rather_than_falling_back(tmp_path: Path) -> None:
    """No built-in fallback: a caller sweeping the wrong repo set is the failure
    this module exists to prevent."""
    with pytest.raises(rr.RepoRosterError, match="not found"):
        _ = rr.all_repos(tmp_path / "absent.yaml")


def test_a_failed_load_is_not_cached_as_a_success(tmp_path: Path) -> None:
    path = tmp_path / "late.yaml"
    with pytest.raises(rr.RepoRosterError, match="not found"):
        _ = rr.all_repos(path)
    _ = _write(tmp_path, "repos:\n  - repo: acme/a\n    roles: [code]\n", "late.yaml")
    assert rr.all_repos(path) == ["acme/a"]


# ── Fail loud: mirrors block ─────────────────────────────────────────────────

_MIRROR_BASE = "repos:\n  - repo: acme/a\n    roles: [code]\n"
_MIRROR_ROW = (
    "  - repo: {repo}\n    path: x.py\n    symbol: CODE_REPOS\n    role: {role}\n    form: {form}\n    reason: test\n"
)

_MIRROR_ERRORS = (
    (
        "missing_reason",
        "mirrors:\n  - repo: acme/a\n    path: x.py\n    symbol: CODE_REPOS\n    role: code\n    form: bare\n",
        "missing required key",
    ),
    (
        "unknown_repo",
        "mirrors:\n" + _MIRROR_ROW.format(repo="acme/ghost", role="code", form="bare"),
        "not a roster row",
    ),
    ("unknown_role", "mirrors:\n" + _MIRROR_ROW.format(repo="acme/a", role="sekret", form="bare"), "unknown role"),
    ("unknown_form", "mirrors:\n" + _MIRROR_ROW.format(repo="acme/a", role="code", form="csv"), "unknown form"),
    (
        "duplicate_mirror",
        "mirrors:\n" + _MIRROR_ROW.format(repo="acme/a", role="code", form="bare") * 2,
        "declared more than once",
    ),
    ("row_not_a_mapping", "mirrors:\n  - acme/a\n", "mirror row must be a mapping"),
    ("block_not_a_list", "mirrors: acme/a\n", "'mirrors' must be a list"),
)


@pytest.mark.parametrize(("block", "match"), [c[1:] for c in _MIRROR_ERRORS], ids=[c[0] for c in _MIRROR_ERRORS])
def test_a_malformed_mirror_raises(tmp_path: Path, block: str, match: str) -> None:
    path = _write(tmp_path, _MIRROR_BASE + block)
    with pytest.raises(rr.RepoRosterError, match=match):
        _ = rr.mirrors(path)


def test_mirrors_on_a_non_mapping_document_raise(tmp_path: Path) -> None:
    path = _write(tmp_path, "- acme/a\n")
    with pytest.raises(rr.RepoRosterError, match="expected a YAML mapping at the top level"):
        _ = rr.mirrors(path)


def test_an_absent_mirrors_block_means_no_mirrors(tmp_path: Path) -> None:
    assert rr.mirrors(_write(tmp_path, _MIRROR_BASE)) == []


def test_mirrors_return_exactly_the_declared_keys(tmp_path: Path) -> None:
    path = _write(tmp_path, _VALID)
    assert rr.mirrors(path) == [
        {
            "repo": "acme/second",
            "path": "loaders/l.py",
            "symbol": "BACKLOG_REPOS",
            "role": "backlog",
            "form": "qualified",
            "reason": "public repo, cannot read the roster",
        }
    ]


def test_expected_mirror_entries_respects_form(tmp_path: Path) -> None:
    path = _write(tmp_path, _VALID)
    assert rr.expected_mirror_entries(path, {"role": "backlog", "form": "qualified"}) == rr.backlog_repos(path)
    assert rr.expected_mirror_entries(path, {"role": "backlog", "form": "bare"}) == ["first", "third"]
