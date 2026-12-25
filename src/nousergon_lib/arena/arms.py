"""The immutable arm register: an append-only event log, never a mutable table.

An arm is a recipe with its refit schedule, fixed when it is registered; the
fitted weights refresh on that schedule. A recipe is never edited in place —
a changed recipe is a new arm with a new id and a fresh score series, because
editing one in place would destroy the track record the comparison rests on.
A refit is the arm running its own recipe, so it changes no id and resets no
series. The arm id contains the hash of its own spec, so a changed spec
cannot reuse an id, and an event log folded into state leaves nothing to
overwrite.

The cap is a retirement criterion with a grace period, not an admission
gate: an arm younger than the grace period is never retired, so the pool may
briefly hold more arms than the cap, and registration is never blocked. The
rule is applied by
:func:`nousergon_lib.arena.engine.evaluate_retirements`.
"""

from __future__ import annotations

import hashlib
import json
import warnings
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import cast

from .window import elapsed_weeks as _elapsed_weeks

__all__ = [
    "ArmRecord",
    "ArmEvent",
    "ArmRegister",
    "ArmState",
    "ImmutableArmError",
    "derive_arm_id",
    "spec_hash",
    "EVENT_REGISTERED",
    "EVENT_RETIRED",
    "EVENT_REFIT",
]

EVENT_REGISTERED = "registered"
EVENT_RETIRED = "retired"

#: A scheduled refit of an existing recipe. Provenance only: it changes no
#: arm id and never resets a ladder.
EVENT_REFIT = "refit"

_EVENT_KINDS = (EVENT_REGISTERED, EVENT_RETIRED, EVENT_REFIT)

_SPEC_HASH_CHARS = 12


class ImmutableArmError(Exception):
    """Raised on any attempt to change what an existing arm id means.

    Never caught and continued: a register that silently accepted a mutation
    would attribute later scores to an id that no longer means what they say.
    """


def _canonical(spec: Mapping[str, object]) -> str:
    return json.dumps(spec, sort_keys=True, separators=(",", ":"), default=str)


def spec_hash(spec: Mapping[str, object]) -> str:
    """Stable hash of an arm spec. Key order and whitespace are irrelevant."""
    digest = hashlib.sha256(_canonical(spec).encode("utf-8")).hexdigest()
    return digest[:_SPEC_HASH_CHARS]


def derive_arm_id(slot: str, name: str, spec: Mapping[str, object]) -> str:
    """``{slot}:{name}:{spec_hash}`` — a changed spec cannot reuse an id.

    A caller who "tweaks a vintage" and re-derives the id gets a different id,
    and therefore a new arm that cannot inherit the old arm's record.
    """
    if not slot or ":" in slot:
        raise ValueError(f"slot must be non-empty and contain no ':'; got {slot!r}")
    if not name or ":" in name:
        raise ValueError(f"name must be non-empty and contain no ':'; got {name!r}")
    return f"{slot}:{name}:{spec_hash(spec)}"


@dataclass(frozen=True)
class ArmRecord:
    """An arm's identity. Written once; never rewritten."""

    arm_id: str
    slot: str
    name: str
    spec_hash: str
    created_date: str
    supersedes: str | None = None
    bootstrap: bool = False
    notes: str = ""
    #: A control (synthetic benchmark) arm. Scored and ranked exactly like
    #: any other arm, but excluded from the retirement cap in both
    #: directions: a control's pairwise win never counts toward another
    #: arm's `pairwise_losses`, and a control is never itself retired
    #: (`nousergon_lib.arena.engine.evaluate_retirements`). Absent on prior
    #: records, which fold to False.
    control: bool = False

    def __post_init__(self) -> None:
        expected_prefix = f"{self.slot}:{self.name}:"
        if not self.arm_id.startswith(expected_prefix):
            raise ImmutableArmError(
                f"arm_id {self.arm_id!r} does not encode slot/name {expected_prefix!r} — an id whose "
                "components disagree with its fields cannot be trusted to "
                "identify a vintage"
            )
        if not self.arm_id.endswith(self.spec_hash):
            raise ImmutableArmError(
                f"arm_id {self.arm_id!r} does not carry spec_hash {self.spec_hash!r}: a changed spec "
                "MUST produce a new arm id"
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "arm_id": self.arm_id,
            "slot": self.slot,
            "name": self.name,
            "spec_hash": self.spec_hash,
            "created_date": self.created_date,
            "supersedes": self.supersedes,
            "bootstrap": self.bootstrap,
            "notes": self.notes,
            "control": self.control,
        }


@dataclass(frozen=True)
class ArmEvent:
    """One append-only lifecycle event. ``record`` is set for ``registered``.

    ``date`` is the day the EVENT happened — the day the row was appended for
    a ``registered``, the day the arm was retired for a ``retired``, the day
    the refit ran for a ``refit``. It is never the recipe's declared
    ``created_date``, which answers a different question; see
    :meth:`ArmRegister.register`.
    """

    kind: str
    arm_id: str
    date: str
    reason: str = ""
    record: ArmRecord | None = None

    def __post_init__(self) -> None:
        if self.kind not in _EVENT_KINDS:
            raise ValueError(
                f"unknown arm event kind {self.kind!r}; known: {_EVENT_KINDS}"
            )
        if self.kind == EVENT_REGISTERED and self.record is None:
            raise ValueError("a 'registered' event must carry its ArmRecord")
        if self.record is not None and self.record.arm_id != self.arm_id:
            raise ImmutableArmError(
                f"event arm_id {self.arm_id!r} disagrees with its record's {self.record.arm_id!r}"
            )

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "kind": self.kind,
            "arm_id": self.arm_id,
            "date": self.date,
            "reason": self.reason,
        }
        if self.record is not None:
            payload["record"] = self.record.to_dict()
        return payload


@dataclass(frozen=True)
class ArmState:
    """The fold of the log for one arm."""

    record: ArmRecord
    retired_date: str | None = None
    retired_reason: str = ""
    #: The day the arm's ``registered`` event was FILED — the event date, not
    #: the recipe's declared ``created_date``. It is the only thing that
    #: answers "was this row in the register on day D", the axis
    #: :meth:`exists_at` and the point-in-time reads are built on. Optional
    #: so a hand-built :class:`ArmState` need not state it; the fold always
    #: sets it.
    filed_date: str | None = None

    @property
    def arm_id(self) -> str:
        return self.record.arm_id

    @property
    def active(self) -> bool:
        return self.retired_date is None

    def exists_at(self, as_of: str) -> bool:
        """Was this arm IN THE ARENA on ``as_of``?

        Both dates answer a different question, and both must be at or before
        ``as_of``:

        * ``filed_date`` — the row was in the register that day. An arm filed
          later was not there to be scored, ranked or retired.
        * ``record.created_date`` — the arm's out-of-sample clock had started.
          An arm whose recipe declares a later start has NO AGE on this day,
          and :func:`nousergon_lib.arena.window.elapsed_weeks` refuses to
          invent one.

        Either being in the future of ``as_of`` means the arm was absent, so
        it has no standing and no retirement question.
        """
        if self.record.created_date > as_of:
            return False
        return self.filed_date is None or self.filed_date <= as_of

    def absence_reason(self, as_of: str) -> str:
        """Why :meth:`exists_at` said no — stated, never implied."""
        parts: list[str] = []
        if self.record.created_date > as_of:
            parts.append(f"created {self.record.created_date}")
        if self.filed_date is not None and self.filed_date > as_of:
            parts.append(f"filed {self.filed_date}")
        if not parts:
            return f"present on {as_of}"
        return f"not yet registered on {as_of} ({', '.join(parts)})"

    def age_weeks(self, as_of: str) -> int:
        """FULL weeks elapsed since ``created_date``.

        Elapsed, not inclusive: an arm created 27 days ago is 3 weeks old, not
        4. A grace period is a promise of a real amount of time, and rounding
        it up would retire an arm a day before the promise expires.
        """
        return _elapsed_weeks(self.record.created_date, as_of)

    def in_trailing_scoring_window(self, as_of: str, trailing_cycles: int, cadence_days: int = 7) -> bool:
        """A retired arm is still scored for a trailing window.

        Retirement must be reviewable, so retirement stops an arm SERVING and
        stops it counting toward the cap — it does not stop it being measured.

        POINT-IN-TIME: an arm retired AFTER ``as_of`` was still active on
        ``as_of``, so it is in the window. A replay of an earlier day reads a
        register that already carries the later retirement, and asking
        ``elapsed_weeks`` for a negative span would raise.
        """
        if self.retired_date is None or self.retired_date > as_of:
            return True
        return _elapsed_weeks(self.retired_date, as_of) * 7 <= trailing_cycles * cadence_days


class ArmRegister:
    """Append-only register. Every mutator returns a NEW register."""

    def __init__(self, events: Sequence[ArmEvent] | None = None) -> None:
        self._events: tuple[ArmEvent, ...] = tuple(events or ())
        self._states: dict[str, ArmState] = self._fold(self._events)

    # -- construction ---------------------------------------------------

    @staticmethod
    def _fold(events: Sequence[ArmEvent]) -> dict[str, ArmState]:
        states: dict[str, ArmState] = {}
        for event in events:
            if event.kind == EVENT_REGISTERED:
                if event.record is None:  # pragma: no cover -- guarded in ArmEvent
                    raise ImmutableArmError(
                        f"registered event for {event.arm_id} carries no record"
                    )
                existing = states.get(event.arm_id)
                if existing is not None:
                    if existing.record != event.record:
                        raise ImmutableArmError(
                            f"arm {event.arm_id} re-registered with a DIFFERENT record; an "
                            "arm id is permanently bound to one vintage"
                        )
                    raise ImmutableArmError(
                        f"arm {event.arm_id} registered twice; the log is append-only but "
                        "not idempotent — a duplicate registration hides which "
                        "created_date the ladder should start from"
                    )
                states[event.arm_id] = ArmState(record=event.record, filed_date=event.date)
            elif event.kind == EVENT_REFIT:
                if event.arm_id not in states:
                    raise ImmutableArmError(
                        f"refit event for unregistered arm {event.arm_id}"
                    )
                # No state change: a refit is the recipe running on its own
                # schedule. The event is kept for provenance only.
                continue
            else:  # EVENT_RETIRED
                state = states.get(event.arm_id)
                if state is None:
                    raise ImmutableArmError(
                        f"retirement event for unregistered arm {event.arm_id}"
                    )
                if state.retired_date is not None:
                    raise ImmutableArmError(
                        f"arm {event.arm_id} retired twice ({state.retired_date} then {event.date}); a second "
                        "retirement would silently rewrite retired_date and "
                        "move the trailing scoring window"
                    )
                states[event.arm_id] = ArmState(
                    record=state.record,
                    retired_date=event.date,
                    retired_reason=event.reason,
                    filed_date=state.filed_date,
                )
        return states

    @classmethod
    def from_dicts(cls, payload: Iterable[Mapping[str, object]]) -> ArmRegister:
        events: list[ArmEvent] = []
        for item in payload:
            record_payload = item.get("record")
            # The register's own rows: the constructor refuses a missing or unknown field.
            record = (
                cast("Callable[..., ArmRecord]", ArmRecord)(**dict(cast("Mapping[str, object]", record_payload)))
                if record_payload
                else None
            )
            events.append(
                ArmEvent(
                    kind=cast("str", item["kind"]),
                    arm_id=cast("str", item["arm_id"]),
                    date=cast("str", item["date"]),
                    reason=cast("str", item.get("reason", "")),
                    record=record,
                )
            )
        return cls(events)

    # -- reads ----------------------------------------------------------

    @property
    def events(self) -> tuple[ArmEvent, ...]:
        return self._events

    def state(self, arm_id: str) -> ArmState:
        try:
            return self._states[arm_id]
        except KeyError as exc:
            raise KeyError(
                f"arm {arm_id!r} is not registered. An arm that writes shadow "
                "artifacts without a register row is never scored and its "
                "data rots unnoticed"
            ) from exc

    def __contains__(self, arm_id: object) -> bool:
        return arm_id in self._states

    def active_arms(self, as_of: str | None = None) -> tuple[str, ...]:
        """Live arms. With ``as_of``, the arms that were live ON that day.

        ``as_of=None`` is "as the register stands now". A past trading day
        makes the read POINT-IN-TIME: an arm filed after that day, or one whose
        recipe declares a later ``created_date``, is excluded rather than aged.
        """
        return tuple(
            sorted(
                a
                for a, s in self._states.items()
                if s.active and (as_of is None or s.exists_at(as_of))
            )
        )

    def all_arms(self) -> tuple[str, ...]:
        return tuple(sorted(self._states))

    def not_yet_registered(self, as_of: str) -> tuple[str, ...]:
        """Every arm in the log that did NOT yet exist on ``as_of``.

        A cycle that scores fewer arms than the register holds, with no
        statement of why, is indistinguishable from one that silently dropped
        them, so the excluded arms are named rather than implied.
        """
        return tuple(
            sorted(arm for arm, state in self._states.items() if not state.exists_at(as_of))
        )

    def scored_arms(self, as_of: str, trailing_cycles: int) -> tuple[str, ...]:
        """Arms to score on ``as_of``: active plus retired-but-trailing.

        POINT-IN-TIME on both ends. An arm retired more than
        ``trailing_cycles`` ago has left the window; an arm not yet registered
        on ``as_of`` had not entered it. Neither is a series the caller owes.
        """
        return tuple(
            sorted(
                arm
                for arm, state in self._states.items()
                if state.exists_at(as_of)
                and state.in_trailing_scoring_window(as_of, trailing_cycles)
            )
        )

    # -- appends --------------------------------------------------------

    def register(
        self,
        slot: str,
        name: str,
        spec: Mapping[str, object],
        created_date: str,
        supersedes: str | None = None,
        bootstrap: bool = False,
        notes: str = "",
        control: bool = False,
        *,
        filed_on: str | None = None,
    ) -> tuple[ArmRegister, ArmRecord]:
        """Append a new vintage. Returns the new register and the record.

        ``created_date`` and ``filed_on`` answer two different questions and
        are never each other's default:

        * ``created_date`` is what the RECIPE declares — the start of the
          arm's out-of-sample clock, which :meth:`ArmState.age_weeks` and
          every grace/promotion rung count from. It may be months before the
          row exists.
        * ``filed_on`` is the trading day the APPEND happens. It is the only
          thing that can answer "was this arm in the register on day D", and
          a grader that asks that question of ``created_date`` demands an arm
          on days before it was filed.

        Copying one into the other is a defect, not a shorthand: every
        ``registered`` event would take the recipe's declared date, so arms
        appended on a single evening would read as registered weeks earlier.

        ``filed_on=None`` is a DEPRECATED compatibility path for callers
        pinned to an older release: it reproduces the defect above (the event
        takes ``created_date``) and warns. It is removed once those callers
        upgrade.
        """
        if filed_on is None:
            warnings.warn(
                "ArmRegister.register(filed_on=...) is not set: the appended `registered` "
                "event will take its date from `created_date`, which is the recipe's "
                "declared date and NOT the day the row was filed. Pass the trading day of "
                "the run doing the append.",
                DeprecationWarning,
                stacklevel=2,
            )
            filed_on = created_date
        elif not isinstance(cast("object", filed_on), str) or not filed_on.strip():
            raise ValueError(
                f"filed_on must be a non-empty ISO-8601 trading day; got {filed_on!r}"
            )
        arm_id = derive_arm_id(slot, name, spec)
        record = ArmRecord(
            arm_id=arm_id,
            slot=slot,
            name=name,
            spec_hash=spec_hash(spec),
            created_date=created_date,
            supersedes=supersedes,
            bootstrap=bootstrap,
            notes=notes,
            control=control,
        )
        if supersedes is not None and supersedes not in self._states:
            raise ImmutableArmError(
                f"arm {arm_id} declares supersedes={supersedes!r}, which is not registered; a "
                "lineage pointer to nothing is worse than none"
            )
        # `filed_on`, NEVER `created_date` — see this method's docstring.
        event = ArmEvent(kind=EVENT_REGISTERED, arm_id=arm_id, date=filed_on, record=record)
        return ArmRegister(self._events + (event,)), record

    def refit(self, arm_id: str, refit_date: str, reason: str = "scheduled refit") -> ArmRegister:
        """Record a scheduled refit of an existing recipe.

        Appends provenance and nothing else: the arm id, its spec hash and its
        score series are all unchanged, so the series stays continuous across
        it.
        """
        state = self.state(arm_id)
        if state.retired_date is not None:
            raise ImmutableArmError(
                f"arm {arm_id} was retired on {state.retired_date}; a retired arm is not refit, it is "
                "only scored for its trailing window"
            )
        event = ArmEvent(kind=EVENT_REFIT, arm_id=arm_id, date=refit_date, reason=reason)
        return ArmRegister(self._events + (event,))

    def refits(self, arm_id: str) -> tuple[str, ...]:
        """Dates on which ``arm_id`` was refit, oldest first."""
        return tuple(
            e.date for e in self._events if e.kind == EVENT_REFIT and e.arm_id == arm_id
        )

    def retire(self, arm_id: str, retired_date: str, reason: str) -> ArmRegister:
        """Append a retirement event. The arm's record itself is untouched."""
        if not reason:
            raise ValueError(
                "retirement requires a reason; an unexplained retirement cannot "
                "be reviewed later"
            )
        self.state(arm_id)  # raises with guidance if unregistered
        event = ArmEvent(kind=EVENT_RETIRED, arm_id=arm_id, date=retired_date, reason=reason)
        return ArmRegister(self._events + (event,))

    def to_dicts(self) -> list[dict[str, object]]:
        return [event.to_dict() for event in self._events]
