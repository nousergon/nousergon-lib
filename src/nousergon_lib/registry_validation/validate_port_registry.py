"""Check port registry schemas, active service uniqueness, and health coverage."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import NoReturn, TypedDict, cast

import yaml

ALLOWED_STATUS = frozenset({"active", "decommissioned"})
ALLOWED_VERIFIED = frozenset({"confirmed_unit_file", "box_health_only"})
REQUIRED_KEYS = frozenset(
    {"port", "service", "owner_repo", "health_check_path", "status", "verified"}
)


class ServiceEntry(TypedDict):
    port: int
    service: str
    owner_repo: str
    health_check_path: str | None
    status: str
    verified: str
    proxy_domain: str | None


def _fail(msg: str) -> NoReturn:
    print(f"❌ PORT_REGISTRY.yaml validation failure:\n   {msg}", file=sys.stderr)
    sys.exit(1)


def _validate_entry(entry: object, index: int) -> ServiceEntry:
    if not isinstance(entry, dict):
        _fail(f"services[{index}] is not a mapping (got {type(entry).__name__})")
    entry = cast(dict[object, object], entry)

    missing = REQUIRED_KEYS - entry.keys()
    if missing:
        _fail(
            f"services[{index}] (service={entry.get('service', '<unknown>')}) "
            f"is missing required keys: {sorted(missing)}"
        )

    svc = entry["service"]
    if not isinstance(svc, str) or not svc:
        _fail(f"services[{index}].service must be a non-empty string")

    port = entry["port"]
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        _fail(f"services[{index}] (service={svc}) port must be an int in [1, 65535], got {port!r}")

    owner = entry["owner_repo"]
    if not isinstance(owner, str) or not owner:
        _fail(f"services[{index}] (service={svc}) owner_repo must be a non-empty string")

    status = entry["status"]
    if status not in ALLOWED_STATUS:
        _fail(
            f"services[{index}] (service={svc}) status={status!r} not in "
            f"{sorted(ALLOWED_STATUS)}"
        )

    verified = entry["verified"]
    if verified not in ALLOWED_VERIFIED:
        _fail(
            f"services[{index}] (service={svc}) verified={verified!r} not in "
            f"{sorted(ALLOWED_VERIFIED)}"
        )

    health = entry["health_check_path"]
    if health is not None and (not isinstance(health, str) or not health):
        _fail(
            f"services[{index}] (service={svc}) health_check_path must be null "
            f"or a non-empty string, got {health!r}"
        )

    proxy = entry.get("proxy_domain")
    if proxy is not None and (not isinstance(proxy, str) or not proxy):
        _fail(
            f"services[{index}] (service={svc}) proxy_domain must be null or "
            f"a non-empty string when present, got {proxy!r}"
        )

    # A publicly routed active service needs a health check.
    # health check shipped unmonitored. Enforce it can't happen again.
    if status == "active" and proxy is not None and health is None:
        _fail(
            f"services[{index}] (service={svc}) is status=active with "
            f"proxy_domain={proxy!r} but health_check_path is null — a "
            f"publicly-routed service must be monitorable"
        )

    return cast(ServiceEntry, entry)


def _validate_collisions(services: list[ServiceEntry]) -> None:
    active = [e for e in services if e.get("status") == "active"]

    ports_seen: dict[int, str] = {}
    for e in active:
        port = e["port"]
        if port in ports_seen:
            _fail(
                f"port {port} claimed by both {ports_seen[port]!r} and "
                f"{e['service']!r} among status=active entries — port collision"
            )
        ports_seen[port] = e["service"]

    names_seen: set[str] = set()
    for e in active:
        svc = e["service"]
        if svc in names_seen:
            _fail(f"service {svc!r} appears more than once among status=active entries")
        names_seen.add(svc)


def _validate_decommissioned(entries: object) -> None:
    if entries is None:
        return
    if not isinstance(entries, list):
        _fail("'decommissioned' must be a list when present")
    for i, e in enumerate(cast(list[object], entries)):
        if not isinstance(e, dict):
            _fail(f"decommissioned[{i}] is not a mapping")
        e = cast(dict[object, object], e)
        if not isinstance(e.get("reason"), str) or not e["reason"]:
            _fail(f"decommissioned[{i}] (service={e.get('service')!r}) missing non-empty reason")


def validate(path: Path) -> int:
    if not path.exists():
        _fail(f"registry file not found at {path}")

    try:
        data = cast(object, yaml.safe_load(path.read_text()))
    except yaml.YAMLError as e:
        _fail(f"YAML parse error: {e}")

    if not isinstance(data, dict):
        _fail(f"top-level YAML must be a mapping (got {type(data).__name__})")
    data = cast(dict[object, object], data)

    if data.get("schema_version") != 1:
        _fail(f"unsupported schema_version (got {data.get('schema_version')!r}, expected 1)")

    box = data.get("box")
    if not isinstance(box, dict):
        _fail("'box' must be a mapping with a non-empty instance_id")
    box = cast(dict[object, object], box)
    if not box.get("instance_id"):
        _fail("'box' must be a mapping with a non-empty instance_id")

    services = data.get("services")
    if not isinstance(services, list):
        _fail("'services' must be a non-empty list")
    services = cast(list[object], services)
    if not services:
        _fail("'services' must be a non-empty list")

    typed_services = [
        _validate_entry(entry, i) for i, entry in enumerate(services)
    ]

    _validate_collisions(typed_services)
    _validate_decommissioned(data.get("decommissioned"))

    active_count = sum(1 for e in typed_services if e["status"] == "active")
    print(
        f"✅ PORT_REGISTRY.yaml validated: {len(services)} service(s) "
        f"({active_count} active, collision-free)"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, required=True, help="Port registry YAML")
    args = parser.parse_args(argv)
    return validate(cast(Path, args.registry))


if __name__ == "__main__":
    sys.exit(main())
