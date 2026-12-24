"""A cadence CYCLE's real shape — every execution that contributed to it.

``work.py`` answers *did this EXECUTION do the work*. That is not the same
question as *did the CYCLE complete*, and on ``ne-weekly-freshness-pipeline``
the two routinely disagree in the direction nothing detects.

## The defect this module exists to close (``alpha-engine-config-I8186``)

``s3://<research-bucket>/_sf_completion/ne-weekly-freshness-pipeline/2026-08-22.json``
reads ``status: SUCCEEDED`` and records **one** ``execution_arn``. That
execution entered 14 states and dispatched ``Director``,
``ScannerLeaderboard`` and two health checks; the other ~21 stages of the
weekly graph were skipped because the *scheduled* execution had already
completed them hours earlier.

**The cycle genuinely completed.** That is what a mechanical recovery IS, and
the marker is not lying about the cycle. What it cannot express is that the
cycle completed across *two* executions — so:

- no consumer can tell a full run from a recovery tail,
- ``sf_success_rate`` counts one execution where two ran,
- and the ``gate:*`` ``Verified-when:`` predicates written against the
  marker's mere existence clear on whichever execution happened to reach
  ``WriteCompletionMarker``.

The fix is not to withhold the marker from a recovery — that would call a
legitimate recovery a failure, which is the overcorrection
``alpha-engine-config-I8186`` explicitly forbids. The fix is to make the
marker carry the cycle's real shape: **which executions contributed, what
each entered, and what the union of them adds up to.**

## Union semantics, and why they are not "most recent wins"

A cycle's coverage is the UNION of its contributing executions' entered
stages, because a recovery rerun deliberately skips what the scheduled run
already did. Reading only the last execution reports a 1-of-16 tail; reading
only the first reports a failure that was subsequently repaired. Neither is
the cycle.

The union is taken over **cadence and recovery roles only**
(:data:`~.roles.CADENCE_ROLES` | :data:`~.roles.RECOVERY_ROLES`). An exercise
run or a smoke test writes real artifacts but is not the cycle's deliverable,
and folding one into the union would let a Tuesday debugging run mark the
week's belief refresh complete — the separation ``roles.py`` calls a binding
invariant.

## Rehearsals are never part of a production cycle (``alpha-engine-config-I12382``)

A weekly-SF **rehearsal** (``rehearsal-<date>-<n>``, started by nous-ergon-ops
``weekly-sf-rehearsal.yml``) runs the real graph with ``pipeline_role:
watch-rerun`` — a RECOVERY role — so the role filter alone admits it. Its
cycle key also comes from its NAME, not the ``calendar_date`` its input
carries. Measured 2026-10-17 on lib v0.124.172:
``read_cycle_shape(ne-weekly-freshness-pipeline, "2026-10-16",
calendar_date="2026-10-17")`` read ``incomplete (partial_cycle), 8/16 across 3
executions``, and all 8 entered stages came from ``rehearsal-2026-10-16-1`` and
``rehearsal-2026-10-16-2``. A Saturday run that skipped one of those stages
could have read COMPLETED on the strength of a rehearsal.

So an execution is a rehearsal when its name starts with
:data:`REHEARSAL_EXECUTION_PREFIX` **or** its input carries a truthy
``rehearsal`` field or ``run_mode: rehearsal`` (:func:`is_rehearsal_execution`
— the input half matches crucible-evaluator's substrate tile, which already
drops any execution whose input carries ``rehearsal``). A rehearsal is dropped
from the union whatever its role, and its name is recorded in
:attr:`CycleShape.rehearsals_excluded` so the drop is visible rather than
silent.

**One exception: the observer.** When the sweep runs INSIDE a rehearsal
(``observer_execution_arn`` names it), that execution stays a contributor, so
its own ``is_observer`` row — which the weekly SF's ``CheckExecutionDidWork``
reads as ``observer_did_work`` — still exists. Other rehearsals are excluded
from that read too.

## Cadence-declared skips (``alpha-engine-config-I11170``)

Completeness is graded against the plan DECLARED for the run, not against a
fixed stage list. The live Saturday trigger carries ``skip_parity: true``, so
``PitParityCompare`` is not due — yet the walk counted it mandatory and every
weekly cycle read ``incomplete (partial_cycle), 15/16`` however well the run
went, including ``2026-09-18``, whose ``watch-rerun-2026-09-18-3`` SUCCEEDED
with ``degraded_summary.degraded: false``. A verdict that cannot reach a
non-``incomplete`` value while the cadence stands cannot distinguish "off by
design" from "broken".

The declaration is read as EVIDENCE from the cycle's own state walk: the SF
enters a marker state (``MarkParityVerdictUnknownByCadence``) exactly when the
cadence declared the skip, and :data:`~.registry.CADENCE_SKIP_MARKER_STAGES`
maps that name to the spine stages its entry excuses. So the fold stays pure —
no EventBridge read, no ``run_scope.json``, no S3 — and the inverse inference
is impossible: **absence never implies a skip** (``sf-pipeline-policy.md``
§2.3a — absence is UNKNOWN, never a pass). A stage not entered with no marker
stays MISSING and the cycle stays INCOMPLETE.

Declared-skipped stages land in :attr:`CycleShape.stages_declared_skipped`,
their own visible state — not entered, not missing — and the reason says
``full_cycle_with_declared_skips`` rather than ``full_cycle``, so no reader
mistakes an excused cycle for an exhaustive one.

## The four cycle verdicts

:class:`CycleVerdict` is closed and has no fall-through:

- :attr:`CycleVerdict.COMPLETED` — the union of contributing executions
  covers the declared spine, stage for stage or by a cadence-declared skip
  the walk can PROVE. Reached in one execution or in five; the count is
  reported, never the discriminator.
- :attr:`CycleVerdict.SKIPPED` — every contributing execution reached a
  declared skip terminal. No work was due.
- :attr:`CycleVerdict.INCOMPLETE` — the union does not cover the spine.
- :attr:`CycleVerdict.IN_FLIGHT` — at least one contributor is still running
  and the union is not yet complete. Never collapsed into INCOMPLETE: a run
  that has not finished has not failed.

A cycle with **no** contributing executions is :attr:`CycleVerdict.INCOMPLETE`
with reason ``no_executions`` — never SKIPPED, never absent from the surface.
A cadence tick that produced no execution at all is the missed-run class, and
rendering it as "nothing to say" is how a never-fired schedule stays invisible
(``observability-policy.md`` §8.3: *no data* is never green).

Public surface:

- :class:`CycleVerdict` / :class:`CycleExecution` / :class:`CycleShape`
- :func:`build_cycle_shape` — pure ``(outcomes) -> CycleShape``.
- :func:`read_cycle_shape` — the boto3 front door for one ``run_date``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from typing import TYPE_CHECKING, TypedDict, cast

from nousergon_lib.rehearsal import REHEARSAL_EXECUTION_PREFIX as rehearsal_execution_prefix

from .partition import cycle_keys
from .read import (
    RunStatus,
    _extract_pipeline_role,  # pyright: ignore[reportPrivateUsage] -- shared pipeline-status helper
    _paged_execution_history,  # pyright: ignore[reportPrivateUsage] -- shared pipeline-status helper
    _parse_ts,  # pyright: ignore[reportPrivateUsage] -- shared pipeline-status helper
    _raise_for_boto_error,  # pyright: ignore[reportPrivateUsage] -- shared pipeline-status helper
    _sfn_client,  # pyright: ignore[reportPrivateUsage] -- shared pipeline-status helper
)
from .registry import (
    declared_skip_stages_for,
    pending_definition_stages_for,
    retiring_definition_stages_for,
    stage_order_for,
    superseded_stages_served,
)
from .roles import CADENCE_ROLES, RECOVERY_ROLES
from .work import WorkOutcome, WorkVerdict, classify_work, entered_states_from_history

if TYPE_CHECKING:  # pragma: no cover
    from mypy_boto3_stepfunctions.client import SFNClient
    from mypy_boto3_stepfunctions.type_defs import ListExecutionsInputTypeDef

logger = logging.getLogger(__name__)

__all__ = [
    "CONTRIBUTING_ROLES",
    "REHEARSAL_EXECUTION_PREFIX",
    "declared_skips_from_input",
    "is_rehearsal_execution",
    "cycle_key_for",
    "CycleExecution",
    "CycleShape",
    "CycleVerdict",
    "build_cycle_shape",
    "read_cycle_shape",
]

#: Roles whose executions count toward a cycle's coverage union. Cadence runs
#: ARE the cycle; recovery runs legitimately complete it after a failure.
#: Exercise and ad-hoc roles are deliberately excluded — see the module
#: docstring and ``roles.py``'s own invariant.
CONTRIBUTING_ROLES = CADENCE_ROLES | RECOVERY_ROLES

#: SF execution names that start with this are rehearsals of the weekly run
#: (nous-ergon-ops ``weekly-sf-rehearsal.yml`` names every one
#: ``rehearsal-<ET date>-<n>``). Defined once, in
#: :mod:`nousergon_lib.rehearsal` — which imports nothing but the standard
#: library — and imported here, re-exported through ``__all__``
#: (``alpha-engine-config-I12382``).
REHEARSAL_EXECUTION_PREFIX = rehearsal_execution_prefix

#: ``run_mode`` value that marks an execution as a rehearsal.
_REHEARSAL_RUN_MODE = "rehearsal"


def _is_rehearsal_name(name: object | None) -> bool:
    return bool(name) and str(name).startswith(REHEARSAL_EXECUTION_PREFIX)


def is_rehearsal_execution(describe_resp: Mapping[str, object]) -> bool:
    """Is this DescribeExecution response a rehearsal? — ``alpha-engine-config-I12382``.

    True when ANY of:

    - the execution name (else the ARN's last segment) starts with
      :data:`REHEARSAL_EXECUTION_PREFIX`;
    - the input JSON carries a truthy ``rehearsal`` field (the rehearsal door
      stamps ``"rehearsal": "<date>-agent-launched"``; crucible-evaluator's
      substrate tile drops on the same field);
    - the input JSON carries ``run_mode: "rehearsal"``.

    A missing or malformed input is not evidence of a rehearsal, so only the
    name decides then. ``rehearsal: false`` is not a rehearsal.
    """
    name = describe_resp.get("name") or str(describe_resp.get("executionArn") or "").rsplit(":", 1)[-1]
    if _is_rehearsal_name(name):
        return True
    raw_input = describe_resp.get("input")
    if not raw_input or not isinstance(raw_input, str):
        return False
    try:
        parsed = json.loads(raw_input)
    except (ValueError, TypeError):
        return False
    if not isinstance(parsed, dict):
        return False
    parsed_object = cast("dict[object, object]", parsed)
    if parsed_object.get("rehearsal"):
        return True
    run_mode = parsed_object.get("run_mode")
    return isinstance(run_mode, str) and run_mode.strip().lower() == _REHEARSAL_RUN_MODE


def declared_skips_from_input(describe_resp: Mapping[str, object]) -> tuple[str, ...] | None:
    """The truthy ``skip_*`` flags this execution was LAUNCHED with, sorted.

    ``alpha-engine-config-I9051``: an execution that entered 1 of 16 stages
    because its input told it to skip the rest, and one that entered 1 of 16
    because it died, used to produce byte-identical
    :class:`CycleExecution` rows. This puts the launch-time declaration on the
    record, so a reader of the marker can check the classification against
    its evidence instead of re-deriving it.

    Returns ``()`` for a readable input that declares no skip (or only falsy
    ones). Returns ``None`` when the input cannot be read (missing, not a
    string, unparseable, or not a JSON object). Unknown is a third fact, and
    rendering it as ``()`` would assert "no skips were declared" on no
    evidence. An execution launched before a given flag existed reads as not
    declaring it, which is true of its input.

    This records the declaration only. It does not change any verdict:
    completeness is still graded on the walk's evidence, including the
    cadence-declared skip markers (``alpha-engine-config-I11170``).
    """
    raw_input = describe_resp.get("input")
    if not raw_input or not isinstance(raw_input, str):
        return None
    try:
        parsed = json.loads(raw_input)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    flags = cast("dict[object, object]", parsed)
    return tuple(sorted(k for k, v in flags.items() if isinstance(k, str) and k.startswith("skip_") and v))


#: How far back ``read_cycle_shape`` will walk ``ListExecutions`` looking for
#: a cycle's contributors. The weekly SF fires THU-SAT and reruns are same-day,
#: so a cycle's executions are always within the most recent few dozen. A cap
#: rather than an unbounded walk: an unbounded scan of a long-lived state
#: machine is an unpriced API bill, and a cycle whose contributors fall off
#: the end is reported as ``walk_exhausted`` rather than silently truncated.
DEFAULT_WALK_CAP: int = 60

#: How far BEFORE a cycle's own date ``read_cycle_shape`` keeps walking.
#: ``ListExecutions`` returns newest-first by ``startDate``, and no execution
#: that started before this window can belong to the cycle: an execution's
#: cycle key resolves from its input ``run_date``, its name, or its
#: ``startDate`` — all three of which are on or after the cycle's own day for
#: a contributor, never a fortnight before it. So the walk has a CORRECT
#: termination condition and does not need to rely on the count cap.
#:
#: ``alpha-engine-config-I10161``. Measured 2026-09-08: every weekly sweep
#: since the mechanism shipped reported ``walk_exhausted: true`` — 60 was
#: smaller than the number of executions this state machine accumulates in a
#: week, so the *documented* downgrade ("an INCOMPLETE verdict under an
#: exhausted walk is not trustworthy") applied on EVERY run and was
#: implemented by no caller. A date bound makes exhaustion exceptional again,
#: which is the precondition for the downgrade meaning anything.
DEFAULT_LOOKBACK_DAYS: int = 14


def cycle_key_for(describe_resp: Mapping[str, object]) -> str | None:
    """The cycle key of one execution — delegates to :func:`~.read._extract_run_date`.

    THIS IS A THIN ALIAS AND MUST STAY ONE. The three-source resolution
    (``input.run_date`` → execution name → ``startDate`` normalised to UTC)
    lives in ``read._extract_run_date`` and nowhere else.

    It briefly lived here as a second implementation, because ``read``'s
    resolver had only two sources and dropped every scheduled execution
    (``alpha-engine-config-I8216``). Two resolvers for one key is how the cycle
    surface and the reliability window start disagreeing about which
    executions belong to which cycle — the defect one layer up from the one
    the third source fixes. The fix was to lift the third source into
    ``read``, not to keep a better copy beside it.
    """
    from .read import _extract_run_date  # pyright: ignore[reportPrivateUsage] -- canonical resolver

    return _extract_run_date(describe_resp)


class CycleVerdict(str, Enum):
    """Did the CYCLE complete? Closed, exhaustive, no fall-through."""

    COMPLETED = "completed"
    SKIPPED = "skipped"
    INCOMPLETE = "incomplete"
    IN_FLIGHT = "in_flight"


@dataclass(frozen=True)
class CycleExecution:
    """One execution's contribution to a cycle."""

    execution_arn: str
    execution_name: str
    pipeline_role: str | None
    status: str
    verdict: str
    reason: str
    duration_sec: float | None
    #: Declared spine stages THIS execution entered, spine order.
    stages_entered: tuple[str, ...] = ()
    #: Every state name this execution entered, in order — the substrate the
    #: coverage sweep intersects against the artifact registry's stage set.
    #: Kept out of ``repr`` because it runs to a few hundred names.
    all_states_entered: tuple[str, ...] = field(default=(), repr=False)
    #: This execution is the one PERFORMING the observation — the sweep runs
    #: as a state inside it. Its entered states are real and count toward the
    #: union; its RUNNING status does not, because it cannot terminate before
    #: the thing it is running. See :func:`build_cycle_shape`.
    is_observer: bool = False
    #: The truthy ``skip_*`` flags in this execution's launch input, sorted
    #: (:func:`declared_skips_from_input`). ``None`` means the input was not
    #: read or could not be parsed, which is unknown and never "no skips";
    #: ``()`` means a readable input declared none (alpha-engine-config-I9051).
    skips: tuple[str, ...] | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "execution_arn": self.execution_arn,
            "execution_name": self.execution_name,
            "pipeline_role": self.pipeline_role,
            "status": self.status,
            "verdict": self.verdict,
            "reason": self.reason,
            "duration_sec": self.duration_sec,
            "stages_entered": list(self.stages_entered),
            "stages_entered_count": len(self.stages_entered),
            "is_observer": self.is_observer,
            "skips": list(self.skips) if self.skips is not None else None,
            "skips_count": len(self.skips) if self.skips is not None else None,
        }


@dataclass(frozen=True)
class CycleShape:
    """The cycle's verdict plus every execution it was derived from."""

    pipeline: str
    run_date: str
    verdict: CycleVerdict
    #: Closed vocabulary: ``full_cycle`` · ``recovered_across_executions`` ·
    #: ``full_cycle_with_declared_skips`` ·
    #: ``recovered_across_executions_with_declared_skips`` · ``declared_skip`` ·
    #: ``no_executions`` · ``partial_cycle`` · ``still_running``.
    #:
    #: The two ``*_with_declared_skips`` reasons exist so a reader can tell a
    #: cycle that ran EVERYTHING from one that was allowed to skip part of the
    #: spine (``alpha-engine-config-I11170``). A bare ``full_cycle`` on a cycle
    #: with a declared skip would be the same class of over-claim the module
    #: docstring's ``recovered_across_executions`` exists to prevent.
    reason: str
    executions: tuple[CycleExecution, ...] = ()
    stage_spine: tuple[str, ...] = field(default=(), repr=False)
    stages_entered: tuple[str, ...] = ()
    stages_missing: tuple[str, ...] = ()
    #: Spine stages the cadence DECLARED skipped for this run, proved by a
    #: marker state in the cycle's own walk
    #: (:data:`~.registry.CADENCE_SKIP_MARKER_STAGES`). Its own visible state:
    #: these stages are neither entered (they did not run) nor missing (their
    #: absence is the declared plan), and a surface must render them as OFF —
    #: never green, never red. Brian's ruling 2026-09-15 on unconsumed data
    #: units is the precedent: off-by-declaration is a third state, not a
    #: rounding of the other two.
    stages_declared_skipped: tuple[str, ...] = ()
    #: True when the ``ListExecutions`` walk hit its cap before running out of
    #: executions — the contributor set may be incomplete, so a COMPLETED
    #: verdict is still trustworthy (the union only grows) but an INCOMPLETE
    #: one is not, and is downgraded to a stated uncertainty by the caller.
    walk_exhausted: bool = False
    #: The execution the sweep itself is running inside, when the observer was
    #: named. Empty when the cycle was read from outside any of its own
    #: executions (the CLI, a backfill, an out-of-band re-sweep).
    observer_execution_arn: str = ""
    #: Names of rehearsal executions that matched this cycle's key and were
    #: DROPPED from the union (``alpha-engine-config-I12382``), oldest-first.
    #: Recorded so a reader can see why the contributor count is lower than
    #: ``ListExecutions`` suggests; never counted toward any verdict.
    rehearsals_excluded: tuple[str, ...] = ()

    @property
    def execution_count(self) -> int:
        return len(self.executions)

    @property
    def is_recovery_tail(self) -> bool:
        """The cycle completed, but not within a single execution.

        The fact ``alpha-engine-config-I8186`` says the old marker could not
        express. It is NOT a failure and must never be rendered as one — it is
        the difference between a clean scheduled run and a repaired week, and
        a reliability surface that cannot see it reports both as one green.
        """
        return self.verdict is CycleVerdict.COMPLETED and self.execution_count > 1

    @property
    def stage_coverage(self) -> str:
        return f"{len(self.stages_entered)}/{len(self.stage_spine)}"

    @property
    def has_declared_skips(self) -> bool:
        """This cycle's plan excluded part of the declared spine."""
        return bool(self.stages_declared_skipped)

    @property
    def did_work(self) -> bool:
        return self.verdict is CycleVerdict.COMPLETED

    @property
    def is_terminal(self) -> bool:
        """The cycle has reached a verdict that will not change by waiting.

        ``IN_FLIGHT`` is the only non-terminal verdict. A consumer that grades
        a non-terminal cycle is grading a partial fact and reporting it as a
        whole one — which is what produced the 2026-09-04 false page (13
        stages called ``absent`` on a cycle the same artifact declared
        ``in_flight``).
        """
        return self.verdict is not CycleVerdict.IN_FLIGHT

    @property
    def verdict_trustworthy(self) -> bool:
        """Is this verdict safe to act on?

        The downgrade :attr:`walk_exhausted` documents and no caller applied.
        The union only GROWS with more contributors, so a ``COMPLETED``
        verdict survives a truncated walk; ``INCOMPLETE`` and its
        ``stages_missing`` do not — an unseen contributor is
        indistinguishable from a stage that never ran.
        """
        if not self.walk_exhausted:
            return True
        return self.verdict in (CycleVerdict.COMPLETED, CycleVerdict.SKIPPED)

    @property
    def untrustworthy_reason(self) -> str:
        """Why :attr:`verdict_trustworthy` is False, or ``""``."""
        if self.verdict_trustworthy:
            return ""
        return (
            f"the ListExecutions walk hit its cap before the cycle window closed, so the "
            f"contributor set may be incomplete and a {self.verdict.value} verdict "
            f"(missing {', '.join(self.stages_missing) or 'nothing'}) cannot be distinguished "
            f"from an unseen contributor that entered those stages"
        )

    def explain(self) -> str:
        head = f"{self.pipeline} cycle {self.run_date}: {self.verdict.value} ({self.reason})"
        across = (
            f" across {self.execution_count} executions"
            if self.execution_count != 1
            else " in 1 execution"
        )
        tail = f", stages {self.stage_coverage}{across}"
        if self.stages_declared_skipped:
            tail += f", declared-skipped {', '.join(self.stages_declared_skipped)}"
        if self.stages_missing:
            tail += f", missing {', '.join(self.stages_missing)}"
        if self.rehearsals_excluded:
            tail += (
                f" [{len(self.rehearsals_excluded)} rehearsal execution(s) excluded: "
                f"{', '.join(self.rehearsals_excluded)}]"
            )
        if self.walk_exhausted:
            tail += " [ListExecutions walk cap reached — contributor set may be incomplete]"
        return head + tail

    def to_dict(self) -> dict[str, object]:
        """Primitive projection — this IS the completion marker's payload."""
        return {
            "pipeline": self.pipeline,
            "run_date": self.run_date,
            "verdict": self.verdict.value,
            "reason": self.reason,
            "did_work": self.did_work,
            "is_recovery_tail": self.is_recovery_tail,
            "execution_count": self.execution_count,
            "executions": [e.to_dict() for e in self.executions],
            "stages_entered": list(self.stages_entered),
            "stages_missing": list(self.stages_missing),
            "stages_declared_skipped": list(self.stages_declared_skipped),
            "stage_coverage": self.stage_coverage,
            "walk_exhausted": self.walk_exhausted,
            "observer_execution_arn": self.observer_execution_arn,
            "rehearsals_excluded": list(self.rehearsals_excluded),
            "is_terminal": self.is_terminal,
            "verdict_trustworthy": self.verdict_trustworthy,
            "explain": self.explain(),
        }


class _CycleShapeCommon(TypedDict):
    pipeline: str
    run_date: str
    executions: tuple[CycleExecution, ...]
    stage_spine: tuple[str, ...]
    stages_entered: tuple[str, ...]
    stages_missing: tuple[str, ...]
    stages_declared_skipped: tuple[str, ...]
    walk_exhausted: bool
    observer_execution_arn: str
    rehearsals_excluded: tuple[str, ...]


def build_cycle_shape(
    *,
    pipeline: str,
    run_date: str,
    outcomes: Sequence[tuple[WorkOutcome, str | None, Sequence[str]]],
    stage_spine: Sequence[str] | None = None,
    walk_exhausted: bool = False,
    observer_execution_arn: str | None = None,
    rehearsals_excluded: Sequence[str] = (),
    input_skips: Mapping[str, tuple[str, ...] | None] | None = None,
) -> CycleShape:
    """Fold one cycle's executions into a single verdict. Pure.

    ``input_skips`` maps an execution ARN to its launch-time skip declaration
    (:func:`declared_skips_from_input`; :func:`read_cycle_shape` builds it). An
    ARN absent from the map gets ``skips=None`` (unknown). It is carried onto
    each :class:`CycleExecution` and never read by the fold
    (``alpha-engine-config-I9051``).

    ``outcomes`` is ``[(work_outcome, pipeline_role, all_entered_states)]``,
    most-recent-first or oldest-first — order is irrelevant to the union and
    the executions are re-sorted oldest-first for the record.

    Only :data:`CONTRIBUTING_ROLES` are folded in. A contributor with **no**
    role is included: an untagged manual run is legitimate and common
    (``roles.py``), and excluding it would drop real work from the union.

    A contributor whose execution name starts with
    :data:`REHEARSAL_EXECUTION_PREFIX` is excluded whatever its role, unless it
    is the observer (``alpha-engine-config-I12382``; see the module
    docstring). ``rehearsals_excluded`` carries names the caller already
    dropped on evidence this pure function cannot see (the input's
    ``rehearsal`` / ``run_mode`` fields — :func:`read_cycle_shape` does that);
    both sets land in :attr:`CycleShape.rehearsals_excluded`.

    ## The observer (``alpha-engine-config-I10161``)

    ``observer_execution_arn`` names the execution the CALLER is running
    inside. Its entered states still count toward the union — they are real
    work — but its ``RUNNING`` status does **not** make the cycle
    ``IN_FLIGHT``, because it cannot possibly have terminated: the caller is
    a state within it.

    Without this, a sweep invoked as a tail state of its own pipeline reads
    ``in_flight (still_running)`` on **every single run**, forever. Measured
    on the live 2026-09-04 cycle: the sweep at ``21:39:18Z`` graded a cycle it
    declared in-flight because ``watch-rerun-2026-09-04-4`` was RUNNING — and
    that execution terminated one second later, at ``21:39:19Z``, on the
    Succeed state two hops past the sweep. The same shape appears on the
    2026-08-28 cycle's artifact, so this was chronic and not an incident. Two
    consequences, and the second is the one that reaches other systems:

    1. ``IN_FLIGHT`` is structurally unreachable as a *signal* — a cycle that
       is genuinely still running is indistinguishable from every healthy one;
    2. :func:`~.completion_marker.augment_marker` stamps ``cycle_verdict:
       in_flight`` and ``did_work: false`` onto the completion marker of a
       cycle that COMPLETED — the object every ``gate:*`` ``Verified-when:``
       predicate reads. That is ``alpha-engine-config-I8186`` re-created with
       the sign flipped, which is exactly what :func:`~.partition.cycle_keys`
       warned about for the mirror-image bug.

    Excluding only the observer is safe in the direction that matters: any
    OTHER running execution of the same cycle still yields ``IN_FLIGHT``, so
    the honest "not yet gradeable" answer is preserved for the case that
    actually means it.
    """
    spine = tuple(stage_spine) if stage_spine is not None else stage_order_for(pipeline)

    observer = (observer_execution_arn or "").strip()

    excluded: list[str] = [n for n in rehearsals_excluded if n]
    contributors: list[tuple[WorkOutcome, str | None, Sequence[str]]] = []
    for outcome, role, states in outcomes:
        is_observer = bool(observer) and (outcome.execution_arn or "") == observer
        if _is_rehearsal_name(outcome.execution_name) and not is_observer:
            # A rehearsal is never the production cycle's deliverable, and its
            # recovery role must not smuggle it into the union
            # (alpha-engine-config-I12382).
            excluded.append(outcome.execution_name or "")
            continue
        if role and role not in CONTRIBUTING_ROLES:
            # Real work, real writes, but not this cycle's deliverable.
            continue
        contributors.append((outcome, role, states))

    executions = tuple(
        CycleExecution(
            execution_arn=outcome.execution_arn or "",
            execution_name=outcome.execution_name or "",
            pipeline_role=role,
            status=outcome.status.value,
            verdict=outcome.verdict.value,
            reason=outcome.reason,
            duration_sec=outcome.duration_sec,
            stages_entered=outcome.stages_entered,
            all_states_entered=tuple(states),
            is_observer=bool(observer) and (outcome.execution_arn or "") == observer,
            skips=(input_skips or {}).get(outcome.execution_arn or ""),
        )
        for outcome, role, states in contributors
    )

    union: set[str] = set()
    all_states: list[str] = []
    for outcome, _role, states in contributors:
        union.update(outcome.stages_entered)
        all_states.extend(states)
    entered = tuple(s for s in spine if s in union)
    # See work.classify_work: a pending-definition stage not entered is not
    # missing (registry.PENDING_DEFINITION_STAGES, alpha-engine-config-I10762).
    pending = pending_definition_stages_for(pipeline)
    # Mirror image: a retiring-definition stage not entered is not missing
    # either — once the definition drops it, no execution can ever enter it
    # again (registry.RETIRING_DEFINITION_STAGES, alpha-engine-config-I11267).
    retiring = retiring_definition_stages_for(pipeline)
    # A cadence-declared skip is EVIDENCE in the walk, never an inference from
    # absence: only a marker state the cycle actually entered can excuse a
    # stage (registry.CADENCE_SKIP_MARKER_STAGES, alpha-engine-config-I11170).
    # A stage that was declared skipped and then entered anyway is reported as
    # entered — the declaration does not erase observed work.
    declared = declared_skip_stages_for(pipeline, all_states)
    declared_skipped = tuple(s for s in spine if s in declared and s not in union)
    # A successor whose predecessor the cycle's walk entered was served under
    # the old name by a pre-change definition (registry.SUPERSEDED_STAGES,
    # alpha-engine-config-I12271). Evidence from the walk, never absence.
    served = superseded_stages_served(pipeline, all_states)
    missing = tuple(
        s
        for s in spine
        if s not in union
        and s not in pending
        and s not in retiring
        and s not in declared_skipped
        and s not in served
    )

    common: _CycleShapeCommon = {
        "pipeline": pipeline,
        "run_date": run_date,
        "executions": executions,
        "stage_spine": spine,
        "stages_entered": entered,
        "stages_missing": missing,
        "stages_declared_skipped": declared_skipped,
        "walk_exhausted": walk_exhausted,
        "observer_execution_arn": observer,
        "rehearsals_excluded": tuple(dict.fromkeys(excluded)),
    }

    if not contributors:
        # No execution at all is the missed-run class, and it is INCOMPLETE.
        # Rendering it as "nothing to report" is how a schedule that never
        # fired stays invisible for a month.
        return CycleShape(verdict=CycleVerdict.INCOMPLETE, reason="no_executions", **common)

    if not entered and all(o.verdict is WorkVerdict.SKIPPED for o, _r, _s in contributors):
        # Every contributor reached a declared skip terminal and no spine
        # stage ran. Checked BEFORE the coverage branch so a cadence-skip
        # marker can never turn a cycle in which nothing happened into a
        # COMPLETED one.
        return CycleShape(verdict=CycleVerdict.SKIPPED, reason="declared_skip", **common)

    if not missing:
        reason = "recovered_across_executions" if len(contributors) > 1 else "full_cycle"
        if declared_skipped:
            # Never a bare ``full_cycle``: the spine was not all run, part of
            # it was excused by the cadence, and a reader must be able to see
            # the difference (alpha-engine-config-I11170).
            reason += "_with_declared_skips"
        return CycleShape(verdict=CycleVerdict.COMPLETED, reason=reason, **common)

    if all(o.verdict is WorkVerdict.SKIPPED for o, _r, _s in contributors):
        return CycleShape(verdict=CycleVerdict.SKIPPED, reason="declared_skip", **common)

    if any(
        o.verdict is WorkVerdict.IN_FLIGHT
        and not (observer and (o.execution_arn or "") == observer)
        for o, _r, _s in contributors
    ):
        # Not yet complete and something OTHER THAN THE OBSERVER is still
        # running. A run that has not finished has not failed — but the
        # execution the caller is running inside can never have finished, and
        # counting it here made IN_FLIGHT the permanent answer.
        return CycleShape(verdict=CycleVerdict.IN_FLIGHT, reason="still_running", **common)

    return CycleShape(verdict=CycleVerdict.INCOMPLETE, reason="partial_cycle", **common)


def read_cycle_shape(
    state_machine_arn: str,
    run_date: str,
    *,
    calendar_date: str | None = None,
    client: SFNClient | None = None,
    walk_cap: int = DEFAULT_WALK_CAP,
    stage_spine: Sequence[str] | None = None,
    observer_execution_arn: str | None = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
) -> CycleShape:
    """Read every execution of ``run_date`` and fold them into one verdict.

    Walks ``ListExecutions`` newest-first up to ``walk_cap``, keeping the
    executions whose ``run_date`` (input field, else execution name, else
    ``startDate`` in UTC — the three sources :func:`~.read._extract_run_date`
    resolves) is one of this cycle's keys.

    ``calendar_date`` is the execution's own wall-clock day, and on a
    trading-day-keyed cycle it is a SECOND legitimate identity for the same
    cycle — see :func:`~.partition.cycle_keys` for the measurement and for
    why this is permanent rather than a migration fallback. The returned
    :attr:`CycleShape.run_date` is always the CANONICAL ``run_date``, so the
    completion marker this shape augments keeps its canonical key.

    The walk terminates on a DATE BOUND, not on the count cap: executions come
    back newest-first by ``startDate``, and once one started more than
    ``lookback_days`` before the cycle's own day, no later page can hold a
    contributor. :data:`DEFAULT_WALK_CAP` remains as a hard stop and is still
    reported as :attr:`CycleShape.walk_exhausted`, but reaching it is now the
    exception rather than — as measured on every weekly sweep since the
    mechanism shipped — the norm (``alpha-engine-config-I10161``).

    ``observer_execution_arn`` is passed straight to :func:`build_cycle_shape`;
    see its docstring for why the execution a sweep runs inside must not make
    its own cycle ``IN_FLIGHT``.

    Rehearsal executions (:func:`is_rehearsal_execution`) are dropped before
    their history is read — unless one is the observer — and named in
    :attr:`CycleShape.rehearsals_excluded` (``alpha-engine-config-I12382``).

    Raises :class:`~.read.SFNAccessDenied` / :class:`~.read.SFNThrottled`
    rather than returning an empty cycle: a transport or authorization
    failure rendered as "no executions" is a verdict manufactured from a
    denial, and this fleet has shipped that bug six times in a week.
    """
    if client is None:  # pragma: no cover — production path
        client = _sfn_client(state_machine_arn)

    pipeline = state_machine_arn.rsplit(":", 1)[-1]
    keys = set(cycle_keys(run_date, calendar_date))
    inspected = 0
    next_token: str | None = None
    collected: list[tuple[WorkOutcome, str | None, list[str]]] = []
    rehearsals: list[str] = []
    skips_by_arn: dict[str, tuple[str, ...] | None] = {}
    observer = (observer_execution_arn or "").strip()
    exhausted = False
    floor = _walk_floor(keys, lookback_days)
    before_floor = False

    while inspected < walk_cap:
        kwargs: ListExecutionsInputTypeDef = {
            "stateMachineArn": state_machine_arn,
            "maxResults": min(100, walk_cap - inspected),
        }
        if next_token:
            kwargs["nextToken"] = next_token
        try:
            page = client.list_executions(**kwargs)
        except Exception as exc:  # noqa: BLE001 — narrowed + re-raised
            _raise_for_boto_error(exc, "ListExecutions")

        rows = page.get("executions") or []
        if not rows:
            break

        for row in rows:
            inspected += 1
            arn = str(row.get("executionArn") or "")
            if not arn:
                continue
            if floor is not None:
                started = _parse_ts(row.get("startDate"))
                if started is not None and started < floor:
                    # Newest-first ordering: everything from here back is
                    # older still, so the cycle's contributor set is CLOSED.
                    # A correct termination condition, not a budget.
                    before_floor = True
                    break
            try:
                desc = client.describe_execution(executionArn=arn)
            except Exception as exc:  # noqa: BLE001
                _raise_for_boto_error(exc, "DescribeExecution")
            if cycle_key_for(desc) not in keys:
                continue
            if arn != observer and is_rehearsal_execution(desc):
                # Not this cycle's work, whatever its role or name-derived key
                # says (alpha-engine-config-I12382). Skipped before the history
                # read: no reason to pay for pages that cannot count.
                rehearsals.append(str(desc.get("name") or arn.rsplit(":", 1)[-1]))
                continue

            start = _parse_ts(desc.get("startDate"))
            stop = _parse_ts(desc.get("stopDate"))
            events = _paged_execution_history(client, arn)
            states = entered_states_from_history(events)
            outcome = classify_work(
                state_machine_name=pipeline,
                status=RunStatus(str(desc.get("status"))),
                entered_states=states,
                duration_sec=(stop - start).total_seconds() if start and stop else None,
                execution_arn=arn,
                execution_name=str(desc.get("name") or "") or None,
                stage_spine=stage_spine,
            )
            collected.append((outcome, _extract_pipeline_role(desc), states))
            skips_by_arn[arn] = declared_skips_from_input(cast("Mapping[str, object]", desc))

        if before_floor:
            break

        next_token = page.get("nextToken")
        if not next_token:
            break
    else:
        exhausted = True

    collected.reverse()  # oldest-first for the record
    rehearsals.reverse()
    if rehearsals:
        logger.info(
            "read_cycle_shape: %s %s excluded %d rehearsal execution(s) from the cycle: %s",
            pipeline,
            run_date,
            len(rehearsals),
            ", ".join(rehearsals),
        )
    return build_cycle_shape(
        pipeline=pipeline,
        run_date=run_date,
        outcomes=collected,
        stage_spine=stage_spine,
        walk_exhausted=exhausted,
        observer_execution_arn=observer_execution_arn,
        rehearsals_excluded=rehearsals,
        input_skips=skips_by_arn,
    )


def _walk_floor(keys: set[str], lookback_days: int) -> datetime | None:
    """The oldest ``startDate`` that could still belong to this cycle.

    ``None`` when no key parses as a date — the walk then falls back to the
    count cap alone rather than guessing a bound, because a wrong floor would
    silently DROP contributors, which is the one direction that manufactures
    absences.
    """
    if lookback_days < 0:
        return None
    parsed: list[date] = []
    for key in keys:
        try:
            parsed.append(date.fromisoformat(key))
        except (TypeError, ValueError):
            continue
    if not parsed:
        return None
    return datetime.combine(
        min(parsed) - timedelta(days=lookback_days), time.min, tzinfo=timezone.utc
    )


def _main(argv: Sequence[str] | None = None) -> int:
    """``python -m nousergon_lib.pipeline_status.cycle_shape``.

    Exit code IS the verdict, matching ``work.py``'s convention so a shell
    caller gates on the same numbers: 0 completed, 0 skipped, 2 incomplete,
    3 in flight.
    """
    import argparse

    parser = argparse.ArgumentParser(prog="nousergon_lib.pipeline_status.cycle_shape")
    parser.add_argument("--state-machine-arn", required=True)
    parser.add_argument("--run-date", required=True)
    parser.add_argument(
        "--calendar-date",
        default=None,
        help=(
            "the execution's own wall-clock day — a second identity for the same "
            "cycle whenever the cycle is keyed on the trading day "
            "(alpha-engine-config-I8809)"
        ),
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    shape = read_cycle_shape(
        args.state_machine_arn, args.run_date, calendar_date=args.calendar_date
    )
    print(json.dumps(shape.to_dict(), indent=2) if args.json else shape.explain())
    return {
        CycleVerdict.COMPLETED: 0,
        CycleVerdict.SKIPPED: 0,
        CycleVerdict.INCOMPLETE: 2,
        CycleVerdict.IN_FLIGHT: 3,
    }[shape.verdict]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
