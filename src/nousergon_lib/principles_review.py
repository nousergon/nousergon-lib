"""Compare deterministic review tools on two prepared, read-only source trees."""

import argparse
import json
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional

import yaml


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
        yield Observation(
            Finding("one_home", path, first["line"], match["extra"]["message"]),
            (match["check_id"], path, matched.hex()),
        )


def _vulture(tree: Path, changed: Iterable[str], confidence: int, scratch: Path) -> Iterator[Observation]:
    python = [str(tree / path) for path in sorted(changed) if path.endswith(".py") and (tree / path).is_file()]
    if not python:
        return
    for row in _run(["vulture", "--min-confidence", str(confidence), *python], scratch, (0, 3)).splitlines():
        match = re.fullmatch(r"(.+):(\d+): (.+) \(\d+% confidence\)", row)
        if match is None:
            raise RuntimeError(f"Unexpected vulture output: {row}")
        name, line, reason = match.groups()
        path = (scratch / name).resolve().relative_to(tree).as_posix()
        yield Observation(Finding("delete_unused", path, int(line), reason), (path, reason))


def _jscpd(
    tree: Path, references: Sequence[Path], config: Mapping[str, object], scratch: Path
) -> Iterator[Observation]:
    config_path = scratch / "jscpd.json"
    config_path.write_text(json.dumps(dict(config)), encoding="utf-8")
    options = "--format python --reporters json --silent --absolute --no-gitignore".split()
    paths = [str(tree), *map(str, references)]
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
        duplicates = _new(_jscpd(base, references, jscpd, scratch), _jscpd(head, references, jscpd, scratch))
        findings = [row for row in duplicates if row.file in changed_set]
        findings.extend(_new(_semgrep(base, rules), _semgrep(head, rules)))
        findings.extend(_new(*(_vulture(tree, changed_set, vulture_confidence, scratch) for tree in (base, head))))
    return sorted(findings, key=lambda row: (row.file, row.line, row.condition, row.reason))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("head", type=Path)
    parser.add_argument("--changed", type=Path, required=True, help="NUL-delimited changed paths")
    parser.add_argument("--rules", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--reference", type=Path, action="append", required=True)
    args = parser.parse_args(argv)
    config = yaml.safe_load(args.config.read_text(encoding="utf-8"))
    changed = filter(None, args.changed.read_text(encoding="utf-8").split("\0"))
    findings = compare(
        args.base,
        args.head,
        changed=changed,
        rules=args.rules,
        references=args.reference,
        jscpd=config["jscpd"],
        vulture_confidence=config["vulture"]["min_confidence"],
    )
    print(json.dumps([asdict(row) for row in findings]))
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
