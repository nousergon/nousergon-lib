"""Compare deterministic review tools across Git commits or prepared source trees."""

import argparse
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Optional

import yaml

_DEFAULTS = Path(__file__).with_name("principles")


@dataclass(frozen=True)
class Finding:
    condition: str
    file: str
    line: int
    reason: str


@dataclass(frozen=True)
class Observation:
    finding: Finding
    identity: tuple[str, ...]


def _run(argv: Sequence[str], cwd: Path, codes: tuple[int, ...] = (0,)) -> str:
    executable = shutil.which(argv[0])
    if executable is None:
        raise FileNotFoundError(argv[0])
    result = subprocess.run([executable, *argv[1:]], cwd=cwd, capture_output=True, text=True, timeout=300)
    if result.returncode not in codes:
        raise RuntimeError(f"{argv[0]} exited {result.returncode}: {result.stderr or result.stdout}")
    return result.stdout


def _semgrep(tree: Path, rules: Path) -> Iterator[Observation]:
    options = (
        "--json --strict --metrics=off --disable-version-check --no-git-ignore "
        "--x-ignore-semgrepignore-files --disable-nosem --no-rewrite-rule-ids"
    )
    payload = json.loads(_run(["semgrep", "scan", *options.split(), "--config", str(rules), "."], tree))
    if payload["errors"]:
        raise RuntimeError(f"Semgrep scan errors: {payload['errors']}")
    for match in payload["results"]:
        path = match["path"]
        first, last = match["start"], match["end"]
        matched = (tree / path).read_bytes()[first["offset"] : last["offset"]]
        condition = match["extra"].get("metadata", {}).get("condition", "one_home")
        yield Observation(
            Finding(condition, path, first["line"], match["extra"]["message"]),
            (match["check_id"], path, matched.hex()),
        )


def _vulture(
    tree: Path,
    changed: Iterable[str],
    confidence: int,
    scratch: Path,
    exclude: Sequence[str],
    report: Optional[Sequence[str]],
) -> Iterator[Observation]:
    python = [str(tree / path) for path in sorted(changed) if path.endswith(".py") and (tree / path).is_file()]
    if not python:
        return
    scope = ["--exclude", ",".join(exclude)] if exclude else []
    argv = ["vulture", "--min-confidence", str(confidence), *scope, *python]
    for row in _run(argv, scratch, (0, 3)).splitlines():
        match = re.fullmatch(r"(.+):(\d+): (.+) \(\d+% confidence\)", row)
        if match is None:
            raise RuntimeError(f"Unexpected vulture output: {row}")
        name, line, reason = match.groups()
        kind = reason.removeprefix("unused ").split(" ", 1)[0]
        if report is not None and ("unreachable_code" if kind == "unreachable" else kind) not in report:
            continue
        path = (scratch / name).resolve().relative_to(tree).as_posix()
        yield Observation(Finding("delete_unused", path, int(line), reason), (path, reason))


def _jscpd(
    tree: Path, references: Sequence[Path], config: Mapping[str, object], scratch: Path
) -> Iterator[Observation]:
    config_path = scratch / "jscpd.json"
    config_path.write_text(json.dumps(dict(config)), encoding="utf-8")
    options = "--format python --reporters json --silent --absolute --no-gitignore".split()
    paths = [str(tree), *(str(root) for root in references if not root.is_relative_to(tree))]
    output = scratch / "jscpd-report.json"
    output.unlink(missing_ok=True)
    _run(["jscpd", *options, "--config", str(config_path), "--output", str(scratch), *paths], scratch)
    report = json.loads(output.read_text(encoding="utf-8"))
    for duplicate in report["duplicates"]:
        first, second = duplicate["firstFile"], duplicate["secondFile"]
        for candidate, reference in ((first, second), (second, first)):
            file = (scratch / candidate["name"]).resolve()
            source = (scratch / reference["name"]).resolve()
            if not file.is_relative_to(tree):
                continue
            for root in references:
                if source.is_relative_to(root):
                    path = file.relative_to(tree).as_posix()
                    other = f"{root.name}/{source.relative_to(root).as_posix()}"
                    yield Observation(
                        Finding("no_duplication", path, candidate["start"], f"Duplicates {other}"),
                        (path, other, duplicate["fragment"]),
                    )
                    break


def _distribution(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()  # PEP 503 normalized name


def _distributions(package: str) -> set[str]:
    return {_distribution(name) for name in importlib.metadata.packages_distributions().get(package, ())}


def _project(tree: Path) -> Optional[str]:
    """The distribution this source tree builds (PEP 621), or None if it declares no project table."""
    if sys.version_info >= (3, 11):
        import tomllib
    else:
        import tomli as tomllib
    pyproject = tree / "pyproject.toml"
    if not pyproject.is_file():
        return None
    table = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project")
    if table is None:
        return None
    if not table.get("name"):
        raise RuntimeError("pyproject.toml has a [project] table without a name")
    return _distribution(table["name"])


def _use_own_source(tree: Path, references: Sequence[Path], project: Optional[str]) -> list[Path]:
    """Replace the installed copy of the package this tree builds with the tree's own source of it.

    A release is an older version of the same files, so comparing with it flags every edit and move.
    In its own repository, code is duplicated only if the tree holds a second copy.
    """
    resolved: list[Path] = []
    for reference in references:
        package, distributions = reference.name, _distributions(reference.name)
        layouts = (tree / "src" / package, tree / package)
        own = next((path for path in layouts if any(path.rglob("*.py"))), None)
        if project in distributions:
            if own is None:
                raise RuntimeError(f"Project {project} has no Python source for its package {package}")
            reference, compared_with = own, "own_source"
        elif project is None and own is not None:
            raise RuntimeError(f"No project name says whether this repository is the source of {package}")
        else:
            # Only a path the caller chose can lack a distribution: _reference_paths refuses one by name.
            compared_with = "installed_release" if distributions else "path_without_distribution"
        row = {"event": "principles_reference", "tree": tree.name, "package": package, "project": project}
        print(json.dumps({**row, "compared_with": compared_with}), file=sys.stderr)
        resolved.append(reference)
    return resolved


def _new(base: Iterable[Observation], head: Iterable[Observation]) -> Iterator[Finding]:
    remaining = Counter(row.identity for row in base)
    for row in head:
        if remaining[row.identity]:
            remaining[row.identity] -= 1
        else:
            yield row.finding


def compare(
    base: Path,
    head: Path,
    *,
    changed: Iterable[str],
    rules: Path,
    references: Sequence[Path],
    jscpd: Mapping[str, object],
    vulture_confidence: int,
    vulture_exclude: Sequence[str] = (),
    vulture_report: Optional[Sequence[str]] = None,
) -> list[Finding]:
    """Run each tool independently on identical inputs apart from the candidate tree.

    The caller supplies plain-file snapshots and paths relative to their root.
    References and rules must be trusted and remain fixed for both scans.
    """
    base, head, rules = base.resolve(strict=True), head.resolve(strict=True), rules.resolve(strict=True)
    references = [reference.resolve(strict=True) for reference in references]
    changed_set = set(changed)
    if any(Path(path).is_absolute() or ".." in Path(path).parts for path in changed_set):
        raise ValueError("Changed paths must be relative to the source trees")
    with TemporaryDirectory(prefix="principles-") as temporary:
        scratch = Path(temporary).resolve()
        project = _project(base)  # The base is trusted: a change cannot rename itself out of the comparison.
        duplicates = _new(
            *(_jscpd(tree, _use_own_source(tree, references, project), jscpd, scratch) for tree in (base, head))
        )
        findings = [row for row in duplicates if row.file in changed_set]
        findings.extend(_new(_semgrep(base, rules), _semgrep(head, rules)))
        findings.extend(
            _new(
                *(
                    _vulture(tree, changed_set, vulture_confidence, scratch, vulture_exclude, vulture_report)
                    for tree in (base, head)
                )
            )
        )
    return sorted(findings, key=lambda row: (row.file, row.line, row.condition, row.reason))


def git_command(repo: Path) -> list[str]:
    git = shutil.which("git")
    if git is None:
        raise FileNotFoundError("git")
    return [git, "--no-replace-objects", "-C", str(repo)]


def snapshot(repo: Path, sha: str, root: Path) -> None:
    """Export regular tracked blobs without running checkout filters or hooks."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        raise ValueError("Snapshot requires a full Git commit SHA")
    command = git_command(repo)
    listing = subprocess.check_output([*command, "ls-tree", "--full-tree", "-rz", sha], timeout=120)
    root.mkdir()
    with subprocess.Popen([*command, "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        stdin, stdout = process.stdin, process.stdout
        if stdin is None or stdout is None:
            raise RuntimeError("Could not open Git batch pipes")
        try:
            for entry in filter(None, listing.split(b"\0")):
                header, raw = entry.split(b"\t", 1)
                mode, _, oid = header.split()
                if mode not in (b"100644", b"100755"):
                    continue
                rel = PurePosixPath(os.fsdecode(raw))
                if rel.is_absolute() or any(part.casefold() in {"..", ".git"} for part in rel.parts):
                    raise ValueError("Unsafe path in candidate tree")
                stdin.write(oid + b"\n")
                stdin.flush()
                object_id, kind, size = stdout.readline().split()
                if object_id != oid or kind != b"blob":
                    raise RuntimeError("Unexpected Git object while exporting source")
                file = root / rel
                file.parent.mkdir(parents=True, exist_ok=True)
                with file.open("xb") as output:
                    remaining = int(size)
                    while remaining:
                        data = stdout.read(min(remaining, 1024 * 1024))
                        if not data:
                            raise RuntimeError("Truncated Git object")
                        output.write(data)
                        remaining -= len(data)
                if stdout.read(1) != b"\n":
                    raise RuntimeError("Unexpected Git batch separator")
            stdin.close()
            if process.wait(timeout=30):
                raise RuntimeError("Git could not export the candidate tree")
        except BaseException:
            process.kill()
            raise


def _reference_paths(names: Sequence[str]) -> list[Path]:
    references: list[Path] = []
    for name in names:
        spec = importlib.util.find_spec(name)
        if spec is None or not spec.submodule_search_locations:
            raise RuntimeError(f"Missing reference package {name}")
        if len(_distributions(name)) != 1:
            raise RuntimeError(f"Reference package {name} must come from exactly one installed distribution")
        references.extend(Path(location) for location in spec.submodule_search_locations)
    return references


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_tree", nargs="?", type=Path)
    parser.add_argument("head_tree", nargs="?", type=Path)
    parser.add_argument("--changed", type=Path, help="NUL-delimited changed paths for prepared trees")
    parser.add_argument("--repo", type=Path, help="Git repository with both commits and their merge base")
    parser.add_argument("--base", help="Full Git base commit SHA")
    parser.add_argument("--head", help="Full Git head commit SHA")
    parser.add_argument("--rules", type=Path, default=_DEFAULTS / "rules.semgrep.yaml")
    parser.add_argument("--config", type=Path, default=_DEFAULTS / "config.yaml")
    parser.add_argument("--reference", type=Path, action="append", help="Override reference_packages from the config")
    args = parser.parse_args(argv)
    config = yaml.safe_load(args.config.read_text(encoding="utf-8"))
    references = args.reference if args.reference is not None else _reference_paths(config["reference_packages"])

    def scan(base: Path, head: Path, changed: Iterable[str]) -> list[Finding]:
        return compare(
            base,
            head,
            changed=changed,
            rules=args.rules,
            references=references,
            jscpd=config["jscpd"],
            vulture_confidence=config["vulture"]["min_confidence"],
            vulture_exclude=config["vulture"].get("exclude", ()),
            vulture_report=config["vulture"].get("report"),
        )

    if args.repo is None:
        if args.base is not None or args.head is not None or not all((args.base_tree, args.head_tree, args.changed)):
            parser.error("Provide base_tree, head_tree and --changed, or use --repo, --base and --head")
        changed = os.fsdecode(args.changed.read_bytes()).split("\0")
        findings = scan(args.base_tree, args.head_tree, filter(None, changed))
    else:
        if not args.base or not args.head or any((args.base_tree, args.head_tree, args.changed)):
            parser.error("Git mode requires --repo, --base and --head, without prepared-tree arguments")
        if not all(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha) for sha in (args.base, args.head)):
            parser.error("--base and --head require full Git commit SHAs")
        repo = args.repo.resolve(strict=True)
        git = git_command(repo)
        base_sha = subprocess.check_output([*git, "merge-base", args.base, args.head], timeout=120).decode().strip()
        paths = subprocess.check_output(
            [*git, "diff", "--name-only", "-z", "--no-renames", base_sha, args.head, "--"], timeout=120
        )
        with TemporaryDirectory(prefix="principles-scan-") as temporary:
            base_tree, head_tree = (Path(temporary) / name for name in ("base", "head"))
            snapshot(repo, base_sha, base_tree)
            snapshot(repo, args.head, head_tree)
            findings = scan(base_tree, head_tree, filter(None, os.fsdecode(paths).split("\0")))
    print(json.dumps([asdict(row) for row in findings]))
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
