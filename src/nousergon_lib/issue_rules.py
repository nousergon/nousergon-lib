"""What an agent may publish and where an issue may start.

Split issues at level 3 or higher before starting or give a reason on a Not split because: line.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Literal, cast

from nousergon_lib import issue_level, pull_asks
from nousergon_lib.gates import closes_when
from nousergon_lib.gates.clause import ClauseMisconfiguredError


class Stopped(Exception):
    """The command ends here. ``reason`` is a fixed code, safe to log."""

    def __init__(self, outcome: Literal["refused", "failed"], reason: str, **fields: object) -> None:
        super().__init__(reason)
        self.outcome: Literal["refused", "failed"] = outcome
        self.reason, self.fields = reason, fields


def _gitleaks(text: str, *, publication: bool) -> list[str]:
    # stdin keeps the text out of the command line and off disk.
    command = ["gitleaks", "stdin", "--no-banner", "--log-level", "error", "--redact", "--exit-code", "2",
               "--ignore-gitleaks-allow", "--report-format", "json", "--report-path", "-"]
    env = os.environ.copy()
    env.pop("GITLEAKS_CONFIG", None)
    if publication:
        env.pop("GITLEAKS_CONFIG_TOML", None)
        command.extend(["--config", str(Path(__file__).with_name("publication.toml"))])
    else:
        env["GITLEAKS_CONFIG_TOML"] = "extend.useDefault = true"
    # Give Gitleaks a complete last line even for a one-line comment.
    if not text.endswith("\n"):
        text += "\n"
    result = subprocess.run(command, input=text, capture_output=True, encoding="utf-8", env=env, timeout=20, check=False)
    if result.returncode not in (0, 2):
        raise Stopped("failed", "scan_unavailable")
    report = json.loads(result.stdout)
    if not isinstance(report, list):
        raise Stopped("failed", "scan_unavailable")
    rows = cast(list[object], report)
    if bool(rows) != (result.returncode == 2):
        raise Stopped("failed", "scan_unavailable")
    last_line = text.count("\n")
    found: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            raise Stopped("failed", "scan_unavailable")
        item = cast(dict[str, object], row)
        rule, line = item.get("RuleID"), item.get("StartLine")
        if not isinstance(rule, str) or not re.fullmatch(r"[\w.-]+", rule):
            raise Stopped("failed", "scan_unavailable")
        if type(line) is not int or not 1 <= line <= last_line:
            raise Stopped("failed", "scan_unavailable")
        if rule not in ("private-reference", "private-tracker-reference"):
            found.append(f"{rule} in line {line}")
    return found


def check_text(text: str) -> None:
    """Scan only the new public text. Python's re needs no grep on the function host."""
    if not text:
        return
    try:
        names = Path(os.environ["AGENT_PR_PRIVATE_NAMES"]).read_text(encoding="utf-8").splitlines()
        if not names or any(not name.strip() for name in names):
            raise Stopped("failed", "scan_unavailable")
        patterns = [re.compile(name) for name in names]
        found = _gitleaks(text, publication=False)
        found.extend(_gitleaks(text, publication=True))
        for number, line in enumerate(text.splitlines(), 1):
            if any(pattern.search(line) for pattern in patterns):
                found.append(f"private-name in line {number}")
    except (KeyError, OSError, ValueError, re.error, OverflowError, RecursionError, subprocess.TimeoutExpired):
        raise Stopped("failed", "scan_unavailable") from None
    if found:
        raise Stopped("refused", "private_text", found=found)


def check_ask(body: str | None, *, issue: bool) -> None:
    """Refuse an ask whose step the owner would not see, or an issue that nothing would ever close."""
    problem = pull_asks.step_problem(body)
    if problem == "missing":
        raise Stopped("refused", "ask_step_missing", needs="a line 'Your step: ...' that tells the owner what to do")
    if problem == "too_long":
        raise Stopped("refused", "ask_step_too_long",
                      needs=f"the line 'Your step: ...' in at most {pull_asks.SENTENCE} characters")
    if not issue:
        return
    try:
        ends = bool(closes_when.parse(body or ""))
    except ClauseMisconfiguredError:
        ends = False
    if not ends:
        raise Stopped("refused", "ask_end_missing",
                      needs=f"one line 'Closes-when: ...' with {', '.join(closes_when.KINDS)}. An issue that the owner's own "
                            "command closes names itself: 'Closes-when: issue-closed:OWNER/NAME#N'")


def check_start(repository: str, body: str, labels: Sequence[str], *, has_parent: bool) -> bool:
    """Return whether the paths under Files belong to this repository."""
    if not has_parent and "ad-hoc" not in labels:
        raise Stopped("refused", "track_missing")
    count = issue_level.demands(body)
    level = issue_level.level_for_count(count)
    if level >= 3 and issue_level.whole_reason(body) is None:
        raise Stopped("refused", "too_large", level=level, demands=count,
                      needs="Split it: each piece works and can be merged on its own. What depends on another piece "
                            "waits as a comment 'Then: ...' on that piece. Or add a line 'Not split because: ...'.")
    lines = [line.strip() for line in body.splitlines()]
    reason = False
    for line in lines:
        match = re.fullmatch(r"Private:\s+(?:host|access|policy|data|weakness),?\s+(.+)", line)
        if match and len(re.findall(r"\w+", match[1])) >= 2:
            reason = True
            break
    here = repository.lower()
    for line in lines:
        match = re.fullmatch(r"Repo:\s+([\w.-]+/[\w.-]+)", line)
        if match and match[1].lower() != here:
            if not reason:
                raise Stopped("refused", "wrong_repository", needs=match[1])
            return False
    if not reason and here in os.environ.get("AGENT_PR_REASON_REPOSITORIES", "").lower().split():
        raise Stopped("refused", "private_reason_missing")
    return True
