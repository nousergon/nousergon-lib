"""Static checks on spot-bootstrap shell scripts.

Every EC2-spot repo writes its instance bootstrap as a bash heredoc: a systemd
unit, a package install, a git clone, a staged config fetch. Those heredocs are
**invisible to every linter we run** — shellcheck sees a string, no systemd
tooling ever parses the unit, and the failure only appears on a freshly
launched instance minutes into a pipeline stage.

Two defects are worth checking for, and one often hides the next behind it:

1. a watchdog unit declaring ``Type=oneshot`` around an endless ExecStart, so
   ``systemctl start`` blocks until SSM kills the command;
2. ``command -v python3.12 || exit 1`` with nothing that installs it — an AMI
   contract nothing provided.

The checks live here once, and each consuming repo's test calls them against
its own script.

Every function is **pure text analysis** — no subprocess, no filesystem beyond
what the caller reads — and returns a list of human-readable violation strings,
empty when the script is clean. The caller owns the assertion, so each repo
keeps its own failure message and its own provenance.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = [
    "EmbeddedUnit",
    "embedded_units",
    "endless_execstart_violations",
    "unprovided_binary_violations",
    "BLOCKING_SERVICE_TYPES",
    "BINARY_PROVIDERS",
]

#: Service types whose ``systemctl start`` waits for ExecStart to exit. For
#: ``oneshot`` in particular, ``TimeoutStartSec`` defaults to infinity — so an
#: endless ExecStart blocks the caller until the caller's own timeout fires.
BLOCKING_SERVICE_TYPES = frozenset({"oneshot"})

#: Shapes that never return on their own.
_ENDLESS = (
    re.compile(r"while\s+true"),
    re.compile(r"while\s+:\s*;"),
    re.compile(r"for\s*\(\(\s*;\s*;\s*\)\)"),
)

#: How a bootstrap may legitimately provide a binary it later asserts.
BINARY_PROVIDERS = ("dnf install", "yum install", "apt-get install", "curl -", "pip install")


@dataclass(frozen=True)
class EmbeddedUnit:
    """A systemd unit written inside a shell heredoc."""

    body: str
    service_type: str
    execstart: str | None


def embedded_units(script_text: str) -> list[EmbeddedUnit]:
    """Every ``[Unit] … [Install]`` block written inside *script_text*."""
    units: list[EmbeddedUnit] = []
    for match in re.finditer(r"\[Unit\].*?\[Install\]", script_text, re.S):
        body = match.group(0)
        type_match = re.search(r"^Type=(\S+)", body, re.M)
        exec_match = re.search(r"^ExecStart=(\S+)", body, re.M)
        units.append(EmbeddedUnit(
            body=body,
            service_type=type_match.group(1) if type_match else "simple",
            execstart=exec_match.group(1) if exec_match else None,
        ))
    return units


def _inline_script_body(script_path: str, script_text: str) -> str:
    """The heredoc body written to *script_path* within the same file.

    Bootstraps write a unit's ExecStart target in a sibling heredoc, e.g.
    ``cat > /usr/local/bin/x.sh <<'WDSH' … WDSH``. Returns "" when the target
    is written elsewhere — nothing to analyse, so nothing to assert.
    """
    pattern = rf"cat\s*>\s*{re.escape(script_path)}\s*<<'?(\w+)'?\n(.*?)\n\1"
    match = re.search(pattern, script_text, re.S)
    return match.group(2) if match else ""


def endless_execstart_violations(script_text: str) -> list[str]:
    """Units whose ExecStart never returns under a blocking service type.

    A genuinely one-shot job (a boot-time pull, a drift check) is correctly
    ``Type=oneshot`` and is not flagged: the check keys on the ExecStart
    script's own body containing an unbounded loop, not on the type alone.
    """
    violations: list[str] = []
    for unit in embedded_units(script_text):
        if not unit.execstart:
            continue
        body = _inline_script_body(unit.execstart, script_text)
        if not body:
            continue
        if not any(rx.search(body) for rx in _ENDLESS):
            continue
        if unit.service_type in BLOCKING_SERVICE_TYPES:
            violations.append(
                f"{unit.execstart} runs an unbounded loop but its unit declares "
                f"Type={unit.service_type}. `systemctl start` blocks until ExecStart "
                f"exits — which it never does — and the caller dies when its own "
                f"timeout kills it. Use Type=simple."
            )
    return violations


def unprovided_binary_violations(block_text: str) -> list[str]:
    """Fatal ``command -v X … exit 1`` guards with nothing that provides X.

    An assertion that a tool exists is a PRECONDITION on the image. A
    bootstrap's job is to establish preconditions, not to require them — so
    every fatal guard must be preceded, in the same block, by an install.
    """
    violations: list[str] = []
    for match in re.finditer(r"command -v (\S+)[^\n]*\|\|[^\n]*exit 1", block_text):
        binary = match.group(1)
        preceding = block_text[: match.start()]
        base = binary.split(".")[0]
        provided = any(
            provider in preceding and (binary in preceding or base in preceding)
            for provider in BINARY_PROVIDERS
        )
        if not provided:
            violations.append(
                f"the block asserts `{binary}` is present but never installs it "
                f"first — a bootstrap establishes preconditions, it does not "
                f"require them."
            )
    return violations
