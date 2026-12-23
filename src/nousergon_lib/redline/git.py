"""Read commits from a Git clone as the classifier's :class:`~nousergon_lib.redline.diff.Change` rows."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from nousergon_lib.principles_review import git_command
from nousergon_lib.redline.diff import Authority, Change, Finding, classify, declared
from nousergon_lib.redline.policy import RedLinePolicy

_STATUS = {"A": "added", "M": "modified", "D": "removed", "R": "renamed", "C": "added", "T": "modified"}
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_DIFF = ("diff", "--no-ext-diff", "--no-textconv", "-M", "--no-color")


def _run(cwd: Path, *args: str) -> str:
    return subprocess.check_output([*git_command(cwd), *args], text=True, timeout=300)


def _show(cwd: Path, spec: str) -> str | None:
    proc = subprocess.run([*git_command(cwd), "show", spec], capture_output=True, check=False, timeout=300)
    try:
        return proc.stdout.decode() if proc.returncode == 0 else None
    except UnicodeDecodeError:
        return None  # unreadable, in the words of diff.Reader


def git_changes(cwd: Path, sha: str, *, base: str | None = None) -> list[Change]:
    """The changes ``sha`` makes against ``base`` (a pull request's delta), or on its own: against its
    first parent, and for a merge only the paths its combined diff names. Raises
    ``subprocess.CalledProcessError`` when Git cannot read the range."""
    only: set[str] | None = None
    if base is None:
        parents = _run(cwd, "rev-list", "--parents", "-n1", sha).split()[1:]
        base = parents[0] if parents else EMPTY_TREE
        if len(parents) > 1:
            only = set(_run(cwd, "diff-tree", "--cc", "--no-commit-id", "--name-only", "-r", "-z", sha).split("\0"))
    against = base
    entries = iter(_run(cwd, *_DIFF, "--name-status", "-z", against, sha).split("\0")[:-1])
    out: list[Change] = []
    for entry in entries:
        status = _STATUS[entry[0]]
        path = next(entries)
        old_path = ""
        if entry[0] in "RC":
            old_path, path = path, next(entries)
        if only is not None and path not in only:
            continue
        raw = _run(cwd, *_DIFF, "-U0", against, sha, "--", *([old_path] if old_path else []), path)
        start = re.search(r"^@@", raw, re.MULTILINE)
        patch = None if "Binary files " in raw else raw[start.start():] if start else ""

        def read(side: str, _p: str = path, _o: str = old_path or path) -> str | None:
            return _show(cwd, f"{against}:{_o}") if side == "old" else _show(cwd, f"{sha}:{_p}")

        out.append(Change(path, status, patch, old_path, read))
    return out


def git_message(cwd: Path, sha: str) -> str:
    return _run(cwd, "log", "-1", "--format=%B", sha)


def commits(cwd: Path, rev: str) -> list[str]:
    """Full SHAs for a revision: one commit, or each commit of a ``BASE..HEAD`` range, oldest first."""
    if ".." in rev:
        return _run(cwd, "rev-list", "--reverse", rev).split()
    return [_run(cwd, "rev-parse", "--verify", f"{rev}^{{commit}}").strip()]


def recent(cwd: Path, ref: str, n: int) -> list[str]:
    """The newest ``n`` commits on ``ref`` (fewer when its history is shorter), oldest first."""
    return _run(cwd, "rev-list", "--reverse", "-n", str(n), ref).split()


def classify_git(cwd: Path, repo: str, sha: str, policy: RedLinePolicy, *,
                 authority: Authority | None = None) -> list[Finding]:
    """The findings of one commit on its own, its ``Red-line:`` trailers included."""
    return classify(repo, git_changes(cwd, sha), policy, authority=authority,
                    declared=declared(git_message(cwd, sha)))


def classify_change(root: Path, repo: str, base: str, head: str, policy: RedLinePolicy, *,
                    tested: str | None = None) -> list[Finding]:
    """The findings of a pull request as one change, with the ``Red-line:`` trailers of its commits,
    which can only add a finding.

    The change is what ``head`` adds since it left ``base``, or what ``tested``, GitHub's merge of the
    two, adds to ``base``. What one commit does and a later one undoes is no finding: it never lands.
    Raises ``subprocess.SubprocessError`` when Git can't read the range."""
    fork = _run(root, "merge-base", base, head).strip()
    changes = git_changes(root, tested, base=base) if tested else git_changes(root, head, base=fork)
    named = {line for sha in commits(root, f"{fork}..{head}") for line in declared(git_message(root, sha))}
    return classify(repo, changes, policy, declared=named)
