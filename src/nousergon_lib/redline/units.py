"""Whether a change to a systemd unit is one that a person decides: its rights, who it runs as, who hears of a failure, when
a check starts.

What a directive allows depends on systemd's defaults, resets, sections, drop-ins and their order, so nothing here works
out whether a new value is wider. Every line counts except the directives listed as harmless, so what isn't known counts.
Nothing of the unit is repeated, because a broken line can hold a secret. ``systemd-analyze security`` grades one unit as it
is and needs systemd; it doesn't say what a change did.
"""

from __future__ import annotations

import re

_KINDS = "service|socket|timer|container|pod|kube|volume|network|image|build|mount|automount|path|slice|swap|target|scope|device"
_DROP_IN = re.compile(rf"(?:\.|^|/)(?:{_KINDS})\.d/[^/]+\.conf$")
_UNIT = re.compile(rf"\.(?:{_KINDS})$|{_DROP_IN.pattern}")
#: A name that says that the unit checks something. A drop-in for all timers is one for the checks' too.
_CHECK = re.compile(r"(?i)(?:check|monitor|alert|watch|probe|health|canary|dead)[^/]*(?:\.d/[^/]+)?$|(?:^|/)(?:timer|service)\.d/[^/]+$")
#: Order, start-up, limits (`limit-loosened` reads those), places of its own. `secret-named` reads the environment.
_HARMLESS: frozenset[str] = frozenset(
    "Description Documentation After Before Wants WantedBy Type RemainAfterExit Restart RestartSec StartLimitIntervalSec"
    " StartLimitBurst TimeoutSec TimeoutStartSec TimeoutStopSec RuntimeMaxSec MemoryMax MemoryHigh MemoryLow MemoryMin"
    " MemorySwapMax CPUQuota CPUWeight CPUSchedulingPolicy IOWeight IOSchedulingClass IOSchedulingPriority Nice TasksMax"
    " OOMScoreAdjust LimitNOFILE KillSignal StateDirectory CacheDirectory RuntimeDirectory LogsDirectory WorkingDirectory"
    " StandardInput SyslogIdentifier Environment EnvironmentFile".split())
#: When a job starts that is no check.
_TIMES: frozenset[str] = frozenset("OnCalendar OnBootSec OnStartupSec OnActiveSec OnUnitActiveSec OnUnitInactiveSec AccuracySec"
                   " RandomizedDelaySec Persistent FixedRandomDelay".split())
#: What a unit runs is code with its own rules, unless a command somewhere has a sign before it: `-` lets its failure
#: pass, `+` and `!` give it full rights. Then every command counts, because an empty one takes back those before it.
_RUNS: frozenset[str] = frozenset("ExecStart ExecStartPre ExecStartPost ExecReload ExecStop".split())
_SIGN = re.compile(r"(?:^|\s;\s)\s*[@:|]*[-+!]")

Line = tuple[str, str, str]


def is_unit(path: str) -> bool:
    return _UNIT.search(path) is not None


def _lines(text: str) -> list[Line]:
    """The section, name and value of each line, in their order. A comment doesn't end a continued line."""
    out: list[Line] = []
    section = ""
    acting = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("#", ";")))
    for line in filter(None, map(str.strip, re.sub(r"\\\n", " ", acting).splitlines())):
        name, _, value = (part.strip() for part in line.partition("="))
        section = line if line.startswith("[") else section
        if not line.startswith("["):
            out.append((section, name, value))
    return out


def unit_change(path: str, new: str | None, old_path: str, old: str | None) -> str:
    """What a person has to know of the change of a unit, else an empty text. An empty path is one where systemd loads no
    unit, so the unit is new or gone. A new one changes nothing that was there, and so does one that goes without being a
    check. A drop-in changes the units that it is for, so it counts when it comes, goes or moves."""
    check, part = (any(kind.search(p) for p in (path, old_path)) for kind in (_CHECK, _DROP_IN))
    if path != old_path and path and old_path and (check or part):
        return "it moves, so systemd reads it for another unit, in another order or not at all"
    if not part and not (path and old_path):
        return "a check goes" if check and not path else ""
    was, now = _lines(old or "" if old_path else ""), _lines(new or "" if path else "")
    signed = any(name in _RUNS and _SIGN.search(value) for _, name, value in [*was, *now])
    harmless = (_HARMLESS | _TIMES | _RUNS) - (_TIMES if check else set()) - (_RUNS if signed else set())
    before, after = ([line for line in side if line[1] not in harmless] for side in (was, now))
    return "" if before == after else "lines that can change its rights, what counts as a failure or when a check starts"
