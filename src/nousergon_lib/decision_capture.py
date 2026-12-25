"""
Decision-artifact persistence schema for agent decision capture.

Each agent decision is persisted as a ``DecisionArtifact`` in S3, holding the
prompt, the input snapshot, the output and the cost, so later analysis can
replay, cluster, judge or price it.

```python
from nousergon_lib.decision_capture import capture_decision

key = capture_decision(
    run_id="run-abc123",
    agent_id="sector_quant",
    model_metadata=model_metadata,
    full_prompt_context=prompt_context,
    input_data_snapshot=snapshot,
    agent_output=output.model_dump(),
)
```
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Literal, Protocol, cast

import boto3  # pyright: ignore[reportMissingTypeStubs]  # boto3 ships no inline types.
from botocore.exceptions import (  # pyright: ignore[reportMissingTypeStubs]  # botocore ships no inline types.
    BotoCoreError,
    ClientError,
)
from krepis.model_metadata import ModelMetadata
from pydantic import BaseModel, ConfigDict, Field, model_validator

logger = logging.getLogger(__name__)


class _S3Client(Protocol):
    def put_object(
        self,
        *,
        Bucket: str,
        Key: str,
        Body: bytes,
        ContentType: str,
    ) -> object: ...


class _Boto3(Protocol):
    def client(self, service_name: str) -> object: ...


# ── Cross-cutting metadata ────────────────────────────────────────────────



class FullPromptContext(BaseModel):
    """The prompt the agent saw: system prompt, user prompt and the tool
    definitions registered for the call.

    ``prompt_version_hash`` ties the capture to one prompt revision.
    """

    model_config = ConfigDict(extra="forbid")

    system_prompt: str
    user_prompt: str
    tool_definitions: list[dict[str, object]] = Field(default_factory=list)
    prompt_version_hash: str | None = None


# ── Top-level artifact ────────────────────────────────────────────────────


_INPUT_SNAPSHOT_DEFAULT_CAP_BYTES = 1_000_000  # 1 MB — see truncate_snapshot()


class DecisionArtifact(BaseModel):
    """One captured agent decision.

    - ``schema_version``: ``1`` (LLM-only) or ``2`` (also allows
      deterministic decisions). Writes use v2, reads accept either; fields
      are additive-only within a version.
    - ``run_id``: unique per pipeline invocation; ties one run's artifacts
      together.
    - ``timestamp``: ISO-8601 capture time, wall clock at the S3 write.
    - ``agent_id``: the producing agent, e.g. ``"sector_quant"`` or
      ``"executor:risk_guard"``.
    - ``model_metadata`` / ``full_prompt_context``: model, cost and prompt;
      both ``None`` for a deterministic decision, never just one.
    - ``input_data_snapshot``: the input payload the agent saw. Truncated
      past ``_INPUT_SNAPSHOT_DEFAULT_CAP_BYTES``;
      ``input_data_truncated_at`` then holds the original byte size.
    - ``input_data_summary``: deterministic text view of the snapshot, not
      load-bearing for replay.
    - ``agent_output``: the agent's output dict, including its reasoning
      and structured decision.

    :func:`is_llm_decision` tells LLM rows from deterministic ones.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1, 2] = 2
    run_id: str
    timestamp: str  # ISO-8601, e.g. "2026-04-29T22:30:00.000Z"
    agent_id: str
    model_metadata: ModelMetadata | None = None
    full_prompt_context: FullPromptContext | None = None
    input_data_snapshot: dict[str, object]
    input_data_summary: str | None = None
    input_data_truncated_at: int | None = Field(default=None, ge=0)
    agent_output: dict[str, object]
    # Reproducibility provenance: the code revision plus the data version the
    # inputs came from, so a replay re-runs the same run by construction.
    # ``None`` when the producer does not populate them.
    code_sha: str | None = None
    data_snapshot_id: str | None = None
    # Join to the ``llm_trace.v1`` record of the producing call: ``trace_id``
    # is the W3C trace id (32 hex) shared by a run, ``span_id`` (16 hex) names
    # the one call. ``None`` for deterministic decisions and untraced calls.
    trace_id: str | None = None
    span_id: str | None = None

    @model_validator(mode="after")
    def _llm_fields_paired(self) -> DecisionArtifact:
        """``model_metadata`` and ``full_prompt_context`` must both be
        present or both be ``None``; catches an LLM producer omitting one.
        """
        if (self.model_metadata is None) != (self.full_prompt_context is None):
            raise ValueError(
                "model_metadata and full_prompt_context must both be "
                "present (LLM agent) or both be None (deterministic "
                "decision); got "
                f"model_metadata={'set' if self.model_metadata is not None else 'None'}, "
                f"full_prompt_context={'set' if self.full_prompt_context is not None else 'None'}."
            )
        return self


def is_llm_decision(artifact: DecisionArtifact) -> bool:
    """True if ``artifact`` came from an LLM agent rather than a deterministic
    decision.

    Consumers gate on this to skip deterministic rows: cost telemetry ($0,
    0 tokens), the replay harness (no model to replay), LLM-as-judge (no
    prompt) and rationale clustering (no reasoning text in ``agent_output``).
    """
    return artifact.model_metadata is not None


# ── Truncation helper for the 1MB cap ─────────────────────────────────────


def _serialized_size(payload: dict[str, object]) -> int:
    """JSON-serialized byte length of ``payload`` — what S3 stores, so the
    cap is checked against the same number."""
    return len(json.dumps(payload, default=str).encode("utf-8"))


def truncate_snapshot(
    payload: dict[str, object],
    cap_bytes: int = _INPUT_SNAPSHOT_DEFAULT_CAP_BYTES,
) -> tuple[dict[str, object], int | None]:
    """Truncate ``payload`` to fit under ``cap_bytes`` as JSON.

    Returns ``(payload, None)`` when it already fits. Otherwise drops the
    largest top-level field repeatedly, replacing each with a
    ``{"_truncated": True, "original_field": <name>, "original_size_bytes":
    <N>}`` marker, and returns the result with the pre-truncation byte size,
    which the caller stores on ``DecisionArtifact.input_data_truncated_at``.

    A truncated artifact cannot be replayed faithfully — it no longer feeds
    the same inputs — so the marker tells consumers to skip replay or fall
    back to the summary. Normal inputs are far smaller than the cap.
    """
    original_size = _serialized_size(payload)
    if original_size <= cap_bytes:
        return payload, None

    # Truncation drops the largest top-level field, marks it, and repeats.
    truncated = dict(payload)
    while _serialized_size(truncated) > cap_bytes:
        sized_fields = [
            (k, _serialized_size({k: v}))
            for k, v in truncated.items()
            if not (
                isinstance(v, dict)
                and cast("dict[object, object]", v).get("_truncated") is True
            )
        ]
        if not sized_fields:
            # Every field is a truncation marker already; collapse to one.
            truncated = cast(
                dict[str, object],
                {
                    "_truncated": True,
                    "reason": "exceeded_cap_after_full_field_drop",
                    "original_size_bytes": original_size,
                    "cap_bytes": cap_bytes,
                },
            )
            break
        sized_fields.sort(key=lambda x: -x[1])
        largest_field, largest_size = sized_fields[0]
        truncated[largest_field] = {
            "_truncated": True,
            "original_field": largest_field,
            "original_size_bytes": largest_size,
        }

    return truncated, original_size


# ── Capture wrapper (constructs DecisionArtifact + writes to S3) ──────────


_DEFAULT_S3_BUCKET = "alpha-engine-research"
_DEFAULT_S3_PREFIX = "decision_artifacts"


class DecisionCaptureWriteError(RuntimeError):
    """Raised when the S3 write of a captured ``DecisionArtifact`` fails.

    Capture never swallows S3 errors: an artifact must land or the run
    hard-fails. A caller that makes capture best-effort catches this and
    alerts on it, so loss stays visible.
    """


def _build_s3_key(
    *,
    s3_prefix: str,
    capture_dt: datetime,
    agent_id: str,
    run_id: str,
) -> str:
    """Compute the canonical S3 key for a captured artifact.

    Format: ``{s3_prefix}/{YYYY}/{MM}/{DD}/{agent_id}/{run_id}.json``, dated
    by the UTC capture day and grouped by agent, so one day's or one agent's
    corpus is a cheap listing.
    """
    yyyy = capture_dt.strftime("%Y")
    mm = capture_dt.strftime("%m")
    dd = capture_dt.strftime("%d")
    return f"{s3_prefix}/{yyyy}/{mm}/{dd}/{agent_id}/{run_id}.json"


def capture_decision(
    *,
    run_id: str,
    agent_id: str,
    model_metadata: ModelMetadata | None,
    full_prompt_context: FullPromptContext | None,
    input_data_snapshot: dict[str, object],
    agent_output: dict[str, object],
    input_data_summary: str | None = None,
    code_sha: str | None = None,
    data_snapshot_id: str | None = None,
    trace_id: str | None = None,
    span_id: str | None = None,
    s3_bucket: str = _DEFAULT_S3_BUCKET,
    s3_prefix: str = _DEFAULT_S3_PREFIX,
    s3_client: _S3Client | None = None,
    timestamp: datetime | None = None,
    snapshot_cap_bytes: int = _INPUT_SNAPSHOT_DEFAULT_CAP_BYTES,
) -> str:
    """Construct a :class:`DecisionArtifact` and write it to S3.

    Returns the S3 key written to. Raises :exc:`DecisionCaptureWriteError` on
    any S3 failure; the caller must not swallow it.

    Parameters
    ----------
    run_id, agent_id
        The run (shared by every agent in one pipeline invocation) and the
        agent that produced the decision.
    model_metadata, full_prompt_context
        Model, token counts, cost and prompt. Both ``None`` for a
        deterministic decision; half-populated raises.
    input_data_snapshot
        The input payload, load-bearing for replay. Truncated to
        ``snapshot_cap_bytes`` if larger, recorded in
        ``DecisionArtifact.input_data_truncated_at``.
    agent_output
        The agent's output dict (a Pydantic model dumped via
        ``model_dump()``).
    input_data_summary
        Optional text summary of the input, derived without an LLM. Useful
        for dashboards; not load-bearing for replay.
    code_sha, data_snapshot_id
        Optional provenance: the producing code revision and the data
        snapshot the inputs came from, so a later replay re-runs against the
        same code and data. Consumers must tolerate ``None``.
    trace_id, span_id
        Optional join to the ``llm_trace.v1`` record of the call (copy
        ``LLMResult.trace_id`` / ``LLMResult.span_id``). ``None`` when the
        call was not traced.
    s3_bucket, s3_prefix
        S3 location overrides.
    s3_client
        For testing: a stubbed boto3 S3 client. Defaults to
        ``boto3.client("s3")``.
    timestamp
        For testing: a fixed UTC datetime. Defaults to now.
    snapshot_cap_bytes
        Override the default 1 MB truncation cap.

    Raises
    ------
    DecisionCaptureWriteError
        If the S3 ``PutObject`` call fails (``BotoCoreError`` or
        ``ClientError``, including ``AccessDenied``).
    """
    capture_dt = timestamp if timestamp is not None else datetime.now(timezone.utc)

    # 1. Apply truncation cap on the snapshot.
    snapshot_for_artifact, truncated_at = truncate_snapshot(
        input_data_snapshot, cap_bytes=snapshot_cap_bytes,
    )

    # 2. Construct the artifact (Pydantic validates).
    artifact = DecisionArtifact(
        run_id=run_id,
        timestamp=capture_dt.isoformat(),
        agent_id=agent_id,
        model_metadata=model_metadata,
        full_prompt_context=full_prompt_context,
        input_data_snapshot=snapshot_for_artifact,
        input_data_summary=input_data_summary,
        input_data_truncated_at=truncated_at,
        agent_output=agent_output,
        code_sha=code_sha,
        data_snapshot_id=data_snapshot_id,
        trace_id=trace_id,
        span_id=span_id,
    )

    # 3. Compute S3 key + serialize.
    s3_key = _build_s3_key(
        s3_prefix=s3_prefix,
        capture_dt=capture_dt,
        agent_id=agent_id,
        run_id=run_id,
    )
    body = artifact.model_dump_json().encode("utf-8")

    # 4. Write to S3 — hard-fail on any error.
    client = (
        s3_client
        if s3_client is not None
        else cast(_S3Client, cast(_Boto3, boto3).client("s3"))
    )
    try:
        client.put_object(
            Bucket=s3_bucket,
            Key=s3_key,
            Body=body,
            ContentType="application/json",
        )
    except (BotoCoreError, ClientError) as exc:
        raise DecisionCaptureWriteError(
            f"Failed to write decision artifact to "
            f"s3://{s3_bucket}/{s3_key}: {exc}"
        ) from exc

    if truncated_at is not None:
        logger.warning(
            "[decision_capture:%s] artifact for run_id=%s truncated "
            "(original size %d bytes > cap %d bytes); replay correctness "
            "may be reduced for this artifact",
            agent_id, run_id, truncated_at, snapshot_cap_bytes,
        )

    return s3_key
