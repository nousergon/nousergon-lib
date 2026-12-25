"""Longest-common-window pairing: the only basis on which two arms are compared.

Two arms are compared only over the dates on which both produced output,
paired per date. Every statistic downstream (:mod:`nousergon_lib.arena.confseq`,
:mod:`nousergon_lib.arena.ranking`) consumes a :class:`PairedWindow`, so it
cannot see un-paired data.

An intersection that is empty or too short yields a window with an
``unmeasurable_reason``, never a pass, a tie or a zero. A miss is not a zero:
:class:`ArmSeries` carries ``misses`` separately from ``scores``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import cast

__all__ = [
    "ArmSeries",
    "elapsed_weeks",
    "PairedWindow",
    "pair_on_common_window",
    "span_weeks",
]

_DAYS_PER_WEEK = 7


def _as_date(value: str) -> date:
    parts = value.split("-")
    if len(parts) != 3:
        raise ValueError(
            f"arena window dates must be ISO YYYY-MM-DD; got {value!r}"
        )
    return date(int(parts[0]), int(parts[1]), int(parts[2]))


def span_weeks(start_date: str, end_date: str) -> int:
    """Inclusive calendar span of ``[start_date, end_date]`` in whole weeks.

    A single date is one week, not zero: zero would make an arm's first cycle
    indistinguishable from an arm with no history at all.
    """
    delta = (_as_date(end_date) - _as_date(start_date)).days
    if delta < 0:
        raise ValueError(
            f"end_date {end_date} precedes start_date {start_date}"
        )
    return delta // _DAYS_PER_WEEK + 1


def elapsed_weeks(start_date: str, end_date: str) -> int:
    """FULL weeks elapsed between two dates. 27 days is 3 weeks, not 4.

    Distinct from :func:`span_weeks`, which is the INCLUSIVE span of a window
    and is what a ladder rung reports. Ages and grace periods use this one.
    """
    delta = (_as_date(end_date) - _as_date(start_date)).days
    if delta < 0:
        raise ValueError(
            f"end_date {end_date} precedes start_date {start_date}"
        )
    return delta // _DAYS_PER_WEEK


def _normalize_lineage(
    arm_id: str, lineage: Mapping[str, Iterable[object]] | None
) -> dict[str, tuple[str, ...]]:
    """Sort and de-duplicate each dimension's values; refuse an empty claim.

    Deterministic ordering is what makes two runs of the same cycle produce
    byte-identical artifacts. A dimension mapped to no values is refused
    rather than emitted: a slot with no provenance to report omits the
    dimension.
    """
    if not lineage:
        return {}
    normalized: dict[str, tuple[str, ...]] = {}
    for dimension, values in cast("Mapping[object, object]", lineage).items():
        if not isinstance(dimension, str) or not dimension:
            raise ValueError(
                f"arm {arm_id}: lineage dimension names must be non-empty strings; "
                f"got {dimension!r}"
            )
        if isinstance(values, str):
            raise ValueError(
                f"arm {arm_id}: lineage[{dimension!r}] must be a sequence of values, not a "
                "bare string — a single version is a one-element sequence, and accepting "
                "the string would silently record it as its own characters"
            )
        collected = sorted({str(v) for v in cast("Iterable[object]", values)})
        if not collected or any(not v for v in collected):
            raise ValueError(
                f"arm {arm_id}: lineage[{dimension!r}] must carry at least one non-empty "
                "value; a dimension with nothing to report is omitted, never declared empty"
            )
        normalized[dimension] = tuple(collected)
    return normalized


@dataclass(frozen=True)
class ArmSeries:
    """One arm's per-date scores, already expressed against the slot benchmark.

    ``scores`` maps ISO date -> the arm's score for that date. The score is
    benchmark-relative by construction: the engine never applies a benchmark
    itself, because the correct benchmark is a per-slot fact (see
    :class:`nousergon_lib.arena.engine.ArenaConfig` and its refusal to let a
    selection-stage slot grade against SPY).

    ``misses`` holds dates on which this arm was expected to produce and did
    not. They are excluded from every window, but carried so the artifact can
    report them.

    ``lineage`` is the slot's own provenance for this series, and the engine
    never reads it. It maps a dimension name the slot chooses to the DISTINCT
    values that dimension took across the dates in ``scores``. One value means
    the whole series rests on one upstream version; two or more means it spans
    a change (see :class:`nousergon_lib.arena.ladder.ScoreLadder`, which emits
    it).

    It is an opaque map rather than a ``feature_version`` field because only
    one slot kind reads a feature layer, and the contract must not name a
    consumer. It records WHICH values, not which date took which: the
    per-date attribution already exists once, in the produce run's manifest
    ``inputs[]``, and a second copy could disagree with it.
    """

    arm_id: str
    scores: Mapping[str, float]
    misses: frozenset[str] = field(default_factory=frozenset)
    lineage: Mapping[str, tuple[str, ...]] = field(
        default_factory=dict[str, tuple[str, ...]]
    )

    def __post_init__(self) -> None:
        if not self.arm_id:
            raise ValueError("ArmSeries.arm_id must be non-empty")
        object.__setattr__(self, "lineage", _normalize_lineage(self.arm_id, self.lineage))
        overlap = set(self.scores) & set(self.misses)
        if overlap:
            raise ValueError(
                f"arm {self.arm_id}: dates recorded as BOTH scored and missed: {sorted(overlap)}"
            )
        for key, value in self.scores.items():
            _as_date(key)
            if value != value:  # NaN
                raise ValueError(
                    f"arm {self.arm_id}: NaN score on {key}; a missing score is a MISS, "
                    "not a NaN"
                )

    @property
    def dates(self) -> frozenset[str]:
        return frozenset(self.scores)

    @property
    def n_dates(self) -> int:
        return len(self.scores)

    @property
    def first_date(self) -> str | None:
        return min(self.scores) if self.scores else None

    @property
    def last_date(self) -> str | None:
        return max(self.scores) if self.scores else None


@dataclass(frozen=True)
class PairedWindow:
    """The per-date paired difference ``arm_a - arm_b`` over their common dates.

    ``unmeasurable_reason`` is ``None`` exactly when the window is usable.
    Callers MUST check :attr:`measurable`; there is deliberately no
    "empty means tie" path.
    """

    arm_a: str
    arm_b: str
    dates: tuple[str, ...]
    diffs: tuple[float, ...]
    scores_a: tuple[float, ...]
    scores_b: tuple[float, ...]
    unmeasurable_reason: str | None = None
    #: Each arm's own information ratio ON THIS WINDOW — see
    #: :func:`_information_ratio`. STORED rather than computed on demand
    #: because :meth:`to_dict` emits only aggregates, so :meth:`from_dict` has
    #: no per-date series to recompute them from: a reader reconstructing a
    #: cycle must get back the ratio that DECIDED it.
    #:
    #: Left as None by a caller, they are derived from ``scores_a``/``scores_b``
    #: in ``__post_init__``, so no call site can forget to pass them.
    information_ratio_a: float | None = None
    information_ratio_b: float | None = None

    def __post_init__(self) -> None:
        # Only fills what the caller left unset. `from_dict` passes the stored
        # values with empty score tuples, and must keep them.
        if self.information_ratio_a is None and self.scores_a:
            object.__setattr__(self, "information_ratio_a", _information_ratio(self.scores_a))
        if self.information_ratio_b is None and self.scores_b:
            object.__setattr__(self, "information_ratio_b", _information_ratio(self.scores_b))

    @property
    def measurable(self) -> bool:
        return self.unmeasurable_reason is None

    @property
    def n_dates(self) -> int:
        return len(self.dates)

    @property
    def start_date(self) -> str | None:
        return self.dates[0] if self.dates else None

    @property
    def end_date(self) -> str | None:
        return self.dates[-1] if self.dates else None

    @property
    def weeks(self) -> int:
        if not self.dates:
            return 0
        return span_weeks(self.dates[0], self.dates[-1])

    @property
    def mean_diff(self) -> float:
        if not self.diffs:
            raise ValueError(
                f"mean_diff on an unmeasurable window ({self.arm_a} vs {self.arm_b}): {self.unmeasurable_reason}"
            )
        return sum(self.diffs) / len(self.diffs)

    @property
    def ir_diff(self) -> float | None:
        """``information_ratio_a - information_ratio_b``, or None when either
        leg is unestimable.

        Where a slot allows arms of DIFFERENT widths, a raw mean selects for
        concentration rather than skill, because mean alpha per name declines
        with depth whenever a ranking carries any signal. IR ~= IC x
        sqrt(breadth) prices that: a narrow arm must beat a wider one by
        enough to pay for the dispersion its concentration bought.

        None rather than a signed default: an arm whose IR cannot be estimated
        has not lost the comparison, it has not been in one.
        """
        a, b = self.information_ratio_a, self.information_ratio_b
        return None if a is None or b is None else a - b

    def to_dict(self) -> dict[str, object]:
        return {
            "arm_a": self.arm_a,
            "arm_b": self.arm_b,
            "n_dates": self.n_dates,
            "weeks": self.weeks,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "mean_diff": self.mean_diff if self.measurable else None,
            # Emitted on EVERY window, whatever the slot decided on, so a
            # reader can see the statistic that did not decide alongside the
            # one that did.
            "information_ratio_a": self.information_ratio_a if self.measurable else None,
            "information_ratio_b": self.information_ratio_b if self.measurable else None,
            "ir_diff": self.ir_diff if self.measurable else None,
            "unmeasurable_reason": self.unmeasurable_reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> PairedWindow:
        """The inverse of :meth:`to_dict` — for a READER, not a re-scorer.

        Every property here is derived from the per-date sequences that
        ``to_dict`` never serialises, so the reconstruction is synthetic.
        ``dates`` is ``start_date`` repeated up to ``end_date`` so
        ``len(dates) == n_dates`` and the endpoints match; ``weeks`` comes
        from those two endpoints alone (:func:`span_weeks`), so the filler
        never affects it. ``diffs`` is ``(mean_diff,)``, which makes
        ``mean_diff`` exact without inventing a per-date series that the
        artifact never stored. ``scores_a``/``scores_b`` are left empty.

        A caller that needs the real per-date series must recompute it from
        the score series (``pair_on_common_window``), never from this
        artifact.
        """
        unmeasurable_reason = data.get("unmeasurable_reason")
        if unmeasurable_reason is not None:
            return cls(
                arm_a=str(data["arm_a"]),
                arm_b=str(data["arm_b"]),
                dates=(),
                diffs=(),
                scores_a=(),
                scores_b=(),
                unmeasurable_reason=str(unmeasurable_reason),
            )
        # The stored ratios, restored verbatim: `to_dict` emits no per-date
        # scores, so they cannot be recomputed here.
        numbers = cast("Mapping[str, float | None]", data)
        ir_a = numbers.get("information_ratio_a")
        ir_b = numbers.get("information_ratio_b")
        n_dates = int(cast("int | float | str", data["n_dates"]))
        start_date = data.get("start_date")
        end_date = data.get("end_date")
        if n_dates <= 0 or start_date is None or end_date is None:
            dates: tuple[str, ...] = ()
        elif n_dates == 1:
            dates = (str(start_date),)
        else:
            dates = (str(start_date),) + (str(start_date),) * (n_dates - 2) + (str(end_date),)
        mean_diff = numbers.get("mean_diff")
        diffs = (float(mean_diff),) if mean_diff is not None else ()
        return cls(
            arm_a=str(data["arm_a"]),
            arm_b=str(data["arm_b"]),
            dates=dates,
            diffs=diffs,
            scores_a=(),
            scores_b=(),
            unmeasurable_reason=None,
            information_ratio_a=None if ir_a is None else float(ir_a),
            information_ratio_b=None if ir_b is None else float(ir_b),
        )



def _information_ratio(scores: Sequence[float]) -> float | None:
    """Mean over SAMPLE standard deviation, or None where neither is defined.

    Not annualised: annualising assumes independent periods, and cohort dates
    routinely overlap, so scaling by sqrt(periods) would report a ratio
    inflated by the overlap rather than by skill.
    """
    n = len(scores)
    if n < 2:
        return None
    mean = sum(scores) / n
    var = sum((x - mean) ** 2 for x in scores) / (n - 1)
    if var <= 0:
        return None
    return mean / (var ** 0.5)


def pair_on_common_window(
    series_a: ArmSeries,
    series_b: ArmSeries,
    min_dates: int = 1,
) -> PairedWindow:
    """Pair two arms per date over the LONGEST window on which both produced.

    The window is the full intersection of both arms' scored dates: not a
    search over candidate windows but the single deterministic window the two
    arms share, so the horizon ladder is not a multiple-comparison problem
    (see :mod:`nousergon_lib.arena.ladder`).

    An intersection smaller than ``min_dates`` yields an unmeasurable
    :class:`PairedWindow` (never a raise), carrying the reason so the caller
    can record ``unmeasurable``.
    """
    if min_dates < 1:
        raise ValueError(f"min_dates must be >= 1; got {min_dates}")
    if series_a.arm_id == series_b.arm_id:
        raise ValueError(
            f"cannot pair arm {series_a.arm_id} against itself — an arm compared to itself is "
            "not a comparison"
        )

    common = sorted(series_a.dates & series_b.dates)
    if len(common) < min_dates:
        return PairedWindow(
            arm_a=series_a.arm_id,
            arm_b=series_b.arm_id,
            dates=(),
            diffs=(),
            scores_a=(),
            scores_b=(),
            unmeasurable_reason=(
                f"common_window_too_short: {len(common)} paired date(s), need {min_dates} "
                f"({series_a.arm_id}: {series_a.n_dates} dates, {series_b.arm_id}: {series_b.n_dates} dates)"
            ),
        )

    scores_a = tuple(float(series_a.scores[d]) for d in common)
    scores_b = tuple(float(series_b.scores[d]) for d in common)
    return PairedWindow(
        arm_a=series_a.arm_id,
        arm_b=series_b.arm_id,
        dates=tuple(common),
        diffs=tuple(a - b for a, b in zip(scores_a, scores_b)),
        scores_a=scores_a,
        scores_b=scores_b,
        unmeasurable_reason=None,
    )
