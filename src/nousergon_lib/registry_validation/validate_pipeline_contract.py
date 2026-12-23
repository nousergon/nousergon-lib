"""Check pipeline boundary schemas, producer and consumer fields, and artifact references."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import NoReturn, cast

import yaml
from typing_extensions import TypeGuard

ALLOWED_FAIL_POSTURE = frozenset({"fail_soft", "fail_loud"})
REQUIRED_BOUNDARY_KEYS = frozenset(
    {
        "boundary_id",
        "producer_stage",
        "producer_repo",
        "artifact_id",
        "required_top_level_fields",
        "required_per_item_fields",
        "per_item_collections",
        "consumers",
    }
)


def _fail(msg: str) -> NoReturn:
    print(f"❌ PIPELINE_CONTRACT.yaml validation failure:\n   {msg}", file=sys.stderr)
    sys.exit(1)


def _is_list(value: object) -> TypeGuard[list[object]]:
    """``isinstance(value, list)``, typed for parsed YAML (elements unchecked)."""
    return isinstance(value, list)


def _is_mapping(value: object) -> TypeGuard[dict[str, object]]:
    """``isinstance(value, dict)``, typed for a parsed YAML mapping (string keys)."""
    return isinstance(value, dict)


def _str_list(value: object, where: str, *, allow_empty: bool = False) -> list[str]:
    if not _is_list(value) or (not value and not allow_empty):
        _fail(f"{where} must be a non-empty list (got {value!r})")
    strs: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            _fail(f"{where} entries must be non-empty strings (got {item!r})")
        strs.append(item)
    return strs


def _load_registry_artifact_ids(registry_path: Path) -> set[object]:
    if not registry_path.exists():
        _fail(f"ARTIFACT_REGISTRY.yaml not found at {registry_path} (needed for artifact_id cross-check)")
    # YAML boundary: the registry is a mapping whose ``artifacts`` is a list of
    # entries. Unchecked on purpose, exactly as before: a malformed registry
    # still raises here rather than validating against an empty id set.
    data = cast("dict[str, object]", yaml.safe_load(registry_path.read_text()) or {})
    entries = cast("Iterable[object]", data.get("artifacts", []))
    return {e["artifact_id"] for e in entries if _is_mapping(e) and "artifact_id" in e}


def _validate_boundary(b: object, index: int, registry_ids: set[object]) -> str:
    if not _is_mapping(b):
        _fail(f"boundaries[{index}] is not a mapping (got {type(b).__name__})")

    missing = REQUIRED_BOUNDARY_KEYS - b.keys()
    if missing:
        _fail(
            f"boundaries[{index}] (id={b.get('boundary_id', '<unknown>')}) "
            f"missing required keys: {sorted(missing)}"
        )

    bid = b["boundary_id"]
    if not isinstance(bid, str) or not bid:
        _fail(f"boundaries[{index}].boundary_id must be a non-empty string")

    if b["artifact_id"] not in registry_ids:
        _fail(
            f"boundaries[{index}] (id={bid}) artifact_id={b['artifact_id']!r} is not "
            f"declared in ARTIFACT_REGISTRY.yaml — the production-coverage axis must "
            f"reference a real registered artifact (dangling reference)."
        )

    top = set(_str_list(b["required_top_level_fields"], f"boundaries[{index}].required_top_level_fields"))
    # Flat artifacts have no
    # per-item collections — empty lists are valid there; top-level fields
    # remain mandatory for every boundary.
    per_item = set(_str_list(b["required_per_item_fields"], f"boundaries[{index}].required_per_item_fields", allow_empty=True))
    collections = _str_list(b["per_item_collections"], f"boundaries[{index}].per_item_collections", allow_empty=True)
    for coll in collections:
        if coll not in top:
            _fail(
                f"boundaries[{index}] (id={bid}) per_item_collections entry {coll!r} "
                f"is not in required_top_level_fields"
            )

    declared = top | per_item
    consumers = b["consumers"]
    if not _is_list(consumers) or not consumers:
        _fail(f"boundaries[{index}] (id={bid}) consumers must be a non-empty list")
    consumed: set[str] = set()
    for j, c in enumerate(consumers):
        if not _is_mapping(c):
            _fail(f"boundaries[{index}].consumers[{j}] is not a mapping")
        if not isinstance(c.get("repo"), str) or not c["repo"]:
            _fail(f"boundaries[{index}].consumers[{j}] missing repo")
        reads = _str_list(c.get("reads"), f"boundaries[{index}].consumers[{j}].reads")
        posture = c.get("fail_posture")
        if posture not in ALLOWED_FAIL_POSTURE:
            _fail(
                f"boundaries[{index}].consumers[{j}] (repo={c['repo']}) fail_posture="
                f"{posture!r} not in {sorted(ALLOWED_FAIL_POSTURE)}"
            )
        undeclared = set(reads) - declared
        if undeclared:
            _fail(
                f"boundaries[{index}].consumers[{j}] (repo={c['repo']}) reads field(s) "
                f"the contract does not declare: {sorted(undeclared)}. Add them to "
                f"required_top_level_fields / required_per_item_fields, or fix the consumer list."
            )
        consumed |= set(reads)

    # ── Invariant #8: symmetric field parity ────────────────────
    # Every top-level field the producer emits must be accounted for: read by a
    # consumer, structurally consumed as a per-item collection, or explicitly
    # tagged producer-only.
    producer_only = set(
        _str_list(
            b.get("producer_only_fields", []),
            f"boundaries[{index}].producer_only_fields",
            allow_empty=True,
        )
    )
    not_top = producer_only - top
    if not_top:
        _fail(
            f"boundaries[{index}] (id={bid}) producer_only_fields contains field(s) "
            f"not in required_top_level_fields: {sorted(not_top)}. Only a declared "
            f"top-level field can be tagged producer-only."
        )
    contradiction = producer_only & consumed
    if contradiction:
        _fail(
            f"boundaries[{index}] (id={bid}) field(s) are BOTH consumed and tagged "
            f"producer_only: {sorted(contradiction)}. A field is either read by a "
            f"consumer or intentionally unconsumed — remove it from one side."
        )
    accounted = consumed | set(collections) | producer_only
    orphans = top - accounted
    if orphans:
        _fail(
            f"boundaries[{index}] (id={bid}) producer emits top-level field(s) that no "
            f"consumer reads and that are not tagged producer-only: {sorted(orphans)}. "
            f"Either wire a consumer that reads them, or add them to "
            f"producer_only_fields to acknowledge the write has no cross-repo reader."
        )
    return bid


def validate(path: Path, registry_path: Path) -> int:
    if not path.exists():
        _fail(f"contract not found at {path}")
    data: object = yaml.safe_load(path.read_text())
    if not _is_mapping(data):
        _fail("top-level YAML is not a mapping")
    if "schema_version" not in data:
        _fail("missing top-level 'schema_version'")
    boundaries = data.get("boundaries")
    if not _is_list(boundaries) or not boundaries:
        _fail("'boundaries' must be a non-empty list")

    registry_ids = _load_registry_artifact_ids(registry_path)
    ids = [_validate_boundary(b, i, registry_ids) for i, b in enumerate(boundaries)]
    if len(ids) != len(set(ids)):
        dupes = sorted({x for x in ids if ids.count(x) > 1})
        _fail(f"duplicate boundary_id(s): {dupes}")

    print(f"✅ PIPELINE_CONTRACT.yaml validated: {len(boundaries)} boundaries (artifact_ids ∈ ARTIFACT_REGISTRY)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--contract", type=Path, required=True, help="Pipeline contract YAML")
    parser.add_argument("--registry", type=Path, required=True, help="Artifact registry YAML")
    args = parser.parse_args(argv)
    return validate(args.contract, args.registry)


if __name__ == "__main__":
    sys.exit(main())
