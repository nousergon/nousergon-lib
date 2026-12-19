"""Compare active registry claims with each execution context's latest probe record."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol, TypedDict, cast

from krepis.model_registry import entry_transport
from typing_extensions import NotRequired

from nousergon_lib import fleet_check_result

logger = logging.getLogger("check_registry_active_reachability")

CHECK_ID = "registry_active_reachability"
CHECK_LABEL = "Registry `status: active` is a measured claim, per execution context"

TRANSIENT_VERDICTS = frozenset({"cooled_down"})
CHAOS_OUTCOMES = ("fails_as_designed", "chaos_serves")


class _ConfigData(TypedDict):
    contexts: list[str]
    bucket: str
    prefix: str
    staleness_minutes: int
    cadence_minutes: int
    unarmed_lanes: NotRequired[dict[str, str]]
    region: NotRequired[str]


class _ProbeEntry(TypedDict):
    model: str
    verdict: str
    detail: NotRequired[str | None]


class _ProbeEntries(TypedDict, total=False):
    entries: list[_ProbeEntry]


class _LaneRecord(_ProbeEntries, total=False):
    ran_at: object
    chaos_probe: _ProbeEntries


class _Cell(TypedDict):
    entry: str
    exec_context: str
    outcome: str
    verdict: str | None
    detail: str


class _Lane(TypedDict):
    exec_context: str
    state: str
    detail: str
    declared_pairs: int
    native_egress_skipped: int
    unarmed_reason: str | None


class _Result(TypedDict):
    schema_version: int
    check_id: str
    evaluated_at: str
    probe_contexts: list[str]
    lanes: list[_Lane]
    cells: list[_Cell]
    population_completeness: dict[str, int]
    false_active_claims: list[str]
    transient_pairs: list[str]
    chaos_serving_pairs: list[str]
    native_egress_skipped: list[str]
    status: NotRequired[str]
    summary: NotRequired[str]


@dataclass(frozen=True)
class ProbeConfig:
    """The configured probe population, storage location, and reporting cadence."""

    contexts: tuple[str, ...]
    bucket: str
    prefix: str
    staleness: timedelta
    cadence_minutes: int
    unarmed_lanes: Mapping[str, str]
    region: str | None = None

    @classmethod
    def load(cls, path: Path) -> ProbeConfig:
        data = cast(_ConfigData, json.loads(path.read_text(encoding="utf-8")))
        raw_contexts = cast(object, data["contexts"])
        if not isinstance(raw_contexts, list) or not raw_contexts:
            raise ValueError("contexts must be a non-empty list of probe context names")
        contexts: list[str] = []
        for context in cast("list[object]", raw_contexts):
            if not isinstance(context, str) or not context:
                raise ValueError("contexts must contain only non-empty names")
            contexts.append(context)
        if len(set(contexts)) != len(contexts):
            raise ValueError("probe context names must be unique")
        if not data["bucket"] or not data["prefix"]:
            raise ValueError("bucket and prefix must be non-empty")
        staleness = timedelta(minutes=data["staleness_minutes"])
        if staleness <= timedelta() or data["cadence_minutes"] <= 0:
            raise ValueError("staleness_minutes and cadence_minutes must be positive")
        return cls(
            contexts=tuple(contexts),
            bucket=data["bucket"],
            prefix=data["prefix"],
            staleness=staleness,
            cadence_minutes=data["cadence_minutes"],
            unarmed_lanes=data.get("unarmed_lanes", {}),
            region=data.get("region"),
        )


def chaos_probe_ids(registry: dict[str, object]) -> set[str]:
    """Every model id the registry declares ``chaos_probe: true``."""
    return {str(m["id"]) for m in _model_rows(registry)
            if m.get("id") and m.get("chaos_probe") is True}


def _model_rows(registry: dict[str, object]) -> list[dict[str, object]]:
    """The registry's ``models:`` rows, typed for the helpers below."""
    return cast("list[dict[str, object]]", registry.get("models") or [])


def native_egress_ids(registry: dict[str, object]) -> set[str]:
    """Every model id the registry declares ``native_egress: true``."""
    return {str(m["id"]) for m in _model_rows(registry)
            if m.get("id") and m.get("native_egress") is True}


class _Body(Protocol):
    def read(self) -> bytes: ...


class _S3Reader(Protocol):
    """The one S3 call :func:`read_lane` makes; a boto3 client satisfies it."""

    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, _Body]: ...  # noqa: N803 - boto3's names


class CannotRun(RuntimeError):
    """The check could not be evaluated.

    Raised rather than returning a pass. A reachability roll-up that reports
    `ok` when it could not read its inputs is the exact shape it exists to
    remove, one layer up.
    """


# ── inputs ────────────────────────────────────────────────────────────────────


def load_registry(path: Path) -> dict[str, object]:
    import yaml

    if not path.is_file():
        raise CannotRun(
            f"registry not found at {path} — the population of this check is "
            f"derived from it, and a check that cannot name its population "
            f"reports nothing rather than reporting everything healthy"
        )
    return cast("dict[str, object]", yaml.safe_load(path.read_text(encoding="utf-8")) or {})


def _active_pairs(registry: dict[str, object], probe_contexts: tuple[str, ...], *, native_egress: bool) -> dict[str, list[str]]:
    """``{context: [entry_id, ...]}`` over `status: active` entries whose
    ``native_egress: true`` flag equals ``native_egress``."""
    native = native_egress_ids(registry)
    pairs: dict[str, list[str]] = {ctx: [] for ctx in probe_contexts}
    for entry in _model_rows(registry):
        if entry_transport(entry) != "api":
            continue  # Native reachability is qualified at the worker boundary.
        mid = str(entry.get("id") or "")
        if not mid or entry.get("status") != "active":
            continue
        if (mid in native) != native_egress:
            continue
        contexts = cast("list[str] | None", entry.get("reachable_from"))
        for ctx in probe_contexts:
            if contexts is None or ctx in contexts:
                pairs[ctx].append(mid)
    return {ctx: sorted(ids) for ctx, ids in pairs.items()}


def declared_pairs(registry: dict[str, object], probe_contexts: tuple[str, ...]) -> dict[str, list[str]]:
    """``{context: [entry_id, ...]}`` — every router-served claim the registry makes.

    An `active` entry with NO `reachable_from` is counted in EVERY probe
    context so a missing field cannot hide the claim.

    `native_egress: true` entries are excluded here and returned by
    :func:`native_egress_pairs` instead — out of scope for a router probe, and
    reported as their own counted line rather than hidden.
    """
    return _active_pairs(registry, probe_contexts, native_egress=False)


def native_egress_pairs(registry: dict[str, object], probe_contexts: tuple[str, ...]) -> dict[str, list[str]]:
    """``{context: [entry_id, ...]}`` for the `native_egress: true` claims this
    check skips explicitly (not router-served, so no router probe measures them)."""
    return _active_pairs(registry, probe_contexts, native_egress=True)


def native_egress_line(result: _Result) -> str:
    """The counted line every summary carries when a native-egress pair was skipped."""
    skipped = result["native_egress_skipped"]
    if not skipped:
        return ""
    return (f"native_egress: {len(skipped)} skipped (not router-served): "
            f"{', '.join(sorted(skipped))}")


def read_lane(context: str, config: ProbeConfig, *, s3: _S3Reader | None = None) -> _LaneRecord | None:
    """One context's latest probe record, or ``None`` if it has never written.

    A read error other than "no such key" RAISES: "the bucket refused us" and
    "this lane has never run" are different facts, and returning None for both
    would report an IAM problem as a dead probe lane. Six instances in one week
    of a transport failure rendered as a definitive negative is why this is
    spelled out (2026-08-22 failure-class note).
    """
    if s3 is None:
        import boto3  # pyright: ignore[reportMissingTypeStubs]  # optional SDK stubs are not installed

        s3 = cast("_S3Reader", boto3.client("s3", region_name=config.region))  # pyright: ignore[reportUnknownMemberType]  # boto3 ships no stubs here
    key = f"{config.prefix}/hosts/{context}/latest.json"
    try:
        body = s3.get_object(Bucket=config.bucket, Key=key)["Body"].read()
    except Exception as e:  # noqa: BLE001 — narrowed immediately below
        if type(e).__name__ in ("NoSuchKey", "404") or "NoSuchKey" in str(e):
            return None
        raise CannotRun(
            f"could not read s3://{config.bucket}/{key}: {type(e).__name__}: {e}. "
            f"This is not evidence that the lane is dead — it is evidence this "
            f"check could not look."
        ) from e
    return cast(_LaneRecord, json.loads(body))


# ── evaluation ────────────────────────────────────────────────────────────────


def _lane_state(record: _LaneRecord | None, now: datetime, staleness: timedelta) -> tuple[str, str]:
    """``(state, detail)`` for one context's lane: `live`, `stale` or `no_lane`."""
    if record is None:
        return "no_lane", "no probe record has ever been written for this context"
    ran_at = record.get("ran_at")
    if not isinstance(ran_at, str):
        return "stale", f"record carries an unreadable ran_at ({ran_at!r})"
    try:
        timestamp = ran_at[:-1] + "+00:00" if ran_at.endswith("Z") else ran_at
        ts = datetime.fromisoformat(timestamp)
    except (TypeError, ValueError):
        return "stale", f"record carries an unreadable ran_at ({ran_at!r})"
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    age = now - ts
    if age > staleness:
        return "stale", (f"last probed {ts.isoformat()} — {age.days}d "
                         f"{age.seconds // 3600}h ago, past the "
                         f"{staleness} the lane's cadence allows")
    return "live", f"last probed {ts.isoformat()}"


def evaluate(registry: dict[str, object], lanes: Mapping[str, _LaneRecord | None], config: ProbeConfig,
             now: datetime | None = None) -> _Result:
    """The whole verdict, as data. Pure — every test asserts against this."""
    now = now or datetime.now(timezone.utc)
    probe_contexts = config.contexts
    pairs = declared_pairs(registry, probe_contexts)
    native_pairs = native_egress_pairs(registry, probe_contexts)
    chaos_ids = chaos_probe_ids(registry)

    cells: list[_Cell] = []
    lane_rows: list[_Lane] = []
    for ctx in probe_contexts:
        state, detail = _lane_state(lanes.get(ctx), now, config.staleness)
        lane_rows.append({
            "exec_context": ctx,
            "state": state,
            "detail": detail,
            "declared_pairs": len(pairs[ctx]),
            "native_egress_skipped": len(native_pairs[ctx]),
            "unarmed_reason": config.unarmed_lanes.get(ctx),
        })
        by_model: dict[str, _ProbeEntry] = {}
        chaos_by_model: dict[str, _ProbeEntry] = {}
        if state == "live":
            record = lanes[ctx] or cast(_LaneRecord, {})
            by_model = {e["model"]: e for e in record.get("entries") or []}
            chaos_by_model = {e["model"]: e for e in
                              (record.get("chaos_probe") or cast(_ProbeEntries, {})).get("entries") or []}
        for mid in pairs[ctx]:
            if state != "live":
                cells.append({"entry": mid, "exec_context": ctx,
                              "outcome": state, "verdict": None,
                              "detail": detail})
                continue
            if mid in chaos_ids:
                row = chaos_by_model.get(mid) or by_model.get(mid)
                if row is not None:
                    cells.append({
                        "entry": mid, "exec_context": ctx,
                        "outcome": ("chaos_serves" if row["verdict"] == "servable"
                                    else "fails_as_designed"),
                        "verdict": row["verdict"],
                        "detail": (row.get("detail") or "")[:300],
                    })
                    continue
            row = by_model.get(mid)
            if row is None:
                cells.append({"entry": mid, "exec_context": ctx,
                              "outcome": "unmeasured", "verdict": None,
                              "detail": ("the lane reported and this entry was "
                                         "not in what it reported")})
                continue
            verdict = row["verdict"]
            cells.append({
                "entry": mid, "exec_context": ctx,
                "outcome": ("serves" if verdict == "servable"
                            else "transient" if verdict in TRANSIENT_VERDICTS
                            else "cannot_serve"),
                "verdict": row["verdict"],
                "detail": (row.get("detail") or "")[:300],
            })

    measured_outcomes = ("serves", "transient", "cannot_serve") + CHAOS_OUTCOMES
    measured = [c for c in cells if c["outcome"] in measured_outcomes]
    false_claims = [c for c in cells if c["outcome"] == "cannot_serve"]
    transient = [c for c in cells if c["outcome"] == "transient"]
    unmeasured = [c for c in cells if c["outcome"] not in measured_outcomes]

    # Out of the population on purpose, and counted so the skip is seen.
    native_skipped = [f"{mid}@{ctx}" for ctx in probe_contexts for mid in native_pairs[ctx]]

    return {
        "schema_version": 1,
        "check_id": CHECK_ID,
        "evaluated_at": now.isoformat(),
        "probe_contexts": list(probe_contexts),
        "lanes": lane_rows,
        "cells": cells,
        "population_completeness": {
            "declared_pairs": len(cells),
            "measured_pairs": len(measured),
            "transparency_gap": len(unmeasured),
        },
        "false_active_claims": [f"{c['entry']}@{c['exec_context']}" for c in false_claims],
        "transient_pairs": [f"{c['entry']}@{c['exec_context']}" for c in transient],
        "chaos_serving_pairs": [f"{c['entry']}@{c['exec_context']}" for c in cells
                                if c["outcome"] == "chaos_serves"],
        "native_egress_skipped": native_skipped,
    }


def summarize(result: _Result) -> tuple[str, str]:
    """``(status, summary)``; the summary always ends with the native-egress
    skip count when any pair was skipped, whatever the status."""
    status, summary = _classify(result)
    line = native_egress_line(result)
    return status, (f"{summary} {line}." if line else summary)


def _classify(result: _Result) -> tuple[str, str]:
    pop = result["population_completeness"]
    false_claims = result["false_active_claims"]
    gap = pop["transparency_gap"]

    if pop["declared_pairs"] == 0:
        return "attention", (
            "0 declared (context, entry) pairs: the registry read found no "
            "`status: active` entry to measure, so nothing was checked. An empty "
            "population is not a pass."
        )
    chaos_serving = result.get("chaos_serving_pairs") or []
    if chaos_serving:
        return "error", (
            f"{len(chaos_serving)} `chaos_probe: true` pair(s) SERVED: "
            f"{', '.join(sorted(chaos_serving))}. The always-fail probe served unexpectedly. "
            f"{len(false_claims)} false `status: active` claim(s); {gap} pair(s) "
            f"unmeasured."
        )
    if false_claims:
        causes: dict[str, list[str]] = {}
        for cell in result["cells"]:
            if cell["outcome"] == "cannot_serve":
                causes.setdefault(cell["verdict"] or "unknown", []).append(
                    f"{cell['entry']}@{cell['exec_context']}")
        named = "; ".join(f"{v}: {', '.join(sorted(m))}"
                          for v, m in sorted(causes.items()))
        return "error", (
            f"{len(false_claims)} of {pop['declared_pairs']} declared "
            f"(context, entry) pairs are `status: active` and MEASURED NOT TO "
            f"SERVE — {named}. {gap} pair(s) unmeasured."
        )
    transient = result.get("transient_pairs") or []
    if gap or transient:
        dead = [lane["exec_context"] for lane in result["lanes"]
                if lane["state"] != "live"]
        parts = [f"no measured pair contradicts its `status: active` claim "
                 f"({pop['measured_pairs']}/{pop['declared_pairs']} measured)"]
        if transient:
            parts.append(f"{len(transient)} pair(s) TRANSIENTLY unavailable this "
                         f"cycle (rate limited / cooling down, not a false "
                         f"claim): {', '.join(sorted(transient))}")
        if gap:
            parts.append(f"{gap} pair(s) were NOT MEASURED — context(s) "
                         f"{', '.join(dead) or 'n/a'} reported nothing usable. "
                         f"`status: active` is unverified there, which is not "
                         f"the same as true.")
        return "attention", "; ".join(parts)
    return "ok", (
        f"all {pop['declared_pairs']} declared (context, entry) pairs were "
        f"measured this cycle and every one serves; transparency gap 0."
    )


def findings(result: _Result) -> list[dict[str, str]]:
    out = [
        {"key": f"{c['entry']}@{c['exec_context']}",
         "detail": f"`status: active` but {c['verdict']}: {c['detail']}"[:500]}
        for c in result["cells"] if c["outcome"] == "cannot_serve"
    ]
    out += [
        {"key": f"{c['entry']}@{c['exec_context']}",
         "detail": (f"`chaos_probe: true` but SERVED ({c['verdict']}): the "
                    f"always-fail seam is reachable by accident")[:500]}
        for c in result["cells"] if c["outcome"] == "chaos_serves"
    ]
    out += [
        {"key": f"{c['entry']}@{c['exec_context']}",
         "detail": (f"transient this cycle ({c['verdict']}), not a false "
                    f"`status: active` claim: {c['detail']}")[:500]}
        for c in result["cells"] if c["outcome"] == "transient"
    ]
    for lane in result["lanes"]:
        if lane["state"] == "live":
            continue
        reason = lane["unarmed_reason"]
        out.append({
            "key": f"lane:{lane['exec_context']}",
            "detail": (f"{lane['state']} — {lane['detail']}; "
                       f"{lane['declared_pairs']} declared pair(s) unmeasured"
                       + (f". Known: {reason}" if reason else ""))[:500],
        })
    out += [
        {"key": f"{c['entry']}@{c['exec_context']}",
         "detail": f"unmeasured — {c['detail']}"[:500]}
        for c in result["cells"] if c["outcome"] == "unmeasured"
    ]
    return out


# ── emission ──────────────────────────────────────────────────────────────────


def emit(result: _Result, status: str, summary: str, config: ProbeConfig) -> None:
    """Publish the shared check envelope while preserving the verdict on transport failure."""
    try:
        fleet_check_result.emit_result(  # pyright: ignore[reportUnknownMemberType]  # shared API uses unparameterized findings
            check_id=CHECK_ID,
            label=CHECK_LABEL,
            status=status,
            summary=summary,
            cadence_minutes=config.cadence_minutes,
            findings=findings(result),
            deep_link=f"s3://{config.bucket}/{config.prefix}/hosts/",
        )
    except ValueError:
        raise
    except Exception:
        logger.exception("REGISTRY_ACTIVE_REACHABILITY_ENVELOPE_FAILED")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, required=True, help="Model registry YAML")
    parser.add_argument(
        "--probe-config", type=Path, required=True,
        help=(
            "JSON with contexts, bucket, prefix, staleness_minutes, and cadence_minutes. "
            "Optional keys: unarmed_lanes (context to reason) and region."
        ),
    )
    parser.add_argument("--emit-check-result", action="store_true",
                        help="publish the fleet check envelope to S3")
    parser.add_argument("--json", action="store_true", help="print the full result")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    try:
        config = ProbeConfig.load(args.probe_config)
    except (OSError, TypeError, KeyError, ValueError) as e:
        print(f"COULD NOT RUN: invalid probe configuration: {e}", file=sys.stderr)
        return 2

    try:
        registry = load_registry(args.registry)
        lanes = {ctx: read_lane(ctx, config) for ctx in config.contexts}
    except CannotRun as e:
        print(f"COULD NOT RUN: {e}", file=sys.stderr)
        return 2

    result = evaluate(registry, lanes, config)
    status, summary = summarize(result)
    result["status"] = status
    result["summary"] = summary

    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        print(f"{status.upper()}: {summary}")
        if result["native_egress_skipped"]:
            print(f"  {native_egress_line(result)}")
        for finding in findings(result):
            print(f"  - {finding['key']}: {finding['detail']}")

    if args.emit_check_result:
        emit(result, status, summary, config)

    # 0 ok, 1 a finding. Never a third code for "found something specific" —
    # the envelope carries the detail and the exit code carries the gate.
    return 0 if status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
