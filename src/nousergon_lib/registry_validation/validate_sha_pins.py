"""Check GitHub Actions commit pins offline or resolve them through the GitHub API."""

from __future__ import annotations

import argparse
import os
import sys
from functools import partial
from pathlib import Path
from typing import IO, Literal, TypedDict, cast

from typing_extensions import NotRequired

from nousergon_lib import action_pins

EXIT_OK = 0
EXIT_VIOLATION = 1
EXIT_USAGE = 2
EXIT_UNMEASURED = 3

FindingSeverity = Literal["violation", "unmeasured"]


class Finding(TypedDict):
    """One pin-shape or pin-resolution finding."""

    severity: FindingSeverity
    file: str
    line: int
    ref: str
    sha: str | None
    error: str
    target_commit: NotRequired[str | None]


def _relpath(path: Path, root: Path | None) -> str:
    """Return repo-relative path, falling back to absolute when not under root."""
    if root is None:
        return str(path.resolve())
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(path.resolve())


def _resolution_finding(get: action_pins.GetFn, owner_repo: str, sha: str, base: Finding) -> Finding | None:
    try:
        verdict = action_pins.classify_object(get, owner_repo, sha)
    except action_pins.ResolutionError as exc:
        return {
            **base,
            "severity": "unmeasured",
            "error": (
                f"UNMEASURED — could not ask GitHub about {sha} in "
                f"{owner_repo}: {exc}. This says "
                "NOTHING about whether the pin is valid."
            ),
        }

    if verdict.kind is action_pins.ObjectKind.COMMIT:
        return None
    if verdict.detail == "tag_object":
        return {
            **base,
            "target_commit": verdict.target_sha,
            "error": (
                f"{sha} is an annotated tag object — use "
                f"{verdict.target_sha} (the target commit) instead. Actions "
                "fails at STARTUP on a tag-object SHA: zero jobs, zero "
                "check-runs, no signal."
            ),
        }
    if verdict.detail == "blob":
        detail = "the SHA names a blob object"
    elif verdict.kind is action_pins.ObjectKind.UNREADABLE:
        detail = "the repository is not visible to this token"
    else:
        detail = "404 — no such object in that repository"
    return {**base, "error": f"Cannot resolve {sha} in {owner_repo}: {detail}"}


def check_workflow_file(path: Path, get: action_pins.GetFn | None = None, *, root: Path | None = None) -> list[Finding]:
    """Check workflow pin shape and, when given a transport, object resolution."""
    findings: list[Finding] = []
    file = _relpath(path, root)
    for line, value in action_pins.iter_uses_lines(path.read_text()):
        parsed = action_pins.parse_uses(value)
        if parsed.kind is action_pins.UsesKind.SKIPPED:
            continue

        target, _, ref = value.partition("@")
        base: Finding = {
            "severity": "violation",
            "file": file,
            "line": line,
            "ref": target,
            "sha": ref or None,
            "error": "",
        }
        if parsed.kind is action_pins.UsesKind.UNPINNED:
            base["error"] = f"`uses: {value}` carries no `@<ref>` at all"
        elif parsed.kind is action_pins.UsesKind.UNPARSEABLE:
            base["error"] = f"`uses: {value}` is not a parseable `owner/repo[/path]@ref` reference"
        elif action_pins.ref_shape(parsed.ref) is not action_pins.RefShape.SHA:
            base["error"] = (
                f"`{target}` is pinned to `{ref}`, which is a tag "
                "or branch, not a 40-hex commit SHA. A mutable ref is "
                "a supply-chain risk."
            )
        else:
            if get is not None:
                finding = _resolution_finding(get, parsed.owner_repo, parsed.ref, base)
                if finding is not None:
                    findings.append(finding)
            continue
        findings.append(base)
    return findings


# ── CLI ────────────────────────────────────────────────────────────────────


def _render(findings: list[Finding], stream: IO[str]) -> None:
    for f in findings:
        loc = f"  {f['file']}:{f['line']}  {f['ref']}"
        if f.get("sha"):
            loc += f" @ {f['sha']}"
        print(f"{loc}\n      → {f['error']}", file=stream)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate SHA pins in workflow files")
    parser.add_argument(
        "--dir",
        type=Path,
        required=True,
        help="Workflow directory",
    )
    parser.add_argument("--root", type=Path, help="Report paths relative to this directory")
    parser.add_argument(
        "--mode",
        choices=("shape", "resolve"),
        default="shape",
        help=(
            "shape (default): offline pin-shape assertions only, safe for a "
            "merge-blocking check. resolve: additionally resolve every pinned "
            "SHA against api.github.com — scheduled use only, never required."
        ),
    )
    args = parser.parse_args(argv)

    workflow_dir = cast(Path, args.dir)
    if not workflow_dir.is_dir():
        print(f"ERROR: directory not found: {workflow_dir}", file=sys.stderr)
        return EXIT_USAGE

    get: action_pins.GetFn | None = None
    if args.mode == "resolve":
        from krepis.secrets import get_secret

        token = os.environ.get("GH_TOKEN") or get_secret("GITHUB_TOKEN", required=False)
        get = partial(action_pins.get_github_object, token=token)

    findings: list[Finding] = []
    files = sorted(workflow_dir.glob("*.yml"))
    root = cast("Path | None", args.root)
    for yml_file in files:
        findings.extend(check_workflow_file(yml_file, get, root=root))

    violations = [f for f in findings if f["severity"] == "violation"]
    unmeasured = [f for f in findings if f["severity"] == "unmeasured"]

    if violations:
        print("SHA PIN VALIDATION FAILED\n", file=sys.stderr)
        _render(violations, sys.stderr)
        plural = "s" if len(violations) > 1 else ""
        print(f"\nFound {len(violations)} invalid SHA pin{plural}.", file=sys.stderr)
        return EXIT_VIOLATION

    if unmeasured:
        print(
            "SHA PIN RESOLUTION UNMEASURED — api.github.com could not be "
            "reached, so the commit-vs-tag-object assertion was NOT "
            "evaluated. This is not a pass.\n",
            file=sys.stderr,
        )
        _render(unmeasured, sys.stderr)
        print(
            f"\n{len(unmeasured)} pin(s) unmeasured. Re-run when GitHub is "
            "reachable; nothing here says a pin is wrong.",
            file=sys.stderr,
        )
        return EXIT_UNMEASURED

    if args.mode == "shape":
        print(
            f"SHA pin shape OK — every external `uses:` across {len(files)} "
            "workflow file(s) is pinned to a 40-hex commit SHA. (No network "
            "call was made; run --mode resolve to check the pins upstream.)"
        )
    else:
        print(
            f"All SHA pins validated across {len(files)} workflow file(s): "
            "every 40-hex ref resolves to a commit object."
        )
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
