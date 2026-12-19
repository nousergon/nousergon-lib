"""Decision-sheet grader: the default pick is SOTA, and a non-SOTA pick carries
its delta inline.

``engagement-protocol-policy.md`` § Ruling requests — the default pick. A
decision sheet is any written set of ruling requests: a docket, a Decision
Queue item body, or a PR body asking for a ruling. On every item the
recommended option is the SOTA option unless a delta is recorded, and a
recorded delta is ``principles.md`` §2.4's four fields, marked ``(a)`` to
``(d)``, inline in the item's Delta field.

ONE HOME. This module is the single definition of the grade. Before it, the
grader lived in nous-ergon-ops ``scripts/decision_sheet_lint.py`` and
alpha-engine-config carried a verbatim copy of ``grade_delta`` held equal by
a hash pinned in both repos (alpha-engine-config-I12310). Both now import it
from here (plan row CL-10).

WHAT THIS CHECKS (the decidable half). An item is one ``**Recommendation:**``
field (or a ``## Recommendation`` heading) together with the fields around it,
up to the next item. When a sheet has ``**Ask:**`` fields, each Ask starts an
item; otherwise each Recommendation does. A markdown table with a
Recommendation column is a sheet too: each body row is an item. Per item:

* ``SOTA`` and ``Delta`` are present, each with content. "No delta" is stated,
  never implied.
* The Delta either opens with the no-delta statement (its first line or
  sentence says "no delta", or it is "none"), or carries all four markers
  ``(a)`` ``(b)`` ``(c)`` ``(d)`` in order, each followed by its own content.

WHAT IT CANNOT CHECK (the judgment half, kept with review): whether the
recommended option really is the one the SOTA field names, and whether the
reasons in (b) and (c) are true.

A text with no Recommendation field is not a decision sheet. It passes, and
the CLI says it graded zero items, so "nothing to grade" never looks like
"graded and clean".

Usage::

  python3 -m nousergon_lib.decision_sheet --check <path|->   # a file, or stdin
  python3 -m nousergon_lib.decision_sheet --from-env PR_BODY  # CI: PR body via env

PR text reaches the CLI only through the environment or a file, never argv,
so it is never interpolated into a shell command. Stdlib only, so a
``--no-deps`` install can run it.

Exit codes: 0 = every item conforms (or there are none); 1 = a finding, or the
input could not be read.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

#: The fields a decision-sheet item is made of. Only these start a field; any
#: other bold label (``**Options:**``, ``**Closes when:**``) ends the previous
#: field without being graded.
GRADED = ("Ask", "Recommendation", "SOTA", "Delta")

#: A field start: ``**Label:** rest`` (canonical) or a ``## Label`` heading
#: (accepted fallback). Leading list markers are tolerated (``- **Ask:** ...``).
_FIELD = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?(?:\*\*(?P<bold>[A-Za-z][A-Za-z /-]*?):\*\*[ \t]*(?P<rest>.*)"
    r"|#{2,4}[ \t]+(?P<head>[A-Za-z][A-Za-z /-]*?)[ \t]*:?[ \t]*)$"
)
#: Anything else that ends a field: a heading of any level, or a rule.
_BOUNDARY = re.compile(r"^[ \t]*(?:#{1,6}[ \t]|---+[ \t]*$|___+[ \t]*$)")
#: An indented or bulleted line: a sub-label inside a field, never a new field.
_NESTED = re.compile(r"^(?:[ \t]+|[ \t]*[-*][ \t]+)")

_NO_DELTA = re.compile(r"\bno\s+delta\b", re.IGNORECASE)
#: "**Delta:** none." is the short form of the no-delta statement.
_NONE = re.compile(r"^\W*none\b", re.IGNORECASE)
_MARKER = re.compile(r"\(([a-d])\)")
#: Content after a marker must carry at least this many word characters, so a
#: bare "(a) (b) (c) (d)" is not four fields.
_MIN_FIELD_WORDS = 2

_RULE = "engagement-protocol-policy.md § Ruling requests"
_ALL_FIELDS = "Every ruling request carries Ask, Recommendation, SOTA and Delta"


@dataclass
class Item:
    """One ruling request: the line that started it and its graded fields."""

    line: int  # 1-based line of the field (or table row) that started the item
    fields: dict[str, str]


@dataclass
class Table:
    """A markdown table with a Recommendation column; each body row is an item."""

    line: int  # 1-based line of the header row
    columns: set[str]  # graded fields the header carries
    items: list[Item]


def _fields(text: str) -> list[tuple[int, str, str]]:
    """(line, label, content) for every graded field, in document order."""
    out: list[tuple[int, str, str]] = []
    current: tuple[int, str, list[str]] | None = None
    for n, raw in enumerate(text.splitlines(), start=1):
        m = _FIELD.match(raw)
        if m:
            label = (m.group("bold") or m.group("head") or "").strip()
            canon = next((g for g in GRADED if g.lower() == label.lower()), None)
            if canon is None and current is not None and _NESTED.match(raw):
                # A bold label on an indented or bulleted line inside a field
                # ("- **SOTA skipped:** (a) ...") is part of that field.
                current[2].append(raw)
                continue
            if current is not None:
                out.append((current[0], current[1], "\n".join(current[2]).strip()))
                current = None
            if canon is not None:
                current = (n, canon, [m.group("rest") or ""])
            continue
        if _BOUNDARY.match(raw):
            if current is not None:
                out.append((current[0], current[1], "\n".join(current[2]).strip()))
                current = None
            continue
        if current is not None:
            current[2].append(raw)
    if current is not None:
        out.append((current[0], current[1], "\n".join(current[2]).strip()))
    return out


def items(text: str) -> list[Item]:
    """Split a sheet into items. Each Ask starts one when the sheet has Asks;
    otherwise each Recommendation does. Fields before the first starter join it.
    Only items that actually make a recommendation are decision-sheet items."""
    fields = _fields(text)
    starter = "Ask" if any(f[1] == "Ask" for f in fields) else "Recommendation"
    result: list[Item] = []
    preamble: dict[str, str] = {}
    for line, label, content in fields:
        if label == starter:
            result.append(Item(line, dict(preamble) if not result else {}))
            preamble = {}
        target = result[-1].fields if result else preamble
        target.setdefault(label, content)
    return [i for i in result if "Recommendation" in i.fields]


_TABLE_ROW = re.compile(r"^[ \t]*\|(.*)\|[ \t]*$")
_TABLE_SEP = re.compile(r"^[ \t]*\|?[ \t]*:?-{3,}:?[ \t]*(?:\|[ \t]*:?-{3,}:?[ \t]*)*\|?[ \t]*$")


def _column_label(header: str) -> str | None:
    """Map a table header cell to a graded field, by the word it contains."""
    h = header.strip().strip("*").lower()
    if "recommend" in h:
        return "Recommendation"
    if "sota" in h:
        return "SOTA"
    if "delta" in h:
        return "Delta"
    if h in ("ask", "decision", "question"):
        return "Ask"
    return None


def _cells(row: str) -> list[str]:
    m = _TABLE_ROW.match(row)
    return [c.strip() for c in m.group(1).split("|")] if m else []


def tables(text: str) -> list[Table]:
    """Markdown tables with a Recommendation column. Each body row is an item.
    A docket written as a table is a decision sheet like any other."""
    lines = text.splitlines()
    found: list[Table] = []
    i = 0
    while i + 1 < len(lines):
        header, sep = lines[i], lines[i + 1]
        if _TABLE_ROW.match(header) and _TABLE_SEP.match(sep):
            labels = [_column_label(c) for c in _cells(header)]
            j = i + 2
            rows: list[Item] = []
            while j < len(lines) and _TABLE_ROW.match(lines[j]):
                cells = _cells(lines[j])
                fields = {lab: cells[k] for k, lab in enumerate(labels) if lab and k < len(cells)}
                rows.append(Item(j + 1, fields))
                j += 1
            if "Recommendation" in labels:
                found.append(Table(i + 1, {lab for lab in labels if lab}, rows))
            i = j
            continue
        i += 1
    return found


def _first_sentence(text: str) -> str:
    first_line = text.strip().splitlines()[0] if text.strip() else ""
    return re.split(r"(?<=[.!?])\s", first_line, maxsplit=1)[0]


def grade_delta(delta: str) -> str | None:
    """None when the Delta conforms; otherwise the reason it does not."""
    if not delta.strip():
        return "the Delta field is empty; state 'This IS the SOTA approach — no delta.' or the four fields"
    if _NO_DELTA.search(_first_sentence(delta)) or _NONE.match(delta):
        return None
    marks = list(_MARKER.finditer(delta))
    order = [m.group(1) for m in marks]
    # The first occurrence of each marker, which must run a, b, c, d in order.
    firsts: dict[str, re.Match[str]] = {}
    for m in marks:
        firsts.setdefault(m.group(1), m)
    missing = [k for k in "abcd" if k not in firsts]
    if missing:
        return (
            "a non-SOTA pick must carry principles.md §2.4's four delta fields inline, "
            f"marked (a)-(d); missing {', '.join(f'({k})' for k in missing)}"
        )
    seq = [firsts[k] for k in "abcd"]
    if [m.start() for m in seq] != sorted(m.start() for m in seq):
        return f"the delta markers are out of order ({' '.join(f'({k})' for k in order)}); write (a), (b), (c), (d)"
    bounds = [m.end() for m in seq]
    starts = [m.start() for m in seq[1:]] + [len(delta)]
    for k, begin, end in zip("abcd", bounds, starts, strict=True):
        if len(re.findall(r"\w+", delta[begin:end])) < _MIN_FIELD_WORDS:
            return f"delta field ({k}) has no content"
    return None


def _grade_item(where: str, item: Item) -> list[str]:
    findings = [
        f"{where}: no {label}. {_ALL_FIELDS} ({_RULE})."
        for label in ("SOTA", "Delta")
        if not item.fields.get(label, "").strip()
    ]
    delta = item.fields.get("Delta", "")
    if delta.strip():
        reason = grade_delta(delta)
        if reason:
            findings.append(f"{where}: {reason} ({_RULE} — the default pick).")
    return findings


def check(text: str) -> tuple[int, list[str]]:
    """Return (items graded, findings). A table row is an item; a table lacking
    the SOTA or Delta column is one finding, and its rows count as graded."""
    findings: list[str] = []
    graded = 0
    for n, item in enumerate(items(text), start=1):
        graded += 1
        findings.extend(_grade_item(f"item {n} (line {item.line})", item))
    for table in tables(text):
        graded += len(table.items)
        missing = [c for c in ("SOTA", "Delta") if c not in table.columns]
        if missing:
            findings.append(
                f"table at line {table.line}: a Recommendation column with no "
                f"{' or '.join(missing)} column. {_ALL_FIELDS} ({_RULE})."
            )
            continue
        for row in table.items:
            findings.extend(_grade_item(f"table row (line {row.line})", row))
    return graded, findings


def _read(check_path: str | None, from_env: str | None) -> str | None:
    if from_env:
        return os.environ.get(from_env)
    if check_path == "-":
        return sys.stdin.read()
    try:
        return Path(str(check_path)).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"::error::cannot read {check_path}: {exc}")
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Grade a decision sheet's SOTA and Delta fields.")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--check", metavar="PATH", help="a decision sheet file, or - for stdin")
    src.add_argument("--from-env", metavar="VAR", help="read the sheet from this environment variable")
    args = parser.parse_args(argv)
    check_path: str | None = args.check
    from_env: str | None = args.from_env

    text = _read(check_path, from_env)
    if text is None:
        if from_env:
            print(f"::error::{from_env} is not set; ungraded is not compliant")
        return 1
    count, findings = check(text)
    for f in findings:
        print(f"::error::{f}")
    print(f"decision sheet: {count} item(s) graded, {len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
