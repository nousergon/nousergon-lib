"""Recognise a console ruling comment, and the markers that go with it.

A decision console records an operator's ruling on an issue as a comment
whose first bold phrase reads ``**Operator decision <YYYY-MM-DD>: <option>**``
(optionally ``**Operator decision <date> (via <session>): <option>**``).
``RULING_COMMENT_RE`` matches that shape and is bounded to one line, so prose
that merely mentions the phrase does not match.

Every reader that must honour a ruling (a guard that refuses to re-apply a gate
the operator ruled off, a sweep that retires a gate, a backfill) imports these
definitions from here, so the writer's shape has one reader-side home.

Stdlib only, on purpose: a guard that recognises a ruling should not need any
larger dependency closure.
"""

from __future__ import annotations

import re

# The terminal marker a retired gate is recorded in. Not ``gate:``-prefixed on
# purpose: it is a marker, not a gate (same standing as ``gate-due``), so no
# ``startswith("gate:")`` consumer reads it as a live gate.
GATE_RETIRED_LABEL = "gate-retired"
GATE_RETIRED_MARKER = "<!-- groom:gate-retired -->"
GATE_RETIRED_LABEL_DESCRIPTION = (
    "A gate on this item was deliberately retired (operator ruling or "
    "dissolved premise) — the backstop must never re-derive one"
)

# The console ruling comment, and the marker an automated actor must carry to
# re-gate over one. The regex tolerates a ``(via <session>)`` variant and is
# bounded to one line so prose containing the phrase cannot match.
RULING_COMMENT_RE = re.compile(r"\*\*Operator decision \d{4}-\d{2}-\d{2}[^:\n]{0,120}:", re.I)
RULING_OVERRIDE_MARKER = "<!-- groom:ruling-override -->"


def is_console_ruling_body(body: str) -> bool:
    """True if *body* IS a console ruling, as opposed to one that QUOTES a
    ruling.

    A comment that cites a ruling (for example a "ruling violation" notice)
    quotes it, so its body also matches ``RULING_COMMENT_RE``; a regex-only
    match would let each such notice re-quote the last, one ``>`` level deeper
    each time.

    Filtering by comment author does not work: a console typically posts the
    ruling through a bot or GitHub App on the operator's behalf, so a genuine
    ruling and a bot's echo of it carry the same author association. The
    discriminator has to be STRUCTURAL, not authorial: a quoted ruling lives on
    a ``>`` blockquote line, an actual ruling does not. That holds whoever
    posts either one."""
    return any(
        RULING_COMMENT_RE.search(line) for line in (body or "").splitlines() if not line.lstrip().startswith(">")
    )
