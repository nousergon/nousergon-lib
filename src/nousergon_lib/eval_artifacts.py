"""
eval_artifacts.py — Canonical S3 layout for eval-style judgment artifacts.

An eval-style pipeline judges captured source data and may run more than
once a day, so the dated artifact is kept as forensic capture and a
sidecar points at the newest one. Canonical S3 layout::

    {prefix}/
      {run_id}.json    ← per-invocation artifact (YYMMDDHHMM encodes date)
      latest.json      ← single-fetch operator UX (mirror)

``prefix`` is the pipeline's S3 prefix. ``run_id`` is a ``YYMMDDHHMM``
UTC timestamp from :func:`new_eval_run_id`, so it sorts lexicographically
and listings come back in chronological order; a ``{calendar_date}/``
sub-partition would only repeat it, and date scoping stays available via
``StartAfter="{prefix}/2605"``.

Use this only for eval-style judgment artifacts. Config-recommendation
artifacts (assembler, regression monitor, cost-anomaly) partition on
``{date}.json`` because they have one writer per day and overwrite is the
intent: the latest verdict is the canonical config.

Example::

    from nousergon_lib.dates import now_dual
    from nousergon_lib.eval_artifacts import (
        new_eval_run_id, eval_artifact_key, eval_latest_key,
    )

    dual = now_dual()
    run_id = new_eval_run_id()
    payload = {
        "calendar_date": dual.calendar_date,
        "trading_day": dual.trading_day,
        "run_id": run_id,
        "verdict": ...,
    }
    dated_key = eval_artifact_key(
        prefix="predictor/variant_gates/triple_barrier",
        run_id=run_id,
    )
    latest_key = eval_latest_key(
        prefix="predictor/variant_gates/triple_barrier",
    )
    s3.put_object(Bucket=bucket, Key=dated_key, Body=...)
    s3.put_object(Bucket=bucket, Key=latest_key, Body=...)  # mirror
"""
from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Protocol, cast

logger = logging.getLogger(__name__)


# Stable filename for the operator-UX single-fetch sidecar: dashboards and
# scripts hard-code it, so it is a constant rather than a setting.
EVAL_LATEST_FILENAME: str = "latest.json"


class _Readable(Protocol):
    def read(self) -> bytes: ...


class _Paginator(Protocol):
    def paginate(self, *, Bucket: str, Prefix: str) -> Iterable[Mapping[str, object]]: ...


class _S3Client(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, object]: ...

    def get_paginator(self, operation_name: str) -> _Paginator: ...


def new_eval_run_id(*, now: datetime | None = None) -> str:
    """Mint a structured-timestamp run identifier in ``YYMMDDHHMM`` form.

    Returns the UTC wall-clock moment as a 10-character ``YYMMDDHHMM``
    string: sortable lexicographically, so listings come back in
    chronological order, and readable in path listings and dashboards.

    Collision profile: minute granularity. Two runs in the same UTC
    minute would collide and overwrite, which the production cadence
    makes effectively impossible. For tests and deterministic ids,
    callers construct a ``YYMMDDHHMM``-shaped string and pass it
    explicitly to whatever helper consumes a ``run_id``.

    Args:
        now: optional UTC datetime override (testing / deterministic
            replay). When None, uses ``datetime.now(timezone.utc)``.

    Returns:
        10-character string ``YYMMDDHHMM``. A run at 2026-05-10 14:37
        UTC returns ``"2605101437"``.
    """
    moment = now if now is not None else datetime.now(timezone.utc)
    if moment.tzinfo is None:
        # Treat naive datetimes as UTC (consistent with dates.now_dual).
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.strftime("%y%m%d%H%M")


def eval_artifact_key(
    prefix: str,
    run_id: str,
    *,
    basename: str = "result.json",
) -> str:
    """Format the canonical S3 key for an eval-style artifact.

    Returns ``{prefix}/{run_id}.json`` when ``basename`` is the default,
    otherwise ``{prefix}/{run_id}_{basename}``. The default covers
    single-file-per-run pipelines; any other basename — say
    ``"haiku_eval.json"`` — marks a per-stage output, and sharing the
    run_id prefix keeps one run's files together in path listings.

    Trailing/leading slashes on ``prefix`` are normalized away. ``run_id``
    is not validated here.

    Args:
        prefix: S3 prefix root for the eval pipeline. Example:
            ``"predictor/variant_gates/triple_barrier"``.
        run_id: ``YYMMDDHHMM`` string from :func:`new_eval_run_id` (or
            any caller-supplied identifier — the function formats the
            key whatever its shape).
        basename: per-file name. ``"result.json"`` collapses to
            ``{run_id}.json``; any other basename gives
            ``{run_id}_{basename}``.

    Returns:
        Fully-formatted S3 key string.
    """
    prefix_clean = prefix.strip("/")
    if basename == "result.json":
        return f"{prefix_clean}/{run_id}.json"
    return f"{prefix_clean}/{run_id}_{basename}"


def eval_latest_key(prefix: str) -> str:
    """Format the canonical S3 key for the operator-UX latest sidecar.

    Returns ``{prefix}/latest.json``: a mirror of the most-recently-
    written dated artifact; the dated key remains the forensic source
    of truth so re-runs are preserved.

    Trailing/leading slashes on ``prefix`` are normalized away.

    Args:
        prefix: S3 prefix root for the eval pipeline.

    Returns:
        S3 key string for the latest sidecar.
    """
    return f"{prefix.strip('/')}/{EVAL_LATEST_FILENAME}"


# ─ Canonical readers ──────────────────────────────────────────────────
# The read side of the write helpers above: sidecar resolution and
# history listing live here so consumers share one fail-graceful
# semantic instead of reimplementing it.


def load_latest_eval_artifact(
    s3_client: _S3Client,
    *,
    bucket: str,
    prefix: str,
) -> dict[str, object] | None:
    """Load the most recent eval-style artifact via the sidecar pointer.

    Resolution, all-or-nothing:

    1. ``s3_client.get_object`` on ``{prefix}/latest.json``
    2. Parse the sidecar JSON, extract ``artifact_key``
    3. ``s3_client.get_object`` on the artifact key
    4. Parse and return the artifact payload

    Returns ``None`` on any failure: missing or malformed sidecar,
    no ``artifact_key``, missing body, a parse error, a transient S3
    error. A failure to read the sidecar logs at INFO (no artifact
    written yet is normal), later failures at WARNING. Callers supply
    their own fallback for the ``None`` case.

    ``s3_client`` is anything that answers ``get_object(Bucket=, Key=)``
    with a dict whose ``Body`` is readable — a real
    ``boto3.client("s3")`` or an in-memory stub.

    Args:
        s3_client: boto3-like S3 client.
        bucket: S3 bucket name.
        prefix: S3 prefix root for the pipeline (e.g. ``"regime"``,
            ``"predictor/variant_gates/triple_barrier"``).

    Returns:
        Parsed artifact payload dict, or ``None`` if unavailable.
    """
    sidecar_key = eval_latest_key(prefix)
    try:
        sidecar_obj = s3_client.get_object(Bucket=bucket, Key=sidecar_key)
        body = cast(_Readable, sidecar_obj["Body"])
        sidecar = cast(object, json.loads(body.read()))
    except Exception as e:
        logger.info(
            "[load_latest_eval_artifact] sidecar read failed at s3://%s/%s (%s) — "
            "no artifact available yet",
            bucket, sidecar_key, type(e).__name__,
        )
        return None

    artifact_key = cast("Mapping[str, object]", sidecar).get("artifact_key") if isinstance(sidecar, dict) else None
    if not artifact_key:
        logger.warning(
            "[load_latest_eval_artifact] sidecar at s3://%s/%s lacks artifact_key",
            bucket, sidecar_key,
        )
        return None

    try:
        body_obj = s3_client.get_object(Bucket=bucket, Key=cast(str, artifact_key))
        body = cast(_Readable, body_obj["Body"])
        return cast("dict[str, object]", json.loads(body.read()))
    except Exception as e:
        logger.warning(
            "[load_latest_eval_artifact] artifact body read failed at s3://%s/%s (%s)",
            bucket, artifact_key, type(e).__name__,
        )
        return None


def list_eval_artifacts(
    s3_client: _S3Client,
    *,
    bucket: str,
    prefix: str,
    n_recent: int | None = None,
) -> list[dict[str, object]]:
    """List eval-style artifacts under ``prefix``, oldest → newest by run_id.

    Lists ``{prefix}/{YYMMDDHHMM}.json`` keys, the canonical flat shape,
    and filters out:

    - the ``latest.json`` sidecar (a pointer, not an artifact)
    - nested keys (none expected under the canonical shape)
    - names that are not 10-digit run_ids, which catches stray files
    - non-``.json`` files

    Sorts lexicographically by run_id — chronological, since the
    timestamp encoding is left-padded — then loads up to ``n_recent``
    most-recent payloads. ``n_recent=None`` loads all.

    Failure of one fetch does not drop the rest of the window: the read
    is logged at WARNING and that artifact skipped.

    Args:
        s3_client: boto3-like S3 client.
        bucket: S3 bucket name.
        prefix: S3 prefix root for the pipeline.
        n_recent: Cap on number of most-recent artifacts to load.
            ``None`` = all. Default ``None``.

    Returns:
        List of parsed artifact payload dicts, oldest → newest.
        Empty list when no artifacts exist (pre-deploy state).
    """
    prefix_clean = prefix.strip("/")
    list_prefix = f"{prefix_clean}/"

    try:
        paginator = s3_client.get_paginator("list_objects_v2")
        run_ids: list[tuple[str, str]] = []  # (run_id, artifact_key)
        for page in paginator.paginate(Bucket=bucket, Prefix=list_prefix):
            for obj in cast("list[Mapping[str, object]]", page.get("Contents", [])):
                key = cast(str, obj.get("Key", ""))
                rel = key[len(list_prefix):]
                if "/" in rel or not rel.endswith(".json"):
                    continue
                run_id = rel[:-len(".json")]
                if run_id == "latest" or not run_id.isdigit() or len(run_id) != 10:
                    continue
                run_ids.append((run_id, key))
    except Exception as e:
        logger.warning(
            "[list_eval_artifacts] listing failed at s3://%s/%s (%s)",
            bucket, list_prefix, type(e).__name__,
        )
        return []

    run_ids.sort()  # lexicographic = chronological with YYMMDDHHMM
    if n_recent is not None and len(run_ids) > n_recent:
        run_ids = run_ids[-n_recent:]

    out: list[dict[str, object]] = []
    for _run_id, key in run_ids:
        try:
            body_obj = s3_client.get_object(Bucket=bucket, Key=key)
            body = cast(_Readable, body_obj["Body"])
            out.append(cast("dict[str, object]", json.loads(body.read())))
        except Exception as e:
            logger.warning(
                "[list_eval_artifacts] body read failed at s3://%s/%s (%s) — "
                "skipping this artifact",
                bucket, key, type(e).__name__,
            )
            continue
    return out
