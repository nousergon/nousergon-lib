"""Check saved OpenTofu plans for secrets, IAM policy size and duplicate resources.

    python -m nousergon_lib.tofu_plans PLAN.json [PLAN.json ...]

Read the JSON from ``tofu show -json`` without calling OpenTofu or AWS. These
checks need to compare resources across modules. Checkov's resource checks do
not do that; conftest/OPA could, but adds a program and a policy language for
three rules. TFLint checks Terraform configuration, not these plan values.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Annotated, Literal, NamedTuple, NoReturn

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from nousergon_lib.fleet_check_result import failure_location

_SECRET_SUFFIXES = ("KEY", "TOKEN", "SECRET", "PASSWORD", "DSN", "DATABASE_URL")
_POLICY_LIMITS = {"aws_iam_role_policy": 10_240, "aws_iam_policy": 6_144}
_IDENTITY_FIELDS = ("id", "region", "bucket", "function_name", "log_group_name")
# Match whole JSON strings before matching whitespace so escapes and spaces in strings count.
_JSON_STRING_OR_SPACE = re.compile(r'"(?:[^"\\]|\\.)*"|[ \t\r\n]+')

_Text = Annotated[str, StringConstraints(min_length=1)]


class _Finding(NamedTuple):
    status: Literal[0, 1, 2]  # warning, refusal, or unreadable input
    message: str


class _Model(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)


class _Resource(_Model):
    address: _Text
    mode: Literal["managed", "data", "ephemeral"]
    type: _Text
    values: dict[str, object]


class _Module(_Model):
    model_config = ConfigDict(extra="forbid")

    address: _Text | None = None
    resources: list[_Resource] = []
    child_modules: list[_Module] = []


class _Values(_Model):
    model_config = ConfigDict(extra="forbid")

    root_module: _Module = Field(default_factory=_Module)
    outputs: dict[str, object] = {}


class _Change(_Model):
    after_unknown: dict[str, object] | bool = False


class _ResourceChange(_Model):
    address: _Text
    change: _Change


class _Plan(_Model):
    # OpenTofu's JSON format permits compatible minor revisions, not new majors.
    format_version: Annotated[str, StringConstraints(pattern=r"^1\.[0-9]+$")]
    planned_values: _Values
    resource_changes: list[_ResourceChange] = []


class _Environment(_Model):
    model_config = ConfigDict(extra="forbid")

    variables: dict[str, object] | None = None


class _FunctionValues(_Model):
    environment: list[_Environment | None] | None = None


def _resources(root: _Module) -> Iterator[_Resource]:
    yield from root.resources
    for child in root.child_modules:
        yield from _resources(child)


def _invalid_constant(_: str) -> NoReturn:
    raise ValueError("invalid JSON constant")


def _policy_length(policy: object) -> int:
    if not isinstance(policy, str):
        raise ValueError("expected a JSON policy string")
    document: object = json.loads(policy, parse_constant=_invalid_constant)
    if not isinstance(document, dict):
        raise ValueError("expected a JSON policy object")
    return len(_JSON_STRING_OR_SPACE.sub(lambda match: match[0] if match[0].startswith('"') else "", policy))


def _size_finding(name: str, length: int, limit: int) -> Iterator[_Finding]:
    if length * 100 > limit * 95:
        yield _Finding(1 if length > limit else 0, f"{name} has {length} of {limit} characters")


def _secret_findings(resource: _Resource) -> Iterator[_Finding]:
    for block in _FunctionValues.model_validate(resource.values).environment or ():
        if block is not None:
            for name in block.variables or ():
                if name.endswith(_SECRET_SUFFIXES):
                    yield _Finding(1, f"{resource.address} holds {name}")


def _policy_findings(resource: _Resource, unknown: bool, role_lengths: Counter[str]) -> Iterator[_Finding]:
    policy = resource.values.get("policy")
    if policy is None and unknown:
        yield _Finding(0, f"{resource.address} policy is not known yet")
        return
    length = _policy_length(policy)
    if resource.type == "aws_iam_role_policy":
        role = resource.values.get("role")
        if not isinstance(role, str) or not role:
            raise ValueError("expected an inline policy's role")
        role_lengths[role] += length
    else:
        yield from _size_finding(resource.address, length, _POLICY_LIMITS[resource.type])


def _findings(plan: _Plan, index: int) -> Iterator[_Finding]:
    unknown_policies = {
        item.address
        for item in plan.resource_changes
        if (unknown := item.change.after_unknown) is True or isinstance(unknown, dict) and unknown.get("policy") is True
    }
    role_lengths: Counter[str] = Counter()
    seen: dict[tuple[str, str], str] = {}
    for resource in _resources(plan.planned_values.root_module):
        address, kind, values = resource.address, resource.type, resource.values
        try:
            if kind == "aws_lambda_function":
                yield from _secret_findings(resource)
            if kind in _POLICY_LIMITS:
                yield from _policy_findings(resource, address in unknown_policies, role_lengths)
        except (ValueError, RecursionError) as exc:
            yield _unreadable(index, exc)

        if (
            resource.mode == "managed"
            and not kind.startswith("aws_iam_role_polic")
            and values.get("id") not in (None, "")
        ):
            identity = kind, json.dumps([values.get(key) for key in _IDENTITY_FIELDS], sort_keys=True)
            if identity in seen:
                yield _Finding(1, f"{seen[identity]} and {address} declare the same resource")
            else:
                seen[identity] = address

    for role, length in role_lengths.items():
        yield from _size_finding(role, length, _POLICY_LIMITS["aws_iam_role_policy"])


def _unreadable(index: int, exc: BaseException) -> _Finding:
    return _Finding(2, f"plan {index} could not be checked: {failure_location(exc)}")


def _check(path: Path, index: int) -> Iterator[_Finding]:
    try:
        plan = _Plan.model_validate_json(path.read_bytes())
    except (OSError, ValueError) as exc:
        yield _unreadable(index, exc)
    else:
        yield from _findings(plan, index)


def _report(finding: _Finding, in_actions: bool) -> None:
    status, message = finding
    if in_actions:
        message = message.replace("%", "%25")
    message = message.replace("\r", "%0D").replace("\n", "%0A")
    if in_actions:
        prefix = "::error::" if status else "::warning::"
    else:
        prefix = "" if status else "warning: "
    print(prefix + message)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("plans", metavar="PLAN.json", type=Path, nargs="+")
    args = parser.parse_args(argv)
    in_actions = os.environ.get("GITHUB_ACTIONS") == "true"
    status = 0
    for index, path in enumerate(args.plans, start=1):
        for finding in _check(path, index):
            _report(finding, in_actions)
            status = max(status, finding.status)
    return status


if __name__ == "__main__":
    sys.exit(main())
