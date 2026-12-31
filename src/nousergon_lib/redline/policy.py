"""Which paths a repository treats as red lines: input data, never code.

The classifier in :mod:`nousergon_lib.redline.diff` reads *what* a change does. Where a fleet keeps the
code that decides its holds, its trading configuration or its decommission manifests is a fact about
that fleet, so it arrives here as a validated document (YAML or JSON) and the classifier carries no
repository's paths.

Every path list is a list of POSIX path prefixes, matched with ``str.startswith`` against a change's
new and old path. ``authority_paths`` are :func:`fnmatch.fnmatchcase` globs. ``ruleset_globs`` are
resolved relative to the policy file and read for the ``required_status_checks`` contexts of GitHub
repository-ruleset JSON exports; a glob that matches nothing or a file that cannot be read is an error.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Literal, cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from nousergon_lib.principles_review import git_command
from nousergon_lib.yaml_strict import safe_load_unique

#: Where a repository keeps its policy.
POLICY_FILE = "redline-policy.yaml"
#: Guard code and infrastructure trees by the names every repository gives them.
_GUARDS = (POLICY_FILE, "CODEOWNERS", ".github/CODEOWNERS", "docs/CODEOWNERS", ".gitleaks")
_TEMPLATES = ("aws/", "iam/", "infrastructure/", "tofu/")


class Topic(BaseModel):
    """An issue topic that is a red line: ``pattern`` is a case-insensitive regular expression. A named
    group ``line`` in it, when it matches a digit 1-5, names the line instead of ``line``."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    pattern: str
    line: int = Field(default=3, ge=1, le=5)

    @field_validator("pattern")
    @classmethod
    def _compiles(cls, pattern: str) -> str:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"not a regular expression: {exc}") from None
        return pattern


class RedLinePolicy(BaseModel):
    """The red-line paths of one fleet. An empty field holds nothing extra; the content rules still run."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    schema_version: Literal[1]
    #: The code that decides holds, approvals and what merges: any change to it is red line 3.
    guard_code: list[str] = Field(default_factory=lambda: list[str]())
    #: The authority card and core rules: any change is red line 3.
    core: list[str] = Field(default_factory=lambda: list[str]())
    #: Per repository name, the trees whose every changed value is trading configuration (red line 2).
    #: A module named for what it decides (``hard_risk``, ``order_router``) needs no entry in any repository.
    trading_paths: dict[str, list[str]] = Field(default_factory=lambda: dict[str, list[str]]())
    #: Hold units and settings naming what may be used even when only a comment changes.
    settings_by_whole_file: bool = True
    #: Regenerated from sources that are graded themselves, subject to whole-file holds.
    generated: list[str] = Field(default_factory=lambda: list[str]())
    #: Manifests whose addition or edit deletes components (red line 4).
    decommission: list[str] = Field(default_factory=lambda: list[str]())
    #: Infrastructure trees where an added ARN, action or principal is an access grant (red line 1).
    template_roots: list[str] = Field(default_factory=lambda: list[str]())
    #: Files that name secrets and hand none out, such as the list of a check that every secret has an owner.
    secret_lists: list[str] = Field(default_factory=lambda: list[str]())
    #: Status-check names a ruleset requires: a condition added to a job of that name skips a guard.
    required_contexts: list[str] = Field(default_factory=lambda: list[str]())
    #: Globs, relative to the policy file, of ruleset exports to read more required contexts from.
    ruleset_globs: list[str] = Field(default_factory=lambda: list[str]())
    #: Globs naming authority-bearing paths (another repository's data, copied in by the caller).
    authority_paths: list[str] = Field(default_factory=lambda: list[str]())
    #: Issue labels (matched whole) that put an issue on a red line before any change exists.
    issue_labels: list[Topic] = Field(default_factory=lambda: list[Topic]())
    #: Issue title or body text (searched) that puts an issue on a red line before any change exists.
    issue_text: list[Topic] = Field(default_factory=lambda: list[Topic]())


class PolicyError(ValueError):
    """A configured policy input is missing, unreadable or malformed: no classification is possible."""


def _contexts(doc: object, where: Path) -> set[str]:
    """The ``required_status_checks`` contexts of one ruleset export. A document that is not a ruleset
    (no ``rules`` list, a rule or check row that is not an object) is refused, never read as none."""
    rules = cast(dict[str, object], doc).get("rules") if isinstance(doc, dict) else None
    if not isinstance(rules, list):
        raise PolicyError(f"{where}: not a ruleset (no rules list)")
    out: set[str] = set()
    for rule in cast(list[object], rules):
        if not isinstance(rule, dict):
            raise PolicyError(f"{where}: a rule is not an object")
        if cast(dict[str, object], rule).get("type") != "required_status_checks":
            continue
        params = cast(dict[str, object], rule).get("parameters")
        checks = cast(dict[str, object], params).get("required_status_checks") if isinstance(params, dict) else None
        if not isinstance(checks, list):
            raise PolicyError(f"{where}: required_status_checks rule without a check list")
        for row in cast(list[object], checks):
            context = cast(dict[str, object], row).get("context") if isinstance(row, dict) else None
            if not isinstance(context, str) or not context:
                raise PolicyError(f"{where}: a required check has no context")
            out.add(context)
    return out


def load_policy(path: Path) -> RedLinePolicy:
    """Read and validate a policy file, folding the contexts its ``ruleset_globs`` name into
    ``required_contexts``. Fails closed: a glob that matches nothing, or a ruleset that cannot be read or
    is not a ruleset, raises :class:`PolicyError` rather than shrinking the guard set. Also raises
    ``OSError``, ``yaml.YAMLError`` (a repeated key included) or ``pydantic.ValidationError``."""
    policy = RedLinePolicy.model_validate(safe_load_unique(path.read_text(encoding="utf-8")))
    contexts = set(policy.required_contexts)
    for pattern in policy.ruleset_globs:
        matches = sorted(path.parent.glob(pattern))
        if not matches:
            raise PolicyError(f"ruleset_globs entry {pattern!r} matches no file beside {path}")
        for ruleset in matches:
            try:
                doc: object = json.loads(ruleset.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise PolicyError(f"{ruleset}: unreadable ruleset ({type(exc).__name__})") from exc
            contexts |= _contexts(doc, ruleset)
    return policy.model_copy(update={"required_contexts": sorted(contexts)})


def policy_at(root: Path, base: str) -> RedLinePolicy:
    """The policy a repository keeps in :data:`POLICY_FILE`, read from its clone at the trusted commit or tree
    ``base``, so that a change can't alter the rules it is judged by. The file adds to what holds in every
    repository, so one without it is held to that: code owners, the secret scan and the file itself are
    guard code, and the usual infrastructure trees can grant access. Raises :class:`PolicyError` when the commit
    or the file can't be read."""
    git = git_command(root)
    try:
        listed = subprocess.run([*git, "ls-tree", "--name-only", f"{base}^{{tree}}", "--", POLICY_FILE],
                                capture_output=True, text=True, check=True, timeout=60).stdout
        text = subprocess.run([*git, "show", f"{base}:{POLICY_FILE}"],
                              capture_output=True, text=True, check=True, timeout=60).stdout if listed else None
        policy = RedLinePolicy(schema_version=1) if text is None else \
            RedLinePolicy.model_validate(safe_load_unique(text))
    except (OSError, ValueError, yaml.YAMLError, subprocess.SubprocessError) as exc:
        raise PolicyError(f"{POLICY_FILE} is unreadable at {base} ({type(exc).__name__})") from None
    if policy.ruleset_globs:
        raise PolicyError(f"{POLICY_FILE}: name the checks in required_contexts; ruleset_globs is for load_policy")
    return policy.model_copy(update={"guard_code": [*policy.guard_code, *_GUARDS],
                                      "template_roots": [*policy.template_roots, *_TEMPLATES]})
