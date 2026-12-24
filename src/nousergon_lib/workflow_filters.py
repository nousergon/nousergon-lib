"""Evaluate GitHub Actions branch and path filters on concrete repo inputs.

The patterns follow GitHub's documented grammar: ``*`` stops at ``/``, ``?`` and ``+`` act on the character before
them, a pattern that starts with ``!`` excludes, and the last pattern that matches decides.

:func:`audit_workflow_scope` lists every push-to-main and pull request trigger of a repository that its path filter
does not narrow, judged against the tracked files. A test in the repository asserts that the list is empty and names
the exemptions.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Iterable, Mapping
from functools import lru_cache
from pathlib import Path
from typing import cast

import yaml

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
    """Return whether a workflow's push trigger options admit the given branch."""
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


# A scope that admits most of the tree adds no scope. Measured on 2026-12-18:
# the widest legitimate filter in the fleet admitted 0.746 of tracked files
# (a paths-ignore list); a catch-all extension list admitted 0.896-0.916.
MAX_ADMITTED_SHARE = 0.85

def _unnamed_paths(patterns: list[str], tracked: tuple[str, ...]) -> Iterable[str]:
    """Probe wildcard matches independent of any name in the allow-list.

    A fresh non-ASCII character cannot occur in a literal or match one of the
    Actions grammar's ASCII character ranges. Test both dotless filenames and
    unnamed extensions, and go deeper than any fixed-depth exclusion.
    """
    used = set("".join((*patterns, *tracked)))
    for codepoint in range(0xE000, 0x110000):
        name = chr(codepoint)
        if name not in used:
            break
    else:
        raise AssertionError("no unused character for the unnamed-path check")
    filename = f"{name}.{name}"
    for depth in range(max(pattern.count("/") for pattern in patterns) + 2):
        prefix = f"{name}/" * depth
        yield prefix + name
        yield prefix + filename


def assert_scoped_trigger(
    key: str, options: dict[str, object], *, exempt: bool, tracked: Iterable[str],
) -> None:
    """Fail unless a scoped trigger has a path filter that narrows what runs it.

    Two effect rules, so no spelling of a catch-all passes:

    * a ``paths`` allow-list must name what it covers: it may not admit an
      unnamed root file or a file in an unnamed top-level directory
      (``['*']``, ``['**', '!README.md']``). Write a deny-list as
      ``paths-ignore`` so the share rule grades it;
    * a filter of either kind may not admit more than ``MAX_ADMITTED_SHARE``
      of the tracked files (an extension list naming every common type).
    """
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
    ignore = field == "paths-ignore"
    files = tuple(tracked)
    if not files:
        raise AssertionError(f"{key}: no tracked files to grade the filter against")
    if not ignore:
        for path in _unnamed_paths(cast(list[str], options[field]), files):
            if _admitted(path, rules, default=False):
                raise AssertionError(
                    f"{key}: paths admits files it does not name (e.g. {path!r}); "
                    "list what the job reads, or write the exclusions as paths-ignore"
                )
    admitted = sum(_admitted(path, rules, default=ignore) for path in files)
    if admitted > MAX_ADMITTED_SHARE * len(files):
        raise AssertionError(
            f"{key}: {field} admits {admitted} of {len(files)} tracked files "
            f"(over {MAX_ADMITTED_SHARE:.0%}) and adds no scope"
        )


def workflow_triggers(workflow_dir: Path) -> dict[str, dict[str, object]]:
    """Map ``<file>:<event>`` to the options of every push-to-main and PR trigger."""
    triggers: dict[str, dict[str, object]] = {}
    for path in sorted([*workflow_dir.glob("*.yml"), *workflow_dir.glob("*.yaml")]):
        document = yaml.safe_load(path.read_text())
        if not isinstance(document, dict):
            raise AssertionError(f"{path.name}: workflow is not a mapping")
        for event, options in scoped_workflow_events(
            cast(dict[object, object], document), source=path.name,
        ).items():
            triggers[f"{path.name}:{event}"] = options
    return triggers


def audit_workflow_scope(
    root: Path,
    exemptions: Mapping[str, str],
    *,
    min_push_triggers: int,
    workflow_dir: str = ".github/workflows",
    signpost: str = "EXEMPT(",
) -> list[str]:
    """Every reason a repo's push-to-main and PR triggers are not scoped.

    A trigger is scoped when its path filter passes ``assert_scoped_trigger``,
    or it is exempt with a written reason and a ``signpost`` in its own file.
    ``min_push_triggers`` is the repo's non-vacuity floor: a scan that finds
    fewer push triggers has read the wrong directory, not a clean repo.
    """
    directory = root / workflow_dir
    triggers = workflow_triggers(directory)
    problems: list[str] = []
    pushes = sum(key.endswith(":push") for key in triggers)
    if pushes < min_push_triggers:
        problems.append(f"{directory}: found {pushes} push-to-main triggers, expected at least {min_push_triggers}")
    tracked = git_tracked_paths(root)
    for key, options in sorted(triggers.items()):
        try:
            assert_scoped_trigger(key, options, exempt=key in exemptions, tracked=tracked)
        except AssertionError as exc:
            problems.append(str(exc))
    for key in sorted(exemptions):
        if key not in triggers:
            problems.append(f"{key}: stale exemption, no such scoped trigger")
            continue
        if not exemptions[key].strip():
            problems.append(f"{key}: record why every event must run")
        name = key.rsplit(":", 1)[0]
        if signpost not in (directory / name).read_text():
            problems.append(f"{key}: add a {signpost} signpost beside the trigger")
    return problems
