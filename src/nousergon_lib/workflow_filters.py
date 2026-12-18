"""Evaluate GitHub Actions branch and path filters on concrete repo inputs."""

from __future__ import annotations

import re
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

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


def _compile_filter(options: dict[str, Any], key: str, field: str) -> list[tuple[re.Pattern[str], bool]]:
    patterns = options[field]
    assert isinstance(patterns, list) and patterns and all(
        isinstance(pattern, str) and pattern.strip() for pattern in patterns
    ), f"{key}: {field} needs at least one nonempty pattern"
    include = not field.endswith("-ignore")
    rules = []
    for pattern in patterns:
        negative = pattern.startswith("!")
        assert include or not negative, f"{key}: {field} does not support ! exclusion"
        try:
            rules.append((_compile(pattern.removeprefix("!")), include and not negative))
        except AssertionError as exc:
            raise AssertionError(f"{key}: {field}: {exc}") from exc
    assert not include or any(rule[1] for rule in rules), f"{key}: {field} needs a positive pattern"
    return rules


def _admitted(value: str, rules: list[tuple[re.Pattern[str], bool]], *, default: bool) -> bool:
    for pattern, include in reversed(rules):
        if pattern.fullmatch(value):
            return include
    return default


def push_covers_branch(options: dict[str, Any], branch: str, *, key: str = "push") -> bool:
    fields = {"branches", "branches-ignore"} & options.keys()
    assert len(fields) <= 1, f"{key}: use either branches or branches-ignore"
    if not fields:
        return not {"tags", "tags-ignore"} & options.keys()
    field, = fields
    return _admitted(branch, _compile_filter(options, key, field), default=field == "branches-ignore")


def scoped_workflow_events(document: dict[str, Any], *, source: str = "workflow") -> dict[str, dict[str, Any]]:
    """Return push-to-main and PR triggers to which the scope guard applies."""
    # PyYAML interprets the bare YAML 1.1 workflow key "on" as boolean True.
    events = document.get("on", document.get(True))
    if isinstance(events, str):
        events = {events: None}
    elif isinstance(events, list):
        events = dict.fromkeys(events)
    assert isinstance(events, dict), f"{source}: workflow has no valid on trigger"
    scoped = {}
    for event in ("push", "pull_request"):
        if event not in events:
            continue
        options = events[event] or {}
        assert isinstance(options, dict), f"{source}:{event}: trigger must be a mapping"
        if event != "push" or push_covers_branch(options, "main", key=f"{source}:{event}"):
            scoped[event] = options
    return scoped


def git_tracked_paths(root: Path) -> tuple[str, ...]:
    """Read tracked paths, preserving names with whitespace or non-UTF-8 bytes."""
    raw = subprocess.check_output(["git", "-C", str(root), "ls-files", "-z"])
    return tuple(item.decode("utf-8", errors="surrogateescape") for item in raw.split(b"\0") if item)


def assert_scoped_trigger(
    key: str, options: dict[str, Any], *, exempt: bool, tracked: Iterable[str],
) -> None:
    fields = {"paths", "paths-ignore"} & options.keys()
    assert len(fields) <= 1, f"{key}: use either paths or paths-ignore"
    if exempt:
        assert not fields, f"{key}: remove stale exemption"
        return
    assert fields, f"{key} needs an Actions path filter or a written exemption"
    field, = fields
    rules = _compile_filter(options, key, field)
    assert any(not _admitted(path, rules, default=field == "paths-ignore") for path in tracked), (
        f"{key}: {field} admits every tracked file and adds no scope"
    )
