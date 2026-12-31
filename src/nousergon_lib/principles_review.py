"""Compare deterministic review tools across Git commits or prepared source trees."""

import argparse
import difflib
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Optional, cast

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


def _run(argv: Sequence[str], cwd: Path, codes: tuple[int, ...] = (0,)) -> "subprocess.CompletedProcess[str]":
    executable = shutil.which(argv[0])
    if executable is None:
        raise FileNotFoundError(argv[0])
    # A Python tool prints warnings about the code it reads, such as an invalid escape, where it prints read errors.
    env = {**os.environ, "PYTHONWARNINGS": "ignore"}
    result = subprocess.run([executable, *argv[1:]], cwd=cwd, env=env, capture_output=True, text=True, timeout=300)
    if result.returncode not in codes:
        raise RuntimeError(f"{argv[0]} exited {result.returncode}")
    return result


def _files(root: Path) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())


_SHEBANG = re.compile(rb"#!\s*\S*(?:/env\s+(?:-\S+\s+|\w+=\S*\s+)*)?(?:python|pypy|uv\s+run\b)[\w.]*(?:\s|$)")


def _python_files(root: Path) -> list[str]:
    """The Python files of a tree, for every tool: a Python suffix, or a Python shebang on a text file of any name."""

    def script(data: bytes) -> bool:
        return _SHEBANG.match(data[:512]) is not None and b"\0" not in data  # A zipapp has a shebang but is binary.

    return [
        name
        for name in _files(root)
        if name.lower().endswith((".py", ".pyi", ".pyw")) or script((root / name).read_bytes())
    ]


def _semgrep(tree: Path, rules: Path, scratch: Path, required: set[str]) -> Iterator[Observation]:
    # Semgrep lists only files that some rule covers. This rule covers all and matches nothing.
    every = {"id": "every-file", "languages": ["regex"], "severity": "INFO", "message": "-", "pattern-regex": "(?!)"}
    config = scratch / "semgrep.yaml"
    own = yaml.safe_load(rules.read_bytes())["rules"]
    config.write_text(yaml.safe_dump({"rules": [*own, every]}), encoding="utf-8")
    options = (
        "--json --strict --metrics=off --disable-version-check --no-git-ignore --max-target-bytes 0 "
        "--x-ignore-semgrepignore-files --disable-nosem --no-rewrite-rule-ids"
    )
    payload = json.loads(_run(["semgrep", "scan", *options.split(), "--config", str(config), "."], tree).stdout)
    if payload["errors"]:
        raise RuntimeError(f"Semgrep reported {len(payload['errors'])} scan errors")
    covered = {pattern for rule in own for pattern in rule.get("paths", {}).get("include", ["*"])}
    for name in sorted(required.intersection(_files(tree)) - set(payload["paths"]["scanned"])):
        if not any(PurePosixPath(name).match(pattern) for pattern in covered):
            continue
        data = (tree / name).read_bytes()
        if b"\0" not in data and "\ufffd" not in data.decode("utf-8", "replace"):  # Semgrep skips binary files.
            raise RuntimeError(f"Semgrep did not read {name}: it takes this text file for a binary one")
    for match in payload["results"]:
        path = match["path"]
        first, last = match["start"], match["end"]
        matched = (tree / path).read_bytes()[first["offset"] : last["offset"]]
        condition = match["extra"].get("metadata", {}).get("condition", "one_home")
        yield Observation(
            Finding(condition, path, first["line"], match["extra"]["message"]),
            (match["check_id"], path, matched.hex()),
        )


def _unused(
    tree: Path,
    changed: set[str],
    confidence: int,
    scratch: Path,
    exclude: Sequence[str],
    report: Optional[Sequence[str]],
    required: set[str],
) -> Iterator[Observation]:
    """Unused code in the changed Python files, read from copies."""
    names = [
        name
        for name in _python_files(tree)
        if name in changed and not any(fnmatch(f"/{name}", pattern) for pattern in exclude)
    ]
    if not names:
        return
    with TemporaryDirectory(dir=scratch) as folder:
        copies = Path(folder)
        for name in names:
            copy = copies / name
            copy.parent.mkdir(parents=True, exist_ok=True)
            # Vulture refuses a file when words after "# type:" are no type. Python runs it: they are a comment.
            copy.write_bytes(re.sub(rb"#([ \t]*)type:", rb"#\1type_", (tree / name).read_bytes()))
        yield from _vulture(copies, names, confidence, report, required)
        # A package's __init__.py imports names for others to use.
        yield from _unused_imports(copies, [name for name in names if Path(name).name != "__init__.py"], required)


def _unused_imports(tree: Path, names: Sequence[str], required: set[str]) -> Iterator[Observation]:
    """Ruff's F401, which knows that a quoted annotation and `cast("Name", ...)` use an import."""
    if not names:
        return
    options = "check --isolated --no-cache --exit-zero --select F401 --target-version py314 --output-format json"
    for row in json.loads(_run(["ruff", *options.split(), *(f"./{name}" for name in names)], tree).stdout):
        path = Path(row["filename"]).relative_to(tree).as_posix()
        line = int(row["location"]["row"])
        if row["code"] == "F401":
            if "importlib.util.find_spec" in row["message"]:
                continue  # In a try that catches ImportError, the import asks whether the package is installed.
            yield Observation(Finding("delete_unused", path, line, "Unused code: import"), (path, row["message"]))
        elif path in required:
            raise RuntimeError(f"ruff could not read {path}: syntax error on line {line}")


def _vulture(
    tree: Path, names: Sequence[str], confidence: int, report: Optional[Sequence[str]], required: set[str]
) -> Iterator[Observation]:
    argv = ["vulture", "--min-confidence", str(confidence), *(str(tree / name) for name in names)]
    result = _run(argv, tree, (0, 1, 3))
    # Vulture names each file it could not read on stderr, and still exits 3 for findings in the other files.
    unread: dict[str, str] = {}
    unknown = result.stderr.replace("Try to change the encoding to UTF-8.\n", "")
    for name in names:
        # A syntax error names the path from the folder it runs in; text it can't decode, the whole path.
        pattern = rf"^(?:Error: Could not read file {re.escape(str(tree))}/)?{re.escape(name)}(?::(\d+|None))?(?:: | - ).*\n"
        if match := re.search(pattern, unknown, re.MULTILINE):
            line = match[1] or ""
            unread[name] = f"syntax error on line {line}" if line.isdigit() else "not valid Python text"
            unknown = re.sub(pattern, "", unknown, flags=re.MULTILINE)
    if unknown or (result.returncode == 1 and not unread):
        raise RuntimeError("vulture failed for a reason that names no changed Python file")
    if errors := [f"{name}: {reason}" for name, reason in unread.items() if name in required]:
        raise RuntimeError(f"vulture could not read {'; '.join(errors)}")
    for row in result.stdout.splitlines():
        match = re.fullmatch(r"(.+):(\d+): (.+) \(\d+% confidence\)", row)
        if match is None:
            raise RuntimeError("Unexpected vulture output")
        name, line, reason = match.groups()
        kind = reason.split(" ")[1] if reason.startswith("unused ") else "unreachable_code"
        if report is not None and kind not in report:
            continue
        path = (tree / name).relative_to(tree).as_posix()
        yield Observation(Finding("delete_unused", path, int(line), f"Unused code: {kind}"), (path, reason))


def _actionlint(tree: Path, changed: set[str], config: Mapping[str, Sequence[str]], scratch: Path) -> Iterator[Observation]:
    """Errors in workflow files. GitHub refuses a file it cannot parse: its checks never run and nothing turns red."""
    workflows = [
        name
        for name in _files(tree)
        if name in changed and re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", name, re.DOTALL)
    ]
    if not workflows:
        return
    # The scanned tree must not configure the tool, so it gets an empty configuration.
    empty = scratch / "actionlint.yaml"
    empty.write_text("{}", encoding="utf-8")
    options = ["-shellcheck=", "-pyflakes=", "-config-file", str(empty), "-format", "{{json .}}"]
    result = _run(["actionlint", *options, *workflows], tree, (0, 1))
    rows = json.loads(result.stdout)
    if bool(rows) != bool(result.returncode):
        raise RuntimeError("actionlint's report does not match its exit code")
    for row in rows:
        text = f"{row['kind']}: {row['message']}"
        if any(re.search(rule, text) for rule in config["report"]) and not any(
            re.search(rule, text) for rule in config["ignore"]
        ):
            # The message can hold line numbers, which move when an old finding does.
            identity = (row["filepath"], re.sub(r"\d+", "", text))
            reason = f"Workflow error: {row['kind']}"
            yield Observation(Finding("valid_workflow", row["filepath"], row["line"], reason), identity)


_MAX_BYTES = 1 << 20
_LEAD = 200  # Lines put before each file, above jscpd's minimum size, so that it counts every file.
Line = tuple[str, int]


@dataclass(frozen=True)
class Place:
    """One spot in the scanned tree that holds a released block."""

    file: str
    source: str
    held: tuple[tuple[int, Line], ...]  # Each line in the file, with the released line it holds.


def _python_sources(root: Path, required: Optional[set[str]] = None) -> Iterator[tuple[str, str]]:
    return _texts(root, _python_files(root), required)


def _texts(root: Path, names: Iterable[str], required: Optional[set[str]]) -> Iterator[tuple[str, str]]:
    """Each readable file's path and text, as jscpd must see it. An unreadable required file is an error."""
    for name in names:
        data = (root / name).read_bytes()
        problem = f"over the {_MAX_BYTES} byte scan limit" if len(data) > _MAX_BYTES else ""
        text = ""
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            problem = problem or "not UTF-8; save it as UTF-8"
        if problem:
            if required is None or name in required:
                raise RuntimeError(f"{name} is {problem}")
            continue
        text = text.replace("\r\n", "\n").replace("\r", "\n")  # jscpd reads a lone CR as no line end; Python does not.
        yield name, text.replace("jscpd:", "jscpd_")  # Its ignore markers would hide the code from the scan.


def _jscpd(
    tree: Path, references: Sequence[Path], config: Mapping[str, object], scratch: Path, required: set[str]
) -> list[Place]:
    """Find every place in the tree that holds a released block.

    jscpd sorts its inputs by path and pairs a block only with its first holder, so the inputs are numbered
    copies, releases first. Only Python files are copied, so the tree cannot configure jscpd.
    """
    config_path = scratch / "jscpd.json"
    config_path.write_text(json.dumps(dict(config)), encoding="utf-8")
    options = f"--format python --reporters json --silent --absolute --no-gitignore --max-size {2 * _MAX_BYTES}".split()
    report_path = scratch / "jscpd-report.json"
    report_path.unlink(missing_ok=True)
    files: list[tuple[str, str]] = []
    for index, reference in enumerate(references):
        sources = [(f"{index:03}/{reference.name}/{name}", text) for name, text in _python_sources(reference)]
        if not sources:
            raise RuntimeError(f"Reference package {reference.name} holds no Python files")
        files.extend(sources)
    releases = len(files)
    files.extend(_python_sources(tree, required))
    with TemporaryDirectory(prefix="jscpd-", dir=scratch) as temporary:
        root = Path(temporary).resolve()
        for number, (_, text) in enumerate(files):
            lead = "".join(f"lead_{number}_{n}\n" for n in range(_LEAD))
            (root / f"{number:09}.py").write_bytes((lead + text).encode("utf-8"))
        _run(["jscpd", *options, "--config", str(config_path), "--output", str(scratch), str(root)], scratch)
    pairs: list[tuple[int, int, range, range]] = []
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if report["statistics"]["total"]["sources"] != len(files):
        raise RuntimeError("jscpd did not read every Python file")
    for clone in report["duplicates"]:
        sides = (clone["firstFile"], clone["secondFile"])
        first, second = (int(Path(side["name"]).stem) for side in sides)
        lines, copies = (range(side["start"] - _LEAD, side["end"] - _LEAD + 1) for side in sides)
        if first > second:
            raise RuntimeError("jscpd did not read the released packages first")
        pairs.append((first, second, lines, copies))
    # A block the releases hold several times is one block: join its lines to those of its first holder.
    origin: dict[Line, Line] = {}

    def released(line: Line) -> Line:
        while line in origin:
            line = origin[line]
        return line

    def aligned(first: int, lines: range, second: int, copies: range) -> Iterator[tuple[int, int]]:
        # Comments, blank lines and line breaks can differ inside a clone, so its lines are matched by their text.
        texts = (
            [line.strip() for line in files[number][1].split("\n")[rows.start - 1 : rows.stop - 1]]
            for number, rows in ((first, lines), (second, copies))
        )
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, *texts, autojunk=False).get_opcodes():
            if tag in ("equal", "replace"):
                for n in range(i2 - i1):
                    yield lines[i1 + n], copies[min(j1 + n, j2 - 1)]

    for first, second, lines, copies in pairs:
        if second < releases:
            for line, copy in aligned(first, lines, second, copies):
                kept, joined = released((files[first][0], line)), released((files[second][0], copy))
                if kept != joined:
                    origin[joined] = kept
    return [
        Place(
            files[second][0],
            files[first][0].split("/", 1)[1],
            tuple((copy, released((files[first][0], line))) for line, copy in aligned(first, lines, second, copies)),
        )
        for first, second, lines, copies in pairs
        if first < releases <= second
    ]


_FORMATS = {"ini": (".conf", ".env", ".service", ".timer"), "hcl": (".tf",), "yaml": (".yaml", ".yml"), "json": (".json",)}


def _format(name: str) -> str:
    """The format that a configuration file's ending names. A file without a known one is refused, so none is skipped."""
    for known, endings in _FORMATS.items():
        if name.endswith(endings):
            return known
    raise ValueError(f"{name}: no configuration format is known for it")


def _configuration(names: Iterable[str], patterns: Sequence[str]) -> dict[str, str]:
    """The configuration files that the patterns choose, each with its format: the last pattern that matches a file counts, and
    one that starts with `!` leaves it out."""
    chosen: dict[str, str] = {}
    for name in names:
        matched = [pattern for pattern in patterns if fnmatch(name, pattern.removeprefix("!"))]
        if matched and not matched[-1].startswith("!"):
            chosen[name] = _format(name)
    return chosen


def _repeated(
    tree: Path, patterns: Sequence[str], limits: Mapping[str, int], scratch: Path, required: set[str]
) -> dict[tuple[str, int], tuple[str, str]]:
    """Each configuration line, by file and number, inside a block that the tree holds twice: its text and the
    file of another copy. Blank lines are left out, so they count toward no size. Only the chosen files are
    copied, so the tree cannot configure jscpd."""
    chosen = _configuration(_files(tree), patterns)
    sources = [
        (name, [(number, line.strip()) for number, line in enumerate(text.split("\n"), 1) if line.strip()], text)
        for name, text in _texts(tree, chosen, required)
    ]
    report_path = scratch / "jscpd-report.json"
    report_path.unlink(missing_ok=True)
    options = f"--reporters json --silent --absolute --no-gitignore --mode weak --max-size {2 * _MAX_BYTES}".split()
    sizes = ["--min-lines", str(limits["minLines"]), "--min-tokens", str(limits["minTokens"])]
    with TemporaryDirectory(prefix="jscpd-", dir=scratch) as temporary:
        root = Path(temporary).resolve()
        for number, (name, _, text) in enumerate(sources):
            filled = "".join(f"{line}\n" for line in text.split("\n") if line.strip())
            (root / f"{number:09}.{chosen[name]}").write_text(filled, encoding="utf-8")
        formats = ["--formats-exts", ";".join(f"{known}:{known}" for known in _FORMATS)]
        _run(["jscpd", *options, *sizes, *formats, "--output", str(scratch), str(root)], scratch)
    held: dict[tuple[str, int], tuple[str, str]] = {}
    for clone in json.loads(report_path.read_text(encoding="utf-8"))["duplicates"]:
        sides = [(int(Path(side["name"]).stem), side) for side in (clone["firstFile"], clone["secondFile"])]
        for (number, side), (other, _) in (sides, sides[::-1]):
            name, lines, _ = sources[number]
            for line, text in lines[side["start"] - 1 : side["end"]]:
                held.setdefault((name, line), (text, sources[other][0]))
    return held


def _new_repeats(
    base: Mapping[tuple[str, int], tuple[str, str]], head: Mapping[tuple[str, int], tuple[str, str]], minimum: int
) -> Iterator[Finding]:
    """Files that repeat at least `minimum` lines which the tree now holds more often than before. A block that
    moves to another file or loses a copy is no finding."""
    known, current = (Counter(text for text, _ in held.values()) for held in (base, head))
    added: dict[str, list[tuple[int, str]]] = {}
    for (name, line), (text, other) in sorted(head.items()):
        if current[text] > known[text]:
            added.setdefault(name, []).append((line, other))
    for name, lines in added.items():
        if len(lines) >= minimum:
            others = ", ".join(sorted({other for _, other in lines}))
            yield Finding("no_duplication", name, lines[0][0], f"Repeats {len(lines)} lines of {others}")


def _duplicated(places: Sequence[Place], allowed: Mapping[str, int]) -> Counter[tuple[str, Line]]:
    """How often each file holds each released line that the tree holds more often than its package allows."""
    holders = {(place.file, copy, line) for place in places for copy, line in place.held}
    total = Counter(line for _, _, line in holders)
    return Counter((file, line) for file, _, line in holders if total[line] > allowed[line[0].split("/", 1)[0]])


def _new_duplicates(
    base: Sequence[Place], head: Sequence[Place], allowed: Mapping[str, int], minimum: int
) -> Iterator[Finding]:
    """Places that duplicate at least `minimum` released lines more than the same file did in base.

    Released lines stay fixed between the scans, so inserting code near an old duplicate changes nothing.
    """
    known, current = (_duplicated(places, allowed) for places in (base, head))
    for place in head:
        added = {line: copy for copy, line in place.held if current[place.file, line] > known[place.file, line]}
        if len(added) >= minimum:
            others = sorted(
                {row.file for row in head if row is not place and any(line in added for _, line in row.held)}
            )
            reason = f"Duplicates {place.source}" + (f"; also in {', '.join(others)}" if others else "")
            yield Finding("no_duplication", place.file, min(added.values()), reason)


def _distribution(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()  # PEP 503 normalized name


def _distributions(reference: Path) -> set[str]:
    """The released distributions, installed beside a reference package, that own it."""
    return {
        _distribution(distribution.metadata["Name"])
        for distribution in importlib.metadata.distributions(path=[str(reference.parent)])
        if any(file.parts[0] == reference.name for file in distribution.files or ())
    }


def _project(tree: Path, required: set[str]) -> Optional[str]:
    """The distribution this source tree builds (PEP 621), or None if it declares no readable project table."""
    pyproject = tree / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        table: object = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project")
        if table is None:
            return None
        name = cast(dict[str, object], table).get("name") if isinstance(table, dict) else None
        if isinstance(name, str) and name:
            return _distribution(name)
        problem = "has a project table without a name"
    except ValueError:
        problem = "is not valid TOML"
    if pyproject.name in required:
        raise RuntimeError(f"pyproject.toml {problem}")
    return None


def _places_allowed(base: Path, head: Path, references: Sequence[Path], required: set[str]) -> dict[str, int]:
    """How many places in the tree may hold a block of each reference (by its index).

    None in a repository that uses the package. One in the repository that builds it: the original,
    wherever it moved. The base names the project, and a change may not enter or leave that role.
    """
    owners = [_distributions(reference) for reference in references]
    project, renamed = _project(base, set()), _project(head, required)
    if project != renamed and any({project, renamed} & names for names in owners):
        raise RuntimeError("pyproject.toml changes the project name to or from a reference package's name")
    allowed: dict[str, int] = {}
    for index, (reference, names) in enumerate(zip(references, owners)):
        allowed[f"{index:03}"] = int(project in names)
        row = {"event": "principles_reference", "package": reference.name, "distribution": sorted(names)}
        print(json.dumps({**row, "places_allowed": int(project in names)}), file=sys.stderr)
    return allowed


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
    actionlint: Mapping[str, Sequence[str]],
    vulture_confidence: int,
    vulture_exclude: Sequence[str] = (),
    vulture_report: Optional[Sequence[str]] = None,
    configuration: Sequence[str] = (),
    repeats: Optional[Mapping[str, int]] = None,
) -> list[Finding]:
    """Run each tool independently on identical inputs apart from the candidate tree.

    The caller supplies plain-file snapshots and paths relative to their root.
    References and rules must be trusted and remain fixed for both scans.
    A file that a tool cannot read is an error only if head adds or edits it. Otherwise the file is skipped, so
    that old content blocks neither other changes nor the change that repairs or deletes it.
    """
    base, head, rules = base.resolve(strict=True), head.resolve(strict=True), rules.resolve(strict=True)
    references = [reference.resolve(strict=True) for reference in references]
    changed_set = set(changed)
    if any(Path(path).is_absolute() or ".." in Path(path).parts for path in changed_set):
        raise ValueError("Changed paths must be relative to the source trees")
    with TemporaryDirectory(prefix="principles-") as temporary:
        scratch = Path(temporary).resolve()
        trees: list[tuple[Path, set[str]]] = [(base, set()), (head, changed_set)]
        allowed = _places_allowed(base, head, references, changed_set)
        before, after = (_jscpd(tree, references, jscpd, scratch, required) for tree, required in trees)
        minimum = int(str(jscpd["minLines"]))
        findings = [row for row in _new_duplicates(before, after, allowed, minimum) if row.file in changed_set]
        if configuration and repeats:
            old, new = (_repeated(tree, configuration, repeats, scratch, needed) for tree, needed in trees)
            findings.extend(row for row in _new_repeats(old, new, repeats["minLines"]) if row.file in changed_set)
        findings.extend(_new(*(_semgrep(tree, rules, scratch, required) for tree, required in trees)))
        # The action installs actionlint only for a change that adds or edits a workflow, so a deleted one is not read.
        kept = {name for name in changed_set if (head / name).is_file()}
        findings.extend(_new(*(_actionlint(tree, kept, actionlint, scratch) for tree, _ in trees)))
        findings.extend(
            _new(
                *(
                    _unused(tree, changed_set, vulture_confidence, scratch, vulture_exclude, vulture_report, required)
                    for tree, required in trees
                )
            )
        )
    return sorted(findings, key=lambda row: (row.file, row.line, row.condition, row.reason))


def git_command(repo: Path) -> list[str]:
    git = shutil.which("git")
    if git is None:
        raise FileNotFoundError("git")
    return [git, "--no-replace-objects", "-C", str(repo)]


def _name(raw: bytes) -> str:
    """A Git path as text that every tool can read and print."""
    return raw.decode("utf-8", "backslashreplace")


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
                rel = PurePosixPath(_name(raw))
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


def _reference_paths(root: Path, names: Sequence[str]) -> list[Path]:
    references = [root / name for name in names]
    for reference in references:
        if len(_distributions(reference)) != 1:
            raise RuntimeError(f"Reference package {reference.name} must come from exactly one released distribution")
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
    parser.add_argument(
        "--configuration", default="", help="patterns of the configuration files to scan for repeated blocks, `!` leaves out"
    )
    parser.add_argument("--references", type=Path, required=True, help="Folder holding the released packages")
    args = parser.parse_args(argv)
    config = yaml.safe_load(args.config.read_text(encoding="utf-8"))
    references = _reference_paths(args.references, config["reference_packages"])

    def scan(base: Path, head: Path, changed: Iterable[str]) -> list[Finding]:
        return compare(
            base,
            head,
            changed=changed,
            rules=args.rules,
            references=references,
            jscpd=config["jscpd"],
            actionlint=config["actionlint"],
            vulture_confidence=config["vulture"]["min_confidence"],
            vulture_exclude=config["vulture"].get("exclude", ()),
            vulture_report=config["vulture"].get("report"),
            configuration=args.configuration.split(),
            repeats=config["repeats"] if args.configuration.strip() else None,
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
            findings = scan(base_tree, head_tree, filter(None, _name(paths).split("\0")))
    print(json.dumps([asdict(row) for row in findings]))
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
