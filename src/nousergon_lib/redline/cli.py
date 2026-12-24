"""``nousergon-redline``: the red lines each commit of a Git clone is on.

EXIT CODES ARE THE CONTRACT::

    0  classified, no red line
    1  classified, at least one red line
    2  COULD NOT CLASSIFY (bad policy, unknown revision, unreadable range), cause on stderr

A caller that lands changes treats any nonzero status as a hold.

Each classified unit prints one JSON object on its own stdout line::

    {"sha": "<40 hex>", "base": "<rev>" | null, "red_lines": [1, 3],
     "findings": [{"line": 3, "path": "...", "rule": "...", "detail": "...", "text": "red line 3 [...] ..."}]}

``change`` grades what a pull request would merge, as one change under the rules that BASE itself keeps, and
prints the ``text`` of each finding on its own line, for a person to read.

``base`` is null for a commit graded on its own (its ``Red-line:`` trailers count) and the ``--against``
revision for a delta graded as one change set (no trailers). An empty range prints nothing and exits 0.

``parity`` is the cutover gate while a second classifier still runs (the copy this one replaces). It
chooses its own comparison set: every commit in ``--base..--head`` (``--head`` an exact 40-hex SHA,
``--base`` the trusted ref) plus the newest ``--window`` commits on ``--base``. It runs the reference
classifier once, ``--reference-cmd "<argv>"`` with those SHAs appended, in the clone; that command must
print one row per SHA in order, in the classify row shape above (a finding may also be its ``text``
string alone), and exit 0 or 1. It classifies each SHA here and compares the red lines and the
(line, path, rule) set. Exit 0: every commit agrees; 1: drift, one JSON line per disagreeing commit;
2: could not compare (bad refs, a failed or short reference run, a malformed row). A summary ends stdout::

    {"commits": 52, "drift": 0, "red": 3,
     "classifier_version": "<version>", "policy_loader": "<qualified name>"}
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
from collections.abc import Sequence
from importlib.metadata import version
from pathlib import Path
from typing import cast

import yaml
from pydantic import ValidationError

from nousergon_lib.redline.diff import Finding, classify, lines_of
from nousergon_lib.redline.git import classify_change, classify_git, commits, git_changes, recent
from nousergon_lib.redline.policy import PolicyError, RedLinePolicy, load_policy, policy_at


def _artifact() -> dict[str, str]:
    return {
        "classifier_version": version("nousergon-lib"),
        "policy_loader": f"{load_policy.__module__}.{load_policy.__qualname__}",
    }


def _row(sha: str, base: str | None, found: list[Finding]) -> str:
    findings = [{"line": f.line, "path": f.path, "rule": f.rule, "detail": f.detail, "text": f.text()}
                for f in found]
    return json.dumps({"sha": sha, "base": base, "red_lines": lines_of(found), "findings": findings, **_artifact()})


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


def _reference_rows(root: Path, command: str, shas: list[str]) -> list[dict[str, object]]:
    argv = [*shlex.split(command), *shas]
    proc = subprocess.run(argv, cwd=root, capture_output=True, text=True, check=False, timeout=3600)
    if proc.returncode not in (0, 1):
        raise ValueError(f"reference classifier exited {proc.returncode}: {proc.stderr.strip()[-300:]}")
    rows: list[dict[str, object]] = []
    for raw in filter(str.strip, proc.stdout.splitlines()):
        doc: object = json.loads(raw)
        if not isinstance(doc, dict):
            raise ValueError("a reference row is not an object")
        rows.append(cast(dict[str, object], doc))
    if [r.get("sha") for r in rows] != shas:
        raise ValueError(f"reference classifier returned {len(rows)} rows for {len(shas)} commits, or out of order")
    return rows


def comparison_set(root: Path, base: str, head: str, window: int) -> list[str]:
    """Every commit in base..head, then the newest ``window`` commits on base, oldest first, each once."""
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise ValueError("--head must be an exact 40-hex commit SHA")
    if window < 1:
        raise ValueError("--window must be at least 1")
    trusted = commits(root, base)[0]
    return list(dict.fromkeys(commits(root, f"{trusted}..{head}") + recent(root, trusted, window)))


def _parity(root: Path, repo: str, policy: RedLinePolicy, shas: list[str], command: str) -> int:
    drift = red = 0
    for row in _reference_rows(root, command, shas):
        sha, lines, findings = str(row.get("sha")), row.get("red_lines"), row.get("findings")
        if not isinstance(lines, list) or not isinstance(findings, list):
            raise ValueError(f"reference row {sha} lacks red_lines or findings")
        theirs = (sorted(cast(list[int], lines)), sorted({_reference_key(f) for f in cast(list[object], findings)}))
        found = classify_git(root, repo, sha, policy)
        ours = (lines_of(found), sorted({(f.line, f.path, f.rule) for f in found}))
        red += bool(theirs[0] or ours[0])
        if theirs != ours:
            drift += 1
            print(json.dumps({"sha": sha, "reference": {"red_lines": theirs[0], "findings": theirs[1]},
                              "ours": {"red_lines": ours[0], "findings": ours[1]}}))
    print(json.dumps({"commits": len(shas), "drift": drift, "red": red, **_artifact()}))
    return 1 if drift else 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="nousergon-redline", description=(__doc__ or "").splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    cl = sub.add_parser("classify", help="classify commits (exit 1: any red line, 2: could not classify)")
    cl.add_argument("rev", nargs="+", help="a commit, or BASE..HEAD for each commit of the range")
    cl.add_argument("--against", metavar="BASE",
                    help="also grade the delta from BASE to each REV's last commit as one change set, trailers excluded")
    ch = sub.add_parser("change", help="classify a pull request as one change, by the policy file of its base")
    ch.add_argument("base", help="the trusted commit it would merge into")
    ch.add_argument("head", help="its last commit")
    pa = sub.add_parser("parity", help="run another classifier beside this one (exit 1: drift, 2: could not compare)")
    pa.add_argument("--expected-version", help="required installed nousergon-lib version")
    pa.add_argument("--base", required=True, help="the trusted ref (e.g. origin/main)")
    pa.add_argument("--head", required=True, help="the exact head SHA under test")
    pa.add_argument("--window", type=int, default=50, help="newest commits on --base also compared (default 50)")
    pa.add_argument("--reference-cmd", required=True,
                    help="the other classifier's command; the SHAs are appended, one JSON row per SHA expected")
    for p in (cl, pa):
        p.add_argument("--policy", type=Path, required=True, help="the red-line policy file (YAML or JSON)")
    for p in (cl, ch, pa):
        p.add_argument("--repo", required=True, help="the repository's name, selecting its trading paths")
        p.add_argument("--root", type=Path, default=Path.cwd(), help="the Git clone (default: the current directory)")
    args = ap.parse_args(argv)
    root: Path = args.root
    repo: str = args.repo
    try:
        if args.cmd == "parity" and args.expected_version is not None:
            installed = _artifact()["classifier_version"]
            if installed != args.expected_version:
                raise ValueError(f"expected classifier {args.expected_version}, installed {installed}")
        if args.cmd == "change":
            on = classify_change(root, repo, args.base, args.head, policy_at(root, args.base))
            for finding in on:
                print(finding.text())
            return 1 if on else 0
        policy = load_policy(args.policy)
        if args.cmd == "parity":
            shas = comparison_set(root, str(args.base), str(args.head), int(args.window))
            return _parity(root, repo, policy, shas, str(args.reference_cmd))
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
