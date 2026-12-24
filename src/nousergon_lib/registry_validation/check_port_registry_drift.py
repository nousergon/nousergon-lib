"""Compare registered ports with a shell watchdog and systemd resource budget."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import NoReturn, TypedDict, cast

import yaml
from typing_extensions import NotRequired


def _fail(msg: str) -> None:
    print(f"❌ port-registry / box_health.sh drift:\n   {msg}", file=sys.stderr)
    sys.exit(1)


def _cannot_measure(msg: str) -> NoReturn:
    """Exit when one or more required comparison inputs cannot be read."""
    print(
        f"⚠️  port-registry check COULD NOT MEASURE (no comparison was performed):"
        f"\n   {msg}",
        file=sys.stderr,
    )
    sys.exit(2)


class _PortRow(TypedDict):
    """The row fields this check reads from ``PORT_REGISTRY.yaml``."""

    service: str
    port: int
    status: NotRequired[str]
    owner_repo: NotRequired[str]


def _load_registry(path: Path) -> list[_PortRow]:
    data: object = yaml.safe_load(path.read_text())
    rows = cast("dict[str, object]", data).get("services") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        _cannot_measure(f"{path} has no non-empty `services:` list this parser can read.")
    for row in cast("list[object]", rows):
        if not isinstance(row, dict) or "service" not in row or "port" not in row:
            _cannot_measure(f"{path} contains a service row without a service or port.")
    return cast("list[_PortRow]", rows)


def _parse_box_health_arrays(text: str) -> tuple[list[str], list[str]]:
    # Arrays inside shell conditionals may be indented.
    services_match = re.search(r"^[ \t]*SERVICES=\(([^)]*)\)", text, re.M)
    ports_match = re.search(r"^[ \t]*PORTS=\(([^)]*)\)", text, re.M)
    if not services_match or not ports_match:
        missing = ", ".join(
            name
            for name, m in (("SERVICES", services_match), ("PORTS", ports_match))
            if not m
        )
        _cannot_measure(
            f"box_health.sh declares no {missing} array this parser can read. "
            f"Nothing was compared against PORT_REGISTRY.yaml — this is a "
            f"parser/source mismatch, not evidence that the ports agree or "
            f"disagree."
        )
    return services_match.group(1).split(), ports_match.group(1).split()


def _load_budget_services(path: Path) -> dict[str, str]:
    """`budget.yaml`'s port-bearing units as {unit: port}, skipping `port: none`.

    Units come from `services:` and from `release_capped:`, whose rows a pinned
    release's own unit file caps. A `release_capped` row is a budgeted unit like
    any other, so one that declares a `port:` is compared too; one without a
    port (a unit with no socket, or a legacy unit awaiting its switch-off) is
    not a port claim and is skipped.

    `port: none` is budget.yaml's explicit opt-out for a service with no
    listening socket; it is a declared value there, so it is not a gap here
    either. A service that omits `port:` entirely already fails
    `generate-box-manifest.py`, which refuses to render rather than monitor one
    fewer port — so this parser does not need to re-litigate that case.
    """
    data: object = yaml.safe_load(path.read_text())
    declared = cast("dict[str, object]", data).get("services") if isinstance(data, dict) else None
    if not isinstance(declared, list):
        _cannot_measure(
            f"{path} has no `services:` list this parser can read. Nothing was "
            f"compared against PORT_REGISTRY.yaml."
        )
    capped = cast("dict[str, object]", data).get("release_capped")
    rows = list(cast("list[object]", declared))
    if isinstance(capped, list):
        rows += [r for r in cast("list[object]", capped) if isinstance(r, dict) and "port" in r]
    out: dict[str, str] = {}
    for raw_svc in rows:
        if not isinstance(raw_svc, dict) or "unit" not in raw_svc:
            continue
        svc = cast("dict[str, object]", raw_svc)
        port = svc.get("port")
        if port is None or str(port) == "none":
            continue
        unit = str(svc["unit"])
        port_text = str(port)
        if unit in out and out[unit] != port_text:
            _fail(f"budget.yaml declares conflicting ports for {unit!r}: {out[unit]} and {port_text}.")
        out[unit] = port_text
    if not out:
        _cannot_measure(
            f"{path} declared no port-bearing services — a comparison against "
            f"an empty set would pass vacuously."
        )
    return out


def _check_budget_agreement(
    registry_services: list[_PortRow], budget_services: dict[str, str]
) -> None:
    """Invariant 3 — see the module docstring."""
    active = {
        str(e["service"]): str(e["port"])
        for e in registry_services
        if e.get("status") == "active" and e.get("service") != "n/a"
    }

    for unit, port in sorted(budget_services.items()):
        if unit not in active:
            _fail(
                f"budget.yaml declares {unit!r} on port {port}, but "
                f"no active PORT_REGISTRY.yaml row registers it."
            )
        if active[unit] != port:
            _fail(
                f"{unit!r} is port {port} in budget.yaml and port "
                f"{active[unit]} in PORT_REGISTRY.yaml. One of them is what the "
                f"box actually binds and the other is what every consumer of "
                f"the registry dials."
            )

    for unit, port in sorted(active.items()):
        if unit.endswith(".service") and unit not in budget_services:
            _fail(
                f"PORT_REGISTRY.yaml registers {unit!r} on port {port} as "
                f"active, but budget.yaml declares no such service. Add the "
                f"service to the budget or mark its registry row decommissioned."
            )


def check(registry_path: Path, box_health_path: Path, budget_path: Path, owner: str) -> int:
    if not registry_path.exists():
        _cannot_measure(f"registry not found at {registry_path}")
    if not box_health_path.exists():
        _cannot_measure(f"box_health.sh not found at {box_health_path}")
    if not budget_path.exists():
        _cannot_measure(
            f"budget.yaml not found at {budget_path} — invariant 3 compares the "
            f"registry against the box's own service registry, and its absence "
            f"means that comparison did not run"
        )

    try:
        services = _load_registry(registry_path)
        watchdog_services, watchdog_ports = _parse_box_health_arrays(box_health_path.read_text())
        budget_services = _load_budget_services(budget_path)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        _cannot_measure(f"could not read comparison inputs: {exc}")

    # 1. Every active row for the watchdog owner must be watched.
    for entry in services:
        if entry.get("status") != "active" or entry.get("owner_repo") != owner:
            continue
        svc = entry["service"]
        port = str(entry["port"])
        if svc != "n/a" and svc not in watchdog_services:
            _fail(
                f"PORT_REGISTRY.yaml lists {svc!r} (port {port}, owner_repo: "
                f"{owner}) as active, but box_health.sh's SERVICES=(...) "
                f"array does not watch it — systemctl is-active would never be "
                f"checked for it"
            )
        if port not in watchdog_ports:
            _fail(
                f"PORT_REGISTRY.yaml lists {svc!r} on port {port} (owner_repo: "
                f"{owner}) as active, but box_health.sh's PORTS=(...) "
                f"array does not include {port} — box-health would not page if "
                f"it died"
            )

    # 2. Every watched port must be registered SOMEWHERE (any owner_repo) —
    #    catches a port box_health.sh watches that was never added to the SoT.
    registered_ports = {str(e["port"]) for e in services if e.get("status") == "active"}
    for port in watchdog_ports:
        if port not in registered_ports:
            _fail(
                f"box_health.sh's PORTS=(...) array watches port {port}, but no "
                f"active PORT_REGISTRY.yaml row registers it — an unregistered "
                f"port needs a row in PORT_REGISTRY.yaml."
            )

    # 3. budget.yaml — the box's own service registry — must agree.
    _check_budget_agreement(services, budget_services)

    print(
        f"✅ box_health.sh + budget.yaml <-> PORT_REGISTRY.yaml: no drift "
        f"({len(watchdog_ports)} watchdog ports, {len(budget_services)} "
        f"budgeted services, all registered and consistent)"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--watchdog", type=Path, required=True)
    parser.add_argument("--budget", type=Path, required=True)
    parser.add_argument("--owner", required=True, help="Registry owner_repo covered by the watchdog")
    args = parser.parse_args(argv)
    return check(args.registry, args.watchdog, args.budget, args.owner)


if __name__ == "__main__":
    sys.exit(main())
