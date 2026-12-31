"""What a settings file lets somebody use or reach: tools, repositories, hosts, ports, networks, a container engine.

An entry that wasn't there in exactly this form at exactly this place counts, and one that goes doesn't. Nothing here works
out whether a value is wider than another, because that depends on the program that reads it. A finding names the word that
made it look, never a value: somebody may have written a secret into the file.

Trivy and Checkov grade a file as it is, by a fixed idea of good. They don't say what a change opened, and a file that was
wide before would fail each time.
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

#: What stands under a key that ends in one of these, or starts with "allow", is somebody's to use.
_REACH = ("tools", "repos", "repositories", "hosts", "domains", "capabilities", "channels", "scopes", "mounts", "volumes",
          "ports")
#: Such a list that names what is refused, left out or only recognised. (`exemption-added` reads exemptions.)
_NARROWS = {"known", "exempt", "left", "denied", "deny", "blocked", "excluded", "exclude", "ignored", "retired"}
#: A check's own list of repositories says what it watches, so a longer one opens nothing.
_WATCHES = {"check", "checks", "monitor", "monitors", "health", "watch"}
#: Which release of an entry: another one is the same entry.
_RELEASE = {"version", "rev", "sha", "sha256", "digest", "checksum"}
#: Package files name what is installed; a workflow runs on GitHub's machine and has its own rule.
_APART = re.compile(r"(?:^|/)(?:pyproject\.toml|package\.json|Cargo\.toml)$|^\.github/workflows/")
_DATA = (".yaml", ".yml", ".json", ".toml")
#: Every address, a network, or a container engine's socket, whose user is root on the machine.
_WIDE = {"every address": re.compile(r"(?<![\d.])0\.0\.0\.0(?![\d.])|\[::\]|(?<![\w:])::/0"),
         "a network": re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}/\d{1,2}\b|(?<![\w:])[0-9a-fA-F:]*::[0-9a-fA-F:]*/\d{1,3}\b"),
         "a container engine's socket": re.compile(r"\b(?:docker|podman|containerd|crio)\.sock\b")}
#: What a template leaves open: `{agent}`, `{{ agent }}`. With a word there the rest often reads as data.
_GAP = re.compile(r"\{\{[^{}\n]*\}\}|\{[A-Za-z_]\w*\}")
_KEY = re.compile(r"""^\s*(?:-\s+)?["']?([A-Za-z_][\w.-]*)["']?\s*[:=]""")

#: The word that made it look, the place, and the entry as it stands there.
Entry = tuple[str, str, str]


def _word(key: str, *, watches: bool) -> str:
    """The word of ``key`` that says it gives something to use; empty when none does."""
    words = words_of(key)
    if not words or _NARROWS & set(words) or watches and words[-1] in ("repos", "repositories"):
        return ""
    return words[-1] if words[-1] in _REACH else "allow" if words[0] in ("allow", "allowed") else ""


def _entry(node: object) -> object:
    if isinstance(node, dict):
        return {str(k): _entry(v) for k, v in cast("dict[object, object]", node).items() if str(k) not in _RELEASE}
    return [_entry(item) for item in cast("list[object]", node)] if isinstance(node, list) else node


def _walk(node: object, place: str, *, watches: bool) -> Iterator[Entry]:
    if isinstance(node, dict):
        for key, value in cast("dict[object, object]", node).items():
            inside = f"{place}.{key}"
            if word := _word(str(key), watches=watches):
                whole = _entry(value)
                many = [{k: v} for k, v in cast("dict[str, object]", whole).items() if v not in (None, False)] \
                    if isinstance(whole, dict) else cast("list[object]", whole) if isinstance(whole, list) else [whole]
                yield from ((word, inside, json.dumps(one, sort_keys=True, default=str)) for one in many
                            if one not in (None, "", False))
            yield from _walk(value, inside, watches=watches)
    elif isinstance(node, list):
        for at, item in enumerate(cast("list[object]", node)):
            fields = cast("dict[object, object]", item) if isinstance(item, dict) else {}
            who = next((str(fields[k]) for k in ("name", "id", "slug") if k in fields), str(at))
            yield from _walk(cast(object, item), f"{place}[{who}]", watches=watches)


def _data(path: str, text: str) -> list[object] | None:
    if path.endswith(".conf"):  # some are TOML
        try:
            return [tomllib.loads(text)]
        except ValueError:
            return None
    if not path.endswith(_DATA):
        return None
    found = read_data(path, text)
    return read_data(path, _GAP.sub("N", text)) if found is None else found


def _lines(path: str, text: str) -> list[str]:
    """The lines that act, a continued one as one line."""
    marks = ("#", "//", ";") if not path.endswith(".json") else ("//",)
    acting = "\n".join(line for line in text.splitlines() if line.strip() and not line.lstrip().startswith(marks))
    return [line.strip() for line in re.sub(r"\\\n", " ", acting).splitlines()]


def _entries(path: str, text: str, *, data: bool, whole: bool) -> Counter[Entry]:
    watches = bool(_WATCHES & {word for part in PurePosixPath(path).parts for word in words_of(part)})
    out: Counter[Entry] = Counter()
    block, lines = "", _lines(path, text)
    keys = [found[1] for line in lines if (found := _KEY.match(line))] if not data and path.endswith((*_DATA, ".conf")) else []
    if word := next((word for key in keys if (word := _word(key, watches=watches))), ""):
        out.update((word, "", line) for line in lines)  # nobody can say what belongs to it, so every line does
    for line in lines:
        if line.endswith(("{", ":")) or line.startswith("["):
            block = line
        if not whole and line.startswith("- ") and not _KEY.match(line):
            out["an entry of a list", "", line] += 1  # what it is a list of stands in lines that nobody read
        # Above it stands whose line it is: a Terraform rule, a service of Compose.
        out.update((what, block, line) for what, wide in _WIDE.items() if wide.search(line))
    for document in (_data(path, text) or []) if data else []:
        out.update(_walk(document, "", watches=watches))
    return out


def opened(path: str, new: str | None, old_path: str, old: str | None, *, whole: bool = True) -> list[str]:
    """What ``path`` with ``new`` gives somebody to use that ``old_path`` with ``old`` didn't. Without ``whole`` they
    are only the lines that changed."""
    if new is None or not is_settings(path) or _APART.search(path):
        return []
    data = whole and _data(path, new) is not None and (old is None or _data(old_path, old) is not None)
    more = _entries(path, new, data=data, whole=whole) - (_entries(old_path, old, data=data, whole=whole) if old is not None else Counter())
    return sorted({word for word, _, _ in more})
