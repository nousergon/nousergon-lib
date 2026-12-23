"""``python -m nousergon_lib.cost_gate.coverage`` — which live repositories lack a blocking gate.

A daily check that names every live repository of an organization that has no
blocking pre-merge cost gate and is not declared exempt. A repository is *in
scope* when GitHub says it is not archived; there is no hand list, roster or
per-repository workflow path. A repository is *covered* when at least one of its
workflow files both runs on ``pull_request``/``merge_group`` and invokes the gate
in its blocking posture (see :func:`classify_workflow`).

Two measurements, so a reader can tell them apart::

    repos        ok | attention | unknown   -- is every live repository covered?
    exemptions   ok | attention             -- are the exemptions still true?

``unknown`` is not ``ok``: a repository whose workflows could not be read was
not measured, and it is named as such rather than counted as covered.

Refs nousergon-lib#166 (refiled from #127, #103).
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import re
import urllib.error
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import cast
from uuid import uuid4

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nousergon_lib import github_http, github_repos
from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.yaml_strict import safe_load_unique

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

#: The measurement keys this check declares; fixed before measuring.
EXPECTED = ("repos", "exemptions")

_ONE_HOUR = timedelta(hours=1)

#: The pre-merge triggers. Anything else (`push`, `schedule`, `workflow_dispatch`)
#: cannot block a merge.
_PRE_MERGE_TRIGGERS = {"pull_request", "merge_group"}


class Exemption(BaseModel):
    """One repository declared not to need the gate, with why and until when it holds."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    reason: str = Field(min_length=1)
    reexam: date


class CoverageConfig(BaseModel):
    """The operator's file: what to check, where, and which repositories are exempt."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    check_id: str = Field(min_length=1)
    checks_bucket: str = Field(min_length=1)
    cadence_minutes: int = Field(gt=0)
    grace_minutes: int = Field(gt=0)
    org: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    exempt: dict[str, Exemption] = Field(default_factory=dict)


def _declared(loc: tuple[int | str, ...]) -> str:
    """The start of `loc` that cannot come from the input: declared field names, each with a list position."""
    names = set(CoverageConfig.model_fields) | set(Exemption.model_fields)
    kept: list[str] = []
    for part in loc:
        if part not in names and not (isinstance(part, int) and kept and kept[-1] in names):
            break
        kept.append(str(part))
    return ".".join(kept) or "top level"


def _refusal(exc: Exception) -> str:
    """Where a config is wrong: declared names and positions. Never a value or an unknown key."""
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{_declared(tuple(error['loc']))}: {error['type']}"
            for error in exc.errors(include_url=False, include_context=False, include_input=False)
        )
    if isinstance(exc, yaml.MarkedYAMLError) and exc.problem_mark is not None:
        return f"{type(exc).__name__} at line {exc.problem_mark.line + 1}"
    return failure_location(exc)


def _log(config: CoverageConfig, step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": config.check_id, "step": step, "run_id": run_id, **fields}), flush=True)


#: A workflow file parsed by PyYAML. `_document` is the one place PyYAML's `Any`
#: becomes `object`, so every later access is narrowed explicitly rather than trusted.
def _document(text: str) -> object:
    """A workflow file parsed as `object`, so every later access is narrowed explicitly."""
    try:
        return cast("object", yaml.safe_load(text))
    except yaml.YAMLError as exc:
        raise ValueError("workflow is not valid YAML") from exc


def _as_mapping(value: object) -> Mapping[str, object] | None:
    """`value` as a str-keyed mapping, or `None` when it is not one.

    Only the entries with string keys are kept: YAML may spell a key as a
    boolean or an integer, and those are not the workflow keys we read.
    """
    if not isinstance(value, dict):
        return None
    mapping = cast("dict[object, object]", value)
    return {key: item for key, item in mapping.items() if isinstance(key, str)}


def _executable_surfaces(doc: object) -> tuple[list[str], list[dict[str, object]]]:
    """Every `run:` body, every `uses:` string and every `with:` mapping in a parsed workflow."""
    runs: list[str] = []
    withs: list[dict[str, object]] = []
    top = _as_mapping(doc)
    if top is None:
        return runs, withs
    jobs = _as_mapping(top.get("jobs"))
    if jobs is None:
        return runs, withs
    for job_value in jobs.values():
        job = _as_mapping(job_value)
        if job is None:
            continue
        with_value = _as_mapping(job.get("with"))
        if with_value is not None:
            withs.append(dict(with_value))
        uses_value = job.get("uses")
        if isinstance(uses_value, str):
            runs.append(uses_value)
        steps_value = job.get("steps")
        if not isinstance(steps_value, list):
            continue
        for step_value in cast("list[object]", steps_value):
            step = _as_mapping(step_value)
            if step is None:
                continue
            step_with = _as_mapping(step.get("with"))
            if step_with is not None:
                withs.append(dict(step_with))
            for key in ("run", "uses"):
                body = step.get(key)
                if isinstance(body, str):
                    runs.append(body)
    return runs, withs


def _strip_shell_comments(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def classify_workflow(text: str) -> str:
    """`blocking`, `warn_only` or `inert` for a workflow file's contents. Raises ValueError on bad YAML."""
    doc = _document(text)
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


def _triggers(text: str) -> bool:
    """Whether a workflow file runs on `pull_request` or `merge_group`. Raises ValueError on bad YAML."""
    doc = _document(text)
    # PyYAML reads the `on:` key as the boolean True (YAML 1.1), so it is not a
    # string key and was dropped by `_as_mapping`; look it up on the raw document.
    raw = cast("dict[object, object]", doc) if isinstance(doc, dict) else {}
    on: object = raw.get("on", raw.get(True))
    if isinstance(on, str):
        return on in _PRE_MERGE_TRIGGERS
    if isinstance(on, list):
        events = cast("list[object]", on)
        return any(isinstance(e, str) and e in _PRE_MERGE_TRIGGERS for e in events)
    events_map = _as_mapping(on)
    if events_map is not None:
        return any(event in _PRE_MERGE_TRIGGERS for event in events_map)
    return False


#: The finding explanations, in the words the reader acts on.
_NO_WORKFLOWS = "no workflows"
_NO_GATE = "no cost gate step"
_WARN_ONLY = "warn-only"
_NO_TRIGGER = "no pull_request or merge_group trigger"


def _verdict(folder: object, get: Callable[[str], object | None], full_name: str) -> str | None:
    """`None` when a repository is covered, else the one reason it is not.

    Raises when a workflow cannot be read: an unreadable repository is not an
    uncovered one, and folding the two together is how a broken read reads as fine.
    """
    if folder is None:
        return _NO_WORKFLOWS
    if not isinstance(folder, list):
        raise ValueError("workflow folder is not a listing")
    saw_gate = False
    saw_warn_only = False
    saw_triggered_gate = False
    for entry_value in cast("list[object]", folder):
        entry = _as_mapping(entry_value)
        if entry is None:
            continue
        name = entry.get("name")
        path = entry.get("path")
        if entry.get("type") != "file" or not isinstance(name, str) or not isinstance(path, str):
            continue
        if not name.endswith((".yml", ".yaml")):
            continue
        answer = _as_mapping(get(f"/repos/{full_name}/contents/{path}"))
        if answer is None:
            raise ValueError("workflow file answer is not a document")
        content = answer.get("content")
        if not isinstance(content, str):
            raise ValueError("workflow file answer holds no content")
        try:
            text = base64.b64decode(content, validate=False).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
            raise ValueError("workflow file content is not base64 UTF-8") from exc
        # Both, always: a file that fails to parse raises here, so it makes its
        # repository unreadable rather than quietly contributing to either side.
        trigger = _triggers(text)
        posture = classify_workflow(text)
        if posture == "inert":
            continue
        saw_gate = True
        if not trigger:
            continue
        saw_triggered_gate = True
        if posture == "warn_only":
            saw_warn_only = True
            continue
        # A blocking gate on a pre-merge trigger: this repository is covered, and
        # no later file can change that.
        return None
    if not saw_gate:
        return _NO_GATE
    if not saw_triggered_gate:
        return _NO_TRIGGER
    # A gate exists on a pre-merge trigger and none of them blocks: warn-only is
    # the only way that happens.
    return _WARN_ONLY if saw_warn_only else _NO_GATE


def measure(
    config: CoverageConfig,
    repos: Sequence[Mapping[str, object]],
    get: Callable[[str], object | None],
    now: datetime,
    run_id: str,
) -> list[Measurement]:
    """The `repos` and `exemptions` measurements. Pure: every read goes through `get`."""
    live: dict[str, Mapping[str, object]] = {}
    for repo in repos:
        full_name = repo.get("full_name")
        if not isinstance(full_name, str) or not full_name:
            continue
        if repo.get("archived") is True:
            continue
        live[full_name] = repo
    _log(config, "list", run_id, repositories=len(live))

    uncovered: list[tuple[str, str]] = []
    unreadable: list[str] = []
    covered: list[str] = []
    for full_name in sorted(live):
        if full_name in config.exempt:
            continue
        try:
            folder = get(f"/repos/{full_name}/contents/.github/workflows")
            why = _verdict(folder, get, full_name)
        except Exception as exc:  # noqa: BLE001 - the location is logged, never the text
            _log(config, "read", run_id, repository=full_name, status="unreadable",
                 location=failure_location(exc))
            unreadable.append(full_name)
            continue
        if why is None:
            covered.append(full_name)
            _log(config, "classify", run_id, repository=full_name, verdict="covered")
        else:
            uncovered.append((full_name, why))
            _log(config, "classify", run_id, repository=full_name, verdict=why)

    if unreadable:
        parts = [f"unreadable: {', '.join(sorted(unreadable))}"]
        if uncovered:
            parts.append("uncovered: " + "; ".join(f"{name}: {why}" for name, why in uncovered))
        repos_m = Measurement(
            key="repos", state="unknown", detail="; ".join(parts),
            observed_at=now, max_age=_ONE_HOUR, final_at=now,
        )
    elif uncovered:
        repos_m = Measurement(
            key="repos", state="attention",
            detail="; ".join(f"{name}: {why}" for name, why in uncovered),
            observed_at=now, max_age=_ONE_HOUR, final_at=now,
        )
    else:
        repos_m = Measurement(
            key="repos", state="ok",
            detail=f"{len(covered)} repositories run a blocking gate",
            observed_at=now, max_age=_ONE_HOUR, final_at=now,
        )

    cases: list[str] = []
    for name in sorted(config.exempt):
        exemption = config.exempt[name]
        if exemption.reexam < now.date():
            cases.append(f"{name}: exemption reexam {exemption.reexam.isoformat()} has passed")
            continue
        if name not in live:
            cases.append(f"{name}: exempt repository is missing from the organization or archived")
            continue
        try:
            folder = get(f"/repos/{name}/contents/.github/workflows")
            why = _verdict(folder, get, name)
        except Exception as exc:  # noqa: BLE001 - the location is logged, never the text
            _log(config, "read", run_id, repository=name, status="unreadable",
                 location=failure_location(exc))
            continue
        if why is None:
            cases.append(f"{name}: exempt repository now runs a blocking gate; remove the exemption")

    exemptions_m = Measurement(
        key="exemptions",
        state="attention" if cases else "ok",
        detail="; ".join(cases) if cases else f"{len(config.exempt)} exemption(s) still hold",
        observed_at=now, max_age=_ONE_HOUR, final_at=now,
    )
    return [repos_m, exemptions_m]


def _reader(token: str) -> Callable[[str], object | None]:
    """The default `get`: a GitHub REST read that answers `None` only on HTTP 404."""

    def get(path: str) -> object | None:
        try:
            with github_http.safe_urlopen(github_http.api_request("GET", path, token), absent_ok=True) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise
        return cast("object", json.loads(raw)) if raw else None

    return get


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m nousergon_lib.cost_gate.coverage",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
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
    _log(config, "config", run_id, org=config.org, exemptions=len(config.exempt))

    def measuring() -> list[Measurement]:
        # Inside the callable passed to `run_check`: a failure here is reported by
        # `run_check` as a failed check, never as "no repositories".
        token = os.environ["GH_TOKEN"]
        return measure(config, github_repos.org_repos(config.org, token), _reader(token), now, run_id)

    return run_check(
        config.check_id,
        measuring,
        label="Cost gate coverage",
        expected=EXPECTED,
        bucket=config.checks_bucket,
        cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes,
        publish=args.publish,
    )


if __name__ == "__main__":
    raise SystemExit(main())
