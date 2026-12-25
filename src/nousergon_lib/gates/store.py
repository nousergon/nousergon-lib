"""The store surface a gate reads, and the two guarded reads it takes.

A gate reads; it never runs. Everything it needs is therefore behind two
operations, fetch one object and list a prefix, and this module is the whole
store contract the engine depends on.

The contract is a Protocol, not an import of one adopter's store class, so both
adopters' stores (different classes and backends) satisfy it without either
depending on the other. Any object with ``get_bytes`` and ``list_keys`` is a
store here.

An absent object and an unreadable one are different answers: both readers
return a record that keeps read, absent and could-not-read apart, because
collapsing the last two is how a gate publishes green over a place it was denied.
Absence feeds a clause's UNMET; a problem with ``access_problem`` feeds
UNMEASURABLE.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol, cast, runtime_checkable

__all__ = [
    "DocumentRead",
    "GateStore",
    "JsonObject",
    "KeysRead",
    "as_json_object",
    "list_store_keys",
    "read_store_document",
]


@runtime_checkable
class GateStore(Protocol):
    """The two reads a gate takes. Deliberately read-only.

    A gate that could write through the handle it grades with could satisfy its
    own clause. Publishing the reading is a separate, explicit write by the CLI,
    never by the engine.
    """

    def get_bytes(self, key: str) -> bytes:
        """The object's bytes, or raise (``FileNotFoundError`` for absence)."""
        ...

    def list_keys(self, prefix: str = "") -> Iterable[str]:
        """Every key under ``prefix``."""
        ...


#: Exception types that mean the key is not there, as opposed to "we could not
#: find out". Closed and small on purpose: anything unlisted is an access
#: failure, the safe direction, so an unclassified error renders UNMEASURABLE
#: (loud) rather than UNMET (a finding against an innocent producer).
_ABSENCE_ERRORS: tuple[type[BaseException], ...] = (FileNotFoundError, KeyError)

#: A decoded JSON object: a value proven to carry keys, so a field read narrows
#: once instead of guessing at an attribute. Values stay ``object`` because a
#: document's shape is decided by what was written. Every reader of an outside
#: answer narrows through :func:`as_json_object`, so "this is an object" has one
#: definition.
JsonObject = Mapping[object, object]


def as_json_object(value: object) -> JsonObject | None:
    """``value`` as a JSON object, or ``None`` when it is another JSON shape.

    The ``cast`` only names the key and value types of the ``Mapping`` the
    ``isinstance`` test established.
    """
    if not isinstance(value, Mapping):
        return None
    return cast(JsonObject, value)


def _is_absence(exc: BaseException) -> bool:
    if isinstance(exc, _ABSENCE_ERRORS):
        return True
    # boto raises ClientError for everything, and its code is the only
    # discriminator reachable without importing boto here. The response is
    # duck-typed and both reads are probed: an exception with no response, or a
    # response whose `Error` is not an object, is not an absence — it falls
    # through to the access failure.
    response: object = getattr(exc, "response", None)
    get_error = getattr(response, "get", None)
    if not callable(get_error):
        return False
    error = as_json_object(get_error("Error"))
    if error is None:
        return False
    get_code = getattr(error, "get", None)
    if not callable(get_code):
        return False
    return str(get_code("Code") or "") in {"NoSuchKey", "404", "NotFound"}


@dataclass(frozen=True)
class DocumentRead:
    """One JSON object out of the store, or the reason it is not here.

    Exactly one of the three fields is meaningful: ``document`` (read it),
    ``absent`` (not there, which is a clause's answer) or ``problem`` (we could
    not find out, which is never an answer).
    """

    source: str
    document: dict[str, object] | None = None
    absent: bool = False
    problem: str | None = None
    #: True when ``problem`` is an access failure (denial, throttle, transport)
    #: rather than a malformed payload. Both are UNMEASURABLE; the flag lets a
    #: clause detail say which side of the boundary the fault is on.
    access_problem: bool = False


def _string_keyed(document: JsonObject) -> dict[str, object]:
    """``document`` as a string-keyed mapping.

    A JSON object's keys are strings already, so this drops nothing a default
    decoder produced; a mapping built another way keeps only the keys that could
    name a field.
    """
    return {str(key): value for key, value in document.items()}


def read_store_document(store: GateStore, key: str) -> DocumentRead:
    """``key`` as a JSON object, with absence and access failure kept apart."""
    try:
        raw = store.get_bytes(key)
    except Exception as exc:  # noqa: BLE001 - re-raised as a typed reading, see below
        # A deliberate catch, not a swallow (`AGENTS.md` fail-loud rule): the
        # failure is one unfetchable object, so the gate's reading of every other
        # clause survives, and `problem` carries this one to UNMEASURABLE.
        if _is_absence(exc):
            return DocumentRead(source=key, absent=True)
        return DocumentRead(
            source=key,
            problem=f"{type(exc).__name__}: {exc}",
            access_problem=True,
        )
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - a malformed payload is a reading, not a crash
        return DocumentRead(
            source=key,
            problem=f"not valid JSON ({type(exc).__name__}: {exc})",
        )
    document = as_json_object(parsed)
    if document is None:
        return DocumentRead(
            source=key,
            problem=f"expected a JSON object, got {type(parsed).__name__}",
        )
    return DocumentRead(source=key, document=_string_keyed(document))


@dataclass(frozen=True)
class KeysRead:
    """The keys under a prefix, or the reason the listing did not happen.

    ``keys == []`` and ``problem is not None`` are different facts: an empty
    listing says the producer wrote nothing, a failed listing says we do not
    know. Grading the second as the first files a finding against a producer
    whose output was never looked at.
    """

    prefix: str
    keys: list[str] | None = None
    problem: str | None = None
    access_problem: bool = False


def list_store_keys(store: GateStore, prefix: str) -> KeysRead:
    """Every key under ``prefix``, with a failed listing kept distinct."""
    try:
        return KeysRead(prefix=prefix, keys=sorted(store.list_keys(prefix)))
    except Exception as exc:  # noqa: BLE001 - see read_store_document
        return KeysRead(
            prefix=prefix,
            problem=f"{type(exc).__name__}: {exc}",
            access_problem=True,
        )
