"""
Write and read the per-module health stamp at ``health/{module}.json``.

One writer and one reader keep the payload's shape from drifting between the
modules that publish it. The stamps explain *why* a freshness alert fired and
feed the dashboard's System Health page; they are enrichment, not a gating
authority, so anything that gates on one needs an independent check.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Final, Literal, Protocol, Required, TypedDict, cast

from nousergon_lib import rehearsal

logger = logging.getLogger(__name__)


class _DeliverableRow(TypedDict):
    """One deliverable, as serialised into the health payload."""

    name: str
    required: bool
    produced: bool
    detail: str
    artifact_key: str | None


class _JsonDict(TypedDict, total=False):
    """The health payload :func:`build_health_payload` builds.

    ``status`` is not optional: every path derives it, and :func:`write_health`
    logs it.
    """

    status: Required[str]
    module: str
    last_success: str | None
    run_date: str
    duration_seconds: float
    summary: Mapping[object, object]
    warnings: list[str]
    error: str | None
    deliverables: list[_DeliverableRow]


class _UpstreamHealth(TypedDict):
    """One ``check_upstream_health`` row."""

    status: object
    age_hours: float
    stale: bool


#: Grace window subtracted from the verification cutoff (``now -
#: duration_seconds``) to absorb clock skew between the writer and S3, and the
#: gap between an artifact's write and the stamp written at the end of the run.
_ARTIFACT_FRESHNESS_BUFFER_SECONDS: Final[int] = 60

# ── Canonical constants ──────────────────────────────────────────────────────

#: The research bucket every fleet module writes its health stamp to.
DEFAULT_HEALTH_BUCKET: Final[str] = "alpha-engine-research"

Status = Literal["ok", "degraded", "failed"]

#: Closed set of status strings, worst → best. The order matters to any
#: consumer that reduces a fleet of stamps to a single worst case.
STATUSES: Final[tuple[str, ...]] = ("failed", "degraded", "ok")

#: Canonical module → ``health/`` S3 key. Keys are the logical names callers
#: pass as ``module_name``; values are the S3 keys they resolve to. An explicit
#: registry, rather than an f-string at every call site, so the readers of
#: which stamps exist share one source of truth.
#:
#: ``data`` is the umbrella name the dashboard groups the weekly collector
#: under; the collector itself stamps ``daily_data`` and per-phase names.
#: Values match the ``health_*`` rows of ``ARTIFACT_REGISTRY.yaml``.
HEALTH_KEYS: Final[dict[str, str]] = {
    "data": "health/daily_data.json",
    "daily_data": "health/daily_data.json",
    "research": "health/research.json",
    "predictor": "health/predictor_inference.json",
    "predictor_inference": "health/predictor_inference.json",
    "predictor_training": "health/predictor_training.json",
    "predictor_health_check": "health/predictor_health_check.json",
    "backtester": "health/backtester.json",
    "executor": "health/executor.json",
    "eod_reconcile": "health/eod_reconcile.json",
}

#: ``health_*`` rows in ``ARTIFACT_REGISTRY.yaml`` — artifact_id → S3 key,
#: the single source the registry validator and dashboard alignment test read.
REGISTRY_HEALTH_ARTIFACTS: Final[dict[str, str]] = {
    "health_alpha_engine_data": "health/daily_data.json",
    "health_alpha_engine_research": "health/research.json",
    "health_alpha_engine_predictor": "health/predictor_inference.json",
    "health_alpha_engine_backtester": "health/backtester.json",
}

#: Candidate ``health/`` filenames per logical module for staleness checks.
HEALTH_CHECK_CANDIDATES: Final[dict[str, tuple[str, ...]]] = {
    "data": ("daily_data.json", "data_phase1.json", "data_phase2.json"),
    "executor": ("executor.json",),
    "predictor": (
        "predictor_inference.json",
        "predictor_training.json",
        "predictor_health_check.json",
    ),
    "research": ("research.json",),
    "backtester": ("backtester.json",),
}

#: Modules shown on the dashboard System Health panel — (module_name, bucket, stale_hrs).
DASHBOARD_HEALTH_MODULES: Final[tuple[tuple[str, str, int], ...]] = (
    ("research", "research", 8 * 24),
    ("predictor_training", "research", 8 * 24),
    ("predictor_inference", "research", 4 * 24),
    ("executor", "research", 4 * 24),
    ("eod_reconcile", "trades", 4 * 24),
)


def health_key(module_name: str) -> str:
    """Resolve the ``health/`` S3 key for ``module_name``.

    Uses :data:`HEALTH_KEYS`, falling back to ``health/{module_name}.json``
    for a name it does not hold.
    """
    return HEALTH_KEYS.get(module_name, f"health/{module_name}.json")


# ── Deliverables ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Deliverable:
    """One declared output artifact of a module run.

    A required deliverable gates the ``"ok"`` status: if any required
    deliverable did not materialise, the run cannot be ``"ok"``. ``detail`` is
    a free-form human note shown on the dashboard's System Health page (row
    counts, the S3 key written, or why the artifact is absent).

    ``artifact_key`` is an optional S3 key backing a ``produced=True`` claim.
    When set, :func:`write_health` re-derives ``produced`` via
    :func:`verify_fresh_s3` before deriving status, so a stale artifact cannot
    support a successful production claim. Left unset, the claim is taken as
    self-reported: not every deliverable has one S3 artifact to check (e.g.
    "sent notification email").
    """

    name: str
    required: bool = True
    produced: bool = False
    detail: str = ""
    artifact_key: str | None = None

    def to_dict(self) -> _DeliverableRow:
        """Serialise for the ``deliverables`` array in the health payload."""
        return {
            "name": self.name,
            "required": self.required,
            "produced": self.produced,
            "detail": self.detail,
            "artifact_key": self.artifact_key,
        }


class _Readable(Protocol):
    def read(self) -> bytes: ...


class _HeadObjectResponse(TypedDict, total=False):
    """Only the ``head_object`` keys this module reads."""

    LastModified: datetime | None


class _GetObjectResponse(TypedDict):
    """Only the ``get_object`` key this module reads."""

    Body: _Readable


class _S3HealthClient(Protocol):
    """The S3 calls this module makes (a boto3 S3 client satisfies it)."""

    def head_object(self, *, Bucket: str, Key: str) -> _HeadObjectResponse: ...

    def get_object(self, *, Bucket: str, Key: str) -> _GetObjectResponse: ...

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...


def _default_s3_client() -> _S3HealthClient:
    """A real S3 client for callers that pass none (constructed lazily)."""
    import boto3  # pyright: ignore[reportMissingTypeStubs]  # boto3 ships no stubs

    # `boto3.client` is untyped, so its result is Unknown here; the cast names
    # the three calls this module makes, all of which a boto3 S3 client answers.
    return cast(_S3HealthClient, boto3.client("s3"))  # pyright: ignore[reportUnknownMemberType]  # boto3 has no type stubs


def _error_code(exc: BaseException) -> str:
    """Botocore's ``Error.Code`` from a raised S3 error, or ``""`` if it has none.

    The parsed payload is a nested mapping filled from the service's XML; a
    level that is absent or not a string leaves the code empty, and the caller
    then treats the error as transient.
    """
    response: object = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return ""
    payload = cast("dict[object, object]", response)
    error = payload.get("Error")
    if not isinstance(error, dict):
        return ""
    nested = cast("dict[object, object]", error)
    code = nested.get("Code")
    return code if isinstance(code, str) else ""


def verify_fresh_s3(
    deliverable: Deliverable,
    *,
    bucket: str = DEFAULT_HEALTH_BUCKET,
    s3_client: _S3HealthClient | None = None,
    since: datetime | None = None,
) -> Deliverable:
    """Re-derive ``produced`` by checking ``artifact_key`` against live S3.

    No-op (returns ``deliverable`` unchanged) when ``artifact_key`` is
    ``None`` or ``produced`` is already ``False`` — there is nothing to
    verify or disprove.

    Otherwise it ``head_object``\\s the key (metadata only; never downloads
    the artifact just to confirm it exists):

    - Confirmed absent (404 / NoSuchKey / NotFound) → a copy with
      ``produced=False`` and a ``detail`` note.
    - Present but ``LastModified`` predates ``since`` (minus a small
      clock-skew buffer) → the same downgrade, with a stale-artifact note.
    - Present and fresh (or ``since`` not given) → a copy with
      ``produced=True`` confirmed.
    - Any other S3 error (permission, network, throttling) → the claim is
      left as declared and a warning is logged, because a trust decision is
      not flipped on incomplete information.
    """
    if deliverable.artifact_key is None or not deliverable.produced:
        return deliverable

    client = s3_client if s3_client is not None else _default_s3_client()

    try:
        head = client.head_object(Bucket=bucket, Key=deliverable.artifact_key)
    except Exception as exc:
        code = _error_code(exc)
        if code in ("404", "NoSuchKey", "NoSuchBucket", "NotFound"):
            logger.warning(
                "verify_fresh_s3: deliverable %r claims produced=True but "
                "s3://%s/%s is absent — downgrading to produced=False "
                "(config#3153 artifact-verified marker).",
                deliverable.name, bucket, deliverable.artifact_key,
            )
            return replace(
                deliverable,
                produced=False,
                detail=(
                    f"{deliverable.detail} "
                    f"[S3-verified: s3://{bucket}/{deliverable.artifact_key} absent]"
                ).strip(),
            )
        # Transient / permission error: fail open on the claim, don't guess.
        logger.warning(
            "verify_fresh_s3: could not verify s3://%s/%s for deliverable %r "
            "(%s) — leaving produced=%s as declared.",
            bucket, deliverable.artifact_key, deliverable.name, exc, deliverable.produced,
        )
        return deliverable

    if since is not None:
        last_modified = head.get("LastModified")
        cutoff = since - timedelta(seconds=_ARTIFACT_FRESHNESS_BUFFER_SECONDS)
        if last_modified is not None and last_modified < cutoff:
            logger.warning(
                "verify_fresh_s3: deliverable %r claims produced=True but "
                "s3://%s/%s was last modified %s (before this run's %s cutoff) "
                "— downgrading to produced=False (config#3153).",
                deliverable.name, bucket, deliverable.artifact_key, last_modified, cutoff,
            )
            return replace(
                deliverable,
                produced=False,
                detail=(
                    f"{deliverable.detail} "
                    f"[S3-verified: s3://{bucket}/{deliverable.artifact_key} "
                    f"stale — last modified {last_modified}, expected >= {cutoff}]"
                ).strip(),
            )

    return replace(
        deliverable,
        detail=(
            f"{deliverable.detail} "
            f"[S3-verified: s3://{bucket}/{deliverable.artifact_key}]"
        ).strip(),
    )


# ── Status derivation ────────────────────────────────────────────────────────


def missing_required(deliverables: list[Deliverable]) -> list[Deliverable]:
    """Return the required deliverables that were not produced.

    The one name for "is this run structurally allowed to be ok?", so a
    caller or test can assert on which deliverable is the blocker.
    """
    return [d for d in deliverables if d.required and not d.produced]


def derive_status(
    deliverables: list[Deliverable],
    error: str | None = None,
    warnings: list[str] | None = None,
) -> Status:
    """Derive the run status from its outcome — pure, no side effects.

    Precedence (worst wins): an ``error`` or a missing required deliverable is
    ``"failed"``; a warning, a missing non-required deliverable, or no
    declared deliverables at all is ``"degraded"``; anything else is ``"ok"``.

    An empty ``deliverables`` list is ``"degraded"``, never ``"ok"``: a run
    that declared nothing asserted no work, so every "all of them were
    produced" clause is vacuously true. That is a run nothing observed, not a
    clean one.

    ``"ok"`` is returned only from the final branch, which is guarded by
    ``not missing_required(...)``, so no argument can make this return
    ``"ok"`` past a missing required deliverable. :func:`write_health` calls
    this and accepts no ``status`` override, so the invariant holds at the
    write boundary too.
    """
    warnings = warnings or []
    blockers = missing_required(deliverables)

    if error:
        return "failed"
    if blockers:
        return "failed"
    # Reaching here guarantees: no error AND no missing required deliverable.
    if not deliverables:
        # Nothing declared, so nothing was asserted.
        return "degraded"
    if warnings or any(not d.produced for d in deliverables):
        return "degraded"
    return "ok"


# ── Writer ───────────────────────────────────────────────────────────────────


def build_health_payload(
    module_name: str,
    deliverables: list[Deliverable],
    run_date: str,
    duration_seconds: float,
    summary: Mapping[object, object] | None = None,
    warnings: list[str] | None = None,
    error: str | None = None,
) -> _JsonDict:
    """Build the canonical health payload without touching S3.

    Returns the stamp readers expect — ``module`` / ``status`` /
    ``last_success`` / ``run_date`` / ``duration_seconds`` / ``summary`` /
    ``warnings`` / ``error`` — plus the ``deliverables`` array. ``status`` is
    derived via :func:`derive_status`, and ``last_success`` is nulled on
    ``"failed"`` so a staleness check can tell "ran and failed today" from
    "hasn't run in N hours".
    """
    warnings = warnings or []
    status = derive_status(deliverables, error=error, warnings=warnings)
    return {
        "module": module_name,
        "status": status,  # "ok" | "degraded" | "failed"
        "last_success": (
            datetime.now(timezone.utc).isoformat() if status != "failed" else None
        ),
        "run_date": run_date,
        "duration_seconds": round(duration_seconds, 1),
        "summary": summary or {},
        "warnings": warnings,
        "error": error,
        "deliverables": [d.to_dict() for d in deliverables],
    }


def write_health(
    module_name: str,
    deliverables: list[Deliverable],
    run_date: str,
    duration_seconds: float,
    *,
    summary: Mapping[object, object] | None = None,
    warnings: list[str] | None = None,
    error: str | None = None,
    bucket: str = DEFAULT_HEALTH_BUCKET,
    s3_client: _S3HealthClient | None = None,
) -> _JsonDict:
    """Derive status, build the payload, and PUT it to ``health/{module}.json``.

    There is deliberately no ``status`` parameter, so a caller cannot stamp
    ``"ok"`` over a missing required deliverable. Returns the payload that was
    written, so callers can log or assert on it.

    ``s3_client`` is injectable, so a write is unit-testable without live S3.
    When omitted, a real ``boto3.client("s3")`` is constructed lazily —
    importing this module requires no AWS credentials.

    Write failures are logged and swallowed: a health-write outage must never
    take down the run it describes.

    A deliverable declaring ``artifact_key`` is re-verified against S3 by
    :func:`verify_fresh_s3` before status is derived, so a ``produced=True``
    claim survives only if the artifact exists and was touched within this
    run's window (``now - duration_seconds``). Deliverables without
    ``artifact_key`` are untouched and cost no extra S3 round-trip.
    """
    run_started_at = datetime.now(timezone.utc) - timedelta(seconds=duration_seconds)
    verified_deliverables = deliverables
    if any(d.artifact_key is not None and d.produced for d in deliverables):
        try:
            verify_client = s3_client if s3_client is not None else _default_s3_client()
            verified_deliverables = [
                verify_fresh_s3(
                    d, bucket=bucket, s3_client=verify_client, since=run_started_at,
                )
                for d in deliverables
            ]
            s3_client = verify_client  # reuse for the put_object below
        except Exception as exc:  # pragma: no cover - defensive; enrichment only
            logger.warning(
                "Failed to verify deliverable artifacts for %s: %s", module_name, exc,
            )

    payload = build_health_payload(
        module_name=module_name,
        deliverables=verified_deliverables,
        run_date=run_date,
        duration_seconds=duration_seconds,
        summary=summary,
        warnings=warnings,
        error=error,
    )
    # Namespace rehearsal heartbeats so they cannot overwrite the live
    # `health/<module>.json` stamps read by the freshness monitor and console.
    key = rehearsal.namespaced_key(health_key(module_name), rehearsal.rehearsal_token())
    try:
        writer = s3_client if s3_client is not None else _default_s3_client()
        writer.put_object(
            Bucket=bucket,
            Key=key,
            Body=json.dumps(payload, indent=2).encode("utf-8"),
            ContentType="application/json",
        )
        logger.info("Health status written: %s → %s", module_name, payload["status"])
    except Exception as exc:  # pragma: no cover - defensive; enrichment only
        logger.warning("Failed to write health status for %s: %s", module_name, exc)
    return payload


# ── Readers ──────────────────────────────────────────────────────────────────


def read_health(
    module_name: str,
    *,
    bucket: str = DEFAULT_HEALTH_BUCKET,
    s3_client: _S3HealthClient | None = None,
) -> dict[str, object] | None:
    """Read the health JSON for ``module_name``. Returns ``None`` if absent.

    Any read failure (missing key, permission, malformed JSON) collapses to
    ``None``, so an upstream-health check treats "no stamp" and "unreadable
    stamp" alike. ``s3_client`` is injectable as in :func:`write_health`.
    """
    try:
        if s3_client is None:
            s3_client = _default_s3_client()
        obj = s3_client.get_object(Bucket=bucket, Key=health_key(module_name))
        parsed: object = json.loads(obj["Body"].read())
    except Exception:
        return None
    # Raw JSON read back from S3: the shape is not checked, and a stamp that is
    # not a JSON object reads as a missing stamp.
    if not isinstance(parsed, dict):
        return None
    return cast("dict[str, object]", parsed)


def check_upstream_health(
    modules: list[str],
    *,
    bucket: str = DEFAULT_HEALTH_BUCKET,
    max_age_hours: float = 48,
    s3_client: _S3HealthClient | None = None,
) -> dict[str, _UpstreamHealth]:
    """Check the health of multiple upstream modules.

    Returns ``{module: {"status": str, "age_hours": float, "stale": bool}}``.
    A module with no stamp is ``{"status": "unknown", "age_hours": -1,
    "stale": True}``. ``age_hours`` is derived from ``last_success``, which is
    nulled on failed runs and so reads as ``-1`` / stale.
    """
    results: dict[str, _UpstreamHealth] = {}
    now = datetime.now(timezone.utc)
    for mod in modules:
        health = read_health(mod, bucket=bucket, s3_client=s3_client)
        if health is None:
            results[mod] = {"status": "unknown", "age_hours": -1, "stale": True}
            continue
        age_hours = -1.0
        last_success = health.get("last_success")
        if isinstance(last_success, str) and last_success:
            try:
                last = datetime.fromisoformat(last_success)
                age_hours = (now - last).total_seconds() / 3600
            except (ValueError, TypeError):
                pass
        results[mod] = {
            "status": health.get("status", "unknown"),
            "age_hours": round(age_hours, 1),
            "stale": age_hours < 0 or age_hours > max_age_hours,
        }
    return results
