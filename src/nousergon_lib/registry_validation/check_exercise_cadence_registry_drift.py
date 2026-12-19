"""Check that a producer cadence manifest agrees with its artifact registry."""

from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path
from typing import TypedDict, cast


class _Policy(TypedDict):
    declared_cadence: str
    cadence_to_symbol: dict[str, str]
    anchored_ids: list[str]


def read_declared_cadence(
    manifest_path: Path, today: datetime.date | None = None
) -> str:
    """Read a scalar cadence or select the latest effective history entry."""
    manifest = cast("dict[str, object]", json.loads(manifest_path.read_text()))
    value = manifest.get("exercise_cadence")

    if isinstance(value, str) and value.strip():
        return value.strip()

    if isinstance(value, list) and value:
        resolve_date = today or datetime.date.today()
        in_force: list[tuple[datetime.date, str]] = []
        # FAIL LOUD on a malformed entry rather than skipping it. A silent
        # `continue` here reproduces the exact bug this script exists to
        # catch: if the NEWEST entry were unparseable it would be dropped and
        # resolution would fall back to an older, wrong value with nothing
        # said. Every entry must parse or the whole declaration is drift.
        for index, entry in enumerate(cast("list[object]", value)):
            if not isinstance(entry, dict):
                raise ValueError(
                    f"{manifest_path} exercise_cadence[{index}] is "
                    f"{type(entry).__name__}, expected an object with "
                    f"'value' and 'effective_from'"
                )
            row = cast("dict[str, object]", entry)
            raw_value = row.get("value")
            raw_effective = row.get("effective_from")
            if not isinstance(raw_value, str) or not raw_value.strip():
                raise ValueError(
                    f"{manifest_path} exercise_cadence[{index}] has no usable "
                    f"'value' (got {raw_value!r})"
                )
            if not isinstance(raw_effective, str) or not raw_effective.strip():
                raise ValueError(
                    f"{manifest_path} exercise_cadence[{index}] "
                    f"({raw_value!r}) has no usable 'effective_from' "
                    f"(got {raw_effective!r})"
                )
            try:
                effective_from = datetime.date.fromisoformat(raw_effective.strip())
            except ValueError as exc:
                raise ValueError(
                    f"{manifest_path} exercise_cadence[{index}] "
                    f"({raw_value!r}) has an unparseable 'effective_from' "
                    f"{raw_effective!r}: {exc}"
                ) from exc
            if effective_from <= resolve_date:
                in_force.append((effective_from, raw_value.strip()))
        if in_force:
            # Latest effective_from <= today wins — ties (two entries
            # declared effective the same day) resolve to list order, which
            # is the manifest's own chronological append order.
            in_force.sort(key=lambda pair: pair[0])
            return in_force[-1][1]

    raise ValueError(
        f"{manifest_path} has no usable 'exercise_cadence' (got {value!r}) — "
        f"expected a non-empty string, or a dated-history list with at least "
        f"one entry whose effective_from is <= today"
    )


def check(
    live_cadence: str,
    declared_cadence: str,
    cadence_to_symbol: dict[str, str],
    registry_rows: list[dict[str, object]],
    anchored_ids: set[str],
) -> list[str]:
    """Return a list of failure strings; empty means agreement.

    Compare the effective producer cadence with the artifact registry declaration.
    """
    failures: list[str] = []

    if live_cadence not in cadence_to_symbol:
        failures.append(
            f"live exercise cadence = {live_cadence!r}, which is not a value this "
            f"registry knows how to map to a cadence symbol (known: "
            f"{sorted(cadence_to_symbol)})."
        )
        return failures

    if live_cadence != declared_cadence:
        expected_symbol = cadence_to_symbol[live_cadence]
        current_symbol = cadence_to_symbol[declared_cadence]
        failures.append(
            f"the exercise cadence manifest and ARTIFACT_REGISTRY.yaml disagree.\n"
            f"       effective cadence: {live_cadence!r}, registry cadence: {declared_cadence!r}\n"
            f"       {len(anchored_ids)} producer-anchored row(s) currently declare "
            f"{current_symbol!r} and would need {expected_symbol!r} if the manifest is correct."
        )
        return failures

    expected_symbol = cadence_to_symbol[declared_cadence]
    by_id = {row["artifact_id"]: row for row in registry_rows}
    wrong = sorted(
        aid
        for aid in anchored_ids
        if aid in by_id and by_id[aid].get("cadence") != expected_symbol
    )
    if wrong:
        failures.append(
            f"knob agrees ({live_cadence!r}) but {len(wrong)} producer-anchored "
            f"row(s) do not carry cadence: {expected_symbol}: {wrong}"
        )
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument(
        "--policy", required=True,
        help="JSON file with declared_cadence, cadence_to_symbol, and anchored_ids. Use - for stdin.",
    )
    parser.add_argument(
        "--cadence-manifest",
        type=Path,
        required=True,
        help="Path to the producer cadence manifest",
    )
    args = parser.parse_args(argv)

    import yaml

    if not args.cadence_manifest.is_file():
        print(
            f"❌ cadence manifest not found at {args.cadence_manifest} — cannot "
            f"compare. An unmeasurable check is a failure, not a pass.",
            file=sys.stderr,
        )
        return 1

    policy_json = sys.stdin.read() if args.policy == "-" else Path(args.policy).read_text()
    policy = cast(_Policy, json.loads(policy_json))
    registry = cast("dict[str, list[dict[str, object]]]", yaml.safe_load(args.registry.read_text()))
    rows = registry["artifacts"]
    anchored = set(policy["anchored_ids"])
    cadence_to_symbol = policy["cadence_to_symbol"]

    try:
        live = read_declared_cadence(args.cadence_manifest)
    except Exception as exc:  # noqa: BLE001 — any read failure is a hard fail
        print(
            f"❌ could not read the declared exercise cadence from "
            f"{args.cadence_manifest}: {exc}\n"
            f"   Treating an unreadable declaration as DRIFT, not as agreement.",
            file=sys.stderr,
        )
        return 1

    failures = check(
        live_cadence=live,
        declared_cadence=policy["declared_cadence"],
        cadence_to_symbol=cadence_to_symbol,
        registry_rows=rows,
        anchored_ids=anchored,
    )
    if failures:
        for failure in failures:
            print(f"❌ exercise-cadence registry drift:\n   {failure}", file=sys.stderr)
        return 1

    print(
        f"✅ exercise cadence {live!r} agrees with ARTIFACT_REGISTRY.yaml "
        f"(cadence: {cadence_to_symbol[live]} on "
        f"{len(anchored)} producer-anchored rows)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
