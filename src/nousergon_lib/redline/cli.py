"""``nousergon-redline``: the red lines each commit of a Git clone is on.

EXIT CODES ARE THE CONTRACT::

    0  classified, no red line
    1  classified, at least one red line
    2  COULD NOT CLASSIFY (bad policy, unknown revision, unreadable range), cause on stderr

A caller that lands changes treats any nonzero status as a hold.

Each classified unit prints one JSON object on its own stdout line::

    {"sha": "<40 hex>", "base": "<rev>" | null, "red_lines": [1, 3],
     "findings": [{"line": 3, "path": "...", "rule": "...", "detail": "...", "text": "red line 3 [...] ..."}]}

``base`` is null for a commit graded on its own (its ``Red-line:`` trailers count) and the ``--against``
revision for a delta graded as one change set (no trailers). An empty range prints nothing and exits 0.

``parity`` is the cutover gate while a second classifier still runs (the copy this one replaces). It
reads that classifier's verdicts as JSON lines, ``--reference FILE`` (``-`` for stdin), each with a
``sha``, an optional ``base`` (as above), ``red_lines`` and ``findings``, where a finding is either an
object with ``line``, ``path`` and ``rule`` or the ``text`` string (``red line N [rule] path: detail``).
It classifies each row's commit here and compares the red lines and the (line, path, rule) set. Exit 0:
every row agrees; 1: drift, one JSON line per disagreeing row; 2: could not compare (an empty or
malformed reference counts: a parity check over nothing proves nothing). A summary line ends stdout::

    {"rows": 12, "drift": 0, "red": 3}
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import yaml
from pydantic import ValidationError

from nousergon_lib.redline.diff import Finding, classify, lines_of
from nousergon_lib.redline.git import classify_git, commits, git_changes
from nousergon_lib.redline.policy import PolicyError, RedLinePolicy, load_policy


def _row(sha: str, base: str | None, found: list[Finding]) -> str:
    findings = [{"line": f.line, "path": f.path, "rule": f.rule, "detail": f.detail, "text": f.text()}
                for f in found]
    return json.dumps({"sha": sha, "base": base, "red_lines": lines_of(found), "findings": findings})


Key = tuple[int, str, str]
_TEXT = re.compile(r"^red line ([1-5]) \[([^\]]+)\] (.+?): ")


def _reference_key(finding: object) -> Key:
    if isinstance(finding, str):
        m = _TEXT.match(finding)
        if m is None:
            raise ValueError(f"unparseable reference finding {finding[:80]!r}")
        return int(m[1]), m[3], m[2]
    if isinstance(finding, dict):
        row = cast(dict[str, object], finding)
        line, path, rule = row.get("line"), row.get("path"), row.get("rule")
        if isinstance(line, int) and isinstance(path, str) and isinstance(rule, str):
            return line, path, rule
    raise ValueError("a reference finding is neither a text nor a {line, path, rule} object")


def _parity(root: Path, repo: str, policy: RedLinePolicy, reference: list[str]) -> int:
    rows = [ln for ln in reference if ln.strip()]
    if not rows:
        raise ValueError("empty reference: no verdicts to compare")
    drift = red = 0
    for raw in rows:
        doc: object = json.loads(raw)
        if not isinstance(doc, dict):
            raise ValueError("a reference row is not an object")
        row = cast(dict[str, object], doc)
        sha, base, lines, findings = row.get("sha"), row.get("base"), row.get("red_lines"), row.get("findings")
        if not isinstance(sha, str) or not (base is None or isinstance(base, str)) \
                or not isinstance(lines, list) or not isinstance(findings, list):
            raise ValueError("a reference row lacks sha, red_lines or findings")
        theirs = (sorted(cast(list[int], lines)), sorted({_reference_key(f) for f in cast(list[object], findings)}))
        found = (classify(repo, git_changes(root, sha, base=base), policy) if base
                 else classify_git(root, repo, sha, policy))
        ours = (lines_of(found), sorted({(f.line, f.path, f.rule) for f in found}))
        red += bool(theirs[0] or ours[0])
        if theirs != ours:
            drift += 1
            print(json.dumps({"sha": sha, "base": base, "reference": {"red_lines": theirs[0], "findings": theirs[1]},
                              "ours": {"red_lines": ours[0], "findings": ours[1]}}))
    print(json.dumps({"rows": len(rows), "drift": drift, "red": red}))
    return 1 if drift else 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="nousergon-redline", description=(__doc__ or "").splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    cl = sub.add_parser("classify", help="classify commits (exit 1: any red line, 2: could not classify)")
    cl.add_argument("rev", nargs="+", help="a commit, or BASE..HEAD for each commit of the range")
    cl.add_argument("--against", metavar="BASE",
                    help="also grade the delta from BASE to each REV's last commit as one change set, trailers excluded")
    pa = sub.add_parser("parity", help="compare another classifier's verdicts (exit 1: drift, 2: could not compare)")
    pa.add_argument("--reference", required=True, help="JSON lines of the other classifier's verdicts, or -")
    for p in (cl, pa):
        p.add_argument("--policy", type=Path, required=True, help="the red-line policy file (YAML or JSON)")
        p.add_argument("--repo", required=True, help="the repository's name, selecting its trading paths")
        p.add_argument("--root", type=Path, default=Path.cwd(), help="the Git clone (default: the current directory)")
    args = ap.parse_args(argv)
    root: Path = args.root
    repo: str = args.repo
    try:
        policy = load_policy(args.policy)
        if args.cmd == "parity":
            ref = str(args.reference)
            text = sys.stdin.read() if ref == "-" else Path(ref).read_text(encoding="utf-8")
            return _parity(root, repo, policy, text.splitlines())
        rows: list[str] = []
        red = False
        for rev in args.rev:
            shas = commits(root, rev)
            for sha in shas:
                found = classify_git(root, repo, sha, policy)
                red = red or bool(found)
                rows.append(_row(sha, None, found))
            if args.against and shas:
                delta = classify(repo, git_changes(root, shas[-1], base=args.against), policy)
                red = red or bool(delta)
                rows.append(_row(shas[-1], args.against, delta))
    except (OSError, ValueError, yaml.YAMLError, ValidationError, PolicyError, subprocess.CalledProcessError,
            subprocess.TimeoutExpired) as exc:
        print(f"nousergon-redline: could not classify: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print("\n".join(rows))
    return 1 if red else 0


if __name__ == "__main__":
    sys.exit(main())
