"""Contract tests for the fleet's ``pipeline_role`` vocabulary.

The vocabulary's whole job is to be TOTAL: a role minted by a producer that
no consumer classifies fails silently — the walk skips it and an older run
renders as current. These tests pin the properties consumers rely on.
"""

from __future__ import annotations

import itertools

import pytest

from nousergon_lib.pipeline_status.roles import (
    ADHOC_ROLES,
    ALL_ROLES,
    CADENCE_ROLES,
    EXERCISE_ROLES,
    RECOVERY_ROLES,
)

_ROLE_SETS = {
    "cadence": CADENCE_ROLES,
    "recovery": RECOVERY_ROLES,
    "exercise": EXERCISE_ROLES,
    "adhoc": ADHOC_ROLES,
}


class TestVocabularyIsTotal:
    def test_every_bucket_is_non_empty(self):
        for name, bucket in _ROLE_SETS.items():
            assert bucket, f"{name} bucket is empty"

    def test_buckets_are_pairwise_disjoint(self):
        for (a_name, a), (b_name, b) in itertools.combinations(
            _ROLE_SETS.items(), 2
        ):
            assert not (a & b), (
                f"{a_name} and {b_name} both claim {sorted(a & b)} — a role "
                f"must classify into exactly one bucket"
            )

    def test_all_roles_is_exactly_the_union(self):
        union = set().union(*_ROLE_SETS.values())
        assert set(ALL_ROLES) == union


class TestExerciseIsNotRecovery:
    """Binding invariant, not a preference.

    A recovery role may complete a cadence cycle. An exercise run is a
    debugging cycle on the same state machine — if it were classified as
    recovery, a Tuesday exercise SUCCESS would mark the week's cadence
    COMPLETE and hide a failed Saturday belief refresh behind a green dot.
    """

    def test_exercise_and_recovery_do_not_overlap(self):
        assert not (EXERCISE_ROLES & RECOVERY_ROLES)


class TestKnownProducerLiterals:
    """The roles the fleet's producers mint today, named explicitly so a
    removal from the vocabulary breaks here rather than in a consumer."""

    @pytest.mark.parametrize(
        "role",
        [
            "weekly",  # the weekly pipeline's scheduled input
            "daily",  # pre-open scheduled input
            "eod",  # end-of-day daemon
            "exercise",  # data step-function definition
            "watch-rerun",  # weekly step-function rerun script
            "recovery",  # operator/agent convention
            "smoke",
            "shell-run",
            "backfill",
            "operator-replay",
        ],
    )
    def test_producer_literal_is_in_the_vocabulary(self, role):
        assert role in ALL_ROLES
