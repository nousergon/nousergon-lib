"""Changes to a systemd unit that a person decides: its rights, who it runs as, who hears of a failure, when a check starts.

What a directive allows depends on systemd's defaults, resets, sections and drop-ins, so nothing here works out whether a
new value is wider. Every directive counts except those listed as harmless, and a new one of systemd counts from its first
day. A finding names the directive and not its value. ``systemd-analyze security`` grades one unit as it is and needs
systemd; it doesn't say what a change did.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

_KINDS = "service|socket|timer|container|pod|kube|volume|network|image|build|mount|automount|path|slice|swap|target|scope"
_UNIT = re.compile(rf"\.(?:{_KINDS})$|\.(?:{_KINDS})\.d/[^/]+\.conf$|(?:^|/)(?:service|timer|socket|container)\.d/[^/]+\.conf$")
_CHECK = re.compile(r"check|monitor|alert|watch|probe|health|canary|dead", re.IGNORECASE)
#: Order, start-up, limits (`limit-loosened` reads those), places of its own, and what it runs, which is code with its own
#: rules. `secret-named` reads the environment.
_HARMLESS = re.compile(
    r"Description|Documentation|After|Before|Wants|WantedBy|Type|RemainAfterExit|Restart\w*|StartLimitIntervalSec|StartLimitBurst"
    r"|Timeout\w*|RuntimeMaxSec|Memory(?:Max|High|Low|Min|SwapMax)|CPU\w+|IO\w+|Nice|TasksMax|OOMScoreAdjust|LimitNOFILE"
    r"|KillMode|KillSignal|(?:State|Cache|Runtime|Logs)Directory|WorkingDirectory|StandardInput|SyslogIdentifier"
    r"|Environment|EnvironmentFile|Exec(?:Start|StartPre|StartPost|Reload|Stop)")
#: When a job that is no check starts.
_TIMES = re.compile(r"On(?:Calendar|BootSec|StartupSec|ActiveSec|UnitActiveSec|UnitInactiveSec)|AccuracySec|RandomizedDelaySec"
                    r"|Persistent|FixedRandomDelay")
#: Before a command: `-` lets its failure pass, `+` and `!` give it full rights.
_PREFIX = re.compile(r"\s*([@:|+!-]*)")


def is_unit(path: str) -> bool:
    return _UNIT.search(path) is not None


def _is_check(path: str) -> bool:
    return _CHECK.search("/".join(PurePosixPath(path).parts[-2:]) if ".d/" in path else PurePosixPath(path).name) is not None


def _directives(text: str, *, check: bool) -> list[tuple[str, str, str]]:
    """Section, name and value of each directive that counts, in their order."""
    out: list[tuple[str, str, str]] = []
    section = ""
    # A comment between two parts of a continued line doesn't end it.
    acting = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("#", ";")))
    for raw in re.sub(r"\\\n", " ", acting).splitlines():
        line = raw.strip()
        name, _, value = (part.strip() for part in line.partition("="))
        if line.startswith("["):
            section = line
        elif name.startswith("Exec") and _HARMLESS.fullmatch(name):
            out += [(section, name, found[1]) for found in [_PREFIX.match(value)] if found and found[1]]
        elif line and not _HARMLESS.fullmatch(name) and (check or not _TIMES.fullmatch(name)):
            out.append((section, name, value))
    return out


def unit_changes(path: str, new: str | None, old_path: str, old: str | None) -> list[str]:
    """The directives that differ between two versions of a unit; an empty path is one where no unit is loaded. None for a unit that is new, or that goes without being
    a check. A drop-in changes the unit it belongs to, so it counts when it comes and when it goes."""
    was, now = old if old_path else None, new if path else None
    check = _is_check(old_path) or _is_check(path)
    if was is None and ".d/" not in path:
        return []
    if now is None and ".d/" not in old_path:
        return ["the whole unit"] if check else []
    if was is not None and now is not None and PurePosixPath(path).name != PurePosixPath(old_path).name and check:
        return ["the name of the unit"]
    before, after = _directives(was or "", check=check), _directives(now or "", check=check)
    if before == after:
        return []
    names = {name for _, name, _ in set(before) ^ set(after)} or {name for _, name, _ in before}
    return sorted(name if re.fullmatch(r"\w+", name) else "a line that is no directive" for name in names)
