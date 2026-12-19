"""Check rollout observations, artifact references, and freshness coverage."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

import yaml

ALLOWED_PHASES = frozenset({"substrate", "observe", "cutover", "promoted"})
ALLOWED_STATES = frozenset({"always-on", "gated-on", "gated-off"})
ALLOWED_VERIFICATION = frozenset(
    {
        "verified",
        "audit-found-needs-curation",
        # In-flight lifecycle states (added 2026-05-31): code/cutover has
        # shipped this session but the confirming measurement is owed.
        # `shipped_observe` — producer merged + running in observe mode,
        # numbers pending. `live_pending` — consumer cutover engaged live,
        # first-run verification owed (the owing ROADMAP id lives in
        # `roadmap_ref`, not baked into the status value).
        "shipped_observe",
        "live_pending",
    }
)
SENTINEL_FLIP_DATES = frozenset({"condition-gated", "TBD"})

REQUIRED_KEYS = frozenset(
    {
        "observation_id",
        "producer_repo",
        "producer_artifact",
        "phase",
        "state",
        "flag",
        "cutover_gate",
        "earliest_flip_date",
        "roadmap_ref",
        "evidence",
    }
)

# ISO date YYYY-MM-DD.
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _fail(msg: str) -> None:
    print(
        f"❌ OBSERVATION_REGISTRY.yaml validation failure:\n   {msg}",
        file=sys.stderr,
    )
    sys.exit(1)


def _apply_defaults(entry: dict, defaults: dict) -> dict:
    merged = dict(defaults)
    merged.update(entry)
    return merged


def _validate_entry(entry: Any, index: int, known_artifact_ids: set[str] | None) -> str:
    if not isinstance(entry, dict):
        _fail(
            f"observations[{index}] is not a mapping "
            f"(got {type(entry).__name__})"
        )

    missing = REQUIRED_KEYS - entry.keys()
    if missing:
        _fail(
            f"observations[{index}] (id={entry.get('observation_id', '<unknown>')}) "
            f"is missing required keys: {sorted(missing)}"
        )

    oid = entry["observation_id"]
    if not isinstance(oid, str) or not oid:
        _fail(
            f"observations[{index}].observation_id must be a non-empty string"
        )

    phase = entry["phase"]
    if phase not in ALLOWED_PHASES:
        _fail(
            f"observations[{index}] (id={oid}) phase={phase!r} not in "
            f"{sorted(ALLOWED_PHASES)}"
        )

    state = entry["state"]
    if state not in ALLOWED_STATES:
        _fail(
            f"observations[{index}] (id={oid}) state={state!r} not in "
            f"{sorted(ALLOWED_STATES)}"
        )

    cutover_gate = entry["cutover_gate"]
    if not isinstance(cutover_gate, str) or not cutover_gate.strip():
        _fail(
            f"observations[{index}] (id={oid}) cutover_gate must be a "
            f"non-empty string"
        )

    # gated-off MUST have a real gate (we already enforced non-empty
    # above; this is a finer assertion: gated-off entries cannot use
    # an empty-feeling placeholder like ``-`` or ``n/a``).
    if state == "gated-off":
        gate_normalized = cutover_gate.strip().lower()
        if gate_normalized in {"-", "n/a", "na", "tbd", "none"}:
            _fail(
                f"observations[{index}] (id={oid}) state=gated-off but "
                f"cutover_gate is a placeholder ({cutover_gate!r}). A "
                f"gated-off entry with no real gate is itself an audit "
                f"finding."
            )

    flip_date = entry["earliest_flip_date"]
    if isinstance(flip_date, str):
        if flip_date in SENTINEL_FLIP_DATES:
            pass
        elif _ISO_DATE_RE.match(flip_date):
            pass
        else:
            _fail(
                f"observations[{index}] (id={oid}) earliest_flip_date="
                f"{flip_date!r} must be ISO date (YYYY-MM-DD) or one of "
                f"{sorted(SENTINEL_FLIP_DATES)}"
            )
    else:
        # PyYAML auto-converts unquoted ISO dates to datetime.date.
        try:
            import datetime as _dt
            if not isinstance(flip_date, _dt.date):
                _fail(
                    f"observations[{index}] (id={oid}) earliest_flip_date "
                    f"must be a string or ISO date (got "
                    f"{type(flip_date).__name__})"
                )
        except ImportError:  # pragma: no cover
            _fail(
                f"observations[{index}] (id={oid}) earliest_flip_date "
                f"type={type(flip_date).__name__} unexpected"
            )

    roadmap_ref = entry["roadmap_ref"]
    if not isinstance(roadmap_ref, str) or not roadmap_ref.strip():
        _fail(
            f"observations[{index}] (id={oid}) roadmap_ref must be a "
            f"non-empty string (L-number, doc path, or 'memory-only')"
        )

    evidence = entry["evidence"]
    if not isinstance(evidence, list):
        _fail(
            f"observations[{index}] (id={oid}) evidence must be a list "
            f"(got {type(evidence).__name__})"
        )
    # Empty evidence list is allowed for entries that are pure
    # memory-only references with no current code wiring (the
    # roadmap_ref is the sole pointer in that case).
    for j, ev in enumerate(evidence):
        if not isinstance(ev, str) or not ev.strip():
            _fail(
                f"observations[{index}] (id={oid}) evidence[{j}] must be "
                f"a non-empty string"
            )

    composes_with = entry.get("composes_with")
    if composes_with is not None:
        if not isinstance(composes_with, list):
            _fail(
                f"observations[{index}] (id={oid}) composes_with must be "
                f"a list when present (got {type(composes_with).__name__})"
            )
        for j, ref in enumerate(composes_with):
            if not isinstance(ref, str) or not ref.strip():
                _fail(
                    f"observations[{index}] (id={oid}) composes_with[{j}] "
                    f"must be a non-empty string"
                )

    verification = entry.get("verification_status")
    if verification is not None and verification not in ALLOWED_VERIFICATION:
        _fail(
            f"observations[{index}] (id={oid}) verification_status="
            f"{verification!r} not in {sorted(ALLOWED_VERIFICATION)}"
        )

    return oid


def _load_artifact_ids(artifact_registry: Path | None) -> set[str] | None:
    """Optionally read the sibling ARTIFACT_REGISTRY.yaml so
    cross-registry ``composes_with`` references resolve. None means
    cross-validation is skipped (e.g. running in isolation against a
    temp fixture)."""
    if artifact_registry is None or not artifact_registry.exists():
        return None
    try:
        data = yaml.safe_load(artifact_registry.read_text())
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    artifacts = data.get("artifacts", [])
    if not isinstance(artifacts, list):
        return None
    return {
        a["artifact_id"]
        for a in artifacts
        if isinstance(a, dict) and isinstance(a.get("artifact_id"), str)
    }


_STATES_REQUIRING_FRESHNESS_COVERAGE = frozenset({"always-on", "gated-on"})


def _validate_freshness_cross_link(
    observations: list[dict],
    artifact_ids: set[str] | None,
    freshness_prefix: str,
) -> None:
    """Require a freshness registry link for active producers under the monitored prefix."""
    if artifact_ids is None:
        return
    for index, entry in enumerate(observations):
        oid = entry.get("observation_id", "<unknown>")
        state = entry.get("state")
        if state not in _STATES_REQUIRING_FRESHNESS_COVERAGE:
            continue
        producer = entry.get("producer_artifact", "")
        if not isinstance(producer, str) or not producer.startswith(freshness_prefix):
            continue
        composes = entry.get("composes_with") or []
        if not isinstance(composes, list):
            continue  # already failed earlier in _validate_entry
        resolved_in_artifact_registry = [
            ref for ref in composes if ref in artifact_ids
        ]
        if not resolved_in_artifact_registry:
            _fail(
                f"observations[{index}] (id={oid}) state={state!r} with "
                f"producer_artifact in {freshness_prefix!r} bucket "
                f"MUST carry at least one composes_with ref that resolves "
                f"to an artifact_id in ARTIFACT_REGISTRY.yaml. Current "
                f"composes_with: {composes!r}. Either (a) add a freshness "
                f"entry to ARTIFACT_REGISTRY.yaml and link it here, or "
                f"(b) flip state to gated-off if the producer isn't "
                f"expected to land yet."
            )


def _audit_failure_surface(observations: list[dict]) -> None:
    """Report missing or non-actionable failure surfaces on always-on entries."""
    missing: list[str] = []
    debt: list[str] = []
    for entry in observations:
        if entry.get("state") != "always-on":
            continue
        oid = entry.get("observation_id", "<unknown>")
        fs = entry.get("failure_surface")
        if not isinstance(fs, str) or not fs.strip():
            missing.append(oid)
        elif fs.strip().startswith("owed:") or "WARN log" in fs:
            debt.append(oid)
    if missing or debt:
        print(
            "⚠️  OBSERVATION_REGISTRY.yaml failure surface audit (non-fatal):\n"
            f"   always-on rows MISSING failure_surface ({len(missing)}): "
            f"{sorted(missing)}\n"
            f"   always-on rows whose failure_surface is incomplete "
            f"(owed/WARN-log, {len(debt)}): {sorted(debt)}\n"
            "   Convert each to `raises` or an alarmed surface with a "
            "consumer; enforcement flips to hard-fail when this list is empty.",
            file=sys.stderr,
        )


def _validate_cross_registry_refs(
    observations: list[dict],
    observation_ids: set[str],
    artifact_ids: set[str] | None,
) -> None:
    """Validate every ``composes_with`` entry points at either a known
    observation_id or a known artifact_id (when the sibling registry is
    co-located). Unresolvable refs fail the build."""
    if artifact_ids is None:
        # Sibling registry not available — skip cross-validation. The
        # standalone unit tests exercise this path explicitly.
        return
    known = observation_ids | artifact_ids
    for index, entry in enumerate(observations):
        oid = entry.get("observation_id", "<unknown>")
        for ref in entry.get("composes_with", []) or []:
            if ref not in known:
                _fail(
                    f"observations[{index}] (id={oid}) composes_with "
                    f"references unknown id {ref!r} (not in this "
                    f"registry and not in ARTIFACT_REGISTRY.yaml)"
                )


def validate(
    path: Path,
    artifact_registry: Path | None = None,
    *,
    freshness_prefix: str,
) -> int:
    if not path.exists():
        _fail(f"registry file not found at {path}")

    try:
        data = yaml.safe_load(path.read_text())
    except yaml.YAMLError as e:
        _fail(f"YAML parse error: {e}")

    if not isinstance(data, dict):
        _fail(
            f"top-level YAML must be a mapping (got {type(data).__name__})"
        )

    if data.get("schema_version") != 1:
        _fail(
            f"unsupported schema_version (got {data.get('schema_version')!r}, "
            f"expected 1)"
        )

    observations = data.get("observations")
    if not isinstance(observations, list) or not observations:
        _fail("'observations' must be a non-empty list")

    defaults = data.get("defaults", {}) or {}
    if not isinstance(defaults, dict):
        _fail("'defaults' must be a mapping when present")

    artifact_ids = _load_artifact_ids(artifact_registry)

    merged: list[dict] = []
    seen_ids: set[str] = set()
    duplicates: set[str] = set()
    for i, entry in enumerate(observations):
        merged_entry = _apply_defaults(entry, defaults) if isinstance(entry, dict) else entry
        oid = _validate_entry(merged_entry, i, artifact_ids)
        if oid in seen_ids:
            duplicates.add(oid)
        seen_ids.add(oid)
        merged.append(merged_entry)

    if duplicates:
        _fail(f"duplicate observation_id(s): {sorted(duplicates)}")

    _validate_cross_registry_refs(merged, seen_ids, artifact_ids)
    _validate_freshness_cross_link(merged, artifact_ids, freshness_prefix)
    _audit_failure_surface(merged)

    artifact_id_count = len(artifact_ids) if artifact_ids is not None else "skipped"
    print(
        f"✅ OBSERVATION_REGISTRY.yaml validated: "
        f"{len(observations)} observations "
        f"(cross-validation against ARTIFACT_REGISTRY.yaml: "
        f"{artifact_id_count})"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, required=True, help="Observation registry YAML")
    parser.add_argument("--artifact-registry", type=Path, help="Artifact registry YAML for cross-validation")
    parser.add_argument("--freshness-prefix", required=True, help="Monitored artifact URI prefix")
    args = parser.parse_args(argv)
    artifact_registry = args.artifact_registry
    if artifact_registry and not artifact_registry.exists():
        artifact_registry = None
    return validate(args.registry, artifact_registry, freshness_prefix=args.freshness_prefix)


if __name__ == "__main__":
    sys.exit(main())
