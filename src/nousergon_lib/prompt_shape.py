"""Prompt-shape lint: no volatile placeholder ahead of cacheable static text.

WHAT IT MEASURES
Prompt caching keys on the LEADING token sequence. A token that changes per
call invalidates everything after it, so the cost of a volatile token is not
the token itself — it is the STATIC CONTENT STRANDED BEHIND IT, which can no
longer be cached. That stranded count is what this lint measures, because it
is the actual harm rather than a proxy for it. One timestamp at the head of a
system prompt is enough to take an agentic loop's cache hit rate to zero.

WHY A RATCHET AND NOT A THRESHOLD
An existing prompt corpus usually strands static content already, so a hard
threshold would fail every change on day one and be switched off within a
week. Instead each template's count is recorded in a baseline file, and the
gate is directional: a count may fall, never rise. New prefix templates must
declare themselves, and an entry whose template is gone fails too. Each
baseline entry is a standing invitation to lower it. The placeholders that
count as volatile are in ``VOLATILE_PLACEHOLDERS``.

ROLE MATTERS, OR THE LINT IS NOISE
`*_user.txt` templates are the post-breakpoint USER turn. Volatile-first is
correct there — that is where the per-call content is supposed to live.
Linting them as violations would flag correct code and train people to ignore
the tool. Only PREFIX templates (rendered into a cached system block, or into
a single blob whose head is the de-facto prefix) are gated.

Usage:
    python3 -m nousergon_lib.prompt_shape --prompts-dir DIR --baseline FILE
    python3 -m nousergon_lib.prompt_shape --prompts-dir DIR --baseline FILE --report
    python3 -m nousergon_lib.prompt_shape --prompts-dir DIR --baseline FILE --update-baseline
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Literal, TypedDict, cast


class PromptShape(TypedDict):
    """Measured cache shape for one prompt template."""

    role: Literal["prefix", "suffix"]
    first_volatile_line: int | None
    stranded_static_lines: int


class BaselinePayload(TypedDict):
    """On-disk prompt-shape baseline schema."""

    _comment: str
    files: dict[str, PromptShape]


class Arguments(argparse.Namespace):
    """Command-line arguments accepted by this lint."""

    prompts_dir: Path
    baseline: Path
    report: bool
    update_baseline: bool
    rule: str | None


#: The ``_comment`` written into a baseline by :func:`update_baseline`.
BASELINE_COMMENT = (
    "Baseline for nousergon_lib.prompt_shape. stranded_static_lines = static "
    "lines sitting BELOW the first volatile placeholder, i.e. content that can "
    "no longer be cached. These numbers may only DECREASE. Raising one is not a fix."
)

# Placeholders whose value changes per call, per day, or per fanned-out item.
# Anything here invalidates a cached prefix from its position onward.
VOLATILE_PLACEHOLDERS = {
    # temporal — always tail-only
    "run_date",
    "trading_day",
    "calendar_date",
    "prior_date",
    "today",
    "as_of",
    "now",
    "timestamp",
    "date",
    # per-run identity
    "run_id",
    "correlation_id",
    "uuid",
    "request_id",
    # per-item, in a fan-out
    "ticker",
    "tickers",
    "sector",
    "team_id",
    "team_title",
    "agent_id",
    "agent_input",
    "agent_output",
    "candidates_text",
    "candidate",
    "event_context",
    "update_reason",
    "triggers_csv",
    # per-run counts and state
    "n_picks",
    "universe_size",
    "open_slots",
    "quant_top_n",
    "regime",
    "market_regime",
    "mode",
    "prior_cycle_scorecard",
    "focus_str",
    "snapshot",
    "prior_report",
}

_PLACEHOLDER = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")

# A template whose rendered output is the post-breakpoint user turn. Volatile
# content belongs at its head; gating it would flag correct code.
SUFFIX_SUFFIXES = ("_user.txt",)


def classify(path: Path) -> Literal["prefix", "suffix"]:
    """prefix | suffix — whether this template's head is cacheable surface."""
    return "suffix" if path.name.endswith(SUFFIX_SUFFIXES) else "prefix"


def stranded_static_lines(text: str) -> tuple[int | None, int]:
    """Return (line number of first volatile placeholder, stranded lines).

    "Stranded" = non-blank lines after that point which are themselves static.
    Those are the lines that could have been cached and now cannot be.
    """
    lines = text.splitlines()
    first: int | None = None
    for i, line in enumerate(lines, start=1):
        if line.lstrip().startswith("#"):
            continue
        names = set(_PLACEHOLDER.findall(line))
        if names & VOLATILE_PLACEHOLDERS:
            first = i
            break
    if first is None:
        return None, 0

    stranded = 0
    for line in lines[first:]:
        if not line.strip():
            continue
        names = set(_PLACEHOLDER.findall(line))
        if names & VOLATILE_PLACEHOLDERS:
            continue
        stranded += 1
    return first, stranded


def scan(prompts_dir: Path) -> dict[str, PromptShape]:
    """Measure every ``*.txt`` template directly under ``prompts_dir``."""
    out: dict[str, PromptShape] = {}
    for path in sorted(prompts_dir.glob("*.txt")):
        first, stranded = stranded_static_lines(path.read_text())
        out[path.name] = {
            "role": classify(path),
            "first_volatile_line": first,
            "stranded_static_lines": stranded,
        }
    return out


def load_baseline(baseline_path: Path) -> dict[str, PromptShape]:
    """The baseline's ``files`` map; an absent file is an empty baseline."""
    if not baseline_path.exists():
        return {}
    payload = cast(BaselinePayload, json.loads(baseline_path.read_text()))
    return payload["files"]


def check(
    current: dict[str, PromptShape],
    baseline: dict[str, PromptShape],
    baseline_name: str,
    rule: str | None = None,
) -> int:
    """Grade ``current`` against ``baseline``: 0 when no prefix template
    regressed, 1 otherwise. ``baseline_name`` is named in the advice."""
    failures: list[str] = []
    improvements: list[str] = []

    for name, cur in sorted(current.items()):
        if cur["role"] == "suffix":
            continue
        base = baseline.get(name)
        if base is None:
            failures.append(
                f"{name}: NEW prefix template with {cur['stranded_static_lines']} "
                f"stranded static lines and no baseline entry.\n"
                f"    Put volatile placeholders at the TAIL so the static block "
                f"above them stays cacheable. If the shape is unavoidable, add it "
                f"to {baseline_name} with --update-baseline and say why in "
                f"the PR."
            )
            continue
        allowed = base["stranded_static_lines"]
        actual = cur["stranded_static_lines"]
        if actual > allowed:
            failures.append(
                f"{name}: stranded static lines rose {allowed} -> {actual} "
                f"(first volatile placeholder at line {cur['first_volatile_line']}).\n"
                f"    Content moved BELOW a volatile placeholder, or a volatile "
                f"placeholder moved UP. Either way that content can no longer be "
                f"cached. Move the volatile placeholder down, not the baseline up."
            )
        elif actual < allowed:
            improvements.append(f"{name}: {allowed} -> {actual}")

    for name in sorted(set(baseline) - set(current)):
        failures.append(f"{name}: in the baseline but no longer exists — remove the entry.")

    if improvements:
        print("Prompt shape improved (lower the baseline with --update-baseline):")
        for line in improvements:
            print(f"  ✓ {line}")
        print()

    if failures:
        cited = f" ({rule})" if rule else ""
        print(f"Prompt-shape lint FAILED{cited}:\n", file=sys.stderr)
        for f in failures:
            print(f"  ✗ {f}\n", file=sys.stderr)
        return 1

    gated = sum(1 for v in current.values() if v["role"] == "prefix")
    print(f"Prompt-shape lint passed — {gated} prefix templates, none regressed.")
    return 0


def report(current: dict[str, PromptShape]) -> int:
    """Print the ranked stranded-line table. Never fails."""
    rows = sorted(current.items(), key=lambda kv: -kv[1]["stranded_static_lines"])
    print(f"{'template':<46}{'role':>8}{'1st_vol':>9}{'stranded':>10}")
    print("-" * 73)
    for name, v in rows:
        first = v["first_volatile_line"] if v["first_volatile_line"] else "-"
        print(f"{name:<46}{v['role']:>8}{str(first):>9}{v['stranded_static_lines']:>10}")
    total = sum(v["stranded_static_lines"] for v in current.values() if v["role"] == "prefix")
    print(f"\nTotal stranded static lines across prefix templates: {total}")
    return 0


def update_baseline(current: dict[str, PromptShape], baseline_path: Path) -> int:
    """Write every prefix template's current shape as the new baseline."""
    payload: BaselinePayload = {
        "_comment": BASELINE_COMMENT,
        "files": {k: v for k, v in current.items() if v["role"] == "prefix"},
    }
    baseline_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    print(f"Baseline written: {baseline_path}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--prompts-dir", type=Path, required=True,
                    help="directory of *.txt prompt templates")
    ap.add_argument("--baseline", type=Path, required=True,
                    help="the JSON baseline file")
    ap.add_argument("--report", action="store_true", help="ranked table, no gate")
    ap.add_argument("--update-baseline", action="store_true")
    ap.add_argument("--rule", default=None,
                    help="the operator's rule this gate enforces, cited in the failure line")
    args = ap.parse_args(argv, namespace=Arguments())

    if not args.prompts_dir.exists():
        print(f"prompts dir not found: {args.prompts_dir}", file=sys.stderr)
        return 1
    if args.report:
        return report(scan(args.prompts_dir))
    if args.update_baseline:
        return update_baseline(scan(args.prompts_dir), args.baseline)
    return check(scan(args.prompts_dir), load_baseline(args.baseline), args.baseline.name, args.rule)


if __name__ == "__main__":
    sys.exit(main())
