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
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import yaml
from pydantic import ValidationError

from nousergon_lib.redline.diff import Finding, classify, lines_of
from nousergon_lib.redline.git import classify_git, commits, git_changes
from nousergon_lib.redline.policy import load_policy


def _row(sha: str, base: str | None, found: list[Finding]) -> str:
    findings = [{"line": f.line, "path": f.path, "rule": f.rule, "detail": f.detail, "text": f.text()}
                for f in found]
    return json.dumps({"sha": sha, "base": base, "red_lines": lines_of(found), "findings": findings})


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="nousergon-redline", description=(__doc__ or "").splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    cl = sub.add_parser("classify", help="classify commits (exit 1: any red line, 2: could not classify)")
    cl.add_argument("rev", nargs="+", help="a commit, or BASE..HEAD for each commit of the range")
    cl.add_argument("--policy", type=Path, required=True, help="the red-line policy file (YAML or JSON)")
    cl.add_argument("--repo", required=True, help="the repository's name, selecting its trading paths")
    cl.add_argument("--root", type=Path, default=Path.cwd(), help="the Git clone (default: the current directory)")
    cl.add_argument("--against", metavar="BASE",
                    help="also grade the delta from BASE to each REV's last commit as one change set, trailers excluded")
    args = ap.parse_args(argv)
    root: Path = args.root
    repo: str = args.repo
    try:
        policy = load_policy(args.policy)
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
    except (OSError, yaml.YAMLError, ValidationError, subprocess.CalledProcessError,
            subprocess.TimeoutExpired) as exc:
        print(f"nousergon-redline: could not classify: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print("\n".join(rows))
    return 1 if red else 0


if __name__ == "__main__":
    sys.exit(main())
