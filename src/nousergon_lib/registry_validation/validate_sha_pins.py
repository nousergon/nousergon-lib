"""Check GitHub Actions commit pins offline or resolve them through the GitHub API."""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO, Literal, NamedTuple, TypedDict, cast
from urllib.parse import quote

from typing_extensions import NotRequired

EXIT_OK = 0
EXIT_VIOLATION = 1
EXIT_USAGE = 2
EXIT_UNMEASURED = 3

# ── Reference parsing ──────────────────────────────────────────────────────
#
# Anchored to a YAML key position: optional indent, an optional sequence dash,
# then `uses:`. Prose in a comment that happens to mention `uses: foo` is not a
# key and does not match — the previous un-anchored pattern would have.
_USES_LINE_RE = re.compile(
    r"^[ \t]*(?:-[ \t]+)?uses:[ \t]*(?P<ref>[^\s#'\"]+)",
    re.MULTILINE,
)

# Matches uses: owner/repo[/path]@<40-char-hex>. Captures (owner/repo/path, sha).
_USES_SHA_RE = re.compile(
    r"uses:\s+([\w.-]+/[\w.-]+(?:/[\w./-]+)?)@([0-9a-f]{40})\b",
    re.MULTILINE,
)

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

_API_BASE = "https://api.github.com"

# Limit scheduled resolution retries.
_RETRY_ATTEMPTS = 3
_RETRY_BACKOFF_S = (1.0, 2.0)
_HTTP_TIMEOUT_S = 10


# ── Resolution result ──────────────────────────────────────────────────────

COMMIT: Literal["commit"] = "commit"
TAG_OBJECT: Literal["tag_object"] = "tag_object"
UNRESOLVABLE: Literal["unresolvable"] = "unresolvable"
UNMEASURED: Literal["unmeasured"] = "unmeasured"

ResolutionStatus = Literal["commit", "tag_object", "unresolvable", "unmeasured"]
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


class Resolution(NamedTuple):
    """Outcome of asking GitHub what a pinned SHA actually is.

    ``status`` is one of the four module constants above. The distinction that
    matters is ``UNRESOLVABLE`` (the API answered, and the answer is that this
    SHA is not a usable commit — a real violation) versus ``UNMEASURED`` (the
    API did not answer, so nothing is known — not a violation).
    """

    status: ResolutionStatus
    target: str | None = None
    detail: str = ""


Resolver = Callable[[str, str, str], Resolution]


def _local_ref(ref: str) -> bool:
    """A ``./…`` composite-action reference lives in this repo — nothing to pin."""
    return ref.startswith("./") or ref.startswith("docker://")


def resolve_pin(owner: str, repo_part: str, sha: str) -> Resolution:
    """Ask api.github.com whether *sha* is a commit, a tag object, or neither.

    Network failures are retried a bounded number of times and then reported as
    ``UNMEASURED``. They are never folded into the negative branch: a timeout
    and a genuinely bad pin are different facts and must not produce the same
    message (this is the exact "transient 5xx folded into the negative branch"
    shape the fleet has been burned by before).
    """
    import requests  # imported lazily so `shape` mode needs no HTTP stack
    from krepis.secrets import get_secret

    token = os.environ.get("GH_TOKEN") or get_secret("GITHUB_TOKEN", required=False)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    commit_url = f"{_API_BASE}/repos/{quote(owner)}/{quote(repo_part)}/commits/{sha}"
    tag_url = f"{_API_BASE}/repos/{quote(owner)}/{quote(repo_part)}/git/tags/{sha}"

    last_detail = ""
    for attempt in range(_RETRY_ATTEMPTS):
        try:
            resp = requests.get(commit_url, headers=headers, timeout=_HTTP_TIMEOUT_S)
            if resp.status_code == 200:
                return Resolution(COMMIT, sha)
            if resp.status_code == 422:
                tag_resp = requests.get(
                    tag_url, headers=headers, timeout=_HTTP_TIMEOUT_S
                )
                if tag_resp.status_code == 200:
                    payload = cast(object, tag_resp.json())
                    if isinstance(payload, dict):
                        payload_dict = cast(dict[str, object], payload)
                        obj = payload_dict.get("object")
                        if isinstance(obj, dict):
                            obj_dict = cast(dict[str, object], obj)
                            obj_type = obj_dict.get("type")
                            target_sha = obj_dict.get("sha")
                            if obj_type in ("tag", "commit") and isinstance(
                                target_sha, str
                            ):
                                return Resolution(TAG_OBJECT, target_sha)
                if tag_resp.status_code >= 500 or tag_resp.status_code == 429:
                    last_detail = f"HTTP {tag_resp.status_code} from git/tags"
                    _sleep_for(attempt)
                    continue
                return Resolution(
                    UNRESOLVABLE,
                    None,
                    "the API rejected it as a commit (422) and it is not a "
                    "readable tag object either",
                )
            if resp.status_code == 404:
                return Resolution(
                    UNRESOLVABLE,
                    None,
                    "404 — no such object in that repository (check the "
                    "owner/repo name and that the SHA exists and is public "
                    "to this token)",
                )
            if resp.status_code >= 500 or resp.status_code in (403, 429):
                # 403/429 here are rate limiting, not authorization: an
                # unauthorized read of a public repo returns 404. Either way it
                # is "we could not look", not "the pin is bad".
                last_detail = f"HTTP {resp.status_code}"
                _sleep_for(attempt)
                continue
            return Resolution(
                UNRESOLVABLE, None, f"unexpected HTTP {resp.status_code}"
            )
        except requests.RequestException as exc:  # timeout, DNS, TLS, reset
            last_detail = f"{type(exc).__name__}: {exc}"
            _sleep_for(attempt)

    return Resolution(
        UNMEASURED,
        None,
        f"api.github.com unreachable after {_RETRY_ATTEMPTS} attempts "
        f"({last_detail or 'no detail'})",
    )


def _sleep_for(attempt: int) -> None:
    """Back off between retries; no sleep after the final attempt."""
    if attempt < len(_RETRY_BACKOFF_S):
        time.sleep(_RETRY_BACKOFF_S[attempt])


# ── File-level checks ──────────────────────────────────────────────────────


def _line_number(text: str, pos: int) -> int:
    """Return 1-indexed line number for a character position."""
    return text[:pos].count("\n") + 1


def _relpath(path: Path, root: Path | None) -> str:
    """Return repo-relative path, falling back to absolute when not under root."""
    if root is None:
        return str(path.resolve())
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(path.resolve())


def check_pin_shape(path: Path, *, root: Path | None = None) -> list[Finding]:
    """OFFLINE: every external ``uses:`` reference must be a 40-hex SHA.

    Makes no network call of any kind. This is the assertion that belongs in a
    merge-blocking check — it is a property of the file in front of it.
    """
    findings: list[Finding] = []
    text = path.read_text()

    for match in _USES_LINE_RE.finditer(text):
        ref = match.group("ref")
        if _local_ref(ref):
            continue
        if "@" not in ref:
            findings.append(
                {
                    "severity": "violation",
                    "file": _relpath(path, root),
                    "line": _line_number(text, match.start()),
                    "ref": ref,
                    "sha": None,
                    "error": f"`uses: {ref}` carries no `@<ref>` at all",
                }
            )
            continue
        target, _, version = ref.partition("@")
        if not _SHA_RE.match(version):
            findings.append(
                {
                    "severity": "violation",
                    "file": _relpath(path, root),
                    "line": _line_number(text, match.start()),
                    "ref": target,
                    "sha": version,
                    "error": (
                        f"`{target}` is pinned to `{version}`, which is a tag "
                        "or branch, not a 40-hex commit SHA. A mutable ref is "
                        "a supply-chain risk."
                    ),
                }
            )

    return findings


def check_workflow_file(
    path: Path, resolver: Resolver | None = None, *, root: Path | None = None
) -> list[Finding]:
    """Check one workflow file's SHA pins.

    **Offline by default.** With ``resolver=None`` (the default) this performs
    only the static shape assertions in :func:`check_pin_shape` and makes no
    network call. Pass ``resolver=resolve_pin`` — or any callable with the same
    signature — to additionally ask GitHub what each pinned SHA resolves to.

    Returns a list of finding dicts. Each carries:
      ``severity`` — ``"violation"`` (a real defect) or ``"unmeasured"``
                     (the upstream API could not be reached; nothing is known)
      ``file``, ``line``, ``ref``, ``sha``, ``error``
      ``target_commit`` — present when the SHA is an annotated tag object
    """
    findings = check_pin_shape(path, root=root)
    if resolver is None:
        return findings

    text = path.read_text()
    for match in _USES_SHA_RE.finditer(text):
        ref = match.group(1)
        sha = match.group(2)
        parts = ref.split("/")
        owner, repo_part = parts[0], parts[1]

        result = resolver(owner, repo_part, sha)
        base: Finding = {
            "severity": "violation",
            "file": _relpath(path, root),
            "line": _line_number(text, match.start()),
            "ref": ref,
            "sha": sha,
            "error": "",
        }
        if result.status == COMMIT:
            continue
        if result.status == TAG_OBJECT:
            findings.append(
                {
                    **base,
                    "severity": "violation",
                    "target_commit": result.target,
                    "error": (
                        f"{sha} is an annotated tag object — use "
                        f"{result.target} (the target commit) instead. Actions "
                        "fails at STARTUP on a tag-object SHA: zero jobs, zero "
                        "check-runs, no signal."
                    ),
                }
            )
        elif result.status == UNRESOLVABLE:
            findings.append(
                {
                    **base,
                    "severity": "violation",
                    "error": (
                        f"Cannot resolve {sha} in {owner}/{repo_part}: "
                        f"{result.detail}"
                    ),
                }
            )
        else:  # UNMEASURED
            findings.append(
                {
                    **base,
                    "severity": "unmeasured",
                    "error": (
                        f"UNMEASURED — could not ask GitHub about {sha} in "
                        f"{owner}/{repo_part}: {result.detail}. This says "
                        "NOTHING about whether the pin is valid."
                    ),
                }
            )

    return findings


# ── CLI ────────────────────────────────────────────────────────────────────


def _render(findings: list[Finding], stream: IO[str]) -> None:
    for f in findings:
        loc = f"  {f['file']}:{f['line']}  {f['ref']}"
        if f.get("sha"):
            loc += f" @ {f['sha']}"
        print(f"{loc}\n      → {f['error']}", file=stream)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate SHA pins in workflow files"
    )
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

    resolver = resolve_pin if cast(str, args.mode) == "resolve" else None

    findings: list[Finding] = []
    files = sorted(workflow_dir.glob("*.yml"))
    for yml_file in files:
        findings.extend(check_workflow_file(yml_file, resolver=resolver, root=args.root))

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
