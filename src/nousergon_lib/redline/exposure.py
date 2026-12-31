"""What a settings file opens, and what it keeps shut, compared between two versions.

A service, a container or an agent reaches what its settings let it reach: ports, networks, the folders and rights of a
unit, the tools, repositories and hosts on a list. Whether a new value is wider than the old one depends on systemd's
resets and defaults, on Compose, on each tool, so this doesn't work it out: an entry that wasn't there counts, and so
does any change to what holds a unit back. Less reach that can be told without doubt, an entry that goes, doesn't.

A finding names the place and never the value, because a settings file can hold a secret that somebody wrote into it.

Trivy, Checkov and ``systemd-analyze security`` grade a file as it is, by a fixed idea of good. They don't say whether a
change made it wider, and a file that was wide before would fail each time.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections import Counter
from collections.abc import Iterator
from pathlib import PurePosixPath
from typing import cast

from nousergon_lib.redline.secret_refs import is_settings, read_data, words_of

_UNIT_SUFFIXES = (".service", ".socket", ".container", ".pod", ".network", ".mount", ".path", ".slice")
#: What a unit may reach, who it runs as and what holds it back.
_UNIT_KEYS = re.compile(
    r"User|Group|DynamicUser|SupplementaryGroups|\w*Capabilit\w+|Protect\w+|Private\w+|Restrict\w+|NoNewPrivileges"
    r"|LockPersonality|MemoryDenyWriteExecute|SystemCall\w+|\w+Paths|IPAddress\w+|Device\w+|AddDevice|Volume|UserNS|ReadOnly"
    r"|PublishPort|Listen\w+|Network|RootDirectory|RootImage|UMask|SecurityLabel\w+|PodmanArgs")
_ASSIGNS = re.compile(r"^\s*([A-Za-z]+)\s*=\s*(.*?)\s*$")

#: What stands under a key with one of these as its last word says what somebody may use or reach.
_REACH = {"tools", "repos", "repositories", "hosts", "domains", "capabilities", "channels", "scopes", "mounts", "volumes",
          "ports"}
#: Such a list that names what is refused, left out or only recognised. (`exemption-added` reads exemptions.)
_NARROWS = {"known", "exempt", "left", "denied", "deny", "blocked", "excluded", "exclude", "ignored", "retired"}
#: A check's own list of repositories says what it watches, so a longer one opens nothing.
_WATCHES = {"check", "checks", "monitor", "monitors", "health", "watch"}
_WATCHED = {"repos", "repositories"}
#: Package files: their lists name what is installed.
_PACKAGES = {"pyproject.toml", "package.json", "Cargo.toml"}
_LOCAL_PORT = re.compile(r"127\.0\.0\.1:.*|\[::1\]:.*")
#: Every address, a network, or the socket of a container engine: who reaches that socket is root on the machine.
_WIDE = re.compile(r"(?<![\d.])0\.0\.0\.0(?![\d.])|\[::\]|(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}/\d{1,2}\b"
                   r"|(?<![\w:])[0-9a-f:]*::/\d{1,3}\b|(?:docker|podman|containerd|crio)\.sock\b")
#: A version or a checksum: a new one is the same entry.
_PIN = re.compile(r"\b(?:sha256:)?[0-9a-f]{12,}\b|\b\d+(?:\.\d+)+(?:[.-]?(?:post|rc|dev|a|b)\d+)?\b")
_KEY = re.compile(r"""^\s*(?:-\s+)?["']?([A-Za-z_][\w.-]*)["']?\s*[:=]""")
_COMMENT = ("#", "//", ";")

#: What a template leaves open: `{agent}`, `{{ agent }}`. With a word there the rest reads as data.
_GAP = re.compile(r"\{\{[^{}\n]*\}\}|\{[A-Za-z_]\w*\}")

Reach = Counter[tuple[str, str]]


def _is_drop_in(path: str) -> bool:
    return re.search(r"\.(?:service|socket|container|slice)\.d/", path) is not None


def is_unit(path: str) -> bool:
    return path.endswith(_UNIT_SUFFIXES) or _is_drop_in(path)


def _acting(text: str) -> list[str]:
    return [line for line in text.replace("\\\n", " ").splitlines() if line.strip() and not line.lstrip().startswith(_COMMENT)]


def _reaches(key: str, *, watches: bool) -> bool:
    words = words_of(key)
    return bool(words) and (words[-1] in _REACH or words[0] in ("allow", "allowed")) and not _NARROWS & set(words) \
        and not (watches and words[-1] in _WATCHED)


def _local(item: object) -> bool:
    fields = cast("dict[object, object]", item) if isinstance(item, dict) else {}
    return fields.get("host_ip") in ("127.0.0.1", "::1") or isinstance(item, str) and bool(_LOCAL_PORT.fullmatch(item))


def _entries(node: object, place: str) -> Iterator[tuple[str, str]]:
    """Each entry of what stands under a key of reach, whole: one that changes in any field is a new one."""
    if isinstance(node, dict):
        for name, value in cast("dict[object, object]", node).items():
            if value not in (False, None):
                yield place, json.dumps([str(name), value], sort_keys=True, default=str)
    elif isinstance(node, list):
        for item in cast("list[object]", node):
            if not (place.endswith("ports") and _local(item)):
                yield place, json.dumps(item, sort_keys=True, default=str)
    elif node not in (None, "", False):
        yield place, str(node)


def _walk(node: object, place: str, *, watches: bool) -> Iterator[tuple[str, str]]:
    if isinstance(node, dict):
        for name, value in cast("dict[object, object]", node).items():
            inside = f"{place}.{name}"
            if _reaches(str(name), watches=watches):
                yield from ((at, _PIN.sub("N", entry)) for at, entry in _entries(value, inside))
            yield from _walk(value, inside, watches=watches)
    elif isinstance(node, list):
        for item in cast("list[object]", node):
            fields = cast("dict[object, object]", item) if isinstance(item, dict) else {}
            who = next((str(fields[k]) for k in ("name", "id", "slug") if k in fields), "")
            yield from _walk(cast(object, item), f"{place}[{who}]", watches=watches)
    elif isinstance(node, str):
        yield from ((place, wide) for wide in _WIDE.findall(node))


def _documents(path: str, text: str) -> list[object] | None:
    if not path.endswith(".conf"):
        if not path.endswith((".yaml", ".yml", ".json", ".toml")):
            return None
        found = read_data(path, text)
        return read_data(path, _GAP.sub("N", text)) if found is None else found
    try:  # some are TOML
        return [tomllib.loads(text)]
    except ValueError:
        return None


def _reach(path: str, text: str, *, parse: bool) -> Reach:
    name = PurePosixPath(path).name
    if name in _PACKAGES:
        return Counter()
    watches = bool(_WATCHES & set(words_of(re.sub(r"[/]", " ", path))))
    documents = _documents(path, text) if parse else None
    if documents is not None:
        return Counter(found for document in documents for found in _walk(document, "", watches=watches))
    # No data, or a template of some: its lines are compared, and an entry of a list can't be placed, so each counts.
    out: Reach = Counter()
    template = path.endswith((".yaml", ".yml", ".json", ".toml"))
    for line in _acting(text):
        key = found[1] if (found := _KEY.match(line)) else ""
        out.update((key, wide) for wide in _WIDE.findall(line))
        if _reaches(key, watches=watches) or template and not key and not re.fullmatch(r"[\s\[\]{},]*", line):
            out[key or "an entry of a list", _PIN.sub("N", line.strip())] += 1
    return out


def _parses(path: str, *texts: str | None) -> bool:
    return all(text is None or _documents(path, text) is not None for text in texts)


def opened(path: str, text: str | None, old_path: str, old: str | None, *, whole: bool = True) -> list[str]:
    """The places where ``path`` with ``text`` lets somebody reach something that ``old`` didn't. Without ``whole`` the
    texts are only the lines that changed, which can look like data and have lost what stood above them."""
    if text is None or not is_settings(path) and not is_unit(path):
        return []
    parse = whole and _parses(path, text) and _parses(old_path, old)
    new = _reach(path, text, parse=parse) - (_reach(old_path, old, parse=parse) if old else Counter())
    return sorted({place or "a line" for place, _ in new})


def _settings(text: str | None, keys: re.Pattern[str]) -> dict[str, list[str]]:
    """The values of each key in their order: a later one can add to the ones before it or take them back."""
    out: dict[str, list[str]] = {}
    for line in _acting(text or ""):
        if (found := _ASSIGNS.match(line)) and keys.fullmatch(found[1]):
            out.setdefault(found[1], []).append(found[2])
    return out


def _changed(old: str | None, text: str | None, keys: re.Pattern[str]) -> list[str]:
    was, now = _settings(old, keys), _settings(text, keys)
    return sorted(key for key in was.keys() | now.keys() if was.get(key) != now.get(key))


def unit_changes(path: str, text: str | None, old: str | None) -> list[str]:
    """The keys whose values say something else about the rights of a unit that was there. One that comes or goes whole
    had no rights to change, but a drop-in changes those of the unit that it belongs to."""
    there = _is_drop_in(path) or old is not None and text is not None
    return _changed(old, text, _UNIT_KEYS) if is_unit(path) and there else []


def check_times(path: str, text: str | None, old: str | None) -> list[str]:
    """The keys that start a check at other times than before; all of them when its timer goes."""
    named = path.endswith(".timer") and (_WATCHES | {"alert", "alerts", "probe"}) & set(words_of(PurePosixPath(path).stem))
    return _changed(old, text, re.compile(r"On\w+")) if named and old is not None else []
