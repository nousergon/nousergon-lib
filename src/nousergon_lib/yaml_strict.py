"""YAML's safe loader, refusing a mapping that repeats a key at any depth.

PyYAML's ``SafeLoader`` keeps the last value of a repeated key, so a config file
can silently override a setting (a grant, a mode, a route) before any schema
validation sees it. YAML 1.2 requires mapping keys to be unique; this loader
enforces that. One home for every config reader in the fleet.
"""

from __future__ import annotations

from collections.abc import Hashable
from pathlib import Path
from typing import Any, cast

import yaml


class DuplicateKeyError(yaml.constructor.ConstructorError):
    """A mapping repeats a key. The message names the keys, never their values."""


class UniqueKeyLoader(yaml.SafeLoader):
    """``yaml.SafeLoader`` that raises :class:`DuplicateKeyError` on a repeated mapping key."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Hashable, Any]:  # pyright: ignore[reportExplicitAny] -- PyYAML's own signature
        pairs = cast(list[tuple[yaml.Node, yaml.Node]], node.value)
        keys = [str(cast(object, self.construct_object(key, deep=True))) for key, _ in pairs]  # pyright: ignore[reportUnknownMemberType]
        if repeated := sorted({key for key in keys if keys.count(key) > 1}):
            raise DuplicateKeyError(None, None, "mapping repeats the key " + ", ".join(repeated), node.start_mark)
        return super().construct_mapping(node, deep=deep)


class UnreadableError(ValueError):
    """A file could not be read as YAML. The message quotes nothing from it."""


def safe_load_unique(text: str) -> object:
    """``yaml.safe_load`` with unique mapping keys enforced."""
    return cast(object, yaml.load(text, Loader=UniqueKeyLoader))  # noqa: S506 -- UniqueKeyLoader is a SafeLoader


def load_private(path: Path) -> object:
    """:func:`safe_load_unique` of a file whose content must not reach a log.

    Every failure is one :class:`UnreadableError` that gives the error type and,
    where the parser knows it, the line: bytes that are not UTF-8, a repeated key
    and an impossible date (a plain ``ValueError`` in PyYAML) included.
    """
    try:
        return safe_load_unique(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, OverflowError, RecursionError, yaml.YAMLError) as exc:
        mark = exc.problem_mark or exc.context_mark if isinstance(exc, yaml.MarkedYAMLError) else None
        where = f" at line {mark.line + 1}" if mark else ""
        raise UnreadableError(f"cannot read {path}: {type(exc).__name__}{where}") from None
