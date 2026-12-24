"""Read the cron schedules that a GitHub Actions workflow file declares.

``tests/test_cron.py`` holds the cases that fix the behaviour.
"""

from __future__ import annotations

import re

# Kept for its existing caller and deleted with it; new code reads schedules with workflow_health.read_schedule.
__all__ = ["schedule_crons"]

# A cron LINE, with the expression left to `_cron_expr` to unwrap. "The rest of
# the line" rather than a character class: a class excluding `#` silently
# drops every cron carrying a trailing comment.
_CRON_RE = re.compile(r"^\s*-\s*cron:\s*(.+?)\s*$", re.M)
_SCHEDULE_RE = re.compile(r"^\s*schedule:\s*$", re.M)
_CRON_ENTRY_RE = re.compile(r"^\s*-\s*cron:", re.M)


def _has_schedule(text: str) -> bool:
    """True when the workflow declares a cron trigger.

    Deliberately textual: parsing the YAML resolves ``on:`` to True in some
    documents (the Norway problem), which drops the trigger block entirely.
    """
    return bool(_SCHEDULE_RE.search(text)) and bool(_CRON_ENTRY_RE.search(text))


def _cron_expr(raw: str) -> str:
    """One cron field value, unquoted and stripped of a trailing comment.

    A comment is only stripped OUTSIDE quotes: ``'0 7 * * *'  # daily`` loses
    the comment, ``"0 7 * * *"`` keeps its five fields intact, and an unquoted
    ``0 7 * * * # daily`` loses everything from the hash.
    """
    raw = raw.strip()
    if raw[:1] in ("'", '"'):
        quote = raw[0]
        end = raw.find(quote, 1)
        if end != -1:
            return raw[1:end]
        return raw[1:]
    return raw.split("#", 1)[0].strip()


def schedule_crons(text: str) -> list[str]:
    """Every cron expression a workflow file declares.

    Returns ``[]`` when the file declares no schedule at all. A file that does
    declare ``schedule:`` but whose crons are unreadable is a different
    condition; callers check for it separately.
    """
    if not _has_schedule(text):
        return []
    return [expr for expr in (_cron_expr(match.group(1)) for match in _CRON_RE.finditer(text)) if expr]
