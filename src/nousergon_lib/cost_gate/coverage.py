"""Name every live organization repository with no blocking pre-merge cost gate.

A repository is covered when at least one of its workflow files runs the gate
on ``pull_request`` or ``merge_group`` and that gate invocation is blocking
(not ``--warn-only``). Anything this check could not read is ``unknown``,
never healthy: a control it cannot see is not a control it can vouch for.

A repository may be declared exempt in the config with a reason and a reexam
date. An exemption is ``attention`` once its reexam has passed, once the
repository leaves the organization, and once the repository starts running a
blocking gate (the exemption should then be removed).

Nothing here reads a deployment fact from code: the organization, the bucket
and the check id all come from the config file given at runtime.

Refs alpha-engine-config-I11228.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import urllib.error
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal, cast
from uuid import uuid4

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nousergon_lib import github_http, github_repos
from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.yaml_strict import safe_load_unique


class Exemption(BaseModel):
    """A declared, temporary waiver of the gate requirement for one repository."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    reason: str = Field(min_length=1)
    reexam: date


RepositoryName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")]


class CoverageConfig(BaseModel):
    """The whole input of one coverage run: what to read and what to grade."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    check_id: str = Field(min_length=1)
    checks_bucket: str = Field(min_length=1)
    cadence_minutes: int = Field(gt=0)
    grace_minutes: int = Field(gt=0)
    org: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    exempt: dict[RepositoryName, Exemption] = Field(default_factory=dict)


#: Every shape the gate is invoked in: the console entry, the `python -m` form, an in-tree
#: script, the reusable workflow, and a local composite action whose steps run the gate.
#: A caller of the composite action is graded, not the action file: an action cannot carry
#: `--warn-only` to the workflow that calls it.
GATE_INVOCATION = re.compile(
    r"nousergon-cost-gate|nousergon_lib\.cost_gate|check_diff_cost\.py|cost-gate\.yml@"
    r"|\./\.github/actions/pre-merge-cost(?!-|\w)",
)

#: `--warn-only` as an actual argument, never as a substring of prose.
WARN_ONLY_FLAG = re.compile(r"(?<!\w)(?<!-)--warn-only(?!\w|-)")


def _executable_surfaces(doc: object) -> tuple[list[str], list[dict[str, object]]]:
    """Every `run:` body, every `uses:` string and every `with:` mapping in a parsed workflow."""
    runs: list[str] = []
    withs: list[dict[str, object]] = []
    if not isinstance(doc, dict):
        return runs, withs
    jobs: object = cast(dict[str, object], doc).get("jobs")
    if not isinstance(jobs, dict):
        return runs, withs
    for job in cast(dict[str, object], jobs).values():
        if not isinstance(job, dict):
            continue
        job = cast(dict[str, object], job)
        job_with = job.get("with")
        if isinstance(job_with, dict):
            withs.append(cast(dict[str, object], job_with))
        job_uses = job.get("uses")
        if isinstance(job_uses, str):
            runs.append(job_uses)
        steps: object = job.get("steps") or []
        if not isinstance(steps, list):
            raise ValueError("workflow steps must be a list")
        for step in cast(list[object], steps):
            if not isinstance(step, dict):
                continue
            step = cast(dict[str, object], step)
            step_with = step.get("with")
            if isinstance(step_with, dict):
                withs.append(cast(dict[str, object], step_with))
            for key in ("run", "uses"):
                value = step.get(key)
                if isinstance(value, str):
                    runs.append(value)
    return runs, withs


def _strip_shell_comments(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def classify_workflow(text: str) -> str:
    """`blocking`, `warn_only` or `inert` for a workflow file's contents. Raises ValueError on bad YAML."""
    try:
        doc: object = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError("workflow is not valid YAML") from exc
    runs, withs = _executable_surfaces(doc)
    code = [_strip_shell_comments(r) for r in runs]
    if not any(GATE_INVOCATION.search(c) for c in code):
        return "inert"
    # Only a body that invokes the gate can make the gate warn-only: another step's own
    # `--warn-only` (for example a lint in the same job) must not.
    if any(WARN_ONLY_FLAG.search(c) for c in code if GATE_INVOCATION.search(c)):
        return "warn_only"
    for mapping in withs:
        for key, value in mapping.items():
            if str(key).strip() == "warn-only" and str(value).strip().lower() == "true":
                return "warn_only"
    return "blocking"


def _premerge(text: str) -> bool:
    """Whether a workflow file runs on `pull_request` or `merge_group`.

    PyYAML reads the bare key `on:` as the boolean `True`, so both spellings are read.
    """
    doc: object = yaml.safe_load(text)
    if not isinstance(doc, dict):
        return False
    doc = cast(dict[object, object], doc)
    events = doc.get("on", doc.get(True))
    if isinstance(events, str):
        return events in ("pull_request", "merge_group")
    if isinstance(events, (list, dict)):
        return "pull_request" in events or "merge_group" in events
    return False


def _coverage(full_name: str, get: Callable[[str], object | None]) -> tuple[bool, str, int]:
    """`(covered, why, workflow count)` for one repository, read only through `get`."""
    folder = get(f"/repos/{full_name}/contents/.github/workflows")
    if folder is None:
        return False, "no workflows", 0
    if not isinstance(folder, list):
        raise ValueError("workflow folder must be a list")
    covered, warn_only, gate, count = False, False, False, 0
    for entry in cast(list[object], folder):
        if not isinstance(entry, dict):
            raise ValueError("workflow entry must be a mapping")
        entry = cast(dict[str, object], entry)
        name = entry.get("name")
        if entry.get("type") != "file" or not isinstance(name, str) or not name.endswith((".yml", ".yaml")):
            continue
        path = entry["path"]
        if not isinstance(path, str):
            raise ValueError("workflow path must be a string")
        obj = get(f"/repos/{full_name}/contents/{path}")
        if not isinstance(obj, dict):
            raise ValueError("workflow content must be a mapping")
        content = cast(dict[str, object], obj)["content"]
        if not isinstance(content, str):
            raise ValueError("workflow content must be a string")
        text = base64.b64decode(content).decode("utf-8")
        # A file that is not valid YAML raises here: its repository is unreadable, never covered.
        posture = classify_workflow(text)
        count += 1
        gate = gate or posture != "inert"
        warn_only = warn_only or posture == "warn_only"
        covered = (_premerge(text) and posture == "blocking") or covered
    why = "warn-only" if warn_only else "no pull_request or merge_group trigger" if gate else "no cost gate step"
    return covered, why, count


def _log(config: CoverageConfig, step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": config.check_id, "step": step, "run_id": run_id, **fields}), flush=True)


def measure(config: CoverageConfig, repos: Sequence[Mapping[str, object]],
            get: Callable[[str], object | None], now: datetime, run_id: str) -> list[Measurement]:
    """Measure repository coverage and exemption drift using only the supplied reader."""
    live: set[str] = set()
    covered: set[str] = set()
    unreadable: list[str] = []
    uncovered: dict[str, str] = {}
    for repo in repos:
        if repo.get("archived") is True:
            continue
        name = repo.get("full_name")
        if not isinstance(name, str):
            raise ValueError("repository name must be a string")
        live.add(name)
        try:
            blocking, why, count = _coverage(name, get)
        except Exception as exc:  # noqa: BLE001 - a repository that cannot be read is unknown
            unreadable.append(name)
            _log(config, "read", run_id, repository=name, error=failure_location(exc))
            continue
        _log(config, "read", run_id, repository=name, workflows=count)
        if blocking:
            covered.add(name)
        elif name not in config.exempt:
            uncovered[name] = why
    findings = [f"{name}: {why}" for name, why in sorted(uncovered.items())]
    state: Literal["ok", "attention", "unknown"] = "ok"
    if unreadable:
        state = "unknown"
        findings = [f"{name}: unreadable" for name in sorted(unreadable)] + findings
    elif uncovered:
        state = "attention"
    detail = "; ".join(findings) if findings else f"{len(covered)} repositories run a blocking gate"
    exemptions: list[str] = []
    for name, exemption in sorted(config.exempt.items()):
        if exemption.reexam < now.date():
            exemptions.append(f"{name}: reexam has passed")
        if name not in live:
            exemptions.append(f"{name}: missing from organization or archived")
        elif name in covered:
            exemptions.append(f"{name}: now runs a blocking gate; remove exemption")
    _log(config, "classify", run_id, repositories=len(live), covered=len(covered),
         uncovered=len(uncovered), unreadable=len(unreadable), exemption_findings=len(exemptions))
    return [
        Measurement(key="repos", state=state, detail=detail, observed_at=now, final_at=now,
                    max_age=timedelta(hours=1)),
        Measurement(key="exemptions", state="attention" if exemptions else "ok",
                    detail="; ".join(exemptions) if exemptions else "exemptions are current",
                    observed_at=now, final_at=now, max_age=timedelta(hours=1)),
    ]


def _reader(token: str) -> Callable[[str], object | None]:
    """The live reader: decoded JSON for a GitHub API path, `None` on HTTP 404."""
    def get(path: str) -> object | None:
        try:
            req = github_http.api_request("GET", path, token)
            with github_http.safe_urlopen(req, absent_ok=True) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise
        return json.loads(raw) if raw else None
    return get


def _declared(loc: tuple[int | str, ...]) -> str:
    """The start of `loc` that cannot come from the input: declared field names and positions."""
    names = CoverageConfig.model_fields.keys() | Exemption.model_fields.keys()
    kept: list[str] = []
    for part in loc:
        if part not in names and not (isinstance(part, int) and kept and kept[-1] in names):
            break
        kept.append(str(part))
    return ".".join(kept) or "top level"


def _refusal(exc: Exception) -> str:
    """Where a config is wrong: declared names and positions. Never a value or an unknown key."""
    if isinstance(exc, ValidationError):
        return "; ".join(f"{_declared(error['loc'])}: {error['type']}" for error in exc.errors(
            include_url=False, include_context=False, include_input=False))
    if isinstance(exc, yaml.MarkedYAMLError) and exc.problem_mark is not None:
        return f"{type(exc).__name__} at line {exc.problem_mark.line + 1}"
    return failure_location(exc)


def main(argv: Sequence[str] | None = None) -> int:
    """Read the config, then run the coverage check through `run_check`."""
    parser = argparse.ArgumentParser(
        prog="python -m nousergon_lib.cost_gate.coverage", description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = CoverageConfig.model_validate(safe_load_unique(args.config.read_text(encoding="utf-8")))
    except Exception as exc:  # noqa: BLE001 - a library's own message can quote the rejected value
        print(json.dumps({"step": "config", "error": _refusal(exc)}), flush=True)
        return 1
    now = datetime.now(timezone.utc)
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())
    _log(config, "config", run_id)

    def measuring() -> list[Measurement]:
        # Reading the token and the organization happens INSIDE the measuring callable, so a
        # failure there is a failed check, never an empty organization reported as healthy.
        try:
            token = os.environ["GH_TOKEN"]
            repos = github_repos.org_repos(config.org, token)
        except Exception as exc:  # noqa: BLE001 - run_check owns the failed check record
            _log(config, "list", run_id, error=failure_location(exc))
            raise
        _log(config, "list", run_id, repositories=len(repos))
        return measure(config, repos, _reader(token), now, run_id)

    return run_check(config.check_id, measuring, label="Cost gate coverage", expected=("repos", "exemptions"),
                     bucket=config.checks_bucket, cadence_minutes=config.cadence_minutes,
                     grace_minutes=config.grace_minutes, publish=args.publish)


if __name__ == "__main__":
    raise SystemExit(main())
