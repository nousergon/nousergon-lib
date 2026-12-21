"""Which paths a repository treats as red lines: input data, never code.

The classifier in :mod:`nousergon_lib.redline.diff` reads *what* a change does. Where a fleet keeps the
code that decides its holds, its trading configuration or its decommission manifests is a fact about
that fleet, so it arrives here as a validated document (YAML or JSON) and the classifier carries no
repository's paths.

Every path list is a list of POSIX path prefixes, matched with ``str.startswith`` against a change's
new and old path. ``authority_paths`` are :func:`fnmatch.fnmatchcase` globs. ``ruleset_globs`` are
resolved relative to the policy file and read for the ``required_status_checks`` contexts of GitHub
repository-ruleset JSON exports; a file that cannot be read contributes none.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal, cast

import yaml
from pydantic import BaseModel, ConfigDict, Field


class RedLinePolicy(BaseModel):
    """The red-line paths of one fleet. An empty field holds nothing extra; the content rules still run."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    schema_version: Literal[1]
    #: The code that decides holds, approvals and what merges: any change to it is red line 3.
    guard_code: list[str] = Field(default_factory=lambda: list[str]())
    #: The authority card and core rules: any change is red line 3.
    core: list[str] = Field(default_factory=lambda: list[str]())
    #: Per repository name, the trees whose every changed value is trading configuration (red line 2).
    trading_paths: dict[str, list[str]] = Field(default_factory=lambda: dict[str, list[str]]())
    #: Regenerated from sources that are graded themselves: never a finding.
    generated: list[str] = Field(default_factory=lambda: list[str]())
    #: Manifests whose addition or edit deletes components (red line 4).
    decommission: list[str] = Field(default_factory=lambda: list[str]())
    #: Infrastructure trees where an added ARN, action or principal is an access grant (red line 1).
    template_roots: list[str] = Field(default_factory=lambda: list[str]())
    #: Status-check names a ruleset requires: a condition added to a job of that name skips a guard.
    required_contexts: list[str] = Field(default_factory=lambda: list[str]())
    #: Globs, relative to the policy file, of ruleset exports to read more required contexts from.
    ruleset_globs: list[str] = Field(default_factory=lambda: list[str]())
    #: Globs naming authority-bearing paths (another repository's data, copied in by the caller).
    authority_paths: list[str] = Field(default_factory=lambda: list[str]())


def _contexts(doc: object) -> set[str]:
    out: set[str] = set()
    rules = cast(dict[str, object], doc).get("rules") if isinstance(doc, dict) else None
    for rule in cast(list[object], rules) if isinstance(rules, list) else []:
        if not isinstance(rule, dict) or cast(dict[str, object], rule).get("type") != "required_status_checks":
            continue
        params = cast(dict[str, object], rule).get("parameters")
        checks = cast(dict[str, object], params).get("required_status_checks") if isinstance(params, dict) else None
        for row in cast(list[object], checks) if isinstance(checks, list) else []:
            context = cast(dict[str, object], row).get("context") if isinstance(row, dict) else None
            if isinstance(context, str) and context:
                out.add(context)
    return out


def load_policy(path: Path) -> RedLinePolicy:
    """Read and validate a policy file, folding the contexts its ``ruleset_globs`` name into
    ``required_contexts``. Raises ``OSError``, ``yaml.YAMLError`` or ``pydantic.ValidationError``."""
    policy = RedLinePolicy.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    contexts = set(policy.required_contexts)
    for pattern in policy.ruleset_globs:
        for ruleset in sorted(path.parent.glob(pattern)):
            try:
                contexts |= _contexts(json.loads(ruleset.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
    return policy.model_copy(update={"required_contexts": sorted(contexts)})
