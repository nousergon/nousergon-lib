"""Canonical SFT (supervised-fine-tuning) trace records for the Crucible/Metron
distillation corpus — the single chokepoint both producers emit through so the
record schema cannot drift between them.

Two producers feed one downstream curate/fine-tune/eval pipeline:

- ``crucible_research`` — per-LLM-call capture
  (LangChain off-the-wire, one JSONL file per run at
  ``decision_artifacts/_sft_raw/{date}/{run_id}/{agent_id}.jsonl``).
- ``metron_advisor`` — per-advisory-call capture
  (Anthropic SDK, one object per call at
  ``metron/_sft_raw/advisor/{date}/{portfolio}/…json``).

Before this module the two emitted *different* field names while both claiming
``schema_version = 1`` (research: ``timestamp``/``model_name`` + top-level frame
dims; metron: ``captured_at``/``model`` + ``meta``). This module defines the
canonical **v2** envelope they converge on.

**Scope boundary:** each producer serializes its own message objects (LangChain
``message_to_dict`` vs the Anthropic SDK) into the ``input_messages`` /
``output_message`` dicts — this module owns the ENVELOPE schema,
NOT the message serialization. Producer-specific dimensions (research frame dims:
``run_id``/``agent_id``/``node_name``/prompt provenance; metron:
``tenant_id``/``portfolio_id``/``source``/``posture``) live in the free-form
``meta`` map, so adding a producer dimension never touches the shared schema.

**Provenance (v3):** every record carries a typed
:class:`SftProvenance` — ``source`` (``live`` | ``replay`` | ``synthetic``) so
teacher-REPLAYED and self-instruct SYNTHETIC traces are separable from
naturally-accrued LIVE ones, and a stable ``content_hash`` over the model INPUT
so live/replay duplicates of the same teacher call collapse cleanly. Teacher
segregation keys off the envelope ``model`` field (the dated teacher version,
e.g. ``claude-haiku-4-5-20251001``) — a distillation corpus must never silently
BLEND teacher versions.

**Public surface:** :data:`SFT_SCHEMA_VERSION`, :class:`SftRecord`,
:class:`SftProvenance`, :func:`build_record`, :func:`content_hash`,
:func:`record_content_hash`, :func:`dedup`,
:func:`to_json_bytes`, :func:`to_jsonl_bytes`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from typing import Literal, TypeAlias, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator
from typing_extensions import TypeAliasType

# v3 adds the typed `provenance` envelope field (source +
# content_hash) so replay/synthetic corpora are separable from live and dupes
# collapse. v2 was the producer-convergence schema; v1 the pre-convergence era
# where research and metron emitted divergent field names. Readers of historical
# _sft_raw must branch on schema_version.
SFT_SCHEMA_VERSION = 3

Source = Literal["live", "replay", "synthetic"]
JsonScalar: TypeAlias = str | int | float | bool | None
JsonValue = TypeAliasType("JsonValue", JsonScalar | list["JsonValue"] | dict[str, "JsonValue"])
JsonObject: TypeAlias = dict[str, JsonValue]


__all__ = [
    "SFT_SCHEMA_VERSION",
    "Source",
    "SftProvenance",
    "SftRecord",
    "build_record",
    "content_hash",
    "record_content_hash",
    "dedup",
    "to_json_bytes",
    "to_jsonl_bytes",
]


def content_hash(input_messages: JsonValue) -> str:
    """Stable SHA-256 over the model INPUT — the dedup key.

    Hashes the canonicalized ``input_messages`` (sorted keys, non-ASCII kept) so
    two captures of the SAME teacher call — e.g. a LIVE trace and a REPLAY of the
    same historical input — produce the same hash and collapse under :func:`dedup`.
    Hashes the input (not the completion) because that is what makes two examples
    "the same teacher call"; completions can vary run-to-run (sampling).
    """
    canon = json.dumps(input_messages, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


class SftProvenance(BaseModel):
    """Typed provenance for one SFT record.

    ``source`` distinguishes naturally-accrued ``live`` traces from teacher-
    ``replay`` mints and self-instruct ``synthetic`` inputs — a distillation run
    must be able to filter to one source cleanly. ``content_hash`` is the stable
    dedup key over the model input (see :func:`content_hash`).
    """

    model_config = ConfigDict(extra="forbid")

    source: Source = "live"
    content_hash: str | None = None


class SftRecord(BaseModel):
    """One captured ``(rendered prompt → completion)`` training example.

    Envelope metadata is strict; the payload fields (``input_messages``,
    ``output_message``, …) are producer-serialized opaque JSON, so they are typed
    permissively. ``meta`` carries producer-specific dimensions.
    """

    # `model` is a plain field name here, not a Pydantic-protected one.
    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    schema_version: int = SFT_SCHEMA_VERSION
    producer: str
    captured_at: str
    model: str | None = None
    call_seq: int | None = None
    input_messages: JsonValue = None
    invocation_params: JsonValue = None
    output_message: JsonValue = None
    output_text: str | None = None
    structured_output: JsonValue = None
    usage: JsonObject | None = None
    cost_usd: float | None = None
    meta: JsonObject = Field(default_factory=dict)
    # Typed provenance (v3). Optional on the model for read-back
    # tolerance of historical v1/v2 dicts; `build_record` always populates it.
    provenance: SftProvenance | None = None

    @field_validator("producer")
    @classmethod
    def _producer_non_empty(cls, v: str) -> str:
        if not str(v).strip():
            raise ValueError("producer must be a non-empty identifier (e.g. 'crucible_research')")
        return v


def build_record(
    producer: str,
    *,
    captured_at: str,
    model: str | None = None,
    call_seq: int | None = None,
    input_messages: JsonValue = None,
    invocation_params: JsonValue = None,
    output_message: JsonValue = None,
    output_text: str | None = None,
    structured_output: JsonValue = None,
    usage: JsonObject | None = None,
    cost_usd: float | None = None,
    meta: JsonObject | None = None,
    source: Source = "live",
    schema_version: int = SFT_SCHEMA_VERSION,
) -> JsonObject:
    """Build a validated canonical SFT record as a plain dict (ready for ``json.dumps``).

    ``captured_at`` is an ISO-8601 string supplied by the caller (the producers own
    their clocks). ``meta`` defaults to ``{}``. ``source`` stamps the record's
    :class:`SftProvenance` (``live`` for naturally-accrued traces — the default;
    ``replay`` for teacher-over-history mints; ``synthetic`` for self-instruct
    inputs); the ``content_hash`` is auto-computed from ``input_messages``. Raises
    ``pydantic.ValidationError`` on a malformed envelope (e.g. empty ``producer``).
    """
    provenance = SftProvenance(
        source=source,
        content_hash=content_hash(input_messages) if input_messages is not None else None,
    )
    record = SftRecord(
        schema_version=schema_version,
        producer=producer,
        captured_at=captured_at,
        model=model,
        call_seq=call_seq,
        input_messages=input_messages,
        invocation_params=invocation_params,
        output_message=output_message,
        output_text=output_text,
        structured_output=structured_output,
        usage=usage,
        cost_usd=cost_usd,
        meta=dict(meta or {}),
        provenance=provenance,
    )
    return cast(JsonObject, record.model_dump())


def record_content_hash(rec: JsonObject) -> str:
    """The record's dedup key — the stored ``provenance.content_hash`` (v3) if
    present, else computed from ``input_messages`` (v1/v2 back-compat)."""
    prov = rec.get("provenance")
    if isinstance(prov, dict):
        stored_hash = prov.get("content_hash")
        if isinstance(stored_hash, str) and stored_hash:
            return stored_hash
    return content_hash(rec.get("input_messages"))


def dedup(records: Iterable[JsonObject]) -> list[JsonObject]:
    """Collapse records sharing a ``content_hash`` to one, keeping the EARLIEST
    (min ``captured_at``) — so a REPLAY mint never displaces the original LIVE
    trace of the same teacher call. Output is ordered by ``captured_at``.
    """
    by_hash: dict[str, JsonObject] = {}
    for rec in records:
        h = record_content_hash(rec)
        prior = by_hash.get(h)
        if prior is None or _captured(rec) < _captured(prior):
            by_hash[h] = rec
    return sorted(by_hash.values(), key=_captured)


def _captured(rec: JsonObject) -> str:
    return str(rec.get("captured_at") or rec.get("timestamp") or "")


def _as_dict(record: SftRecord | JsonObject) -> JsonObject:
    return cast(JsonObject, record.model_dump()) if isinstance(record, SftRecord) else record


def to_json_bytes(record: SftRecord | JsonObject) -> bytes:
    """Serialize one record to a single JSON object (object-per-call layout)."""
    return json.dumps(_as_dict(record), default=str).encode("utf-8")


def to_jsonl_bytes(records: Sequence[SftRecord | JsonObject]) -> bytes:
    """Serialize many records to newline-delimited JSON (JSONL-per-run layout)."""
    return "\n".join(json.dumps(_as_dict(r), default=str) for r in records).encode("utf-8")
