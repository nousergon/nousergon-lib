"""``ArenaConfig.multiplicity`` — the multiple-testing correction on the promotion bar.

Each test names the false promotion it prevents. With K challengers raced
against one incumbent, K anytime-valid sequences each at ``alpha`` promote a
challenger that does not truly lead with probability up to K x ``alpha``.
``bonferroni`` runs each at ``alpha / K``.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from nousergon_lib.arena import (
    MULTIPLICITY_BONFERRONI,
    MULTIPLICITY_NONE,
    ArenaConfig,
    ArmSeries,
    decide_pointer,
    promotion_level,
)
from nousergon_lib.arena.engine import ArenaConfigError
from nousergon_lib.arena.ranking import EVIDENCE_ANYTIME_VALID, EVIDENCE_POINT

AS_OF = "2026-10-03"
WEEKS = 25


def _weekly(arm_id: str, value: float) -> ArmSeries:
    end = date.fromisoformat(AS_OF)
    dates = [(end - timedelta(days=(WEEKS - 1 - i) * 7)).isoformat() for i in range(WEEKS)]
    return ArmSeries(arm_id=arm_id, scores=dict.fromkeys(dates, value))


def _config(**kw: object) -> ArenaConfig:
    base: dict[str, object] = {
        "slot": "s",
        "slot_kind": "strategy",
        "diff_clip": 0.05,
        "promote_evidence": EVIDENCE_ANYTIME_VALID,
        "promote_min_weeks": 4,
    }
    base.update(kw)
    return ArenaConfig(**base)  # pyright: ignore[reportArgumentType]


def _race() -> dict[str, ArmSeries]:
    """``lead``'s edge clears the sequence at alpha = 0.05 but not at 0.05 / 3."""
    return {
        "inc": _weekly("inc", 0.0),
        "lead": _weekly("lead", 0.04),
        "flat_a": _weekly("flat_a", 0.0),
        "flat_b": _weekly("flat_b", 0.0),
    }


def test_without_the_correction_three_simultaneous_races_promote_at_the_single_race_level() -> None:
    decision = decide_pointer(config=_config(), as_of=AS_OF, incumbent="inc", series_by_arm=_race())
    assert decision.champion == "lead" and decision.moved


def test_the_correction_holds_a_lead_that_only_clears_one_race_s_bar() -> None:
    decision = decide_pointer(
        config=_config(multiplicity=MULTIPLICITY_BONFERRONI), as_of=AS_OF, incumbent="inc", series_by_arm=_race()
    )
    assert decision.champion == "inc" and not decision.moved
    lead = next(c for c in decision.comparisons if c.challenger == "lead")
    assert lead.bound is not None and not lead.bound.supported


def test_a_single_challenger_is_tested_at_the_configured_level() -> None:
    series = {"inc": _weekly("inc", 0.0), "lead": _weekly("lead", 0.04)}
    decision = decide_pointer(
        config=_config(multiplicity=MULTIPLICITY_BONFERRONI), as_of=AS_OF, incumbent="inc", series_by_arm=series
    )
    assert decision.champion == "lead"


def test_the_level_divides_by_every_challenger_tried() -> None:
    config = _config(multiplicity=MULTIPLICITY_BONFERRONI, alpha=0.06)
    assert promotion_level(config, 3) == pytest.approx(0.02)
    assert promotion_level(config, 1) == pytest.approx(0.06)
    assert promotion_level(_config(alpha=0.06), 3) == pytest.approx(0.06)


def test_a_correction_declared_where_no_sequence_decides_is_refused() -> None:
    with pytest.raises(ArenaConfigError, match="no sequence"):
        _config(multiplicity=MULTIPLICITY_BONFERRONI, promote_evidence=EVIDENCE_POINT)
    with pytest.raises(ArenaConfigError, match="multiplicity must be"):
        _config(multiplicity="holm")


def test_the_cycle_record_round_trips_the_correction_and_reads_old_records_as_none() -> None:
    config = _config(multiplicity=MULTIPLICITY_BONFERRONI)
    recorded = config.to_dict()
    again = ArenaConfig.from_dict(recorded, slot="s", slot_kind="strategy", benchmark=config.benchmark)
    assert again.multiplicity == MULTIPLICITY_BONFERRONI
    old = {k: v for k, v in recorded.items() if k != "multiplicity"}
    assert (
        ArenaConfig.from_dict(old, slot="s", slot_kind="strategy", benchmark=config.benchmark).multiplicity
        == MULTIPLICITY_NONE
    )
