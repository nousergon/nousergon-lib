"""Check that every credential-shaped SSM parameter name is tracked under spend or declared no-cost.

``python -m nousergon_lib.spend.coverage --config FILE [--names-file FILE] [--publish]`` runs once;
without ``--publish`` it prints the record and writes nothing. Lists parameter NAMES only
(paginated ``describe_parameters``) and never reads values. Zero discovered names is ``unknown``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal, Protocol, TypedDict, cast
from uuid import uuid4

import boto3  # pyright: ignore[reportMissingTypeStubs]
import yaml
from botocore.exceptions import ClientError  # pyright: ignore[reportMissingTypeStubs]
from krepis.aws_region import resolve_region
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from typing_extensions import Self

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.yaml_strict import safe_load_unique

MAX_AGE = timedelta(hours=1)
CREDENTIAL_PATTERN = re.compile(r"key|token|secret|password", re.IGNORECASE)
_NONEMPTY = Annotated[str, Field(pattern=r".*\S.*")]
_PARAM = Annotated[str, Field(pattern=r"^/?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")]


class _Param(TypedDict):
    Name: str


class _Page(TypedDict):
    Parameters: list[_Param]


class _Paginator(Protocol):
    def paginate(self) -> Iterable[_Page]: ...


class SSMClient(Protocol):
    def get_paginator(self, operation_name: Literal["describe_parameters"]) -> _Paginator: ...


class CoverageConfig(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    check_id: _NONEMPTY
    checks_bucket: _NONEMPTY
    cadence_minutes: Annotated[int, Field(gt=0)]
    grace_minutes: Annotated[int, Field(gt=0)]
    region: _NONEMPTY | None = None
    spend_sources: dict[_NONEMPTY, Annotated[list[_PARAM], Field(min_length=1)]] = Field(default_factory=dict)
    no_cost: dict[_PARAM, _NONEMPTY] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _unique_and_nonempty(self) -> Self:
        listed = [n for params in self.spend_sources.values() for n in params] + list(self.no_cost)
        if not listed:
            raise ValueError("at least one spend source or no_cost entry is required")
        if len(set(listed)) != len(listed):
            raise ValueError("a parameter is listed twice")
        return self

    def declared_names(self) -> frozenset[str]:
        return frozenset(n for params in self.spend_sources.values() for n in params) | frozenset(self.no_cost)


def is_credential_like(name: str) -> bool:
    """True when the leaf name (after the final ``/``) matches key/token/secret/password."""
    return bool(CREDENTIAL_PATTERN.search(name.rsplit("/", 1)[-1]))


def list_parameter_names(ssm: SSMClient | None = None, *, region: str | None = None) -> list[str]:
    """List every SSM parameter NAME via paginated ``describe_parameters``; never reads a value."""
    client = ssm or cast(SSMClient, boto3.client("ssm", region_name=region or resolve_region()))  # pyright: ignore[reportUnknownMemberType]
    return [p["Name"] for page in client.get_paginator("describe_parameters").paginate() for p in page["Parameters"]]


def load_names_file(path: Path) -> list[str]:
    """Read a JSON list of non-empty parameter names for offline or test runs."""
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("names file must be a JSON list of non-empty strings")
    items = cast(list[object], raw)
    if not all(isinstance(item, str) and item.strip() for item in items):
        raise ValueError("names file must be a JSON list of non-empty strings")
    return [cast(str, item) for item in items]


def _code(exc: ClientError) -> str:
    return cast("dict[str, dict[str, str]]", exc.response).get("Error", {}).get("Code", "an unnamed error")


def _log(config: CoverageConfig, step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": config.check_id, "step": step, "run_id": run_id, **fields}), flush=True)


def _m(key: str, state: Literal["ok", "attention", "unknown"], detail: str, now: datetime) -> Measurement:
    return Measurement(key=key, state=state, detail=detail, observed_at=now, final_at=now, max_age=MAX_AGE)


def measure(
    config: CoverageConfig, now: datetime, run_id: str, *, list_names: Callable[[], Sequence[str]] | None = None
) -> list[Measurement]:
    """Compare discovered parameter names against the configured spend and no-cost lists."""
    reader = list_names or (lambda: list_parameter_names(region=config.region))
    try:
        discovered = frozenset(reader())
    except Exception as exc:  # noqa: BLE001 - report only safe code or failure location
        reason = f"SSM answered {_code(exc)}" if isinstance(exc, ClientError) else failure_location(exc)
        _log(config, "list", run_id, state="unknown", error=reason)
        return [_m("untracked", "unknown", reason, now), _m("stale", "unknown", reason, now)]
    if not discovered:
        _log(config, "list", run_id, state="unknown", total=0)
        return [_m("untracked", "unknown", "no parameter names discovered", now),
                _m("stale", "unknown", "no parameter names discovered", now)]
    declared = config.declared_names()
    creds = [n for n in discovered if is_credential_like(n)]
    untracked = sorted(n for n in creds if n not in declared)
    stale = sorted(n for n in declared if n not in discovered)
    _log(config, "list", run_id, total=len(discovered), credentials=len(creds),
         untracked=len(untracked), stale=len(stale))
    return [
        _m("untracked", "attention", f"{len(untracked)} untracked credential(s): {', '.join(untracked)}", now)
        if untracked else _m("untracked", "ok", f"all {len(creds)} credential-like parameter(s) across {len(discovered)} total are tracked", now),
        _m("stale", "attention", f"{len(stale)} listed parameter(s) no longer exist: {', '.join(stale)}", now)
        if stale else _m("stale", "ok", f"all {len(declared)} listed parameter(s) exist", now),
    ]


def _refusal(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        names = CoverageConfig.model_fields.keys()
        parts: list[str] = []
        for err in exc.errors(include_url=False, include_context=False, include_input=False):
            loc = [str(p) for p in err["loc"] if p in names][:1]
            parts.append(f"{'.'.join(loc) or 'top level'}: {err['type']}")
        return "; ".join(parts)
    if isinstance(exc, yaml.MarkedYAMLError) and exc.problem_mark is not None:
        return f"{type(exc).__name__} at line {exc.problem_mark.line + 1}"
    return failure_location(exc)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.spend.coverage", description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--names-file", type=Path, help="JSON list of parameter names instead of live SSM")
    parser.add_argument("--publish", action="store_true", help="publish the check record; only the unit does")
    args = parser.parse_args(argv)
    if args.names_file is not None and args.publish:
        print(json.dumps({"step": "config", "error": "--names-file cannot be used with --publish"}), flush=True)
        return 1
    try:
        config = CoverageConfig.model_validate(safe_load_unique(args.config.read_text(encoding="utf-8")))
    except Exception as exc:  # noqa: BLE001 - validation messages may quote rejected values
        print(json.dumps({"step": "config", "error": _refusal(exc)}), flush=True)
        return 1
    now = datetime.now(timezone.utc)
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())
    reader = (lambda: load_names_file(args.names_file)) if args.names_file else None
    return run_check(
        config.check_id, lambda: measure(config, now, run_id, list_names=reader),
        label="Spend vendor coverage", expected=("untracked", "stale"), bucket=config.checks_bucket,
        cadence_minutes=config.cadence_minutes, grace_minutes=config.grace_minutes, publish=args.publish,
    )


if __name__ == "__main__":
    sys.exit(main())
