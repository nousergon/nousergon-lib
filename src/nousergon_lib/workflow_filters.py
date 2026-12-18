"""Evaluate GitHub Actions branch and path filters on concrete repo inputs."""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path
from typing import cast

# GitHub's filter patterns differ from fnmatch: ? and + repeat the
# preceding character, and a single * does not cross a slash.
_TOKENS = re.compile(r"\\.|\*\*/|\*\*|\*|\[[a-zA-Z0-9-]+\]|[?+]|.", re.DOTALL)
_WILDCARDS = {"**/": r"(?:.*/)?", "**": ".*", "*": "[^/]*"}


@lru_cache(maxsize=512)
def _compile(pattern: str) -> re.Pattern[str]:
    parts: list[str] = []
    repeatable = False
    for token in _TOKENS.findall(pattern):
        if token in _WILDCARDS:
            parts.append(_WILDCARDS[token])
            repeatable = False
        elif token in ("?", "+"):
            if not repeatable:
                raise AssertionError(f"invalid GitHub filter pattern {pattern!r}: {token!r} needs a preceding character")
            parts.append(token)
            repeatable = False
        else:
            parts.append(token if token.startswith("[") and len(token) > 1 else re.escape(token.removeprefix("\\")))
            repeatable = True
    try:
        return re.compile("".join(parts), re.DOTALL)
    except re.error as exc:
        raise AssertionError(f"invalid GitHub filter pattern {pattern!r}: {exc}") from exc


def matches_filter(pattern: str, value: str) -> bool:
    """Match one positive Actions pattern, raising a guard message on invalid input."""
    return _compile(pattern).fullmatch(value) is not None


def _compile_filter(options: dict[str, object], key: str, field: str) -> list[tuple[re.Pattern[str], bool]]:
    patterns = options[field]
    if not isinstance(patterns, list) or not patterns or not all(
        isinstance(pattern, str) and pattern.strip() for pattern in cast(list[object], patterns)
    ):
        raise AssertionError(f"{key}: {field} needs at least one nonempty pattern")
    include = not field.endswith("-ignore")
    rules: list[tuple[re.Pattern[str], bool]] = []
    for pattern in cast(list[str], patterns):
        negative = pattern.startswith("!")
        if not include and negative:
            raise AssertionError(f"{key}: {field} does not support ! exclusion")
        try:
            rules.append((_compile(pattern.removeprefix("!")), include and not negative))
        except AssertionError as exc:
            raise AssertionError(f"{key}: {field}: {exc}") from exc
    if include and not any(rule[1] for rule in rules):
        raise AssertionError(f"{key}: {field} needs a positive pattern")
    return rules


def _admitted(value: str, rules: list[tuple[re.Pattern[str], bool]], *, default: bool) -> bool:
    for pattern, include in reversed(rules):
        if pattern.fullmatch(value):
            return include
    return default


def push_covers_branch(options: dict[str, object], branch: str, *, key: str = "push") -> bool:
    fields = {"branches", "branches-ignore"} & options.keys()
    if len(fields) > 1:
        raise AssertionError(f"{key}: use either branches or branches-ignore")
    if not fields:
        return not {"tags", "tags-ignore"} & options.keys()
    field, = fields
    return _admitted(branch, _compile_filter(options, key, field), default=field == "branches-ignore")


def scoped_workflow_events(document: dict[object, object], *, source: str = "workflow") -> dict[str, dict[str, object]]:
    """Return push-to-main and PR triggers to which the scope guard applies."""
    # PyYAML interprets the bare YAML 1.1 workflow key "on" as boolean True.
    events = document.get("on", document.get(True))
    if isinstance(events, str):
        events = {events: None}
    elif isinstance(events, list):
        events = dict.fromkeys(cast(list[str], events))
    if not isinstance(events, dict):
        raise AssertionError(f"{source}: workflow has no valid on trigger")
    triggers = cast(dict[str, object], events)
    scoped: dict[str, dict[str, object]] = {}
    for event in ("push", "pull_request"):
        if event not in triggers:
            continue
        raw_options = triggers[event]
        if raw_options is not None and not isinstance(raw_options, dict):
            raise AssertionError(f"{source}:{event}: trigger must be a mapping")
        options = {} if raw_options is None else cast(dict[str, object], raw_options)
        if event != "push" or push_covers_branch(options, "main", key=f"{source}:{event}"):
            scoped[event] = options
    return scoped


def git_tracked_paths(root: Path) -> tuple[str, ...]:
    """Read tracked paths, preserving names with whitespace or non-UTF-8 bytes."""
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("git is required to evaluate tracked paths")
    raw = subprocess.check_output([git, "-C", str(root), "ls-files", "-z"])
    return tuple(item.decode("utf-8", errors="surrogateescape") for item in raw.split(b"\0") if item)


def assert_scoped_trigger(
    key: str, options: dict[str, object], *, exempt: bool, tracked: Iterable[str],
) -> None:
    fields = {"paths", "paths-ignore"} & options.keys()
    if len(fields) > 1:
        raise AssertionError(f"{key}: use either paths or paths-ignore")
    if exempt:
        if fields:
            raise AssertionError(f"{key}: remove stale exemption")
        return
    if not fields:
        raise AssertionError(f"{key} needs an Actions path filter or a written exemption")
    field, = fields
    rules = _compile_filter(options, key, field)
    if all(_admitted(path, rules, default=field == "paths-ignore") for path in tracked):
        raise AssertionError(f"{key}: {field} admits every tracked file and adds no scope")
