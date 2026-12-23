"""Cost gate coverage — which live repositories of an organization run the cost gate.

``python -m nousergon_lib.cost_gate.coverage --config FILE [--publish]`` names every live
repository of one organization that has **no blocking pre-merge cost gate** and is not
declared exempt. The gate is the console entry shipped next to this module
(``nousergon-cost-gate``), so a repository runs it only when one of its default-branch
workflow files invokes it and does not downgrade it with ``--warn-only``.

The organization, the bucket and the cadence come from ``--config`` at runtime; this
module holds no repository name. Two measurements come out of one run:

``repos``
    ``ok`` when every in-scope repository runs a blocking gate, ``attention`` naming each
    that does not and why, ``unknown`` when some repository could not be read at all.
``exemptions``
    ``attention`` naming each exemption that has passed its re-exam date, that names a
    repository which is gone or archived, or that is now unnecessary because the
    repository runs a blocking gate; ``ok`` otherwise.

Every failure to READ is ``unknown``, never ``attention``: "I could not read this" and
"this has no gate" have different remedies. Log lines name repositories and counts, never
file contents or exception text (``fleet_check_result.failure_location``).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import urllib.error
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from nousergon_lib import fleet_check_result, github_http, github_repos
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


def _executable_surfaces(doc: object) -> tuple[list[str], list[dict]]:
    """Every `run:` body, every `uses:` string and every `with:` mapping in a parsed workflow."""
    runs: list[str] = []
    withs: list[dict] = []
    if not isinstance(doc, dict):
        return runs, withs
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return runs, withs
    for job in jobs.values():
        if not isinstance(job, dict):
            continue
        if isinstance(job.get("with"), dict):
            withs.append(job["with"])
        if isinstance(job.get("uses"), str):
            runs.append(job["uses"])
        for step in job.get("steps") or []:
            if not isinstance(step, dict):
                continue
            if isinstance(step.get("with"), dict):
                withs.append(step["with"])
            for key in ("run", "uses"):
                if isinstance(step.get(key), str):
                    runs.append(step[key])
    return runs, withs


def _strip_shell_comments(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def classify_workflow(text: str) -> str:
    """`blocking`, `warn_only` or `inert` for a workflow file's contents. Raises ValueError on bad YAML."""
    try:
        doc = yaml.safe_load(text)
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


#: An exemption key names one `owner/name` repository.
EXEMPTION_KEY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class Exemption(BaseModel):
    """A repository declared to be off the cost gate until `reexam`, for `reason`."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    reason: str = Field(min_length=1)
    reexam: date


class Config(BaseModel):
    """The check's own settings: what to grade, how often, and what is exempt."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    check_id: str = Field(min_length=1)
    checks_bucket: str = Field(min_length=1)
    cadence_minutes: int = Field(gt=0)
    grace_minutes: int = Field(gt=0)
    org: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    exempt: dict[str, Exemption] = Field(default_factory=dict)

    @field_validator("exempt")
    @classmethod
    def _qualified_keys(cls, value: dict[str, Exemption]) -> dict[str, Exemption]:
        for key in value:
            if not EXEMPTION_KEY.match(key):
                raise ValueError("exemption key is not owner/name")
        return value


def _log(config: Config, step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": config.check_id, "step": step, "run_id": run_id, **fields}), flush=True)


def _declared(loc: tuple[int | str, ...]) -> str:
    """The start of `loc` that cannot come from the input: declared field names, each with a list position."""
    names = Config.model_fields.keys() | Exemption.model_fields.keys()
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
            f"{_declared(error['loc'])}: {error['type']}"
            for error in exc.errors(include_url=False, include_context=False, include_input=False)
        )
    if isinstance(exc, yaml.MarkedYAMLError) and exc.problem_mark is not None:
        return f"{type(exc).__name__} at line {exc.problem_mark.line + 1}"
    return fleet_check_result.failure_location(exc)


def _reader(token: str) -> Callable[[str], object | None]:
    """The default `get`: one GitHub contents-API read, `None` on HTTP 404."""

    def get(path: str) -> object | None:
        try:
            with github_http.safe_urlopen(github_http.api_request("GET", path, token), absent_ok=True) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise
        return json.loads(raw) if raw else None

    return get


#: The events a gate must run on to be pre-merge.
PRE_MERGE_EVENTS = frozenset({"pull_request", "merge_group"})


def _events(text: str) -> frozenset[str]:
    """The event names a workflow file triggers on. PyYAML reads a bare `on:` key as the boolean True."""
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return frozenset()
    if not isinstance(doc, dict):
        return frozenset()
    on = doc.get("on", doc.get(True))
    if isinstance(on, str):
        return frozenset({on})
    if isinstance(on, list):
        return frozenset(event for event in on if isinstance(event, str))
    if isinstance(on, dict):
        return frozenset(str(event) for event in on)
    return frozenset()


def _verdict(text: str) -> str:
    """`covered`, `warn-only`, `no pull_request or merge_group trigger` or `inert` for one workflow.

    A file covers its repository only when it invokes the gate, classifies `blocking` and runs
    on a pre-merge event. It raises ValueError on bad YAML, as `classify_workflow` does.
    """
    posture = classify_workflow(text)
    if posture == "inert":
        return "inert"
    if not (_events(text) & PRE_MERGE_EVENTS):
        return "no pull_request or merge_group trigger"
    if posture == "warn_only":
        return "warn-only"
    return "covered"


def measure(
    config: Config,
    repos: Sequence[Mapping[str, object]],
    get: Callable[[str], object | None],
    now: datetime,
    run_id: str,
) -> list[Measurement]:
    """Grade one organization's cost gate coverage with no network of its own."""
    by_name: dict[str, Mapping[str, object]] = {}
    for repo in repos:
        name = repo.get("full_name")
        if isinstance(name, str):
            by_name[name] = repo

    in_scope: list[str] = []
    unreadable: list[str] = []
    uncovered: dict[str, str] = {}
    covered: set[str] = set()

    for name in sorted(by_name):
        repo = by_name[name]
        if repo.get("archived") is True:
            continue
        in_scope.append(name)
        _log(config, "read", run_id, repository=name)
        try:
            folder = get(f"/repos/{name}/contents/.github/workflows")
            if folder is None:
                uncovered[name] = "no workflows"
                _log(config, "classify", run_id, repository=name, files=0, covered=False)
                continue
            if not isinstance(folder, list):
                raise TypeError("workflow folder answer is not a list")
            files = 0
            verdicts: list[str] = []
            for entry in folder:
                if not isinstance(entry, Mapping) or entry.get("type") != "file":
                    continue
                path = entry.get("path")
                filename = entry.get("name")
                if not isinstance(path, str) or not isinstance(filename, str):
                    continue
                if not (filename.endswith(".yml") or filename.endswith(".yaml")):
                    continue
                files += 1
                obj = get(f"/repos/{name}/contents/{path}")
                if not isinstance(obj, Mapping):
                    raise TypeError("workflow file answer is not an object")
                content = obj.get("content")
                if not isinstance(content, str):
                    raise TypeError("workflow file answer holds no content")
                text = base64.b64decode(content).decode("utf-8")
                verdicts.append(_verdict(text))
        except Exception:  # noqa: BLE001 - any read failure makes this repository unreadable
            unreadable.append(name)
            _log(config, "classify", run_id, repository=name, unreadable=True)
            continue

        if "covered" in verdicts:
            covered.add(name)
            _log(config, "classify", run_id, repository=name, files=files, covered=True)
        elif "warn-only" in verdicts:
            uncovered[name] = "warn-only"
            _log(config, "classify", run_id, repository=name, files=files, covered=False)
        elif "no pull_request or merge_group trigger" in verdicts:
            uncovered[name] = "no pull_request or merge_group trigger"
            _log(config, "classify", run_id, repository=name, files=files, covered=False)
        else:
            uncovered[name] = "no cost gate step"
            _log(config, "classify", run_id, repository=name, files=files, covered=False)

    exempt_names = set(config.exempt)

    # `repos`: unreadable first, then uncovered.
    if unreadable:
        parts = [f"unreadable: {', '.join(sorted(unreadable))}"]
        if uncovered:
            parts.append("; ".join(f"{name}: {why}" for name, why in sorted(uncovered.items())))
        repos_state = "unknown"
        repos_detail = "; ".join(parts)
    else:
        actionable = {name: why for name, why in uncovered.items() if name not in exempt_names}
        if actionable:
            repos_state = "attention"
            repos_detail = "; ".join(f"{name}: {why}" for name, why in sorted(actionable.items()))
        else:
            repos_state = "ok"
            repos_detail = f"{len(covered)} repositories run a blocking gate"

    # `exemptions`: stale, gone/archived, or no longer necessary.
    exemption_problems: list[str] = []
    for key in sorted(config.exempt):
        exemption = config.exempt[key]
        if exemption.reexam < now.date():
            exemption_problems.append(f"{key}: re-exam passed {exemption.reexam.isoformat()}")
        repo = by_name.get(key)
        if key not in in_scope or repo is None or repo.get("archived") is True:
            exemption_problems.append(f"{key}: repository missing or archived")
        elif key in covered:
            exemption_problems.append(f"{key}: now runs a blocking gate")

    if exemption_problems:
        exemptions_state = "attention"
        exemptions_detail = "; ".join(exemption_problems)
    else:
        exemptions_state = "ok"
        exemptions_detail = f"{len(config.exempt)} exemptions current"

    return [
        Measurement(
            key="repos",
            state=repos_state,
            detail=repos_detail,
            observed_at=now,
            final_at=now,
            max_age=timedelta(hours=1),
        ),
        Measurement(
            key="exemptions",
            state=exemptions_state,
            detail=exemptions_detail,
            observed_at=now,
            final_at=now,
            max_age=timedelta(hours=1),
        ),
    ]


def _measuring(config: Config, now: datetime, run_id: str) -> Callable[[], list[Measurement]]:
    """Read the token and the organization's repositories inside the run, so `run_check` reports a failure."""

    def run() -> list[Measurement]:
        token = os.environ["GH_TOKEN"]
        repos = github_repos.org_repos(config.org, token)
        _log(config, "list", run_id, org=config.org, repositories=len(repos))
        return measure(config, repos, _reader(token), now, run_id)

    return run


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m nousergon_lib.cost_gate.coverage",
        description=__doc__,
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = Config.model_validate(safe_load_unique(args.config.read_text(encoding="utf-8")))
    except Exception as exc:  # noqa: BLE001 - a library's own message can quote the rejected value
        print(json.dumps({"step": "config", "error": _refusal(exc)}), flush=True)
        return 1
    run_id = os.environ.get("INVOCATION_ID") or str(uuid.uuid4())
    _log(config, "config", run_id)
    now = datetime.now(timezone.utc)
    return run_check(
        config.check_id,
        _measuring(config, now, run_id),
        label="Cost gate coverage",
        expected=("repos", "exemptions"),
        bucket=config.checks_bucket,
        cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes,
        publish=args.publish,
    )


if __name__ == "__main__":
    raise SystemExit(main())
