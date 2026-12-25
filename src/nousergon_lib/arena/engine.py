"""The arena engine — one cycle: ladders, pointer decision, retirements, artifact.

This is the single implementation all four slots (universe cut, selection
producer, model M, strategy S) consume, so the rules cannot drift into four
versions. It is pure compute: no I/O, no S3, no logging. Callers supply
per-date scores and receive an :class:`ArenaCycle` to persist.

**The decision rule:**

- The pointer goes to the arm leading the incumbent on the **longest window
  the two of them share**, among arms whose lead the **anytime-valid
  sequence** supports. If no arm's lead is supported, the incumbent holds.
- A challenger is promotable only once its **paired** window with the
  incumbent reaches ``promote_min_weeks``. The evidence bar itself is
  per-slot: ``promote_evidence`` is the anytime-valid sequence by default, or
  ``point`` — the largest positive mean paired difference among age-eligible
  challengers — where a slot has declared that delta. Under ``point`` the
  sequence is still computed and emitted; it just does not decide.
- WHO a challenger must beat is per-slot too (``promote_against``). By
  default it is the incumbent alone. Under ``every_arm``, defined on
  ``point`` evidence, a challenger takes the pointer only when it leads the
  incumbent after ``promote_min_weeks`` paired weeks AND beats every other
  eligible challenger head to head, each pair on its own longest common
  window. Every one of those head-to-heads is computed and emitted each
  cycle.
- The pointer moves **freely, in both directions, with no cooldown and no
  hysteresis**: an arm that leads for a time holds the pointer, and hands it
  back when the other arm regains the edge. What makes that safe is that the
  decision window is CUMULATIVE: a single bad week cannot flip a cumulative
  ranking. A trailing window under the same rule would thrash.
- An arm is **retired** when it is at least ``grace_weeks`` old AND at least
  ``cap`` arms beat it pairwise. Arms are never blocked from being created;
  the pool may exceed ``cap`` while a newly added recipe is inside its grace
  window.

**An arm is a recipe, and a refit is not a new arm.** The roster is a set of
recipes — features, hyperparameters, training-window rule and refit cadence,
all fixed at registration — whose fitted weights refresh on the schedule the
recipe itself declares. A retrain is therefore the arm doing its job, and its
score series stays continuous across every refit. A new arm exists only when
a recipe is deliberately added or changed.

**Improper training is a HARD TASK FAILURE, never a miss.** :func:`run_cycle`
raises :class:`TrainingIntegrityError` rather than scoring, because arms in a
slot share a training substrate — a defect that spoils one arm's fit is
evidence the whole cycle's inputs are compromised, and recording it as a miss
lets the pipeline continue and publish a verdict built on void inputs: a
record asserting an action that never happened. A training step can report
success on every model while the features every model was fitted on were
hard-zeroed, and the cycle must not publish a verdict built on that.

``ArmSeries.misses`` keeps its original and much narrower meaning: an arm
that legitimately had nothing to say for a cycle, such as a cut that selected
zero names. "This arm had nothing to say" and "this arm was trained on broken
inputs" must never render identically.

**Two hard preconditions on SERVING, independent of ranking.** An arm may
lead the ladder and still not be allowed to serve. Both are supplied by the
caller as :class:`ServingPrecondition` results because both are slot-specific
facts the engine cannot compute:

1. **The behavioural veto** (slot M). It must stay in its scale-DEPENDENT
   form: a scale-invariant version looks healthy once you divide the collapse
   away, so it would pass a model that emits almost no signal at all.
2. **Input completeness.** An arm scored on partial inputs may rank first
   and still be unfit to trade.

A precondition failure on the INCUMBENT forces the pointer to move to the
best eligible arm even without a supported lead — the alternative is serving
an arm that is known to be unfit. If no arm is eligible, the cycle's status
is ``unservable`` and it fails loud; it is never an empty pass.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from itertools import combinations
from typing import cast

from .arms import ArmRegister
from .confseq import DEFAULT_ALPHA, DEFAULT_OPT_N, ConfSeqBound, confidence_sequence
from .ladder import ScoreLadder, build_ladder
from .ranking import (
    EVIDENCE_ANYTIME_VALID,
    EVIDENCE_POINT,
    PairVerdict,
    PairwiseRanking,
    rank_pairwise,
)
from .window import ArmSeries, PairedWindow, pair_on_common_window

__all__ = [
    "ArenaConfig",
    "TrainingStatus",
    "TrainingIntegrityError",
    "assert_training_integrity",
    "ServingPrecondition",
    "Comparison",
    "PointerDecision",
    "RetirementVerdict",
    "ArmExclusion",
    "ArenaCycle",
    "decide_pointer",
    "evaluate_retirements",
    "run_cycle",
    "BENCHMARK_POPULATION",
    "PROMOTE_AGAINST_INCUMBENT",
    "PROMOTE_AGAINST_EVERY_ARM",
    "MULTIPLICITY_NONE",
    "MULTIPLICITY_BONFERRONI",
    "promotion_level",
    "SELECTION_SLOT_KINDS",
    "ARENA_CYCLE_SCHEMA_VERSION",
]

ARENA_CYCLE_SCHEMA_VERSION = 1

#: The default benchmark: the population the arm selected FROM.
BENCHMARK_POPULATION = "population"

#: The pointer ranks on the mean paired difference. Every slot's behaviour
#: before ``ArenaConfig.promote_statistic`` existed, and still the default.
STATISTIC_MEAN_DIFF = "mean_diff"

#: The pointer ranks on the difference of the two arms' information ratios over
#: the pair's common window. For a slot whose arms carry different widths on
#: purpose — see ``ArenaConfig.promote_statistic``.
STATISTIC_INFORMATION_RATIO = "information_ratio"

#: A challenger is promotable when it leads the INCUMBENT. Every slot's
#: behaviour before ``ArenaConfig.promote_against`` existed, and still the
#: default.
PROMOTE_AGAINST_INCUMBENT = "incumbent"

#: A challenger is promotable only when it leads the incumbent AND beats every
#: other eligible challenger head to head, each pair on its own longest common
#: window. See ``ArenaConfig.promote_against``.
PROMOTE_AGAINST_EVERY_ARM = "every_arm"

#: Each challenger's promotion sequence runs at the configured ``alpha``.
#: Every slot's behaviour before ``ArenaConfig.multiplicity`` existed, and
#: still the default.
MULTIPLICITY_NONE = "none"

#: Each challenger's promotion sequence runs at ``alpha`` divided by the
#: number of challengers raced against the incumbent that cycle. See
#: ``ArenaConfig.multiplicity``.
MULTIPLICITY_BONFERRONI = "bonferroni"

#: Slot kinds whose job is to beat the population they drew from, and which
#: therefore may never be graded against SPY. Grading a selection stage
#: against SPY inverts wins and losses outright whenever SPY trails the
#: population the arms were drawn from.
SELECTION_SLOT_KINDS = ("universe_cut", "selection_producer")


class ArenaConfigError(ValueError):
    """A slot configuration that cannot produce a meaningful comparison."""


class TrainingIntegrityError(RuntimeError):
    """At least one arm was not trained properly. The cycle does not run.

    Deliberately a hard raise and not a status field: a status field can be
    read, logged, and ignored by a caller that then writes a complete-looking
    artifact. Raising means the task fails and the pipeline stops, which is
    the rule.
    """


@dataclass(frozen=True)
class TrainingStatus:
    """Whether one arm's most recent fit is sound enough to be scored on.

    Supplied by the slot — the engine cannot inspect a training run. ``ok``
    is False for a degenerate, partial, or input-compromised fit. It is NOT
    the place to record "this arm produced no output this cycle"; that is a
    miss, and it belongs in :attr:`ArmSeries.misses`.
    """

    arm_id: str
    ok: bool
    reason: str = ""

    def to_dict(self) -> dict[str, object]:
        return {"arm_id": self.arm_id, "ok": self.ok, "reason": self.reason}


def assert_training_integrity(
    statuses: Mapping[str, TrainingStatus],
    required_arms: Sequence[str],
) -> None:
    """Raise unless every required arm reports a sound fit.

    A missing status is as fatal as a failed one: an arm whose training was
    never asserted about is indistinguishable from an arm whose training
    silently failed, and the cycle must not proceed on inputs nobody vouched
    for.
    """
    missing = sorted(a for a in required_arms if a not in statuses)
    if missing:
        raise TrainingIntegrityError(
            f"no training status reported for arm(s) {missing}; an unasserted fit is "
            "treated as a failed fit — the cycle does not run on inputs "
            "nobody vouched for"
        )
    failed = sorted(a for a in required_arms if not statuses[a].ok)
    if failed:
        detail = "; ".join("{}: {}".format(a, statuses[a].reason or "no reason given") for a in failed)
        raise TrainingIntegrityError(
            f"arm(s) not trained properly, so the whole cycle fails: {detail}. Arms "
            "in a slot share a training substrate, so a defect that spoils one "
            "arm's fit is evidence the cycle's inputs are compromised. This is "
            "a TASK FAILURE, not a miss and not a degraded run."
        )


@dataclass(frozen=True)
class ArenaConfig:
    """Per-slot parameters. Every one is a slot fact, none is a fleet constant."""

    slot: str
    slot_kind: str
    benchmark: str = BENCHMARK_POPULATION
    #: Two-sided level of the anytime-valid sequence governing PROMOTION.
    alpha: float = DEFAULT_ALPHA
    #: Declared bound on a per-date score DIFFERENCE, in the score's units.
    #: The sub-Gaussian scale is derived from it, so the interval's validity
    #: is checkable from configuration alone.
    diff_clip: float = 0.05
    variance_mode: str = "declared"
    opt_n: int = DEFAULT_OPT_N
    #: Minimum paired dates before a comparison is attempted at all. This is
    #: NOT a thin-evidence gate — the confidence sequence is the evidence bar
    #: — it only refuses a window from which no statistic can be formed.
    min_paired_dates: int = 1
    #: The cap, applied as a RETIREMENT criterion, never as an admission gate.
    cap: int = 5
    #: An arm younger than this is never retired, whatever its ranking.
    grace_weeks: int = 4
    #: A new arm is promotable only after this many paired weeks (20 paired
    #: trading days at the default of 4) against the incumbent. Scored and
    #: laddered from week one; the pointer cannot move to the arm before this
    #: threshold — within eligibility the decision is the confidence sequence
    #: alone. Previously declared a second time on the consumer side because
    #: this field did not exist here.
    promote_min_weeks: int = 4
    #: Evidence bar for SERVING. The anytime-valid sequence is the default:
    #: a lead promotes only
    #: when the confidence sequence's lower bound clears zero. ``point``
    #: promotes the age-eligible challenger with the largest positive mean
    #: paired difference instead, and is a PER-SLOT DECLARED DELTA — never a
    #: global default — recorded with its rationale: a paper account that
    #: re-decides weekly makes a reversible false promotion cheaper
    #: than never promoting at all. The confidence sequence is still computed
    #: and emitted on every comparison under ``point``, so the evidence the
    #: sequence would have required stays on the record even when it did not
    #: decide.
    promote_evidence: str = EVIDENCE_ANYTIME_VALID
    #: WHICH statistic the pointer ranks on, orthogonal to the evidence bar
    #: above. ``mean_diff`` (the default, and every slot's behaviour before
    #: this field existed) ranks on the mean paired difference.
    #: ``information_ratio`` ranks on the difference of the two arms' own
    #: information ratios over the pair's common window.
    #:
    #: A slot needs the second exactly when its arms carry DIFFERENT WIDTHS on
    #: purpose. A raw mean then selects for concentration rather than skill —
    #: mean alpha per name declines with depth whenever a ranking carries any
    #: signal — so the narrowest arm wins a comparison it did not earn. IR
    #: prices the concentration (IR ~= IC x sqrt(breadth)).
    promote_statistic: str = STATISTIC_MEAN_DIFF
    #: WHO a promotable challenger must beat, orthogonal to the evidence bar
    #: and the statistic above. ``incumbent`` (the default, and every slot's
    #: behaviour before this field existed) promotes the challenger with the
    #: best lead over the incumbent, each lead measured on that challenger's
    #: own common window with the incumbent.
    #:
    #: ``every_arm`` compares all arms each week, tracks their performance,
    #: and promotes an arm only when, after the minimum paired weeks, it
    #: outperforms the champion and all other challengers; otherwise each arm
    #: is compared on the common window of weeks it shares. A challenger is
    #: promotable only when it (1) leads the incumbent on a paired window of
    #: at least ``promote_min_weeks``, AND (2) beats every OTHER challenger
    #: that passes its serving preconditions, each head to head on that pair's
    #: own longest common window. Every such head-to-head is computed every
    #: cycle and emitted on ``PointerDecision.rivals`` whatever the outcome.
    #:
    #: Why it matters under ``point``: ``incumbent`` mode picks the largest
    #: lead over the incumbent, and leads measured on DIFFERENT windows are not
    #: comparable — a challenger with a large lead over a short window can take
    #: the pointer from one that beats it head to head on the window the two
    #: actually share. Requiring a head-to-head win over every rival removes
    #: that cross-window comparison from the promotion path. The winner, when
    #: one exists, is unique: a strict win is antisymmetric on a shared window.
    #:
    #: Declared only with ``promote_evidence=point``: what "beats" means under
    #: the anytime-valid sequence across several simultaneous head-to-heads is
    #: a different multiplicity question, and no slot has declared it.
    promote_against: str = PROMOTE_AGAINST_INCUMBENT
    #: The multiple-testing correction on the anytime-valid PROMOTION bar.
    #: With K challengers raced against one incumbent, K sequences each at
    #: ``alpha`` promote a challenger that does not truly lead with
    #: probability up to K x ``alpha``, not ``alpha``. ``bonferroni`` runs
    #: each at ``alpha / K``, which bounds that familywise rate at ``alpha``
    #: whatever the dependence between arms, and keeps each sequence
    #: anytime-valid (a union bound over K time-uniform events). Holm or a
    #: closed procedure would be tighter, but their thresholds depend on the
    #: other arms' ranks each week, which an anytime-valid sequence monitored
    #: continuously cannot use without losing its guarantee. A deflated Sharpe
    #: ratio does not apply: no Sharpe ratio is tested here. Declared only
    #: with ``promote_evidence=anytime_valid``; under ``point`` no sequence
    #: decides, so there is nothing to correct.
    multiplicity: str = MULTIPLICITY_NONE
    #: Never retire below this many active arms. Two arms are the bare
    #: minimum for a comparison to exist at all; three leaves slack for one
    #: arm to miss a cycle or fail a serving precondition and still leave a
    #: live comparison. A slot stranded at one arm is the
    #: `no_promotable_challenger` defect this engine exists to prevent.
    min_active_arms: int = 3
    #: A retired arm keeps being scored for this many cycles past retirement,
    #: so "we retired the wrong one" stays detectable.
    retired_trailing_cycles: int = 8
    #: Evidence bar for a pairwise loss in the RETIREMENT ranking. Point
    #: estimate by default: the four-week grace period IS the evidence bar
    #: for retirement, and the sequence is the evidence bar for SERVING.
    #: Requiring anytime-valid support at four weeks would retire nothing and
    #: defeat the cap.
    retire_evidence: str = EVIDENCE_POINT
    #: Emitted-ladder size cap. Never affects a decision.
    max_ladder_weeks: int | None = None

    def __post_init__(self) -> None:
        if self.cap < 1:
            raise ArenaConfigError(f"cap must be >= 1; got {self.cap}")
        if self.min_active_arms < 2:
            raise ArenaConfigError(
                "min_active_arms must be >= 2: a slot with one arm produces "
                "ZERO comparisons, which is exactly the "
                "`no_promotable_challenger` defect this engine exists to "
                f"prevent; got {self.min_active_arms}"
            )
        if self.min_active_arms > self.cap:
            raise ArenaConfigError(
                f"min_active_arms ({self.min_active_arms}) exceeds cap ({self.cap}); the floor would "
                "permanently block every retirement the cap requires"
            )
        if self.grace_weeks < 1:
            raise ArenaConfigError(f"grace_weeks must be >= 1; got {self.grace_weeks}")
        if self.promote_min_weeks < 1:
            raise ArenaConfigError(
                f"promote_min_weeks must be >= 1; got {self.promote_min_weeks}. Zero "
                "would promote an arm on its first cycle, which is the eligibility "
                "age the minimum exists to set."
            )
        if self.retire_evidence not in (EVIDENCE_POINT, EVIDENCE_ANYTIME_VALID):
            raise ArenaConfigError(
                "retire_evidence must be 'point' or 'anytime_valid'; got "
                f"{self.retire_evidence!r}"
            )
        if self.promote_evidence not in (EVIDENCE_POINT, EVIDENCE_ANYTIME_VALID):
            raise ArenaConfigError(
                "promote_evidence must be 'point' or 'anytime_valid'; got "
                f"{self.promote_evidence!r}"
            )
        if self.promote_statistic not in (STATISTIC_MEAN_DIFF, STATISTIC_INFORMATION_RATIO):
            raise ArenaConfigError(
                "promote_statistic must be 'mean_diff' or 'information_ratio'; "
                f"got {self.promote_statistic!r}"
            )
        if self.promote_against not in (PROMOTE_AGAINST_INCUMBENT, PROMOTE_AGAINST_EVERY_ARM):
            raise ArenaConfigError(
                f"promote_against must be {PROMOTE_AGAINST_INCUMBENT!r} or "
                f"{PROMOTE_AGAINST_EVERY_ARM!r}; got {self.promote_against!r}"
            )
        if (
            self.promote_against == PROMOTE_AGAINST_EVERY_ARM
            and self.promote_evidence != EVIDENCE_POINT
        ):
            raise ArenaConfigError(
                f"slot {self.slot!r} declares promote_against="
                f"{PROMOTE_AGAINST_EVERY_ARM!r} with promote_evidence="
                f"{self.promote_evidence!r}. The every-arm rule is defined on "
                "the point estimate: a challenger must beat the incumbent and "
                "every other eligible challenger head to head. Requiring the "
                "anytime-valid sequence to support several simultaneous "
                "head-to-heads is a different false-promotion question that no "
                "slot has ruled on, so the combination is refused rather than "
                "guessed."
            )
        if self.multiplicity not in (MULTIPLICITY_NONE, MULTIPLICITY_BONFERRONI):
            raise ArenaConfigError(
                f"multiplicity must be {MULTIPLICITY_NONE!r} or "
                f"{MULTIPLICITY_BONFERRONI!r}; got {self.multiplicity!r}"
            )
        if self.multiplicity != MULTIPLICITY_NONE and self.promote_evidence != EVIDENCE_ANYTIME_VALID:
            raise ArenaConfigError(
                f"slot {self.slot!r} declares multiplicity={self.multiplicity!r} with "
                f"promote_evidence={self.promote_evidence!r}. The correction divides the "
                "level of the anytime-valid sequence; under the point estimate no sequence "
                "decides, so the declaration would change nothing and read as a guard."
            )
        if (
            self.promote_statistic == STATISTIC_INFORMATION_RATIO
            and self.promote_evidence != EVIDENCE_POINT
        ):
            raise ArenaConfigError(
                f"slot {self.slot!r} declares promote_statistic="
                f"{STATISTIC_INFORMATION_RATIO!r} with promote_evidence="
                f"{self.promote_evidence!r}. The anytime-valid sequence is a "
                "bound on the MEAN of bounded per-date differences; it says "
                "nothing about a difference of two ratios, and applying it "
                "there would report a "
                "coverage guarantee the construction does not have. A slot "
                "ranking on the information ratio must declare "
                f"promote_evidence={EVIDENCE_POINT!r}, whose bar is the point "
                "estimate it actually ranks on. The sequence is still computed "
                "and emitted on mean_diff for every comparison, so the evidence "
                "it would have required stays on the record."
            )
        if self.slot_kind in SELECTION_SLOT_KINDS and self.benchmark != BENCHMARK_POPULATION:
            raise ArenaConfigError(
                f"slot {self.slot!r} is a selection-stage slot ({self.slot_kind}) and must be graded "
                f"against the POPULATION it selected from, not {self.benchmark!r}. Grading a "
                "selection stage against SPY inverts wins and losses whenever "
                "SPY trails the drawn-from population."
            )

    def to_dict(self) -> dict[str, object]:
        """The decision-governing knobs, for the cycle record.

        ``slot``, ``slot_kind`` and ``benchmark`` are deliberately omitted:
        they are already top-level fields of :class:`ArenaCycle` and a fact
        emitted twice is a fact that can disagree with itself. Everything
        here is a parameter that changed an outcome — a reader reconstructing
        why the pointer did what it did needs the thresholds that were in
        force, not the thresholds in today's config.
        """
        return {
            "alpha": self.alpha,
            "diff_clip": self.diff_clip,
            "variance_mode": self.variance_mode,
            "opt_n": self.opt_n,
            "min_paired_dates": self.min_paired_dates,
            "cap": self.cap,
            "grace_weeks": self.grace_weeks,
            "promote_min_weeks": self.promote_min_weeks,
            "promote_evidence": self.promote_evidence,
            "promote_statistic": self.promote_statistic,
            "promote_against": self.promote_against,
            "multiplicity": self.multiplicity,
            "min_active_arms": self.min_active_arms,
            "retired_trailing_cycles": self.retired_trailing_cycles,
            "retire_evidence": self.retire_evidence,
        }

    @classmethod
    def from_dict(
        cls, data: Mapping[str, object], *, slot: str, slot_kind: str, benchmark: str
    ) -> ArenaConfig:
        """The inverse of :meth:`to_dict`.

        ``slot``, ``slot_kind`` and ``benchmark`` are required KEYWORD
        arguments rather than read off ``data``, because :meth:`to_dict`
        deliberately omits them — they already live on the enclosing
        :class:`ArenaCycle` and a fact emitted twice is a fact that can
        disagree with itself. A caller reconstructing a whole cycle passes
        the cycle's own top-level fields; :meth:`ArenaCycle.from_dict` does
        exactly that.

        ``max_ladder_weeks`` is NOT recoverable — :meth:`to_dict` never
        emits it ("never affects a decision") — so it is left at its
        dataclass default (``None``, no cap) rather than guessed. That is
        the one field on which a reconstructed ``ArenaConfig`` can
        legitimately differ from the config a cycle was actually produced
        under; nothing it governs (ladder emission size) is read by a
        decision.
        """
        numbers = cast("Mapping[str, float]", data)
        return cls(
            slot=slot,
            slot_kind=slot_kind,
            benchmark=benchmark,
            alpha=float(numbers["alpha"]),
            diff_clip=float(numbers["diff_clip"]),
            variance_mode=str(data["variance_mode"]),
            opt_n=int(numbers["opt_n"]),
            min_paired_dates=int(numbers["min_paired_dates"]),
            cap=int(numbers["cap"]),
            grace_weeks=int(numbers["grace_weeks"]),
            promote_min_weeks=int(numbers["promote_min_weeks"]),
            promote_evidence=str(data["promote_evidence"]),
            # `.get` with the pre-field default: a cycle recorded before
            # `promote_statistic` existed was decided on the mean paired
            # difference, and reconstructing it as anything else would
            # misreport why that pointer moved.
            promote_statistic=str(data.get("promote_statistic", STATISTIC_MEAN_DIFF)),
            # Same convention: a cycle recorded before `promote_against`
            # existed was decided against the incumbent alone.
            promote_against=str(data.get("promote_against", PROMOTE_AGAINST_INCUMBENT)),
            # Same convention: a cycle recorded before `multiplicity` existed
            # ran every sequence at the configured alpha.
            multiplicity=str(data.get("multiplicity", MULTIPLICITY_NONE)),
            min_active_arms=int(numbers["min_active_arms"]),
            retired_trailing_cycles=int(numbers["retired_trailing_cycles"]),
            retire_evidence=str(data["retire_evidence"]),
        )


@dataclass(frozen=True)
class ServingPrecondition:
    """A hard gate on SERVING, evaluated outside the engine and passed in."""

    name: str
    passed: bool
    reason: str = ""

    def to_dict(self) -> dict[str, object]:
        return {"name": self.name, "passed": self.passed, "reason": self.reason}

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> ServingPrecondition:
        """The inverse of :meth:`to_dict`. Every field is stored directly."""
        return cls(
            name=str(data["name"]),
            passed=bool(data["passed"]),
            reason=str(data.get("reason") or ""),
        )


def _eligible(preconditions: Sequence[ServingPrecondition]) -> bool:
    return all(p.passed for p in preconditions)


@dataclass(frozen=True)
class Comparison:
    """One challenger measured against the incumbent on their common window."""

    challenger: str
    incumbent: str
    window: PairedWindow
    bound: ConfSeqBound | None
    status: str
    reason: str

    @property
    def supported(self) -> bool:
        return self.bound is not None and self.bound.supported

    def to_dict(self) -> dict[str, object]:
        payload = self.window.to_dict()
        payload.update(
            {
                "challenger": self.challenger,
                "incumbent": self.incumbent,
                "status": self.status,
                "reason": self.reason,
                "confidence_sequence": self.bound.to_dict() if self.bound else None,
                "supported": self.supported,
            }
        )
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Comparison:
        """The inverse of :meth:`to_dict`.

        ``window`` is reconstructed from the SAME dict: ``to_dict`` starts
        from ``self.window.to_dict()`` and layers ``challenger``/
        ``incumbent``/... on top rather than nesting it, so the window's own
        keys (``arm_a``, ``arm_b``, ``n_dates``, ...) are top-level here
        too — :meth:`PairedWindow.from_dict` reads exactly those. See that
        method for what is and is not recoverable about the per-date series.
        ``supported`` is not read back: it is the ``bound.supported``
        property, recomputed from the restored bound.
        """
        bound = data.get("confidence_sequence")
        return cls(
            challenger=str(data["challenger"]),
            incumbent=str(data["incumbent"]),
            window=PairedWindow.from_dict(data),
            bound=ConfSeqBound.from_dict(cast("Mapping[str, object]", bound)) if bound is not None else None,
            status=str(data["status"]),
            reason=str(data.get("reason") or ""),
        )


@dataclass(frozen=True)
class PointerDecision:
    """Where the champion pointer sits after this cycle, and why."""

    slot: str
    as_of: str
    incumbent: str | None
    champion: str | None
    moved: bool
    status: str  # decided | held | unmeasurable | unservable | bootstrap
    reason: str
    comparisons: tuple[Comparison, ...]
    ineligible: Mapping[str, tuple[ServingPrecondition, ...]]
    #: Under ``promote_against="every_arm"``: every head-to-head between two
    #: eligible challengers, each on that pair's own longest common window,
    #: with the confidence-sequence bound computed and carried. Emitted on
    #: every cycle the mode is in force, whatever the outcome, so "all arms
    #: compared each week, performance tracked" is a reading of the artifact
    #: rather than a claim. Empty under ``incumbent`` mode, which compares no
    #: challenger against another.
    rivals: tuple[PairVerdict, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "slot": self.slot,
            "as_of": self.as_of,
            "incumbent": self.incumbent,
            "champion": self.champion,
            "moved": self.moved,
            "status": self.status,
            "reason": self.reason,
            "comparisons": [c.to_dict() for c in self.comparisons],
            "rivals": [v.to_dict() for v in self.rivals],
            "ineligible": {
                arm: [p.to_dict() for p in checks]
                for arm, checks in sorted(self.ineligible.items())
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> PointerDecision:
        """The inverse of :meth:`to_dict`."""
        return cls(
            slot=str(data["slot"]),
            as_of=str(data["as_of"]),
            incumbent=cast("str | None", data.get("incumbent")),
            champion=cast("str | None", data.get("champion")),
            moved=bool(data["moved"]),
            status=str(data["status"]),
            reason=str(data.get("reason") or ""),
            comparisons=tuple(
                Comparison.from_dict(c)
                for c in cast("Iterable[Mapping[str, object]]", data.get("comparisons") or ())
            ),
            # `.get`: a decision recorded before `rivals` existed compared no
            # challenger against another, which is exactly the empty tuple.
            rivals=tuple(
                PairVerdict.from_dict(v)
                for v in cast("Iterable[Mapping[str, object]]", data.get("rivals") or ())
            ),
            ineligible={
                str(arm): tuple(ServingPrecondition.from_dict(p) for p in checks)
                for arm, checks in cast(
                    "Mapping[object, Iterable[Mapping[str, object]]]", data.get("ineligible") or {}
                ).items()
            },
        )


@dataclass(frozen=True)
class RetirementVerdict:
    """Whether one arm is retired this cycle, and the reason either way."""

    arm_id: str
    retire: bool
    reason: str
    age_weeks: int
    pairwise_losses: int
    is_champion: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "arm_id": self.arm_id,
            "retire": self.retire,
            "reason": self.reason,
            "age_weeks": self.age_weeks,
            "pairwise_losses": self.pairwise_losses,
            "is_champion": self.is_champion,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> RetirementVerdict:
        """The inverse of :meth:`to_dict`. Every field is stored directly."""
        return cls(
            arm_id=str(data["arm_id"]),
            retire=bool(data["retire"]),
            reason=str(data.get("reason") or ""),
            age_weeks=int(cast("int | float | str", data["age_weeks"])),
            pairwise_losses=int(cast("int | float | str", data["pairwise_losses"])),
            is_champion=bool(data["is_champion"]),
        )


@dataclass(frozen=True)
class ArmExclusion:
    """One arm the cycle did NOT score, and why it was absent.

    A cycle is graded AS OF a trading day, so it contains exactly the arms
    that were in the arena on that day. Every other registered arm is
    excluded — and named here, with the two dates that decide it, so a reader
    comparing the cycle's arm count against the register today can tell an
    intentional point-in-time exclusion from a silently dropped arm.
    """

    arm_id: str
    reason: str
    created_date: str
    filed_date: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "arm_id": self.arm_id,
            "reason": self.reason,
            "created_date": self.created_date,
            "filed_date": self.filed_date,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> ArmExclusion:
        """The inverse of :meth:`to_dict`. Every field is stored directly."""
        filed = data.get("filed_date")
        return cls(
            arm_id=str(data["arm_id"]),
            reason=str(data.get("reason") or ""),
            created_date=str(data["created_date"]),
            filed_date=None if filed is None else str(filed),
        )


@dataclass(frozen=True)
class ArenaCycle:
    """The durable artifact for one evaluation cycle of one slot."""

    schema_version: int
    slot: str
    slot_kind: str
    benchmark: str
    as_of: str
    ladders: tuple[ScoreLadder, ...]
    ranking: PairwiseRanking | None
    decision: PointerDecision
    retirements: tuple[RetirementVerdict, ...]
    scored_arms: tuple[str, ...]
    #: Every arm that was live in the slot ON `as_of`, CONTROLS INCLUDED.
    #: Kept for backward compatibility with existing consumers reading arm
    #: counts off this field — do not repurpose it to exclude controls; use
    #: `promotable_arms` for that instead. POINT-IN-TIME, like the rest of
    #: the cycle: an arm registered after `as_of` is absent from this field
    #: and named in `not_yet_registered_arms` instead.
    active_arms: tuple[str, ...]
    #: `active_arms` with controls excluded — the pool `min_active_arms`
    #: actually governs (`evaluate_retirements`'s docstring). A control is a
    #: real point of comparison but can never take the pointer, so it can
    #: never serve as the floor's slack; `len(promotable_arms)` is the number
    #: a consumer should compare against a slot's `min_active_arms` floor, not
    #: `len(active_arms)`. Computed by the same helper (`_promotable_arms`)
    #: that `evaluate_retirements` uses to check the floor, so the two can
    #: never disagree about which arms count.
    promotable_arms: tuple[str, ...]
    #: The parameters in force for THIS cycle. Emitted so a reader can
    #: reconstruct the decision without the current config, which may since
    #: have changed — `promote_evidence` and `promote_min_weeks` in particular
    #: change what a given set of comparisons decides.
    config: ArenaConfig
    #: Registered arms the cycle deliberately did NOT score because they were
    #: not in the arena on ``as_of`` — filed later, or declaring a later
    #: ``created_date``. Emitted on EVERY cycle, the empty tuple included, so
    #: that "no arm was excluded" is a reading rather than an absence.
    #: Defaulted only so a hand-built cycle in a test need not state it;
    #: :func:`run_cycle` always sets it.
    not_yet_registered_arms: tuple[ArmExclusion, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "slot": self.slot,
            "slot_kind": self.slot_kind,
            "benchmark": self.benchmark,
            "as_of": self.as_of,
            "config": self.config.to_dict(),
            "scored_arms": list(self.scored_arms),
            "active_arms": list(self.active_arms),
            "promotable_arms": list(self.promotable_arms),
            "ladders": [ladder.to_dict() for ladder in self.ladders],
            "ranking": self.ranking.to_dict() if self.ranking else None,
            "decision": self.decision.to_dict(),
            "retirements": [verdict.to_dict() for verdict in self.retirements],
            "not_yet_registered_arms": [
                exclusion.to_dict() for exclusion in self.not_yet_registered_arms
            ],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> ArenaCycle:
        """The inverse of :meth:`to_dict` — the whole `arena_cycle` artifact.

        This is the entry point a consumer that only ever reads the artifact
        (never recomputes it) actually calls; every sibling ``from_dict`` in
        this package exists to make this one possible. ``ArenaConfig`` is
        reconstructed from the nested ``config`` payload PLUS this cycle's
        own ``slot``/``slot_kind``/``benchmark`` — see
        :meth:`ArenaConfig.from_dict` for why those three are not inside
        ``config`` at all.

        Round-trips exactly through :meth:`to_dict` for every field this
        artifact actually serialises. The one documented exception is
        ``ArenaConfig.max_ladder_weeks``, which ``to_dict`` never emits
        (see that method) and which this cycle's own decision never reads.
        """
        config = ArenaConfig.from_dict(
            cast("Mapping[str, object]", data["config"]),
            slot=str(data["slot"]),
            slot_kind=str(data["slot_kind"]),
            benchmark=str(data["benchmark"]),
        )
        ranking = data.get("ranking")
        return cls(
            schema_version=int(cast("int | float | str", data["schema_version"])),
            slot=str(data["slot"]),
            slot_kind=str(data["slot_kind"]),
            benchmark=str(data["benchmark"]),
            as_of=str(data["as_of"]),
            ladders=tuple(
                ScoreLadder.from_dict(d)
                for d in cast("Iterable[Mapping[str, object]]", data.get("ladders") or ())
            ),
            ranking=(
                PairwiseRanking.from_dict(cast("Mapping[str, object]", ranking))
                if ranking is not None
                else None
            ),
            decision=PointerDecision.from_dict(cast("Mapping[str, object]", data["decision"])),
            retirements=tuple(
                RetirementVerdict.from_dict(v)
                for v in cast("Iterable[Mapping[str, object]]", data.get("retirements") or ())
            ),
            scored_arms=tuple(str(a) for a in cast("Iterable[object]", data.get("scored_arms") or ())),
            active_arms=tuple(str(a) for a in cast("Iterable[object]", data.get("active_arms") or ())),
            promotable_arms=tuple(str(a) for a in cast("Iterable[object]", data.get("promotable_arms") or ())),
            config=config,
            not_yet_registered_arms=tuple(
                ArmExclusion.from_dict(d)
                for d in cast(
                    "Iterable[Mapping[str, object]]", data.get("not_yet_registered_arms") or ()
                )
            ),
        )


def promotion_statistic(config: ArenaConfig, window: PairedWindow) -> float | None:
    """The quantity ``config`` ranks the pointer on, for one pair's window.

    ONE function, so eligibility and ranking can never be computed from two
    different statistics — the property `_promotable`'s docstring already
    claimed and which a second call site would quietly break.

    ``None`` means "not estimable on this window", which is NOT a loss: an arm
    whose information ratio cannot be formed (one date, or a constant series)
    has not lost the comparison, it has not been in one. Callers must filter
    on None before comparing.
    """
    if config.promote_statistic == STATISTIC_INFORMATION_RATIO:
        return window.ir_diff
    return window.mean_diff


def _leads(config: ArenaConfig, window: PairedWindow) -> bool:
    """Does the challenger lead the incumbent on the statistic that decides?"""
    value = promotion_statistic(config, window)
    return value is not None and value > 0


def _age_eligible(config: ArenaConfig, window: PairedWindow) -> bool:
    """Has this pair been measured together for long enough to promote on?

    The bar is the PAIRED window — the dates on which both arms produced —
    not either arm's own age. An arm registered months ago that has shared
    one week with the incumbent has one week of evidence against it.
    """
    return window.weeks >= config.promote_min_weeks


def _measured_reason(
    config: ArenaConfig, window: PairedWindow, bound: ConfSeqBound
) -> str:
    """Why this measured comparison can or cannot take the pointer.

    A comparison below the age bar keeps status ``measured`` and stays in the
    record: it WAS measured, and a reader must be able to see the lead that
    was not acted on. Dropping it, or restating it as ``unmeasurable``, would
    make a deliberate hold indistinguishable from an absent comparison — the
    dominant bug class this module guards against.
    """
    if not _age_eligible(config, window):
        return (
            f"below promote_min_weeks: {window.weeks} paired week(s) < "
            f"{config.promote_min_weeks}; measured but not promotable this cycle"
        )
    if config.promote_evidence == EVIDENCE_POINT:
        if promotion_statistic(config, window) is None:
            return (
                f"{config.promote_statistic} is not estimable on this window "
                f"({window.n_dates} paired date(s)) — measured, but there is no "
                "point estimate to rank on"
            )
        return (
            f"leads the incumbent on point estimate of {config.promote_statistic} "
            "(promote_evidence=point)"
            if _leads(config, window)
            else f"does not lead the incumbent on point estimate of "
            f"{config.promote_statistic} (promote_evidence=point)"
        )
    return (
        "lead supported by the anytime-valid sequence"
        if bound.supported
        else "lead not supported by the anytime-valid sequence"
    )


def _lead_margin(config: ArenaConfig, window: PairedWindow) -> float:
    """The winner's margin, in the units the decision was taken in.

    Reported as the DECIDING statistic rather than always as ``mean_diff``: a
    pointer that moved on an information-ratio lead and whose record states a
    mean-difference margin is a record that explains the wrong decision.
    """
    value = promotion_statistic(config, window)
    return window.mean_diff if value is None else value


def _fallback_rank_key(config: ArenaConfig, comparison: Comparison) -> float:
    """The ordering key for the unfit-incumbent fallback branch.

    ``-inf`` for a comparison whose deciding statistic is not estimable, so it
    sorts BELOW every comparison that has one but stays a candidate: this
    branch must yield an arm — the incumbent cannot serve — and dropping the
    unestimable ones could empty it. Using zero instead would rank an
    unmeasured arm above a genuinely losing one.
    """
    if config.promote_evidence == EVIDENCE_POINT:
        value = promotion_statistic(config, comparison.window)
        return float("-inf") if value is None else value
    return comparison.bound.lower if comparison.bound else float("-inf")


def promotion_level(config: ArenaConfig, n_challengers: int) -> float:
    """The level each challenger's promotion sequence runs at, under ``config.multiplicity``.

    ``n_challengers`` counts the challengers raced against the incumbent this
    cycle, measurable or not: an arm whose window could not be formed was
    still tried, and leaving it out would loosen the bar for the rest.
    """
    if config.multiplicity == MULTIPLICITY_BONFERRONI and n_challengers > 1:
        return config.alpha / n_challengers
    return config.alpha


def _promotable(
    config: ArenaConfig,
    comparisons: Sequence[Comparison],
    rivals: Sequence[PairVerdict] = (),
) -> list[tuple[float, Comparison]]:
    """``(rank key, comparison)`` for every challenger allowed to take the pointer.

    Two bars, both hard: the paired-week age (``promote_min_weeks``) and the
    configured evidence mode. The rank key is the quantity the mode decided
    on — the confidence-sequence lower bound under ``anytime_valid``, and
    under ``point`` whatever ``config.promote_statistic`` names, resolved
    through :func:`promotion_statistic` so that ranking and eligibility can
    never be computed from two different statistics.

    Under ``promote_against="every_arm"`` a third bar applies: the challenger
    must also beat every other eligible challenger head to head
    (:func:`_rival_blockers` is empty). At most one challenger can clear it.
    """
    eligible = [
        c
        for c in comparisons
        if c.status == "measured" and c.window.measurable and _age_eligible(config, c.window)
    ]
    if config.promote_evidence == EVIDENCE_POINT:
        # Built as a loop rather than a comprehension so the None filter and
        # the rank key come from ONE evaluation of the statistic. A
        # comprehension calling it twice would be two evaluations of a value
        # that must agree, which is the shape this function's docstring
        # promises cannot happen.
        ranked: list[tuple[float, Comparison]] = []
        for c in eligible:
            value = promotion_statistic(config, c.window)
            if value is not None and value > 0:
                ranked.append((value, c))
        if config.promote_against == PROMOTE_AGAINST_EVERY_ARM:
            ranked = [
                (value, c)
                for value, c in ranked
                if not _rival_blockers(config, c.challenger, rivals)
            ]
        return ranked
    return [(c.bound.lower, c) for c in eligible if c.bound is not None and c.bound.supported]


def _head_to_head(
    config: ArenaConfig,
    challengers: Sequence[str],
    series_by_arm: Mapping[str, ArmSeries],
) -> tuple[PairVerdict, ...]:
    """Every pair of ``challengers``, each on that pair's own longest common window.

    The ``promote_against="every_arm"`` record: all arms are compared each
    week with their performance tracked, and otherwise each arm is compared on
    the common window of weeks it shares. Each verdict rests on the dates BOTH
    arms produced, so a young arm is judged only against the slice of an older
    arm's history it overlaps, and no pool-wide window ever truncates an
    established arm's record — the same rule retirement already applies.

    The winner is decided on the same statistic the pointer ranks on
    (:func:`promotion_statistic`). The confidence-sequence bound is computed
    and carried on every measurable pair even though it does not decide, so
    the evidence the sequence would have required stays on the record.
    """
    verdicts: list[PairVerdict] = []
    for arm_a, arm_b in combinations(sorted(challengers), 2):
        window = pair_on_common_window(
            series_by_arm[arm_a], series_by_arm[arm_b], min_dates=config.min_paired_dates
        )
        if not window.measurable:
            verdicts.append(
                PairVerdict(
                    arm_a=arm_a,
                    arm_b=arm_b,
                    window=window,
                    bound=None,
                    winner=None,
                    loser=None,
                    reason=window.unmeasurable_reason or "unmeasurable",
                )
            )
            continue
        bound = confidence_sequence(
            window.diffs,
            alpha=config.alpha,
            clip=config.diff_clip,
            variance_mode=config.variance_mode,
            opt_n=config.opt_n,
        )
        value = promotion_statistic(config, window)
        span = f"over {window.n_dates} paired date(s) ({window.weeks} week(s))"
        if value is None:
            winner = loser = None
            reason = (
                f"{config.promote_statistic} is not estimable on this window "
                f"({window.n_dates} paired date(s)); no head-to-head verdict"
            )
        elif value > 0:
            winner, loser = arm_a, arm_b
            reason = f"{arm_a} beats {arm_b} by {value:.6g} {config.promote_statistic} {span}"
        elif value < 0:
            winner, loser = arm_b, arm_a
            reason = f"{arm_b} beats {arm_a} by {-value:.6g} {config.promote_statistic} {span}"
        else:
            winner = loser = None
            reason = f"tied on {config.promote_statistic} {span}; neither outperforms the other"
        verdicts.append(
            PairVerdict(
                arm_a=arm_a,
                arm_b=arm_b,
                window=window,
                bound=bound,
                winner=winner,
                loser=loser,
                reason=reason,
            )
        )
    return tuple(verdicts)


def _rival_margin(config: ArenaConfig, verdict: PairVerdict, arm: str) -> float | None:
    """``arm``'s margin over the other arm of ``verdict``, signed from ``arm``'s side.

    ``None`` when the pair has no verdict to give: no usable common window, or
    a deciding statistic that is not estimable on it.
    """
    if not verdict.window.measurable:
        return None
    value = promotion_statistic(config, verdict.window)
    if value is None:
        return None
    return value if verdict.arm_a == arm else -value


def _rival_blockers(
    config: ArenaConfig, arm: str, rivals: Sequence[PairVerdict]
) -> list[tuple[str, PairVerdict]]:
    """The rivals ``arm`` does NOT outperform head to head, with the verdict.

    "Outperforms" is strict: a tie blocks, because an arm that merely matches
    a rival has not outperformed it. A pair with no verdict at all — no shared
    window, or a statistic not estimable on it — does not block: there is no
    comparison for the arm to have lost, and treating an absent comparison as
    a loss would let an arm that never overlapped another hold the pointer
    hostage forever. Such a pair is still on the record in ``rivals``.
    """
    blockers: list[tuple[str, PairVerdict]] = []
    for verdict in rivals:
        if arm not in (verdict.arm_a, verdict.arm_b):
            continue
        margin = _rival_margin(config, verdict, arm)
        if margin is not None and margin <= 0:
            other = verdict.arm_b if verdict.arm_a == arm else verdict.arm_a
            blockers.append((other, verdict))
    return blockers


def _describe_blockers(blockers: Sequence[tuple[str, PairVerdict]]) -> str:
    return ", ".join(
        f"{other} ({verdict.window.n_dates} paired date(s), {verdict.window.weeks} week(s))"
        for other, verdict in blockers
    )


def _with_rival_reason(
    config: ArenaConfig, comparison: Comparison, rivals: Sequence[PairVerdict]
) -> Comparison:
    """Append the head-to-head outcome to a comparison that leads the incumbent.

    Only a measured, age-eligible lead is annotated: those are the comparisons
    the rival bar decides between, and a reader must be able to see WHICH
    rival held a lead back, not merely that one did.
    """
    if (
        comparison.status != "measured"
        or not comparison.window.measurable
        or not _age_eligible(config, comparison.window)
        or not _leads(config, comparison.window)
    ):
        return comparison
    blockers = _rival_blockers(config, comparison.challenger, rivals)
    if blockers:
        suffix = (
            "; does not outperform every other eligible challenger head to head — "
            f"not ahead of {_describe_blockers(blockers)} (promote_against=every_arm)"
        )
    else:
        suffix = (
            "; outperforms every other eligible challenger head to head, each on "
            "that pair's own common window (promote_against=every_arm)"
        )
    return replace(comparison, reason=comparison.reason + suffix)


def _hold_reason(
    config: ArenaConfig,
    comparisons: Sequence[Comparison],
    rivals: Sequence[PairVerdict] = (),
) -> str:
    """Why the incumbent held: which bar nothing cleared, and what was below it.

    A hold caused entirely by the age bar reads differently from a hold on
    the evidence — the first clears itself with time and the second may not —
    so the reason names the blocked challengers rather than reporting a bare
    "no challenger qualified".
    """
    measured = [c for c in comparisons if c.status == "measured" and c.window.measurable]
    too_young = [c for c in measured if not _age_eligible(config, c.window)]
    if config.promote_against == PROMOTE_AGAINST_EVERY_ARM:
        mode = (
            "no age-eligible challenger both leads the incumbent and outperforms "
            "every other eligible challenger head to head on point estimate of "
            f"{config.promote_statistic} (promote_evidence=point, "
            "promote_against=every_arm)"
        )
        blocked = [
            (c.challenger, _rival_blockers(config, c.challenger, rivals))
            for c in measured
            if _age_eligible(config, c.window) and _leads(config, c.window)
        ]
        detail = "; ".join(
            f"{arm} leads the incumbent but is not ahead of {_describe_blockers(blockers)}"
            for arm, blockers in sorted(blocked)
            if blockers
        )
        if detail:
            mode = f"{mode}. {detail}"
    elif config.promote_evidence == EVIDENCE_POINT:
        mode = (
            "no age-eligible challenger leads the incumbent on point estimate of "
            f"{config.promote_statistic} (promote_evidence=point)"
        )
    else:
        mode = "no age-eligible challenger's lead is supported by the anytime-valid sequence"
    if too_young:
        detail = "; ".join(
            f"{c.challenger}: {c.window.weeks} paired week(s)" for c in sorted(too_young, key=lambda c: c.challenger)
        )
        return (
            f"{mode}. Below promote_min_weeks={config.promote_min_weeks}: {detail}"
        )
    return mode


def decide_pointer(
    config: ArenaConfig,
    as_of: str,
    incumbent: str | None,
    series_by_arm: Mapping[str, ArmSeries],
    preconditions: Mapping[str, Sequence[ServingPrecondition]] | None = None,
) -> PointerDecision:
    """Move the pointer to the best promotable lead, or hold the incumbent.

    Free movement in both directions, no cooldown, no hysteresis margin. The
    self-damping property that makes this safe is that the comparison window
    is cumulative, not trailing.

    Two bars stand between a lead and the pointer:

    - **Age.** A challenger whose PAIRED window with the incumbent is shorter
      than ``config.promote_min_weeks`` can never be chosen. Its comparison is
      still measured, still carries its confidence bound, and stays in
      ``comparisons`` with status ``measured`` and a reason naming the
      shortfall — a lead held back is a fact about this cycle, not an absence.
    - **Evidence**, per ``config.promote_evidence``: the anytime-valid
      sequence's lower bound above zero (the default), or the largest
      positive mean paired difference (``point``, a per-slot declared delta).
      The bound is computed and emitted either way.

    Under ``config.promote_against="every_arm"`` a third bar applies: the
    challenger must also beat every OTHER challenger that passes its serving
    preconditions, head to head on each pair's own longest common window.
    Every such head-to-head is computed and returned on ``rivals`` whatever
    the outcome. Arms failing a serving precondition — the behavioural veto,
    input completeness, a control's exclusion — are neither candidates nor
    rivals: an arm that may not serve cannot hold the pointer, and so cannot
    keep another arm off it.
    """
    checks = {arm: tuple(preconditions.get(arm, ())) for arm in series_by_arm} if preconditions else dict.fromkeys(series_by_arm, ())
    ineligible = {arm: c for arm, c in checks.items() if not _eligible(c)}
    eligible_arms = sorted(arm for arm in series_by_arm if arm not in ineligible)

    if not eligible_arms:
        return PointerDecision(
            slot=config.slot,
            as_of=as_of,
            incumbent=incumbent,
            champion=None,
            moved=False,
            status="unservable",
            reason=(
                "no arm passes its serving preconditions; the slot has nothing "
                "it is permitted to serve"
            ),
            comparisons=(),
            ineligible=ineligible,
        )

    incumbent_eligible = incumbent is not None and incumbent in eligible_arms

    if incumbent is None or incumbent not in series_by_arm:
        # Bootstrap: no incumbent, an arm must serve, and the alternative is
        # no production behaviour at all.
        ranking = rank_pairwise(
            {arm: series_by_arm[arm] for arm in eligible_arms},
            created_dates=dict.fromkeys(eligible_arms, as_of),
            as_of=as_of,
            evidence_mode=EVIDENCE_POINT,
            alpha=config.alpha,
            clip=config.diff_clip,
            variance_mode=config.variance_mode,
            opt_n=config.opt_n,
            min_dates=config.min_paired_dates,
        )
        chosen = ranking.ordering[0]
        return PointerDecision(
            slot=config.slot,
            as_of=as_of,
            incumbent=incumbent,
            champion=chosen,
            moved=chosen != incumbent,
            status="bootstrap",
            reason=(
                "no eligible incumbent; bootstrap-promoted the highest Copeland "
                "arm"
            ),
            comparisons=(),
            ineligible=ineligible,
        )

    comparisons: list[Comparison] = []
    promotion_alpha = promotion_level(config, sum(arm != incumbent for arm in eligible_arms))
    for challenger in eligible_arms:
        if challenger == incumbent:
            continue
        window = pair_on_common_window(
            series_by_arm[challenger],
            series_by_arm[incumbent],
            min_dates=config.min_paired_dates,
        )
        if not window.measurable:
            comparisons.append(
                Comparison(
                    challenger=challenger,
                    incumbent=incumbent,
                    window=window,
                    bound=None,
                    status="unmeasurable",
                    reason=window.unmeasurable_reason or "unmeasurable",
                )
            )
            continue
        bound = confidence_sequence(
            window.diffs,
            alpha=promotion_alpha,
            clip=config.diff_clip,
            variance_mode=config.variance_mode,
            opt_n=config.opt_n,
        )
        comparisons.append(
            Comparison(
                challenger=challenger,
                incumbent=incumbent,
                window=window,
                bound=bound,
                status="measured",
                reason=_measured_reason(config, window, bound),
            )
        )

    # Every eligible challenger against every other, each pair on its own
    # longest common window — only under the every-arm rule, which is the
    # only rule that reads them. Computed before `_promotable` so the rival
    # bar and the record come from ONE set of verdicts.
    rivals: tuple[PairVerdict, ...] = ()
    if config.promote_against == PROMOTE_AGAINST_EVERY_ARM:
        rivals = _head_to_head(
            config, [arm for arm in eligible_arms if arm != incumbent], series_by_arm
        )
        comparisons = [_with_rival_reason(config, c, rivals) for c in comparisons]

    # (rank key, comparison) pairs for the challengers this cycle is allowed
    # to promote. Building the tuple here rather than reaching through
    # `c.bound` at the ranking site keeps the bound's presence a fact of the
    # list's construction instead of an invariant a reader has to hold in
    # their head. `_promotable` applies BOTH bars — the paired-week age and
    # the configured evidence mode — so there is exactly one place a
    # challenger can become choosable.
    supported: list[tuple[float, Comparison]] = _promotable(config, comparisons, rivals)

    if not incumbent_eligible:
        # The incumbent is not permitted to serve. The pointer MUST move, and
        # a supported lead is not required — continuing to serve a known-unfit
        # arm is never the safer option.
        #
        # The age bar and the evidence bar are PROMOTION bars, so they rank
        # this branch's candidates but cannot empty it: with the incumbent
        # barred from serving, "nothing clears the bar" must still yield an
        # arm, or the slot serves an arm it knows is unfit. The ordered
        # fallback — promotable first, then any measured comparison, then the
        # first eligible arm — is why the age rule is applied here as a
        # PREFERENCE and everywhere else as a veto.
        candidates = supported or [
            (
                _fallback_rank_key(config, c),
                c,
            )
            for c in comparisons
            if c.status == "measured" and c.window.measurable
        ]
        if candidates:
            chosen = max(candidates, key=lambda item: (item[0], item[1].challenger))[1].challenger
        else:
            chosen = eligible_arms[0]
        return PointerDecision(
            slot=config.slot,
            as_of=as_of,
            incumbent=incumbent,
            champion=chosen,
            moved=chosen != incumbent,
            status="decided",
            reason=(
                "incumbent {} failed a serving precondition ({}); pointer "
                "forced to the best eligible arm".format(
                    incumbent,
                    "; ".join(
                        f"{p.name}: {p.reason}"
                        for p in ineligible.get(incumbent, ())
                        if not p.passed
                    ),
                )
            ),
            comparisons=tuple(comparisons),
            ineligible=ineligible,
            rivals=rivals,
        )

    if not comparisons:
        rejected_challengers = {
            arm: tuple(check for check in arm_checks if not check.passed)
            for arm, arm_checks in ineligible.items()
            if arm != incumbent
        }
        if rejected_challengers:
            reason = "no challenger passes its serving preconditions: " + "; ".join(
                f"{arm} ({', '.join(f'{check.name}: {check.reason}' for check in arm_checks)})"
                for arm, arm_checks in sorted(rejected_challengers.items())
            )
        else:
            reason = (
                "slot contains only the incumbent and therefore has no challenger; "
                "a slot with one arm produces zero comparisons, and the "
                "champion is still scored"
            )
        return PointerDecision(
            slot=config.slot,
            as_of=as_of,
            incumbent=incumbent,
            champion=incumbent,
            moved=False,
            status="unmeasurable",
            reason=reason,
            comparisons=(),
            ineligible=ineligible,
        )

    if all(c.status == "unmeasurable" for c in comparisons):
        return PointerDecision(
            slot=config.slot,
            as_of=as_of,
            incumbent=incumbent,
            champion=incumbent,
            moved=False,
            status="unmeasurable",
            reason=(
                "no challenger shares a usable window with the incumbent: "
                + "; ".join(c.reason for c in comparisons)
            ),
            comparisons=tuple(comparisons),
            ineligible=ineligible,
            rivals=rivals,
        )

    if not supported:
        return PointerDecision(
            slot=config.slot,
            as_of=as_of,
            incumbent=incumbent,
            champion=incumbent,
            moved=False,
            status="held",
            reason=_hold_reason(config, comparisons, rivals),
            comparisons=tuple(comparisons),
            ineligible=ineligible,
            rivals=rivals,
        )

    # Rank promotable challengers by the statistic the evidence mode decided
    # on. Under `anytime_valid` that is the confidence sequence's lower bound,
    # which is what makes leads on windows of different lengths comparable
    # without a cross-window aggregation: a short window produces a wide
    # interval and therefore a small lower bound on its own. Under `point` it
    # is the mean paired difference, and `promote_min_weeks` is the only thing
    # standing between a one-week fluke and the pointer — which is why that
    # mode is declared per slot with its minimum, never on its own.
    winner_key, winner = max(supported, key=lambda item: (item[0], item[1].challenger))
    if config.promote_evidence == EVIDENCE_POINT:
        evidence = f"point estimate, mean paired difference {winner_key:.6g} > 0"
    else:
        evidence = f"anytime-valid sequence, lower bound {winner_key:.6g} > 0"
    # Named in the reason only when it is not the default, so a slot that
    # never declared it renders byte-identically to before the field existed.
    against = ""
    if config.promote_against == PROMOTE_AGAINST_EVERY_ARM:
        against = f", promote_against={config.promote_against}"
        own = [v for v in rivals if winner.challenger in (v.arm_a, v.arm_b)]
        beaten = sum(1 for v in own if v.winner == winner.challenger)
        evidence = (
            f"{evidence}, and it outperforms every other eligible challenger it "
            f"shares a window with head to head ({beaten} of {len(own)}), each on "
            "that pair's own common window"
        )
    return PointerDecision(
        slot=config.slot,
        as_of=as_of,
        incumbent=incumbent,
        champion=winner.challenger,
        moved=winner.challenger != incumbent,
        status="decided",
        reason=(
            f"{winner.challenger} leads {incumbent} by "
            f"{_lead_margin(config, winner.window):.6g} "
            f"{config.promote_statistic} over {winner.window.n_dates} paired "
            f"date(s) ({winner.window.weeks} week(s)); "
            f"decided on the {evidence} "
            f"(promote_evidence={config.promote_evidence}, promote_min_weeks={config.promote_min_weeks}"
            f"{against})"
        ),
        comparisons=tuple(comparisons),
        ineligible=ineligible,
        rivals=rivals,
    )


def _promotable_arms(register: ArmRegister, as_of: str | None = None) -> tuple[str, ...]:
    """The active pool with controls excluded — the ``min_active_arms`` floor.

    A control (synthetic benchmark) is a real point of comparison but can
    never take the pointer, so it can never serve as the floor's slack
    (`evaluate_retirements`'s docstring). This is the single computation both
    `evaluate_retirements` (which checks the floor) and `run_cycle` (which
    emits it as `ArenaCycle.promotable_arms`) read, so the "controls
    excluded" rule lives in exactly one place.

    ``as_of`` makes the pool POINT-IN-TIME: an arm registered after that day
    was not in the arena then, so it is neither part of the floor nor a
    candidate for retirement.
    """
    active = register.active_arms(as_of)
    control_ids = frozenset(a for a in active if register.state(a).record.control)
    return tuple(a for a in active if a not in control_ids)


def evaluate_retirements(
    config: ArenaConfig,
    as_of: str,
    register: ArmRegister,
    ranking: PairwiseRanking,
    champion: str | None,
) -> tuple[RetirementVerdict, ...]:
    """Apply the cap-with-grace rule, in its literal form.

    An active arm is retired when **both** hold:

    - it is at least ``grace_weeks`` old, and
    - at least ``cap`` other arms beat it pairwise, each on that pair's own
      longest common window.

    Three things can veto a retirement, and each is reported rather than
    silently applied: the arm is the champion; retiring would drop the active
    pool below ``min_active_arms``; or the arm is inside its grace window.

    **The champion cannot be retired by this rule, by construction** — it is
    excluded explicitly here, and it is also excluded structurally: an arm
    that ``cap`` arms beat pairwise cannot simultaneously hold a lead that
    the pointer decision supports. Both are asserted in the test suite.

    **Control arms are excluded from the cap in both directions, never as a
    side effect of the pairwise ranking.** A control is a real point of
    comparison — it stays in ``ranking`` unchanged, exactly like any other
    arm, because the pairwise aggregation must not be slot-aware. Only this
    function, which owns the cap/grace/floor rule, is control-aware:

    - a control never receives a retirement verdict at all (never in
      ``ordered``, never in the returned tuple) — it is not part of the
      real-arm rotation the cap governs;
    - a control's pairwise **win** never counts toward another arm's
      ``pairwise_losses`` — a benchmark beating a real arm says nothing about
      that arm's standing among its actual competitors. ``ranking.standings``
      is control-blind by construction (the ranking must not be slot-aware),
      so this function subtracts, from each arm's reported
      ``standing.losses``, the count of that arm's losses in
      ``ranking.verdicts`` whose winner is a control. This composes with any
      ``standings`` a caller supplies (including a hand-built
      :class:`~nousergon_lib.arena.ranking.ArmStanding` in a test) rather than
      requiring ``standings`` and ``verdicts`` to agree;
    - ``min_active_arms`` is checked against the **real-arm** pool size
      (``active`` below already excludes controls), not
      ``register.active_arms()`` — a deliberate choice: the floor exists so a
      comparison always has slack, and a control cannot serve as that slack
      since it can never lose its exemption or take the pointer.
      ``register.active_arms()`` itself is unchanged and still includes
      controls, since `run_cycle` and the emitted ``ArenaCycle.active_arms``
      correctly report every live arm, controls included.
    """
    control_ids = frozenset(
        a for a in register.active_arms(as_of) if register.state(a).record.control
    )
    active = list(_promotable_arms(register, as_of))
    control_losses: dict[str, int] = dict.fromkeys(active, 0)
    for verdict in ranking.verdicts:
        if verdict.winner in control_ids and verdict.loser in control_losses:
            control_losses[verdict.loser] += 1

    verdicts: list[RetirementVerdict] = []
    remaining = len(active)

    # Deterministic order: worst-standing first, so that when the floor binds
    # it is the WORST arms that survive on the floor, never an arbitrary set.
    ordered = sorted(
        active,
        key=lambda a: ranking.ordering.index(a) if a in ranking.ordering else -1,
        reverse=True,
    )

    for arm in ordered:
        state = register.state(arm)
        age_weeks = state.age_weeks(as_of)
        standing = ranking.standings.get(arm)
        losses = (standing.losses if standing else 0) - control_losses.get(arm, 0)

        if arm == champion:
            verdicts.append(
                RetirementVerdict(arm, False, "champion: the serving arm is never retired", age_weeks, losses, True)
            )
            continue
        if standing is None:
            verdicts.append(
                RetirementVerdict(
                    arm,
                    False,
                    "unranked: no pairwise standing this cycle, so no evidence to retire on",
                    age_weeks,
                    0,
                    False,
                )
            )
            continue
        if age_weeks < config.grace_weeks:
            verdicts.append(
                RetirementVerdict(
                    arm,
                    False,
                    f"grace: {age_weeks} week(s) old, grace period is {config.grace_weeks}",
                    age_weeks,
                    losses,
                    False,
                )
            )
            continue
        if losses < config.cap:
            verdicts.append(
                RetirementVerdict(
                    arm,
                    False,
                    f"in top {config.cap}: only {losses} arm(s) beat it pairwise",
                    age_weeks,
                    losses,
                    False,
                )
            )
            continue
        if remaining - 1 < config.min_active_arms:
            verdicts.append(
                RetirementVerdict(
                    arm,
                    False,
                    (
                        f"floor: retiring would leave {remaining - 1} active arm(s), below "
                        f"min_active_arms={config.min_active_arms}; a slot stranded below the floor "
                        "produces zero comparisons"
                    ),
                    age_weeks,
                    losses,
                    False,
                )
            )
            continue

        remaining -= 1
        verdicts.append(
            RetirementVerdict(
                arm,
                True,
                (
                    f"{losses} arm(s) beat it pairwise (cap {config.cap}) and it is {age_weeks} week(s) "
                    f"old (grace {config.grace_weeks})"
                ),
                age_weeks,
                losses,
                False,
            )
        )

    return tuple(sorted(verdicts, key=lambda v: v.arm_id))


def run_cycle(
    config: ArenaConfig,
    as_of: str,
    register: ArmRegister,
    series_by_arm: Mapping[str, ArmSeries],
    incumbent: str | None,
    preconditions: Mapping[str, Sequence[ServingPrecondition]] | None = None,
    training: Mapping[str, TrainingStatus] | None = None,
) -> ArenaCycle:
    """Score every arm, decide the pointer, evaluate retirements, emit the artifact.

    ``series_by_arm`` must cover every arm the register says should be scored
    this cycle — active arms plus retired arms still inside their trailing
    scoring window. A missing series is a defect, not an omission, and raises.

    ``training`` must carry a :class:`TrainingStatus` for every ACTIVE arm in
    any slot whose arms are fitted. Any arm reporting an unsound fit — or no
    status at all — fails the whole cycle with
    :class:`TrainingIntegrityError`. Slots whose arms are not fitted (a
    deterministic universe cut, say) pass ``training=None``.

    **The cycle is POINT-IN-TIME.** It contains exactly the arms that were in
    the arena on ``as_of``: an arm whose ``registered`` row was filed later,
    or whose recipe declares a later ``created_date``, is EXCLUDED from the
    cycle rather than aged. It is not scored, not ranked, not eligible for the
    pointer and receives no retirement verdict, and it is named in
    :attr:`ArenaCycle.not_yet_registered_arms` with the dates that decide it.

    Neither of the two shortcuts is taken, and both are forbidden:
    :func:`~nousergon_lib.arena.window.elapsed_weeks` still RAISES on a
    negative age — that refusal is the only reason this defect was ever found
    — and an absent arm's age is never clamped to zero, which would hand an
    arm that did not exist a standing and a retirement verdict on a day it
    was absent from.

    A series supplied for a not-yet-registered arm is DROPPED for the same
    reason, not scored: a shadow backfilled for a recipe that did not exist
    on ``as_of`` is a look-ahead on that day whatever produced it. The drop is
    reported in the same field, so it is never silent.
    """
    absent = {
        arm: register.state(arm) for arm in register.not_yet_registered(as_of)
    }
    not_yet_registered_arms = tuple(
        ArmExclusion(
            arm_id=arm,
            reason=state.absence_reason(as_of),
            created_date=state.record.created_date,
            filed_date=state.filed_date,
        )
        for arm, state in sorted(absent.items())
    )
    series_by_arm = {
        arm: series for arm, series in series_by_arm.items() if arm not in absent
    }

    expected = set(register.scored_arms(as_of, config.retired_trailing_cycles))
    supplied = set(series_by_arm)
    missing = sorted(expected - supplied)
    if missing:
        raise ValueError(
            f"no series supplied for arm(s) {missing}; every registered arm is scored "
            f"every cycle, and a retired arm keeps being scored for {config.retired_trailing_cycles} cycle(s) "
            "so that 'we retired the wrong one' stays detectable"
        )
    unregistered = sorted(supplied - set(register.all_arms()))
    if unregistered:
        raise ValueError(
            f"series supplied for unregistered arm(s) {unregistered}; writing shadow output "
            "without a register row leaves the data to rot unnoticed"
        )

    if training is not None:
        assert_training_integrity(training, register.active_arms(as_of))

    ladders = tuple(
        build_ladder(series_by_arm[arm], as_of, max_weeks=config.max_ladder_weeks)
        for arm in sorted(series_by_arm)
    )

    active = register.active_arms(as_of)
    active_series = {arm: series_by_arm[arm] for arm in active if arm in series_by_arm}
    ranking = None
    if len(active_series) >= 2:
        ranking = rank_pairwise(
            active_series,
            created_dates={arm: register.state(arm).record.created_date for arm in active_series},
            as_of=as_of,
            evidence_mode=config.retire_evidence,
            alpha=config.alpha,
            clip=config.diff_clip,
            variance_mode=config.variance_mode,
            opt_n=config.opt_n,
            min_dates=config.min_paired_dates,
        )

    decision = decide_pointer(
        config=config,
        as_of=as_of,
        incumbent=incumbent,
        series_by_arm=active_series,
        preconditions=preconditions,
    )

    retirements: tuple[RetirementVerdict, ...] = ()
    if ranking is not None:
        retirements = evaluate_retirements(
            config=config,
            as_of=as_of,
            register=register,
            ranking=ranking,
            champion=decision.champion,
        )

    return ArenaCycle(
        schema_version=ARENA_CYCLE_SCHEMA_VERSION,
        slot=config.slot,
        slot_kind=config.slot_kind,
        benchmark=config.benchmark,
        as_of=as_of,
        ladders=ladders,
        ranking=ranking,
        decision=decision,
        retirements=retirements,
        scored_arms=tuple(sorted(series_by_arm)),
        active_arms=active,
        promotable_arms=_promotable_arms(register, as_of),
        config=config,
        not_yet_registered_arms=not_yet_registered_arms,
    )
