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

from datetime import datetime, timezone

# Stable filename for the operator-UX single-fetch sidecar: dashboards and
# scripts hard-code it, so it is a constant rather than a setting.
EVAL_LATEST_FILENAME: str = "latest.json"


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


