"""Loader and validator for a repository roster: one YAML file that classifies
every repository of an organisation by role.

The roster replaces hand-kept repository lists scattered across scripts, which
drift apart because every copy looks authoritative on its own. Callers ask the
roster instead::

    from nousergon_lib import repo_roster

    for repo in repo_roster.backlog_repos(ROSTER_PATH):
        ...

Functions that read the roster take its path as their first argument; the
library holds no roster and no default location. A consumer binds its own path once
(for example with a thin module that passes its path through). Parsing and
validation are cached per resolved path; :func:`cache_clear` drops the cache.

**Document shape.** A top-level mapping with a ``repos:`` list and an optional
``mirrors:`` list::

    repos:
      - repo: owner/name
        roles: [backlog, code]
      - repo: owner/other
        roles: []
        exclusion_reason: "Why this repository holds no role."
        reexam: 2027-01-01
    mirrors:
      - repo: owner/name
        path: path/in/that/repo.py
        symbol: CODE_REPOS
        role: code
        form: bare
        reason: "Why this consumer cannot read the roster."

**Roles.** ``backlog`` marks a repository whose issues are a groomed backlog;
``code`` marks one that receives pull requests. Row order is preserved, so a
caller may read list position as priority.

**Mirrors.** A consumer that cannot read the roster (for example a public
repository, when the roster is private) may carry a literal copy of a role's
membership, but only when the roster declares it in ``mirrors:``.
:func:`expected_mirror_entries` gives the exact list such a copy must equal, so a
drift check can assert equality. A mirror is legal; a mirror that drifts is a
failure for that check to report.

**Fail loud.** A missing file, invalid YAML, a malformed row, a duplicate repo,
an unknown role, a role-less row without a written ``exclusion_reason`` and an
ISO ``reexam`` date, or a malformed mirror row raises :class:`RepoRosterError`.
There is no fallback to a built-in list: a caller that silently swept the wrong
repository set is the failure this module exists to prevent.

Depends on PyYAML only.
"""

from __future__ import annotations

import datetime as _dt
import os
import re
from collections.abc import Iterator, Sequence
from functools import cache
from pathlib import Path
from typing import NamedTuple, TypedDict, Union, cast

import yaml
from typing_extensions import Required

__all__ = [
    "MIRROR_REQUIRED_KEYS",
    "VALID_MIRROR_FORMS",
    "VALID_ROLES",
    "ExcludedRosterRow",
    "MirrorDifference",
    "MirrorRow",
    "RepoRosterError",
    "RosterDoc",
    "RosterRow",
    "all_repos",
    "backlog_repos",
    "cache_clear",
    "code_repos",
    "excluded_repos",
    "expected_mirror_entries",
    "extract_literal_entries",
    "literal_assignments",
    "load_rows",
    "mirror_difference",
    "mirrors",
    "repos_with_role",
]

RosterPath = Union[str, "os.PathLike[str]"]
"""A roster location: a string or any path-like object."""

VALID_ROLES = frozenset({"backlog", "code"})

#: A mirror lists entries either as ``owner/name`` (qualified) or ``name`` (bare).
VALID_MIRROR_FORMS = frozenset({"qualified", "bare"})

#: Every key a ``mirrors:`` row must carry, each a non-blank string.
MIRROR_REQUIRED_KEYS = ("repo", "path", "symbol", "role", "form", "reason")

_LITERAL_ASSIGNMENT = re.compile(
    r"^(?:export\s+)?(?:const|let|var)?\s*"
    r"(?P<symbol>[A-Za-z_][A-Za-z0-9_]*REPOS[A-Za-z0-9_]*)\s*=\s*[\[(]",
    re.MULTILINE,
)


class RosterRow(TypedDict, total=False):
    """A validated row from the roster's ``repos`` block."""

    repo: Required[str]
    roles: list[str]
    exclusion_reason: str
    reexam: _dt.date | str


class MirrorRow(TypedDict):
    """A validated declaration from the roster's ``mirrors`` block."""

    repo: str
    path: str
    symbol: str
    role: str
    form: str
    reason: str


class MirrorDifference(NamedTuple):
    """Membership differences for two unequal ordered mirror lists.

    Both lists are empty when only entry order or repetition differs.
    """

    missing: list[str]
    extra: list[str]


class ExcludedRosterRow(TypedDict):
    """A validated role-less row, including its mandatory review metadata."""

    repo: str
    roles: list[str]
    exclusion_reason: str
    reexam: _dt.date | str


class RosterDoc(TypedDict, total=False):
    """The portions of the YAML document consumed by this module."""

    repos: object
    mirrors: object


class RepoRosterError(RuntimeError):
    """Raised when the roster is missing, malformed, or internally inconsistent."""


def _key(path: RosterPath) -> str:
    """One cache key per file, however the caller spells its path."""
    return str(Path(path).resolve())


@cache
def _read(key: str) -> object:
    roster_path = Path(key)
    if not roster_path.exists():
        raise RepoRosterError(f"repo roster not found at {roster_path}")
    try:
        return cast(object, yaml.safe_load(roster_path.read_text()))
    except yaml.YAMLError as exc:
        raise RepoRosterError(f"repo roster is not valid YAML: {exc}") from exc


def _load_doc(key: str) -> RosterDoc:
    data = _read(key)
    if not isinstance(data, dict):
        raise RepoRosterError(f"{key}: expected a YAML mapping at the top level")
    return cast(RosterDoc, data)


def _validate_exclusion(roster_path: str, repo: str, row: dict[object, object]) -> None:
    """A role-less row must say why and when to look again.

    This keeps the roster a total classifier rather than a place repositories
    go to be quietly forgotten.
    """
    raw_reason = row.get("exclusion_reason")
    reason = raw_reason.strip() if isinstance(raw_reason, str) else ""
    if not reason:
        raise RepoRosterError(
            f"{roster_path}: {repo!r} has no roles and no 'exclusion_reason'. "
            "A repo excluded from every role must say why."
        )
    reexam = row.get("reexam")
    if not isinstance(reexam, (_dt.date, str)) or not str(reexam).strip():
        raise RepoRosterError(f"{roster_path}: {repo!r} has an exclusion_reason but no 'reexam' date.")
    try:
        _dt.date.fromisoformat(str(reexam))
    except ValueError as exc:
        raise RepoRosterError(f"{roster_path}: {repo!r} 'reexam' must be YYYY-MM-DD; got {reexam!r}") from exc


@cache
def _load(key: str) -> tuple[RosterRow, ...]:
    roster_path = key
    data = _read(key)
    if not isinstance(data, dict) or "repos" not in data:
        raise RepoRosterError(f"{roster_path}: expected a top-level 'repos:' key")

    document = cast(dict[object, object], data)
    rows = document["repos"]
    if not isinstance(rows, list) or not rows:
        raise RepoRosterError(f"{roster_path}: 'repos' must be a non-empty list")
    row_values = cast(list[object], rows)

    seen: set[str] = set()
    validated_rows: list[RosterRow] = []
    for raw_row in row_values:
        if not isinstance(raw_row, dict) or "repo" not in raw_row:
            raise RepoRosterError(f"{roster_path}: every row needs a 'repo' key; got {raw_row!r}")
        row = cast(dict[object, object], raw_row)

        repo = row["repo"]
        if not isinstance(repo, str) or "/" not in repo:
            raise RepoRosterError(f"{roster_path}: {repo!r} must be 'owner/name'")
        if repo in seen:
            raise RepoRosterError(f"{roster_path}: {repo!r} listed more than once")
        seen.add(repo)

        roles = row.get("roles", [])
        if not isinstance(roles, list):
            raise RepoRosterError(f"{roster_path}: {repo!r} 'roles' must be a list")
        role_values = cast(list[object], roles)
        if not all(isinstance(role, str) for role in role_values):
            raise RepoRosterError(f"{roster_path}: {repo!r} 'roles' must be a list")

        unknown = set(cast(list[str], role_values)) - VALID_ROLES
        if unknown:
            raise RepoRosterError(
                f"{roster_path}: {repo!r} has unknown role(s) {sorted(unknown)}; valid roles are {sorted(VALID_ROLES)}"
            )

        if not role_values:
            _validate_exclusion(roster_path, repo, row)

        validated_rows.append(cast(RosterRow, row))

    return tuple(validated_rows)


def load_rows(path: RosterPath) -> tuple[RosterRow, ...]:
    """Every validated ``repos:`` row, in file order."""
    return _load(_key(path))


def repos_with_role(path: RosterPath, role: str) -> list[str]:
    """Repos holding ``role``, in roster order."""
    return [r["repo"] for r in load_rows(path) if role in r.get("roles", [])]


def backlog_repos(path: RosterPath) -> list[str]:
    """Repos whose GitHub Issues are a groomed backlog.

    Order follows the roster file top to bottom, so a caller may treat list
    position as priority.
    """
    return repos_with_role(path, "backlog")


def code_repos(path: RosterPath) -> list[str]:
    """Repos that receive pull requests (swept for PR accounting)."""
    return repos_with_role(path, "code")


def all_repos(path: RosterPath) -> list[str]:
    """Every repo declared in the roster, regardless of role."""
    return [r["repo"] for r in load_rows(path)]


def excluded_repos(path: RosterPath) -> list[ExcludedRosterRow]:
    """Rows declaring no role, with their written reason and re-exam date."""
    return [cast(ExcludedRosterRow, dict(r)) for r in load_rows(path) if not r.get("roles")]


@cache
def _load_mirrors(key: str) -> tuple[MirrorRow, ...]:
    """Validated ``mirrors:`` rows. Empty tuple when the block is absent."""
    raw_rows = _load_doc(key).get("mirrors")
    if raw_rows is None:
        row_values: list[object] = []
    elif not isinstance(raw_rows, list):
        raise RepoRosterError("roster 'mirrors' must be a list")
    else:
        row_values = cast(list[object], raw_rows)

    declared = {r["repo"] for r in _load(key)}
    seen: set[tuple[str, str, str]] = set()
    validated_rows: list[MirrorRow] = []
    for raw_row in row_values:
        if not isinstance(raw_row, dict):
            raise RepoRosterError(f"mirror row must be a mapping; got {raw_row!r}")
        row = cast(dict[object, object], raw_row)

        missing = [
            key for key in MIRROR_REQUIRED_KEYS if not isinstance(row.get(key), str) or not cast(str, row[key]).strip()
        ]
        if missing:
            raise RepoRosterError(
                f"mirror {row.get('repo')}:{row.get('path')}:{row.get('symbol')} "
                f"is missing required key(s) {missing}. Every mirror must say which "
                f"role it mirrors and WHY it cannot import repo_roster."
            )

        typed_row = cast(MirrorRow, row)
        if typed_row["repo"] not in declared:
            raise RepoRosterError(
                f"mirror declares repo {typed_row['repo']!r}, which is not a roster row. "
                "A mirror lives in a repo the roster classifies."
            )
        if typed_row["role"] not in VALID_ROLES:
            raise RepoRosterError(
                f"mirror {typed_row['repo']}:{typed_row['path']}:{typed_row['symbol']} has unknown role "
                f"{typed_row['role']!r}; valid roles are {sorted(VALID_ROLES)}"
            )
        if typed_row["form"] not in VALID_MIRROR_FORMS:
            raise RepoRosterError(
                f"mirror {typed_row['repo']}:{typed_row['path']}:{typed_row['symbol']} has unknown form "
                f"{typed_row['form']!r}; valid forms are {sorted(VALID_MIRROR_FORMS)}"
            )

        mirror_key = (typed_row["repo"], typed_row["path"], typed_row["symbol"])
        if mirror_key in seen:
            raise RepoRosterError(f"mirror {mirror_key} declared more than once")
        seen.add(mirror_key)

        validated_rows.append(typed_row)

    return tuple(validated_rows)


def mirrors(path: RosterPath) -> list[dict[str, str]]:
    """Declared literal copies of a role's membership, in consumers that cannot
    read the roster. A drift check asserts each one EQUAL to
    :func:`expected_mirror_entries` for its row."""
    return [{key: row[key] for key in MIRROR_REQUIRED_KEYS} for row in _load_mirrors(_key(path))]


def expected_mirror_entries(path: RosterPath, row: dict[str, str]) -> list[str]:
    """The exact list a given mirror row must contain, in roster order and in
    the mirror's declared form."""
    repos = repos_with_role(path, row["role"])
    if row["form"] == "bare":
        return [r.split("/", 1)[1] for r in repos]
    return list(repos)


def literal_assignments(text: str) -> Iterator[tuple[str, int]]:
    """Yield repository-list symbols and their one-based match lines.

    Recognizes bracket and tuple assignments to identifiers containing
    ``REPOS``. The same shapes work in source files and fenced code blocks.
    """
    for match in _LITERAL_ASSIGNMENT.finditer(text):
        yield match.group("symbol"), text.count("\n", 0, match.start()) + 1


def extract_literal_entries(text: str, symbol: str) -> list[str] | None:
    """Read quoted entries from the first literal assignment to ``symbol``.

    Returns ``None`` if no assignment matches or its delimiter is unclosed.
    An empty literal returns an empty list.
    """
    for match in _LITERAL_ASSIGNMENT.finditer(text):
        if match.group("symbol") != symbol:
            continue
        start = match.end()
        opener = text[start - 1]
        closer = "]" if opener == "[" else ")"
        depth = 1
        for index in range(start, len(text)):
            if text[index] == opener:
                depth += 1
            elif text[index] == closer:
                depth -= 1
                if depth == 0:
                    return re.findall(r"""['"]([^'"]+)['"]""", text[start:index])
        return None
    return None


def mirror_difference(expected: Sequence[str], actual: Sequence[str]) -> MirrorDifference | None:
    """Return ``None`` for an exact ordered match, otherwise list membership differences."""
    if list(expected) == list(actual):
        return None
    return MirrorDifference(
        [entry for entry in expected if entry not in actual],
        [entry for entry in actual if entry not in expected],
    )


def cache_clear() -> None:
    """Drop every cached parse, so the next call re-reads each roster file."""
    _read.cache_clear()
    _load.cache_clear()
    _load_mirrors.cache_clear()
