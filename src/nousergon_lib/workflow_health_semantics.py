"""Finding-surface semantics, declared by a workflow in its own file.

Shipped in this library so every repo declaring them runs one validator from
the library version it already pins:

    workflow-health-semantics --workflow-dir .github/workflows

A declaration is a set of keys in the workflow's top-level ``env:`` block::

    WORKFLOW_HEALTH_SEMANTICS: finding-surface
    WORKFLOW_HEALTH_FINDING_STEPS: |               # one step name per line
      Compare the live alarms with the files
    WORKFLOW_HEALTH_FINDING_ISSUE: <tracking issue>
    WORKFLOW_HEALTH_FINDING_REASON: <why a non-zero exit is the finding>
    WORKFLOW_HEALTH_NOT_A_FINDING: |               # continue-on-error steps that are not findings
      Set up credentials

``operator-gated`` takes ``WORKFLOW_HEALTH_GATE_STEPS``, ``WORKFLOW_HEALTH_GATE_ISSUE`` and
``WORKFLOW_HEALTH_GATE_REASON`` instead.

Dependencies stay at **yaml and the standard library**: a guard job that
installs only ``pyyaml`` can run this file by path.
"""

from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TypeVar, cast

import yaml

logger = logging.getLogger(__name__)


# A workflow whose contract is "exit non-zero when it finds something" (an
# alarm-drift comparator, a guard job) is not broken when it exits 1. Grading
# on run conclusion alone cannot tell "found something" apart from "cannot
# run", which is why finding-surface exists.
#
# The declaration lives in the workflow file itself, discovered by the same
# read that parses its `schedule:` trigger, so deleting the workflow deletes
# its declaration and a renamed step is caught by reading that same file.

#: The only legal values of `WORKFLOW_HEALTH_SEMANTICS`. A closed vocabulary,
#: because a typo must fail loudly rather than silently fall through to
#: execution-health grading with no signal.
SEMANTICS_EXECUTION_HEALTH = "execution-health"
SEMANTICS_FINDING_SURFACE = "finding-surface"
#: A post-merge security boundary whose contract is "stay RED until a human
#: runs the command this merge printed".
SEMANTICS_OPERATOR_GATED = "operator-gated"
LEGAL_SEMANTICS = (SEMANTICS_EXECUTION_HEALTH, SEMANTICS_FINDING_SURFACE,
                    SEMANTICS_OPERATOR_GATED)

#: Keys read out of a workflow file's top-level environment block.
SEMANTICS_KEY = "WORKFLOW_HEALTH_SEMANTICS"
FINDING_STEPS_KEY = "WORKFLOW_HEALTH_FINDING_STEPS"
FINDING_ISSUE_KEY = "WORKFLOW_HEALTH_FINDING_ISSUE"
FINDING_REASON_KEY = "WORKFLOW_HEALTH_FINDING_REASON"
#: operator-gated declaration keys - deliberately separate names even though
#: the shape (steps/issue/reason) is the same: the two semantics answer
#: different questions, and one must never be read as the other.
GATE_STEPS_KEY = "WORKFLOW_HEALTH_GATE_STEPS"
GATE_ISSUE_KEY = "WORKFLOW_HEALTH_GATE_ISSUE"
GATE_REASON_KEY = "WORKFLOW_HEALTH_GATE_REASON"

#: Steps a finding surface deliberately does NOT declare, listed by name so
#: the omission is a decision rather than an oversight.
FINDING_EXEMPT_KEY = "WORKFLOW_HEALTH_NOT_A_FINDING"


@dataclass(frozen=True)
class FindingSurface:
    """One workflow's declared finding-surface semantics, read from its own file."""
    workflow: str
    steps: tuple[str, ...]
    issue: str
    reason: str


@dataclass(frozen=True)
class OperatorGated:
    """One workflow's declared operator-gated semantics, read from its own file.

    ``steps`` are the step(s) whose failure IS the "waiting on the operator"
    signal. A tuple, though a detector commonly has exactly one such step, so
    a detector gating more than one resource is not forced to under-declare.
    """
    workflow: str
    steps: tuple[str, ...]
    issue: str
    reason: str


def _as_dict(value: object) -> dict[str, object] | None:
    """``value`` as a YAML mapping, or ``None`` when it is anything else."""
    return cast("dict[str, object]", value) if isinstance(value, dict) else None


def _as_list(value: object) -> list[object] | None:
    """``value`` as a YAML sequence, or ``None`` when it is anything else."""
    return cast("list[object]", value) if isinstance(value, list) else None


def _named_steps(doc: dict[str, object]) -> list[dict[str, object]]:
    """Every step mapping, in every job, that carries a string ``name``."""
    out: list[dict[str, object]] = []
    jobs = _as_dict(doc.get("jobs"))
    if jobs is None:
        return out
    for job in jobs.values():
        job_map = _as_dict(job)
        steps = _as_list(job_map.get("steps")) if job_map is not None else None
        if steps is None:
            continue
        for step in steps:
            step_map = _as_dict(step)
            if step_map is not None and isinstance(step_map.get("name"), str):
                out.append(step_map)
    return out


def _declared_lines(value: object) -> list[str]:
    """A declared name list: a YAML block string (one name per line) or a
    YAML sequence, stripped, with blank entries dropped."""
    if isinstance(value, str):
        return [s.strip() for s in value.splitlines() if s.strip()]
    items = _as_list(value)
    if items is None:
        return []
    return [str(s).strip() for s in items if str(s).strip()]


def _workflow_step_names(doc: dict[str, object]) -> set[str]:
    """Every `steps[].name` declared anywhere in a parsed workflow document.

    The denominator a declaration's steps are checked against. Unnamed steps
    contribute nothing: GitHub synthesises their display name, so a
    declaration can never legitimately match one.
    """
    return {str(step["name"]).strip() for step in _named_steps(doc)}


def _tolerated_step_names(doc: dict[str, object]) -> set[str]:
    """Every named step carrying ``continue-on-error: true``.

    In a finding surface that flag IS the statement "a non-zero exit here is
    a finding", so these are the population the declaration must account for.
    """
    return {
        str(step["name"]).strip()
        for step in _named_steps(doc)
        if step.get("continue-on-error") is True
    }


def _parse_declaration(
    name: str, doc: dict[str, object],
) -> tuple[FindingSurface | None, list[str]]:
    """``(declaration, errors)`` for one parsed workflow document.

    Returns ``(None, [])`` for a workflow that declares nothing or declares
    `execution-health` - the default, and not a finding surface. Returns
    ``(None, errors)`` for a MALFORMED declaration: never a partially-applied
    one, because every degenerate reading of a broken declaration is a mute.
    """
    declared = _as_dict(doc.get("env"))
    if declared is None:
        return None, []
    raw = declared.get(SEMANTICS_KEY)
    if raw is None:
        # No declaration. Not an error, and not a finding surface: a workflow
        # that says nothing is graded on execution health.
        return None, []
    if not isinstance(raw, str) or raw.strip() not in LEGAL_SEMANTICS:
        return None, [
            f"{name}: {SEMANTICS_KEY}={raw!r} is not one of {LEGAL_SEMANTICS} - "
            f"a typo here would silently grade a declared finding surface as "
            f"execution health, which is the defect the declaration exists to fix"
        ]
    if raw.strip() in (SEMANTICS_EXECUTION_HEALTH, SEMANTICS_OPERATOR_GATED):
        # Not a finding surface. operator-gated is validated by its own
        # parser, so one typo cannot fail twice under two messages.
        return None, []

    errors: list[str] = []
    steps: tuple[str, ...] = tuple(_declared_lines(declared.get(FINDING_STEPS_KEY)))
    if not steps:
        errors.append(
            f"{name}: {SEMANTICS_KEY}={SEMANTICS_FINDING_SURFACE} with no "
            f"{FINDING_STEPS_KEY} - a finding surface that names no finding "
            f"step would mute EVERY failure of this workflow, including a "
            f"revoked credential")
    step_names = _workflow_step_names(doc)

    # The declared -> exists direction below catches a RENAME. The reverse
    # direction, exists -> declared, is the population of continue-on-error
    # steps: adding a checker step and forgetting to declare it used to pass
    # silently, and its red was then graded as a broken check rather than as
    # the finding it is.
    exempt = set(_declared_lines(declared.get(FINDING_EXEMPT_KEY)))
    for bogus in sorted(exempt - step_names):
        errors.append(
            f"{name}: {FINDING_EXEMPT_KEY} names step {bogus!r}, which is "
            f"not a step in this workflow")
    undeclared = sorted(_tolerated_step_names(doc) - set(steps) - exempt)
    if undeclared:
        errors.append(
            f"{name}: step(s) {undeclared} carry continue-on-error but are "
            f"neither in {FINDING_STEPS_KEY} nor in {FINDING_EXEMPT_KEY}. A "
            f"tolerated step's red is graded as a broken check instead of as "
            f"a finding. Declare it, or name it as deliberately not a finding.")

    for step in steps:
        if step not in step_names:
            errors.append(
                f"{name}: {FINDING_STEPS_KEY} names step {step!r}, which is "
                f"not a step in this workflow. Renaming a step without "
                f"updating the declaration would silently reclassify a broken "
                f"monitor as a finding - or leave a working one paging")
    issue = declared.get(FINDING_ISSUE_KEY)
    if not isinstance(issue, str) or not issue.strip():
        errors.append(
            f"{name}: {SEMANTICS_FINDING_SURFACE} requires {FINDING_ISSUE_KEY} "
            f"- the findings need a destination that is not this reconciler's "
            f"own row")
    reason = declared.get(FINDING_REASON_KEY)
    if not isinstance(reason, str) or not reason.strip():
        errors.append(
            f"{name}: {SEMANTICS_FINDING_SURFACE} requires {FINDING_REASON_KEY} "
            f"- one line saying why this workflow's non-zero exit is a finding")
    if errors:
        return None, errors
    return FindingSurface(
        workflow=name, steps=steps,
        issue=str(issue).strip(), reason=" ".join(str(reason).split()),
    ), []


# Operator-gated: a workflow that stays RED until an operator runs the command
# the merge printed. Graded as healthy only when it has gone green at least
# once in the window - proving the gate mechanism and the check both work -
# AND every failing run failed at one of the declared gate steps, the same
# anti-mute guard the finding surfaces use, so a broken credential or a
# checkout failure is never laundered into "waiting on the operator". A
# workflow that has never gone green keeps its ungraded status: a control
# nobody has seen clear is never "expected", whatever it declares.
def _parse_operator_gate_declaration(
    name: str, doc: dict[str, object],
) -> tuple[OperatorGated | None, list[str]]:
    """``(declaration, errors)`` for one parsed workflow document's
    `operator-gated` semantics - the counterpart to `_parse_declaration`.

    Returns ``(None, [])`` for a workflow declaring nothing, `execution-
    health`, or `finding-surface`: an invalid `WORKFLOW_HEALTH_SEMANTICS` is
    reported once, by `_parse_declaration`, not by both parsers.
    """
    declared = _as_dict(doc.get("env"))
    if declared is None:
        return None, []
    raw = declared.get(SEMANTICS_KEY)
    if not isinstance(raw, str) or raw.strip() != SEMANTICS_OPERATOR_GATED:
        return None, []

    errors: list[str] = []
    steps: tuple[str, ...] = tuple(_declared_lines(declared.get(GATE_STEPS_KEY)))
    if not steps:
        errors.append(
            f"{name}: {SEMANTICS_OPERATOR_GATED} with no {GATE_STEPS_KEY} - "
            f"a declaration naming no gate step would mute EVERY failure of "
            f"this workflow, including a genuinely broken one")
    step_names = _workflow_step_names(doc)
    for step in steps:
        if step not in step_names:
            errors.append(
                f"{name}: {GATE_STEPS_KEY} names step {step!r}, which is not "
                f"a step in this workflow. Renaming a step without updating "
                f"the declaration would silently reclassify a broken control "
                f"as healthy - or leave a working one paging")
    issue = declared.get(GATE_ISSUE_KEY)
    if not isinstance(issue, str) or not issue.strip():
        errors.append(
            f"{name}: {SEMANTICS_OPERATOR_GATED} requires {GATE_ISSUE_KEY} - "
            f"the security-boundary decision this gate implements needs a "
            f"citation that is not this reconciler's own row")
    reason = declared.get(GATE_REASON_KEY)
    if not isinstance(reason, str) or not reason.strip():
        errors.append(
            f"{name}: {SEMANTICS_OPERATOR_GATED} requires {GATE_REASON_KEY} - "
            f"one line saying why this workflow's red is an operator gate, "
            f"not a defect")
    if errors:
        return None, errors
    return OperatorGated(
        workflow=name, steps=steps,
        issue=str(issue).strip(), reason=" ".join(str(reason).split()),
    ), []


#: A declaration read out of one workflow file: the parsed value (or ``None``)
#: and the errors that make it malformed.
Declared = TypeVar("Declared", FindingSurface, OperatorGated)
Parser = Callable[[str, dict[str, object]], "tuple[Declared | None, list[str]]"]


def _declarations(
    workflow_dir: Path,
    *,
    strict: bool,
    parse: Parser[Declared],
    kind: str,
    subject: str,
) -> dict[str, Declared]:
    """The ONE read of a folder of workflow files, for either declaration kind.

    Each file is parsed once and handed to ``parse``; every malformed
    declaration is collected, then either raises (``strict``) or is logged at
    ERROR.

    ``kind`` is the words that name the declaration in the errors
    (``operator-gated`` / ``workflow-health``) and ``subject`` the words in
    the log line; they are passed in whole because the two messages differ in
    more than that word and those differences are kept verbatim.
    """
    d = Path(workflow_dir)
    found: dict[str, Declared] = {}
    all_errors: list[str] = []
    for path in sorted(d.glob("*.y*ml")):
        try:
            doc = yaml.safe_load(path.read_text())
        except yaml.YAMLError as exc:
            all_errors.append(f"{path.name}: unparseable workflow ({exc})")
            continue
        doc_map = _as_dict(doc)
        if doc_map is None:
            continue
        decl, errors = parse(path.name, doc_map)
        all_errors.extend(errors)
        if decl is not None:
            found[path.name] = decl
    if all_errors:
        if strict:
            raise ValueError(
                f"invalid {kind} declaration(s) in "
                f"{d}:\n  " + "\n  ".join(all_errors))
        for msg in all_errors:
            logger.error(
                "%s declaration REJECTED (graded on execution "
                "health instead, un-muted): %s", subject, msg)
    return found


def declared_operator_gated(
    workflow_dir: Path, *, strict: bool = False,
) -> dict[str, OperatorGated]:
    """Every workflow in ``workflow_dir`` declaring `operator-gated`
    semantics, keyed by filename. Same strict/non-strict contract as
    :func:`declared_finding_surfaces` - see that docstring."""
    return _declarations(
        workflow_dir, strict=strict, parse=_parse_operator_gate_declaration,
        kind="operator-gated", subject="operator-gated")


def declared_finding_surfaces(
    workflow_dir: Path, *, strict: bool = False,
) -> dict[str, FindingSurface]:
    """Every workflow in ``workflow_dir`` declaring `finding-surface`
    semantics, keyed by filename.

    ``strict=True`` RAISES on any malformed declaration - this is the CI
    guard (`--validate-declarations`), run in the repo that owns the workflow
    files, where a wrong declaration is a merge-blocking defect.

    ``strict=False`` (the grading path) DROPS a malformed declaration and
    logs it at ERROR. That is not a silent swallow: the workflow keeps its
    ORIGINAL, un-muted grade, so a broken declaration can only ever make this
    reconciler page MORE, never less, and the ERROR line plus the un-muted
    row stay on the console and in the artifact.

    Raising here instead would take down grading for every workflow in a
    repo because one of them was renamed.
    """
    return _declarations(
        workflow_dir, strict=strict, parse=_parse_declaration,
        kind="finding-surface", subject="workflow-health")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--workflow-dir", default=".github/workflows", metavar="PATH",
                    help="the directory of workflow files to validate "
                         "(default: .github/workflows)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    wf_dir = Path(args.workflow_dir)
    if not wf_dir.is_dir():
        raise SystemExit(f"--workflow-dir {wf_dir} is not a directory")
    try:
        surfaces = declared_finding_surfaces(wf_dir, strict=True)
        gates = declared_operator_gated(wf_dir, strict=True)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    for name, decl in sorted(surfaces.items()):
        steps = ", ".join(repr(s) for s in decl.steps)
        print(f"{name}: finding-surface, steps {steps}, tracked at {decl.issue}")
    for name, decl in sorted(gates.items()):
        steps = ", ".join(repr(s) for s in decl.steps)
        print(f"{name}: operator-gated, steps {steps}, tracked at {decl.issue}")
    print(f"{len(surfaces)} declared finding surface(s), {len(gates)} declared "
          f"operator-gated detector(s) in {wf_dir}: all valid")
    return 0


if __name__ == "__main__":
    sys.exit(main())
