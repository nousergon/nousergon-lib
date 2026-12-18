"""Contract tests for the shared repo-tree exclusion set."""

from __future__ import annotations

from pathlib import Path

import pytest

from nousergon_lib import scan_exclusions as sx


def test_worktrees_is_excluded() -> None:
    """The name whose absence double-counts a checkout. Asserted by itself,
    because the set can be edited and every other member restated without it."""
    assert ".worktrees" in sx.EXCLUDED_DIR_NAMES


@pytest.mark.parametrize(
    "name", [".git", ".venv", "venv", "node_modules", "__pycache__", "build", "dist"]
)
def test_the_usual_non_source_directories_are_excluded(name: str) -> None:
    assert name in sx.EXCLUDED_DIR_NAMES


def test_a_file_inside_a_worktree_is_not_counted(tmp_path: Path) -> None:
    """One real module and one copy under ``.worktrees/``: one site, not two."""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "agent.py").write_text("X = 1\n")
    copy = tmp_path / ".worktrees" / "checkout-two" / "pkg"
    copy.mkdir(parents=True)
    (copy / "agent.py").write_text("X = 1\n")

    found = [p.relative_to(tmp_path).as_posix() for p in sx.iter_files(tmp_path)]
    assert found == ["pkg/agent.py"]


def test_only_directory_components_are_excluded(tmp_path: Path) -> None:
    """A FILE named like an excluded directory is still source."""
    (tmp_path / "build.py").write_text("X = 1\n")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "out.py").write_text("X = 1\n")
    assert [p.name for p in sx.iter_files(tmp_path)] == ["build.py"]


def test_a_path_outside_the_root_is_not_excluded(tmp_path: Path) -> None:
    assert sx.is_excluded(tmp_path / "other" / ".git" / "x.py", tmp_path / "root") is False


def test_iter_files_honours_the_pattern_and_sorts(tmp_path: Path) -> None:
    for name in ("b.yml", "a.yml", "c.py"):
        (tmp_path / name).write_text("")
    (tmp_path / "sub").mkdir()
    assert [p.name for p in sx.iter_files(tmp_path, "*.yml")] == ["a.yml", "b.yml"]
