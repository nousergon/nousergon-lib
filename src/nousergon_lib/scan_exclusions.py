"""The one list of directory names a repository-tree scanner must never walk.

A scanner that walks a checkout with ``rglob`` behind its own private exclusion
set drifts from every other scanner's set. The costly miss is ``.worktrees``: a
git worktree kept inside the checkout is a second copy of the same repository,
so a scanner that walks it counts every file twice, and its result depends on
what happens to be lying around a developer's disk rather than on the
repository. A fresh CI checkout has no worktrees, so CI never sees the fault.

Members are matched against the PARTS of a path relative to the scan root, so a
name here excludes the directory at any depth. Only directory components are
tested: a file named ``build`` is still scanned, a file inside ``build/`` is not.

Stdlib only.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

__all__ = ["EXCLUDED_DIR_NAMES", "is_excluded", "iter_files"]

#: Directory names never walked by a repo-tree scan.
#:
#: - ``.worktrees`` — a git worktree is a SECOND checkout of the same repo.
#:   Its files are copies; counting them double-counts the repo.
#: - ``.git`` — VCS internals, including the per-worktree admin dirs.
#: - ``.venv`` / ``venv`` / ``env`` / ``.tox`` / ``node_modules`` — installed
#:   third-party code. Never the repo's own source, and large enough to make a
#:   scan slow as well as wrong.
#: - ``__pycache__`` / ``.pytest_cache`` / ``.mypy_cache`` / ``.ruff_cache`` —
#:   build and tool caches, derived from the source already being scanned.
#: - ``build`` / ``dist`` — packaging output, likewise derived.
EXCLUDED_DIR_NAMES: frozenset[str] = frozenset({
    ".worktrees",
    ".git",
    ".venv",
    "venv",
    "env",
    ".tox",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "build",
    "dist",
})


def is_excluded(path: Path, root: Path) -> bool:
    """True when ``path`` lies under an excluded directory beneath ``root``.

    Only the DIRECTORY components are tested — a file named ``build`` is not
    excluded, a file inside ``build/`` is. A path outside ``root`` is never
    excluded.
    """
    try:
        rel = path.relative_to(root)
    except ValueError:
        return False
    return bool(EXCLUDED_DIR_NAMES & set(rel.parts[:-1]))


def iter_files(root: Path, pattern: str = "*.py") -> Iterable[Path]:
    """Every file under ``root`` matching ``pattern``, excluded dirs skipped.

    Sorted, so a caller's output order is a property of the repo rather than
    of the filesystem.
    """
    for path in sorted(root.rglob(pattern)):
        if not path.is_file():
            continue
        if is_excluded(path, root):
            continue
        yield path
