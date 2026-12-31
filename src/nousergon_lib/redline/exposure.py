"""What a settings file opens, and what it keeps shut.

A service, a container or an agent reaches what its settings let it reach: the ports it listens on, the networks that a
firewall lets in, the folders and rights of a unit, and the tools, repositories and hosts on a list. :func:`opened`
compares two versions of a file and says what is reachable that wasn't, and :func:`unshut` which protection is gone.

Trivy, Checkov and ``systemd-analyze security`` grade a file as it is, by a fixed idea of good. They don't say whether a
change made it wider, and a file that was wide before would fail each time.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterator
from pathlib import PurePosixPath
from typing import cast

from nousergon_lib.redline.secret_refs import is_settings, read_data, words_of

UNIT_SUFFIXES = (".service", ".socket", ".container", ".mount", ".path")
_UNIT_LINE = re.compile(r"^([A-Za-z]+)\s*=\s*(.*?)\s*$")
#: Keys of a unit that let it reach more, each value for itself.
_UNIT_OPENS = {"AddCapability", "AddDevice", "AmbientCapabilities", "BindPaths", "BindReadOnlyPaths", "DeviceAllow",
               "IPAddressAllow", "ListenDatagram", "ListenStream", "PublishPort", "ReadWritePaths", "SupplementaryGroups",
               "Volume"}
#: Keys of a unit that hold it back. One whose value names what stays allowed gets looser by a longer value.
_UNIT_SHUTS = re.compile(r"Protect\w+|Private\w+|Restrict\w+|NoNewPrivileges|LockPersonality|MemoryDenyWriteExecute"
                         r"|SystemCall\w+|DynamicUser|InaccessiblePaths|ReadOnlyPaths|NoExecPaths|IPAddressDeny|DropCapability"
                         r"|CapabilityBoundingSet|UserNS|ReadOnly")
_ALLOWS = {"CapabilityBoundingSet", "RestrictAddressFamilies", "RestrictNamespaces", "SystemCallFilter", "SystemCallArchitectures"}
_OFF = {"", "no", "false", "0", "off"}
#: How much of each value the key shuts. A value that isn't here counts by itself.
_STRONGER = {"full": {"yes", "true"}, "strict": {"yes", "true", "full"}, "yes": {"true", "read-only", "tmpfs"},
             "true": {"yes", "read-only", "tmpfs"}}

#: A list under a key with one of these as its last word says what somebody may use or reach.
_LISTS = {"tools", "repos", "repositories", "hosts", "domains", "capabilities", "channels", "scopes", "mounts", "volumes"}
#: Such a list that names what is refused, left out or only recognised. (`exemption-added` reads exemptions.)
_NARROWS = {"known", "exempt", "left", "denied", "deny", "blocked", "excluded", "exclude", "ignored", "retired"}
#: A check's list says what it watches, so a longer one opens nothing.
_WATCHES = re.compile(r"check|monitor|health|watch", re.IGNORECASE)
#: The socket of a container engine: who reaches it is root on the machine.
_ENGINE = re.compile(r"(?:docker|podman|containerd|crio)\.sock\b")
_EVERYWHERE = re.compile(r"(?<![\d.])0\.0\.0\.0(?=[:/\s\"',\]]|$)|\[::\]|(?<![\w:])::/0")
_CIDR = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}/\d{1,2}\b|(?<![\w:])[0-9a-f:]*::/\d{1,3}\b")
#: A published port without the address it listens on: `8080:80`, `80`.
_BARE_PORT = re.compile(r"[\d-]+(?::[\d-]+)?(?:/(?:tcp|udp))?")


def _unit(text: str) -> Iterator[tuple[str, str]]:
    for line in text.replace("\\\n", " ").splitlines():
        if found := _UNIT_LINE.match(line):
            yield found[1], found[2]


def _is_unit(path: str) -> bool:
    return path.endswith(UNIT_SUFFIXES) or ".service.d/" in path


def _walk(node: object, place: str, key: str) -> Iterator[tuple[str, str]]:
    words = words_of(key)
    listed = bool(words) and (words[-1] in _LISTS or words[0] == "allow") and not _NARROWS & set(words)
    if isinstance(node, dict):
        for name, value in cast("dict[object, object]", node).items():
            if listed and value not in (False, None):
                yield place, str(name)
            yield from _walk(value, f"{place}.{name}", str(name))
    elif isinstance(node, list):
        for item in cast("list[object]", node):
            fields = cast("dict[object, object]", item) if isinstance(item, dict) else {}
            who = next((str(fields[k]) for k in ("name", "id", "slug", "repo") if k in fields), "")
            if isinstance(item, (dict, list)):
                yield from _walk(cast(object, item), f"{place}[{who}]", key if isinstance(item, list) else "")
            elif listed:
                yield place, str(item)
            elif key == "ports" and _BARE_PORT.fullmatch(str(item)):
                yield place, f"port {item} on every address"


def _opens(path: str, text: str | None) -> set[tuple[str, str]]:
    if not text or not is_settings(path) and not _is_unit(path):
        return set()
    acting = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("#", "//", ";")))
    out = {("", f"the container engine's socket ({m[0]})") for m in _ENGINE.finditer(acting)}
    out |= {("", f"every address ({line.strip()[:60]})") for line in acting.splitlines() if _EVERYWHERE.search(line)}
    if path.endswith((".tf", ".hcl", ".tfvars")):
        out |= {("", f"network {m[0]}") for m in _CIDR.finditer(acting)}
    if _is_unit(path):
        for key, value in _unit(acting):
            if key in _UNIT_OPENS:
                out |= {(key, item) for item in ([value] if key in ("PublishPort", "Volume") else value.split())}
            elif key in ("User", "Group") and value in ("root", "0"):
                out.add((key, value))
        return out
    if _WATCHES.search(path) or PurePosixPath(path).name in ("pyproject.toml", "package.json"):
        return out
    return out | {found for document in _documents(path, text) for found in _walk(document, "", "")}


def _documents(path: str, text: str) -> list[object]:
    if path.endswith(".conf"):  # some are TOML
        try:
            return [tomllib.loads(text)]
        except ValueError:
            return []
    return read_data(path, text) or []


def opened(path: str, text: str | None, old_path: str, old: str | None) -> list[str]:
    """What ``path`` with ``text`` lets somebody reach that ``old`` didn't, for a person to read."""
    return [f"{place} {what}".strip() for place, what in sorted(_opens(path, text) - _opens(old_path, old))]


def _shuts(text: str | None) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for key, value in _unit(text or ""):
        if _UNIT_SHUTS.fullmatch(key):
            out.setdefault(key, set()).update([value] if key in _ALLOWS else value.lower().split())
    return out


def _keeps(key: str, was: set[str], now: set[str]) -> bool:
    if key in _ALLOWS:  # shorter is tighter; a list with ~ names what is refused, so it has to stay as it is
        before, after = (set(" ".join(v).split()) for v in (was, now))
        return before == after or bool(now) and not any("~" in v for v in was | now) and after <= before
    return all(v in _OFF or v in now or any(v in _STRONGER.get(n, ()) for n in now) for v in was)


def unshut(path: str, text: str | None, old_path: str, old: str | None) -> list[str]:
    """Which protections of the unit ``old`` are gone or weaker in ``text``."""
    if not _is_unit(path) or not _is_unit(old_path) or old is None:
        return []
    was, now = _shuts(old), _shuts(text)
    return [f"{key}={' '.join(sorted(values))}" for key, values in sorted(was.items())
            if not _keeps(key, values, now.get(key, set()))]


def is_check_timer(path: str) -> bool:
    return path.endswith(".timer") and re.search(r"check|monitor|alert|watch|probe|health", PurePosixPath(path).name) is not None


def rarer(text: str | None, old: str | None) -> list[str]:
    """The times that a timer starts at and no longer does."""
    times = [{f"{k}={v}" for k, v in _unit(side or "") if k.startswith("On") and v} for side in (old, text)]
    return sorted(times[0] - times[1])
