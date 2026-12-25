"""The ``pipeline_role`` vocabulary — one classification, fleet-wide.

Every Step Functions execution carries a ``pipeline_role`` on its input JSON,
and consumers filter executions to a set of roles to read a pipeline's current
state. Producers mint roles, consumers import these sets, and a producer's
contract test fails on a role outside :data:`ALL_ROLES`. An unknown role raises
nowhere: filtering skips it silently.

A missing role is legitimate — untagged manual runs are common — so only a
non-empty role outside :data:`ALL_ROLES` is a violation.
"""

from __future__ import annotations

# Cron-triggered first-try runs; these ARE the cycle.
CADENCE_ROLES = frozenset({"weekly", "daily", "eod"})

# Ad-hoc executions that may COMPLETE a cadence cycle whose scheduled run
# failed, so a consumer may let one clear a failed cadence verdict. The weekly
# rerun script sets ``watch-rerun``; ``recovery`` is for any other recovery. A
# rerun that re-submits a failed execution's own input keeps the role it had.
RECOVERY_ROLES = frozenset({"watch-rerun", "recovery"})

# Synthetic runs of a real pipeline for debugging. Never a member of
# RECOVERY_ROLES: an exercise success is not the cycle's deliverable and must
# not mark the week complete.
EXERCISE_ROLES = frozenset({"exercise"})

# Operator-initiated one-offs that must never displace a cadence verdict.
ADHOC_ROLES = frozenset({"smoke", "shell-run", "backfill", "operator-replay"})

#: Every role a fleet producer may legitimately mint.
ALL_ROLES = CADENCE_ROLES | RECOVERY_ROLES | EXERCISE_ROLES | ADHOC_ROLES

_BUCKETS: tuple[tuple[str, frozenset[str]], ...] = (
    ("cadence", CADENCE_ROLES),
    ("recovery", RECOVERY_ROLES),
    ("exercise", EXERCISE_ROLES),
    ("adhoc", ADHOC_ROLES),
)


def classify(role: str | None) -> str | None:
    """Bucket name for ``role``, or None when it is untagged or unknown.

    A role outside :data:`ALL_ROLES` is a contract violation the caller should
    surface, not drop; callers that need to tell it from a missing role check
    ``role`` for emptiness themselves.
    """
    if not role:
        return None
    for name, bucket in _BUCKETS:
        if role in bucket:
            return name
    return None


def cadence_filter(cadence_role: str) -> frozenset[str]:
    """The roles a cadence row reads: ``cadence_role`` plus the recovery overlays.

    Exercise and ad-hoc roles are absent, so neither can displace or complete
    the cadence verdict.
    """
    if cadence_role not in CADENCE_ROLES:
        raise ValueError(
            f"{cadence_role!r} is not a cadence role; expected one of "
            f"{sorted(CADENCE_ROLES)}"
        )
    return frozenset({cadence_role}) | RECOVERY_ROLES


__all__ = [
    "ADHOC_ROLES",
    "ALL_ROLES",
    "CADENCE_ROLES",
    "EXERCISE_ROLES",
    "RECOVERY_ROLES",
    "cadence_filter",
    "classify",
]
