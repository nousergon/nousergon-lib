"""Decision-sheet grader: the default pick is SOTA, and a non-SOTA pick carries
its delta inline.

``engagement-protocol-policy.md`` § Ruling requests — the default pick. A
decision sheet is any written set of ruling requests: a docket, a Decision
Queue item body, or a PR body asking for a ruling. On every item the
recommended option is the SOTA option unless a delta is recorded, and a
recorded delta is ``principles.md`` §2.4's four fields, marked ``(a)`` to
``(d)``, inline in the item's Delta field.

ONE HOME. This module is the single definition of the grade. Consumers
import it (or run ``python -m nousergon_lib.decision_sheet``) instead of
carrying a copy; a vendored copy held equal by a pinned hash is the failure
this replaces.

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
import hashlib
import os
import re
import sys
from collections.abc import Sequence, Set
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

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
    for i, k in enumerate("abcd"):
        if len(re.findall(r"\w+", delta[bounds[i] : starts[i]])) < _MIN_FIELD_WORDS:
            return f"delta field ({k}) has no content"
    return None


class _AskBlockMetadata(TypedDict, total=False):
    body: str | None
    labels: Sequence[str] | None
    author: str | None
    created_at: str | None
    state: str | None


class AskBlockItem(_AskBlockMetadata):
    """Decision item with its full body and routing metadata."""

    id: str


class AskBlockGrade(TypedDict):
    """Structured grade for a single decision item body."""

    id: str
    state: str | None
    labels: list[str]
    author: str | None
    created_at: str | None
    body_chars: int
    body_sha256: str
    automated: bool
    grandfathered: bool
    fields: dict[str, str | None]
    missing: list[str]
    plain_label_only: list[str]
    delta_finding: str | None
    compliant: bool


class _FieldForm(TypedDict):
    form: str | None
    plain_only: bool
    content: bool


_FENCE_RE = re.compile(r"^(```|~~~).*?^\1[^\n]*$", re.M | re.S)


def _label_re(label: str) -> str:
    # "Closes when" also matches "Closes-when" / "Closes  when".
    return r"[\s-]+".join(re.escape(w) for w in label.split())


def _field_forms(body: str, ask_fields: Sequence[str]) -> dict[str, _FieldForm]:
    """For each field: the accepted form found (bold / heading / combined heading),
    whether only a non-canonical plain ``Label:`` line exists, and whether content follows."""
    text = _FENCE_RE.sub("", body or "")
    lines = text.splitlines()
    out: dict[str, _FieldForm] = {}
    for field in ask_fields:
        lab = _label_re(field)
        # "**Ask:**", "**Ask**:", "**Ask (operator action):**", "**Recommendation: (a).** ..."
        bold = re.compile(rf"\*\*\s*{lab}\s*(?:\([^)\n]*\))?\s*(?::\s*\*\*|\*\*\s*:|:)(.*)$", re.I)
        plain = re.compile(rf"^\s*(?:[-*]\s+)?`?{lab}`?\s*:(.*)$", re.I)
        heading = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
        found: _FieldForm = {"form": None, "plain_only": False, "content": False}
        for i, line in enumerate(lines):
            m = bold.search(line)
            form = None
            rest = ""
            if m:
                form, rest = "bold", m.group(1)
            else:
                h = heading.match(line)
                if h:
                    htext = re.sub(r"\s*\([^)]*\)?\s*$", "", h.group(1))  # "## Ask (operator, ...)"
                    parts = [p.strip() for p in re.split(r"\s*(?:/|,|&|\+|\band\b)\s*", htext)]
                    names = [re.sub(r"[:*_`]", "", p).strip() for p in parts]
                    hits = [n for n in names if re.fullmatch(lab, n, re.I)]
                    if hits:
                        form = "heading" if len(names) == 1 else "heading_combined"
            if form is None:
                if plain.match(line) and found["form"] is None:
                    found["plain_only"] = True
                continue
            content = bool(re.search(r"[A-Za-z0-9]", rest))
            if not content:
                for nxt in lines[i + 1 : i + 6]:
                    if not nxt.strip():
                        continue
                    starts_field = heading.match(nxt) or any(
                        re.search(rf"^\W*\*\*\s*{_label_re(f)}\b", nxt, re.I) for f in ask_fields
                    )
                    content = not starts_field and bool(re.search(r"[A-Za-z0-9]", nxt))
                    break
            if found["form"] is None or (content and not found["content"]):
                found = {"form": form, "plain_only": False, "content": content}
            if found["content"]:
                break
        out[field] = found
    return out


_DELTA_BOLD = re.compile(r"\*\*\s*Delta\s*(?:\([^)\n]*\))?\s*(?::\s*\*\*|\*\*\s*:|:)(.*)$", re.I)
_DELTA_LINE_START = re.compile(r"^\s*(?:[-*]\s+)?\*\*\s*Delta\b", re.I)
_DELTA_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+\**Delta\**\s*(?:\([^)\n]*\))?\s*:?\s*#*\s*$", re.I)
_SOFT_WRAP = re.compile(r"[ \t]*\n[ \t]*(?=\S)")
#: A line that ends a field: a bold label opening a line (not indented or
#: bulleted, which is a sub-label inside the field), a heading, or a rule.
_FIELD_END = re.compile(r"^(?:\*\*[A-Za-z][^*\n]*?(?::\s*\*\*|\*\*\s*:)|\s{0,3}#{1,6}\s|\s*(?:---+|___+)\s*$)")


def delta_text(body: str, *, ask_fields: Sequence[str]) -> str | None:
    """The full text of the item's Delta field (all its lines), or None when the
    field is absent or only appears under a combined heading (``## SOTA / Delta``),
    where the Delta's own text cannot be told apart. Pure."""
    lines = _FENCE_RE.sub("", body or "").splitlines()
    # A field that opens its line wins over a mention mid-line (prose quoting
    # "`**Delta:**`"); a mid-line field ("**SOTA:** x. **Delta:** none.") is
    # the fallback.
    starts = [i for i, ln in enumerate(lines) if _DELTA_LINE_START.match(ln) or _DELTA_HEADING.match(ln)]
    starts = starts or [i for i, ln in enumerate(lines) if _DELTA_BOLD.search(ln)]
    for i in starts[:1]:
        line = lines[i]
        m = _DELTA_BOLD.search(line)
        parts = [m.group(1)] if m and not _DELTA_HEADING.match(line) else []
        for nxt in lines[i + 1 :]:
            if _FIELD_END.match(nxt):
                break
            parts.append(nxt)
        text = "\n".join(parts)
        # The next item-shape field ends the Delta even mid-line, as in a
        # one-paragraph body ("... **Delta:** none. **Closes when:** ...").
        other_fields = "|".join(_label_re(field) for field in ask_fields if field != "Delta")
        nxt_field = (
            re.search(
                r"\*\*\s*(?:" + other_fields + r")\b[^*\n]*?(?::\s*\*\*|\*\*\s*:)",
                text,
                re.I,
            )
            if other_fields
            else None
        )
        if nxt_field:
            text = text[: nxt_field.start()]
        # A single newline inside a paragraph is a soft wrap in Markdown, not a
        # sentence or line boundary the grade should see.
        return _SOFT_WRAP.sub(" ", text).strip()
    return None


def grade_ask_block(
    item: AskBlockItem,
    *,
    ask_fields: Sequence[str],
    decision_labels: Set[str],
    automated_authors: Set[str],
    automated_markers: Sequence[str],
    grandfather_before: str,
    delta_grade_from: str,
) -> AskBlockGrade:
    """Grade the full item body and return the field forms and findings.

    The caller supplies its field names, label vocabulary, automation signals,
    and ISO date cutoffs. Bold labels and headings count when they have content.
    Automated items may omit Recommendation and Delta. The Delta content grade
    applies on and after its cutoff, and grandfathered items pass regardless.
    """
    labels = sorted(set(item.get("labels") or ()) & decision_labels)
    body = item.get("body") or ""
    forms = _field_forms(body, ask_fields)
    automated = item.get("author") in automated_authors or any(m in body for m in automated_markers)
    created = (item.get("created_at") or "")[:10]
    grandfathered = bool(created) and created < grandfather_before
    required = [f for f in ask_fields if not (automated and f in ("Recommendation", "Delta"))]
    missing = [f for f in required if not (forms[f]["form"] and forms[f]["content"])]
    plain_only = [f for f in missing if forms[f]["plain_only"]]
    delta_finding = None
    if "Delta" not in missing and bool(created) and created >= delta_grade_from:
        delta = delta_text(body, ask_fields=ask_fields)
        if delta is not None:
            delta_finding = grade_delta(delta)
    return {
        "id": item["id"],
        "state": item.get("state"),
        "labels": labels,
        "author": item.get("author"),
        "created_at": item.get("created_at"),
        "body_chars": len(body),
        "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
        "automated": automated,
        "grandfathered": grandfathered,
        "fields": {f: forms[f]["form"] for f in ask_fields},
        "missing": missing,
        "plain_label_only": plain_only,
        "delta_finding": delta_finding,
        "compliant": grandfathered or not (missing or delta_finding),
    }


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
