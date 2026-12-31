"""Whether a settings file gives somebody more to use or reach: tools, repositories, hosts, ports, networks, an engine's
socket.

A file is read as lines, whatever its form, so one that is a template or broken is read as well as any other. A line belongs
to the lines that it stands under. One that speaks of reach, or stands under one that does, counts when it wasn't there
before under the same lines. Nothing here works out whether a value is wider than another, because that depends on the
program that reads it. A finding names the word that made it look, never the line: it may hold a secret.

Trivy and Checkov grade a file as it is, by a fixed idea of good. They don't say what a change opened, and a file that was
wide before would fail each time.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import PurePosixPath

from nousergon_lib.redline.secret_refs import is_settings, words_of

#: What stands at a key that ends in one of these, or starts with "allow", is somebody's to use.
_REACH = {"tools", "repos", "repositories", "hosts", "domains", "capabilities", "channels", "scopes", "mounts", "volumes", "ports"}
#: Such a list that names what is refused, left out or only recognised. (`exemption-added` reads exemptions.)
_NARROWS = {"known", "exempt", "left", "denied", "deny", "blocked", "excluded", "exclude", "ignored", "retired"}
#: A check's own list of repositories says what it watches, so a longer one opens nothing.
_WATCHES = {"check", "checks", "monitor", "monitors", "health", "watch"}
#: Package files name what is installed; a workflow runs on GitHub's machine and has its own rule.
_APART = re.compile(r"(?:^|/)(?:pyproject\.toml|package(?:-lock)?\.json|Cargo\.toml)$|^\.github/workflows/")
#: Every address, a network of either kind, or a container engine's socket, whose user is root on the machine.
_WIDE = {"every address": re.compile(r"(?<![\d.])0\.0\.0\.0(?![\d.])|(?<![^\s\"'=\[]):{2}(?![^\s\"'\],])"),
         "a network": re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}/\d{1,2}\b|(?<![\w:])(?=[0-9a-fA-F:]*:[0-9a-fA-F]*:)[0-9a-fA-F:]+/\d{1,3}\b"),
         "a container engine's socket": re.compile(r"\b(?:docker|podman|containerd|crio)\.sock\b")}
#: A key anywhere in a line, also in a mapping on one line, a table's head (`[tools]`) and a block's (`ports {`).
_KEY = re.compile(r"""([A-Za-z_][\w.-]*)["']?\s*(?:[:=](?!/)|\{|\]\s*$)""")
#: A text in quotes. One that is no key can hold a key's name as prose.
_TEXT = re.compile(r'''"(?:\\.|[^"\\])*"(\s*[:=])?''')
#: A plain list on one line, so that an entry which goes is one line that goes.
_LIST = re.compile(r"(?m)^(\s*(?:- )?[^\[\]{}\n]*[:=][ \t]*\[)([^\[\]{}\n]*)\],?[ \t]*$")
#: Which release of an entry: another number is the same entry.
_RELEASE = re.compile(r"""(?<![\w.-])((?:version|rev|sha|sha256|digest|checksum)["']?\s*[:=]\s*)["']?(?:[a-z0-9]+:)?v?\d[\w.+-]*["']?"""
                      r"""|(?<![\w.-])((?:rev|sha|sha256|digest|checksum)["']?\s*[:=]\s*)["']?(?:[a-z0-9]+:)?[0-9a-f]{40,}["']?""")
_OPENS_ONLY = re.compile(r"[-\[{(\s]*")
_CLOSES_ONLY = re.compile(r"[\])},;\s]*")


def _word(line: str, *, watches: bool) -> str:
    """The word that says that ``line`` gives something to use; empty when none does."""
    for key in _KEY.findall(_TEXT.sub(lambda text: text[0] if text[1] else "", line)):
        words = words_of(key)
        if not words or _NARROWS & set(words) or watches and words[-1] in ("repos", "repositories"):
            continue
        if words[-1] in _REACH or words[0] in ("allow", "allowed"):
            return words[-1] if words[-1] in _REACH else "allow"
    return next((what for what, wide in _WIDE.items() if wide.search(line)), "")


def _reach(path: str, text: str) -> Counter[tuple[str, tuple[str, ...]]]:
    """Each line that speaks of reach or stands under one that does: the word, then the line after those it stands under."""
    watches = bool(_WATCHES & {word for part in PurePosixPath(path).parts for word in words_of(part)})
    out: Counter[tuple[str, tuple[str, ...]]] = Counter()
    above: list[tuple[int, str, str]] = []  # how far in it stands, the line, its word
    acting = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("#", "//", ";")))
    acting = _LIST.sub(lambda found: "\n".join([found[1], *(" " * 99 + one.strip() for one in found[2].split(","))]), acting)
    document, opener = 0, -1
    for raw in re.sub(r"\\\n\s*", " ", acting).splitlines():
        line = _RELEASE.sub(r"\1\2#", raw.strip().rstrip(","))
        depth = 2 * (len(raw) - len(raw.lstrip())) + line.startswith("- ")  # an entry may stand as far out as its list's key
        if line.startswith("---"):
            document, above = document + 1, []
        if _CLOSES_ONLY.fullmatch(line) or line.startswith("---"):
            continue
        table = line.startswith("[") and line.endswith("]") and depth == 0
        while above and (above[-1][0] >= depth or table):
            above.pop()
        if above and opener == above[-1][0]:  # `{` alone says nothing of whose it is, so its first line does
            above[-1] = (opener, line, above[-1][2])
        opener = depth if _OPENS_ONLY.fullmatch(line) else -1
        word = _word(line, watches=watches) or (above[-1][2] if above else "")
        if word and opener < 0:
            out[word, (str(document), *(one for _, one, _ in above), line)] += 1
        above.append((-1 if table else depth, line, word))
    return out


def opens(path: str) -> bool:
    """Whether what stands in ``path`` can give somebody something."""
    return is_settings(path) and _APART.search(path) is None


def opened(path: str, new: str | None, old: str | None) -> list[str]:
    """What ``path`` gives somebody to use with ``new`` that it didn't with ``old``."""
    if new is None or not opens(path):
        return []
    return sorted({word for word, _ in _reach(path, new) - _reach(path, old or "")})
