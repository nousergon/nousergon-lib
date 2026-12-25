"""
config.py — canonical experiment-package-first config resolution.

A config file is looked up under each config root in this order: the
experiment package (``experiments/$ALPHA_ENGINE_EXPERIMENT_ID/<subdir>/<file>``),
then the legacy top-level copy (``<subdir>/<file>``), then a repo-local
fallback supplied by the caller.

``NOUSERGON_CONFIG_ROOT`` names the only config root; otherwise the roots are
``~/alpha-engine-config`` and ``<repo_root>/../alpha-engine-config``.

It returns *paths*, not parsed config; each consumer keeps its own parse and
validation. Divergences are exposed as options with defaults, so a consumer
can adopt the helper without losing its specifics::

    from nousergon_lib.config import resolve_experiment_config

    path = resolve_experiment_config(
        "executor", "risk.yaml",
        repo_root=Path(__file__).parent.parent,
        resolve=True,
        resolve_symlinks=True,
        exclude_suffixes=(".example",),
    )
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Union

__all__ = ["resolve_experiment_config", "DEFAULT_EXPERIMENT_ID", "CONFIG_ROOT_ENV"]

# The experiment slot used when ``ALPHA_ENGINE_EXPERIMENT_ID`` is unset.
DEFAULT_EXPERIMENT_ID = "reference"

# The variable a host sets to name the one folder experiment configuration is
# read from. When it has a value, that folder is the only config root.
CONFIG_ROOT_ENV = "NOUSERGON_CONFIG_ROOT"

_CONFIG_REPO_DIRNAME = "alpha-engine-config"

PathLike = Union[str, os.PathLike[str]]


def _config_roots(repo_root: Path, github_workspace: str | None) -> list[Path]:
    """Build the ordered config roots.

    A value of ``NOUSERGON_CONFIG_ROOT`` must be an existing directory and is
    then the only root; a typo therefore stops the service instead of silently
    falling back to another root.

    Otherwise the roots are ``~/alpha-engine-config`` and
    ``<repo_root>/../alpha-engine-config``, plus
    ``$GITHUB_WORKSPACE/alpha-engine-config`` when ``github_workspace`` is given.
    """
    env_root = os.environ.get(CONFIG_ROOT_ENV, "")
    if env_root.strip():
        configured = Path(env_root).expanduser()
        if not configured.is_dir():
            raise FileNotFoundError(
                f"{CONFIG_ROOT_ENV} is set to {env_root!r}, which is not a directory. "
                f"It names the only config root searched, so no other root is used."
            )
        return [configured]

    roots = [
        Path.home() / _CONFIG_REPO_DIRNAME,
        repo_root.parent / _CONFIG_REPO_DIRNAME,
    ]
    if github_workspace:
        roots.append(Path(github_workspace) / _CONFIG_REPO_DIRNAME)
    return roots


def _candidate_paths(
    subdir: str,
    filename: str,
    *,
    repo_root: Path,
    experiment_id: str,
    github_workspace: str | None,
    repo_local_fallbacks: Sequence[Path],
) -> list[Path]:
    """Assemble the ordered candidate list: experiment, legacy, local."""
    roots = _config_roots(repo_root, github_workspace)
    candidates: list[Path] = [
        root / "experiments" / experiment_id / subdir / filename for root in roots
    ]
    candidates += [root / subdir / filename for root in roots]
    candidates += list(repo_local_fallbacks)
    return candidates


def _is_excluded(path: Path, exclude_suffixes: Sequence[str]) -> bool:
    """True if ``path`` ends with any excluded suffix (e.g. ``.example``).

    The full name is matched, not ``Path.suffix``: ``config.example.yaml`` has
    suffix ``.yaml`` but must still be excluded by a ``.example`` tail.
    """
    name = path.name
    return any(name.endswith(suffix) for suffix in exclude_suffixes)


def _exists(path: Path, *, resolve_symlinks: bool) -> bool:
    """Existence test, optionally resolving symlinks first.

    With ``resolve_symlinks=True`` the candidate is resolved and tested with
    ``os.path.isfile``, which rejects directories and dangling symlinks.
    """
    if resolve_symlinks:
        return os.path.isfile(os.path.realpath(path))
    return path.exists()


def resolve_experiment_config(
    subdir: str,
    filename: str,
    *,
    repo_root: PathLike,
    extra_fallbacks: Iterable[PathLike] = (),
    repo_local_fallback: PathLike | None = None,
    experiment_id: str | None = None,
    github_workspace: str | bool | None = None,
    resolve: bool = False,
    resolve_symlinks: bool = False,
    exclude_suffixes: Sequence[str] = (),
    error_message: str | None = None,
) -> list[Path] | Path:
    """Resolve a config file experiment-package-first.

    Args:
        subdir: Config subdirectory inside the config repo.
        filename: Config file name.
        repo_root: The consumer repo's root; its parent is searched for a
            sibling ``alpha-engine-config`` clone, and it anchors the default
            repo-local fallback (``<repo_root>/<subdir>/<filename>``).
        extra_fallbacks: Extra repo-local candidates appended after the
            default fallback.
        repo_local_fallback: Override the default repo-local fallback.
        experiment_id: Override the experiment slot. Defaults to
            ``$ALPHA_ENGINE_EXPERIMENT_ID`` or
            :data:`DEFAULT_EXPERIMENT_ID` (``reference``).
        github_workspace: Add ``$GITHUB_WORKSPACE/alpha-engine-config`` as a
            config root. ``True`` reads ``$GITHUB_WORKSPACE`` from the
            environment, a string sets it explicitly; the default omits it.
        resolve: If ``True``, return the first existing candidate and raise
            ``FileNotFoundError`` if none exists. If ``False`` (default),
            return the full ordered candidate list without touching the
            filesystem.
        resolve_symlinks: When resolving, follow symlinks and accept only
            real files; the returned path is then the resolved one.
        exclude_suffixes: Candidate name suffixes that are never a match, and
            are filtered from the returned list too, so the listed candidates
            and the resolution always agree.
        error_message: Override the ``FileNotFoundError`` message when
            ``resolve=True`` and nothing matches.

    Returns:
        With ``resolve=False``: the ordered ``list[Path]`` of candidates. With
        ``resolve=True``: the first existing candidate ``Path``.

    Raises:
        FileNotFoundError: When ``resolve=True`` and no candidate exists, or
            when ``NOUSERGON_CONFIG_ROOT`` does not name a directory.
    """
    repo_root_path = Path(repo_root)

    if experiment_id is None:
        experiment_id = os.environ.get("ALPHA_ENGINE_EXPERIMENT_ID", DEFAULT_EXPERIMENT_ID)

    # True → read the variable; str → use it as given; None/False → no CI root.
    if github_workspace is True:
        ws: str | None = os.environ.get("GITHUB_WORKSPACE")
    elif github_workspace in (None, False):
        ws = None
    else:
        ws = str(github_workspace)

    if repo_local_fallback is not None:
        repo_local_fallbacks: list[Path] = [Path(repo_local_fallback)]
    else:
        repo_local_fallbacks = [repo_root_path / subdir / filename]
    repo_local_fallbacks += [Path(p) for p in extra_fallbacks]

    candidates = _candidate_paths(
        subdir,
        filename,
        repo_root=repo_root_path,
        experiment_id=experiment_id,
        github_workspace=ws,
        repo_local_fallbacks=repo_local_fallbacks,
    )

    if exclude_suffixes:
        candidates = [c for c in candidates if not _is_excluded(c, exclude_suffixes)]

    if not resolve:
        return candidates

    for candidate in candidates:
        if _exists(candidate, resolve_symlinks=resolve_symlinks):
            return Path(os.path.realpath(candidate)) if resolve_symlinks else candidate

    if error_message is None:
        error_message = (
            f"Config {subdir}/{filename} not found. Searched: "
            f"{[str(c) for c in candidates]}"
        )
    raise FileNotFoundError(error_message)
