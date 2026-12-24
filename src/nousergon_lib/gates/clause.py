"""The clause state machine: MET, UNMET, UNMEASURABLE — and containment.

Lifted from `crucible/crucible/gate.py` on its second adoption
(`shared-code-policy`; `data_collection_plan_260914.md` §4.1, item P-02). The
reasoning below is the original's, kept verbatim in meaning because it is the
part that was paid for in incidents rather than in design.

**A clause is met, unmet, or UNMEASURABLE, and UNMEASURABLE is never met.**
``unmeasurable`` is a fact about OUR READING, never about the system being
graded, and it renders distinctly rather than being folded into "unmet" so an
operator does not go fix a producer when the fault is on our side of the
boundary. Two things make a reading unmeasurable: a store read that raised (a
denial, a throttle — we could not obtain the artifact), and an artifact whose
schema PREDATES the question the clause now asks (we obtained it and it cannot
answer). Neither is "the system failed", and neither is ever met.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, MutableMapping
from dataclasses import dataclass
from functools import wraps
from typing import Callable, Protocol, TypedDict, cast

__all__ = [
    "CLAUSE_FUNCTION_PREFIX",
    "CLAUSE_MEMBER_RANK",
    "Clause",
    "ClauseDict",
    "ClauseMisconfiguredError",
    "ContainedClause",
    "clause_member_status",
    "contain_clause_exceptions",
    "contained",
    "is_contained",
    "unmeasurable",
]


class ClauseDict(TypedDict):
    """One clause row on the wire: a fixed set of keys, each a string, a bool,
    a list of strings, or ``null``.

    A ``TypedDict``, not ``dict[str, object]``: the row's shape is known, so it
    is stated rather than erased, and a reader of ``to_dict()`` gets the keys.
    """

    name: str
    requirement: str
    met: bool
    unmeasurable: bool
    detail: str
    evidence: list[str]
    earliest_satisfiable: str | None
    phase: str | None
    source: str | None
    as_of: str | None


@dataclass(frozen=True)
class Clause:
    """One gate condition and what the store said about it."""

    name: str
    requirement: str
    met: bool
    detail: str
    evidence: tuple[str, ...] = ()
    unmeasurable: bool = False
    #: The first day on which THIS clause could next read MET, derived by the
    #: clause itself and never restated by a caller. ``None`` on every MET
    #: clause (nothing to wait for) and on every clause whose requirement
    #: carries no calendar floor. A date here is a statement about WHEN, never
    #: a softened statement about WHETHER.
    earliest_satisfiable: dt.date | None = None
    #: The phase by whose exit this clause must read MET. Free-form so an
    #: adopter names its own ladder's rungs; the ladder validates the set.
    phase: str | None = None
    #: Where the reading came from — the registry file, the descriptor, the
    #: adapter. `console-policy` §5.1's fourth field ("source"); ``evidence``
    #: carries the keys, this carries who read them.
    source: str | None = None
    #: When the evidence itself was stamped, as the evidence stamped it — not
    #: the moment of the read. `console-policy` §5.1's third field.
    as_of: str | None = None

    def to_dict(self) -> ClauseDict:
        return {
            "name": self.name,
            "requirement": self.requirement,
            "met": self.met,
            "unmeasurable": self.unmeasurable,
            "detail": self.detail,
            # Ordered, not de-duplicated: a repeated key in this list is
            # evidence of a real collision rather than an artifact of a bare
            # read that de-duplication would mask.
            "evidence": sorted(self.evidence),
            "earliest_satisfiable": (
                None if self.earliest_satisfiable is None else self.earliest_satisfiable.isoformat()
            ),
            "phase": self.phase,
            "source": self.source,
            "as_of": self.as_of,
        }


#: The rank a clause's member status is reduced under. HIGHER IS WORSE.
#: ``UNMEASURABLE`` ranks worse than ``UNMET`` for the same reason every
#: ``N/A-*`` status ranks worse than ``RED`` — "we could not read this" must
#: never render better than "we read it and it said no".
CLAUSE_MEMBER_RANK: dict[str, int] = {"MET": 0, "UNMET": 1, "UNMEASURABLE": 2}


def clause_member_status(clause: Clause) -> str:
    """``MET`` / ``UNMET`` / ``UNMEASURABLE`` for one clause."""
    if clause.unmeasurable:
        return "UNMEASURABLE"
    return "MET" if clause.met else "UNMET"


def unmeasurable(
    name: str,
    requirement: str,
    detail: str,
    evidence: Iterable[str] = (),
    *,
    phase: str | None = None,
    source: str | None = None,
) -> Clause:
    """One clause that could not be read, with the reason.

    ``met=False`` and ``unmeasurable=True`` together, always: ``met`` is what
    the ladder and ``met_ratio`` count, and an unmeasurable clause that set
    ``met`` True would be *no data* painted green — the single failure mode the
    gate design exists to forbid.
    """
    return Clause(
        name,
        requirement,
        False,
        detail,
        tuple(evidence),
        unmeasurable=True,
        phase=phase,
        source=source,
    )


#: The prefix a clause function carries so :func:`contain_clause_exceptions`
#: can find it. The containment wrapper is applied by walking a module's
#: globals for this prefix, so a clause added tomorrow is contained without
#: anybody remembering to decorate it — the difference between a rule and a
#: habit.
CLAUSE_FUNCTION_PREFIX = "_clause_"


class ClauseMisconfiguredError(ValueError):
    """A clause was CALLED wrongly — the arguments cannot describe any system.

    The one thing :func:`contained` re-raises, and the distinction is between a
    fact about the environment and a bug in the clause list. Every other
    exception a clause can raise is a failed READING: a client that would not
    build, a bucket that would not list, a document that would not parse. Those
    are UNMEASURABLE, because the system was not observed. This one is different
    in kind — the only place such a call can come from is a clause assembler,
    never an operator, a box, or a credential. Rendering it as UNMEASURABLE
    would put a bug in our own clause list behind a message that reads like an
    AWS problem, and it would render that way forever.
    """


class ContainedClause(Protocol):
    """A clause callable, as :func:`contained` returns it.

    ``__call__`` takes ``object``, not ``Any``: the wrapper forwards the
    caller's arguments untouched and never reads them, so declaring what they
    are would be a claim nobody made — while ``object`` states exactly the
    truth, that the wrapper itself imposes no parameter type.

    The RESULT is ``Clause``, unchanged from the original signature. A
    successful call yields the clause ``fn`` returned and a raise is replaced by
    an UNMEASURABLE ``Clause``: in BOTH cases the caller receives a ``Clause``,
    so a caller written against the original signature still type checks, which
    is why returning ``_R | Clause`` would have been the wrong change.

    The marker attribute is ``contained`` rather than a private name, so the
    idempotency check in :func:`contain_clause_exceptions` reads a declared
    part of this protocol instead of reaching into another object's private
    state.
    """

    __name__: str

    #: ``True`` on every wrapper :func:`contained` returns. A declared member of
    #: the protocol, not an undeclared attribute: the walk in
    #: :func:`contain_clause_exceptions` reads it to stay idempotent, and a
    #: declared member is what makes that read legitimate.
    contained: bool

    def __call__(self, *args: object, **kwargs: object) -> Clause: ...


def is_contained(value: object) -> bool:
    """Whether ``value`` has already been through :func:`contained`.

    A ``getattr`` with a default on an arbitrary namespace entry: the marker is
    absent on every plain clause function, which is exactly what tells the walk
    to wrap it.
    """
    return bool(getattr(value, "contained", False))


def contained(fn: Callable[..., Clause]) -> ContainedClause:
    """``fn``, with any escaped exception turned into an UNMEASURABLE clause.

    **No gate clause may raise into its caller.** A clause is one reading among
    hundreds; a reading that could not be taken is that clause's UNMEASURABLE,
    never the death of the whole ladder. Measured in crucible on 2026-09-09: one
    clause gained a call whose CLIENT CONSTRUCTION raised ``NoRegionError``
    outside the try block the read itself had, and every arc failed at the stage
    that renders the ladder. One unguarded line in one clause darkened every
    phase gate in the system and turned a gate READ into a system FAILURE.

    Guarding each clause individually is what failed there; so the containment
    lives HERE and a clause author cannot forget it.

    **This is a deliberate swallow**, so, explicitly: the failure mode swallowed
    is "a clause raised instead of returning a reading"; the primary deliverable
    — a gate result carrying every other clause — survives; and the recording
    surface is the returned clause's own UNMEASURABLE detail, which names the
    exception type and message and is rendered on the ladder and the board.
    ``met=False`` always, so an uncontainable clause can never be counted as
    passing. ``Exception``, not ``BaseException``: a KeyboardInterrupt or a spot
    reclamation must still stop the process.
    """

    @wraps(fn)
    def _guarded(*args: object, **kwargs: object) -> Clause:
        try:
            return fn(*args, **kwargs)
        except ClauseMisconfiguredError:
            # Re-raised, not contained: see the class.
            raise
        except Exception as exc:  # noqa: BLE001 - the whole point of this wrapper
            name = fn.__name__
            if name.startswith(CLAUSE_FUNCTION_PREFIX):
                name = name[len(CLAUSE_FUNCTION_PREFIX) :]
            return unmeasurable(
                name,
                f"{name} could be evaluated at all",
                f"the clause raised {type(exc).__name__}: {exc}. A clause that raises has learned nothing "
                "about the system, so this is UNMEASURABLE — it is not a finding about "
                "the system, and it does not darken the other clauses",
            )

    # The marker is declared on the wrapper's TYPE (``_Guarded``), so every call
    # to ``contained`` produces a callable that reports it and no instance
    # attribute is written from outside.
    guard = _Guarded(fn, _guarded)
    guard.__name__ = _guarded.__name__
    return guard


class _Guarded:
    """The wrapper :func:`contained` returns: forwards to the guarded function,
    and declares the ``contained`` marker the idempotency check reads.
    """

    contained: bool = True

    def __init__(self, fn: Callable[..., Clause], guarded: Callable[[], Clause]) -> None:
        self._fn = fn
        self._guarded = guarded
        self.__name__ = fn.__name__

    def __call__(self, *args: object, **kwargs: object) -> Clause:
        return self._guarded(*args, **kwargs)


def _as_clause_callable(value: object) -> Callable[..., Clause]:
    """``value`` as a clause callable, for the namespace walk.

    The walk over ``globals()`` sees ``object``; what says the value is a clause
    is the prefix convention, which no type can carry. ``cast`` narrows to
    exactly the shape :func:`contained` accepts — ``Callable[..., Clause]``, the
    same narrowing the original made here — so the wrapper's contract is
    unchanged and nothing upstream has to be ``Any``.
    """
    return cast("Callable[..., Clause]", value)


def contain_clause_exceptions(namespace: MutableMapping[str, object], *, prefix: str = CLAUSE_FUNCTION_PREFIX) -> int:
    """Wrap every ``prefix``-named callable in ``namespace`` with :func:`contained`.

    Called once at import time from the bottom of a clause module, with
    ``globals()``. Rebinding the module global is what makes it reach assemblers
    that look their clauses up by name at call time: they get the contained
    version without being edited.

    Raises if it wraps nothing — a containment pass that silently matched no
    clause is the shape of a guard that grades an empty set.
    """
    wrapped = 0
    for name, value in list(namespace.items()):
        if not name.startswith(prefix) or not callable(value):
            continue
        if is_contained(value):
            continue
        namespace[name] = contained(_as_clause_callable(value))
        wrapped += 1
    if wrapped == 0:
        raise ClauseMisconfiguredError(
            f"contain_clause_exceptions wrapped no function under prefix {prefix!r}. A "
            "containment pass that matches nothing is a guard over an empty set: it "
            "reports success having protected no clause at all."
        )
    return wrapped
