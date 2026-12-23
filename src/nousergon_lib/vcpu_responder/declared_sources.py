"""Assemble the responder's two declared inputs from the files that own them.

The vCPU responder decides against two lists: the instance-type allow-list and
the never-stop instance ids. Both are already declared elsewhere, so retyping
either into the function's configuration would make a copy that drifts. This
CLI derives them at deploy time from the declaring files, and the deploy
injects the result as ``DECLARED_INSTANCE_TYPES`` and ``PROTECTED_INSTANCE_IDS``.

* The **allow-list** is the union of every ``--allowlist`` JSON file's
  ``instance_types`` list and every ``ec2:InstanceType`` condition value in the
  IAM policy documents found under each ``--policies-dir``
  (``<dir>/<sub><suffix>/<policy-file>``).
* The **protected ids** are every ``instance_id`` value, at any depth, in each
  ``--protected`` JSON file.

FAIL CLOSED, in both directions. A missing or short allow-list read narrows the
allow-list, which turns legitimate instances into stop candidates. A missing
protected source drops a box from the never-stop set. Either raises
:class:`SourceUnreadable`, and the CLI exits 1 with the reason on stderr, so the
deploy stops instead of shipping a partial reading.

Usage::

    python -m nousergon_lib.vcpu_responder.declared_sources types \\
        --allowlist launchers.json --policies-dir checkout/lambdas \\
        --policy-suffix=-dispatcher --min-policies 10
    python -m nousergon_lib.vcpu_responder.declared_sources protected \\
        --protected targets-a.json --protected targets-b.json
    python -m nousergon_lib.vcpu_responder.declared_sources report ...   # both, with provenance, as JSON

``types`` and ``protected`` print a comma-joined list; ``report`` prints JSON.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast

_INSTANCE_ID_RE = re.compile(r"^i-[0-9a-f]{8,17}$")
_TYPE_RE = re.compile(r"^[a-z0-9]+\.[a-z0-9]+$")

DEFAULT_POLICY_FILE = "iam-policy.json"


class SourceUnreadable(RuntimeError):
    """A declared source could not be read. Never downgraded to a warning."""


def _load_json(path: Path) -> object:
    if not path.is_file():
        raise SourceUnreadable(f"{path} is absent")
    try:
        return cast(object, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SourceUnreadable(f"{path}: unreadable ({type(exc).__name__})") from None


# ── the allow-list union ────────────────────────────────────────────────────


def types_from_policy(doc: object) -> set[str]:
    """Every ``ec2:InstanceType`` condition value in one IAM policy document.

    Case-insensitive on the condition KEY, because IAM is: a case-sensitive read
    would return an empty set for a policy that does constrain types. A single
    statement (not wrapped in a list) and a scalar value are both accepted, as
    IAM accepts them.
    """
    out: set[str] = set()
    if not isinstance(doc, dict):
        return out
    raw = cast(dict[str, object], doc).get("Statement")
    statements: list[object] = (
        [raw] if isinstance(raw, dict) else cast(list[object], raw) if isinstance(raw, list) else []
    )
    for stmt in statements:
        if not isinstance(stmt, dict):
            continue
        condition = cast(dict[str, object], stmt).get("Condition")
        if not isinstance(condition, dict):
            continue
        for kv in cast(dict[str, object], condition).values():
            if not isinstance(kv, dict):
                continue
            for key, val in cast(dict[str, object], kv).items():
                if key.lower() != "ec2:instancetype":
                    continue
                values = cast(list[object], val) if isinstance(val, list) else [val]
                out.update(str(v) for v in values)
    return out


def _allowlist_file(path: Path) -> list[str]:
    doc = _load_json(path)
    raw = cast(dict[str, object], doc).get("instance_types") if isinstance(doc, dict) else None
    declared = [str(t) for t in cast(list[object], raw)] if isinstance(raw, list) else []
    if not declared:
        raise SourceUnreadable(
            f"{path} declares no `instance_types` — an empty allow-list is not a narrow one, "
            "it makes every instance a stop candidate"
        )
    return declared


def _policies_under(base: Path, suffix: str, policy_file: str) -> dict[str, object]:
    if not base.is_dir():
        raise SourceUnreadable(f"{base} is not a directory")
    out: dict[str, object] = {}
    for sub in sorted(base.iterdir()):
        if not sub.is_dir() or not sub.name.endswith(suffix):
            continue
        policy = sub / policy_file
        if policy.is_file():
            out[str(sub)] = _load_json(policy)
    return out


def instance_type_allowlist(
    allowlists: Sequence[Path],
    policies_dirs: Sequence[Path] = (),
    *,
    policy_suffix: str = "",
    policy_file: str = DEFAULT_POLICY_FILE,
    min_policies: int = 0,
) -> tuple[list[str], dict[str, list[str]]]:
    """The union of every declared instance-type allow-list: (sorted union, {source: sorted types})."""
    if not allowlists:
        raise SourceUnreadable("no --allowlist given; refusing to assemble an allow-list from nothing")
    provenance: dict[str, list[str]] = {}
    union: set[str] = set()
    for path in allowlists:
        declared = _allowlist_file(path)
        provenance[path.name] = sorted(declared)
        union.update(declared)

    if policies_dirs:
        policies: dict[str, object] = {}
        for base in policies_dirs:
            policies.update(_policies_under(base, policy_suffix, policy_file))
        floor = max(min_policies, 1)
        if len(policies) < floor:
            raise SourceUnreadable(
                f"read only {len(policies)} policy document(s) under "
                f"{', '.join(str(p) for p in policies_dirs)}; the floor is {floor}. A short read "
                "narrows the allow-list, which is the dangerous direction."
            )
        for name, doc in sorted(policies.items()):
            # A policy with no type condition is recorded as [] rather than
            # skipped, so a condition that DISAPPEARS shows in the provenance.
            types = types_from_policy(doc)
            provenance[name] = sorted(types)
            union.update(types)

    bad = sorted(t for t in union if not _TYPE_RE.fullmatch(t))
    if bad:
        raise SourceUnreadable(f"{len(bad)} value(s) are not EC2 instance types")
    return sorted(union), provenance


# ── the protected instance ids ──────────────────────────────────────────────


def _ids_in(obj: object, out: set[str]) -> None:
    """Every ``instance_id`` value anywhere in a declaration document.

    Keyed on the FIELD rather than the shape, so a new declaration file nests
    its ids wherever it likes.
    """
    if isinstance(obj, dict):
        for key, val in cast(dict[str, object], obj).items():
            if key == "instance_id" and isinstance(val, str):
                out.add(val)
            else:
                _ids_in(val, out)
    elif isinstance(obj, list):
        for item in cast(list[object], obj):
            _ids_in(item, out)


def protected_instance_ids(sources: Sequence[Path]) -> tuple[list[str], dict[str, list[str]]]:
    """Every declared never-stop id: (sorted ids, {source: sorted ids})."""
    if not sources:
        raise SourceUnreadable("no --protected given; refusing to assemble an empty never-stop set")
    provenance: dict[str, list[str]] = {}
    found: set[str] = set()
    for path in sources:
        here: set[str] = set()
        _ids_in(_load_json(path), here)
        if not here:
            raise SourceUnreadable(
                f"{path} declares no `instance_id` — the file moved or its shape changed, "
                "and a silent empty read here removes protection"
            )
        provenance[path.name] = sorted(here)
        found |= here
    bad = sorted(i for i in found if not _INSTANCE_ID_RE.fullmatch(i))
    if bad:
        raise SourceUnreadable(f"{len(bad)} value(s) are not EC2 instance ids")
    return sorted(found), provenance


# ── CLI ─────────────────────────────────────────────────────────────────────


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python -m nousergon_lib.vcpu_responder.declared_sources",
        description="Derive the vCPU responder's allow-list and protected ids from their declaring files.",
    )
    ap.add_argument("what", choices=("types", "protected", "report"))
    ap.add_argument(
        "--allowlist",
        type=Path,
        action="append",
        default=[],
        help="JSON file with an `instance_types` list (repeatable)",
    )
    ap.add_argument(
        "--policies-dir",
        type=Path,
        action="append",
        default=[],
        help="directory whose subdirectories hold IAM policy documents (repeatable)",
    )
    ap.add_argument(
        "--policy-suffix",
        default="",
        help="only subdirectories whose name ends with this (write --policy-suffix=-x for a leading dash)",
    )
    ap.add_argument("--policy-file", default=DEFAULT_POLICY_FILE, help="policy file name in each subdirectory")
    ap.add_argument(
        "--min-policies",
        type=int,
        default=None,
        help="fewer policy documents than this is a broken source; required with --policies-dir",
    )
    ap.add_argument(
        "--protected",
        type=Path,
        action="append",
        default=[],
        help="JSON file declaring `instance_id` values never to stop (repeatable)",
    )
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.policies_dir and args.min_policies is None:
        parser.error("--min-policies is required with --policies-dir: the floor is what catches a short read")
    what = cast(str, args.what)

    def types() -> tuple[list[str], dict[str, list[str]]]:
        return instance_type_allowlist(
            cast(list[Path], args.allowlist),
            cast(list[Path], args.policies_dir),
            policy_suffix=cast(str, args.policy_suffix),
            policy_file=cast(str, args.policy_file),
            min_policies=cast("int | None", args.min_policies) or 0,
        )

    def protected() -> tuple[list[str], dict[str, list[str]]]:
        return protected_instance_ids(cast(list[Path], args.protected))

    try:
        if what == "types":
            print(",".join(types()[0]))
        elif what == "protected":
            print(",".join(protected()[0]))
        else:
            tlist, tprov = types()
            ids, iprov = protected()
            print(
                json.dumps(
                    {
                        "instance_types": tlist,
                        "instance_types_provenance": tprov,
                        "protected_instance_ids": ids,
                        "protected_instance_ids_provenance": iprov,
                    },
                    indent=2,
                )
            )
    except SourceUnreadable as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
