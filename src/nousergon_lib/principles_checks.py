"""Repository opt-in checks for the Principles scan."""

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, TypedDict, cast

if TYPE_CHECKING:
    from coverage import CoverageData


class NetGrowth(TypedDict):
    max_added_lines: int
    exclude: list[str]


class NewTests(TypedDict):
    suite: list[str]
    marker_expr: str


class RepositoryRules(TypedDict, total=False):
    net_growth: NetGrowth
    new_tests: NewTests


class FileCoverage(TypedDict):
    executed_lines: list[int]
    executed_branches: list[list[int]]


# Read actual node IDs from pytest's hook instead of parsing terminal output.
_COLLECTION = """
from pathlib import Path
import json
import pytest

output, *args = sys.argv[1:]

class RecordCollection:
    def pytest_collection_finish(self, session):
        Path(output).write_text(json.dumps([item.nodeid for item in session.items]), encoding="utf-8")

raise SystemExit(pytest.main(args, plugins=[RecordCollection()]))
"""


def _growth(git: Callable[[Sequence[str]], str], base: str, head: str, config: NetGrowth) -> str:
    include = [f":(top,glob)**/*.{suffix}" for suffix in ("py", "sh", "ts", "js", "sql")]
    exclude = [f":(top,glob,exclude){pattern}" for pattern in config.get("exclude", [])]
    rows = git(
        [
            "diff",
            "--numstat",
            "-z",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            base,
            head,
            "--",
            *include,
            *exclude,
        ]
    )
    growth = 0
    for row in filter(None, rows.split("\0")):
        added, deleted, _ = row.split("\t", 2)
        if added != "-":
            growth += int(added) - int(deleted)
    limit = config["max_added_lines"]
    trailers = git(
        [
            "log",
            "--format=%x00%(trailers:key=Principles-Net-Growth,valueonly,separator=%x00)",
            f"{base}..{head}",
            "--",
        ]
    )
    breaks = [value.strip() for value in trailers.split("\0") if re.fullmatch(r"live-break[ \t]+\S.*", value.strip())]
    print(f"net_growth: {growth:+d} code lines (limit {limit:+d})", file=sys.stderr)
    for value in breaks:
        print(f"Principles-Net-Growth: {json.dumps(value)}", file=sys.stderr)
    if growth > limit and not breaks:
        return f"Net code growth {growth:+d} exceeds limit {limit:+d}"
    return ""


def _run_python(
    tree: Path,
    script: str,
    args: Sequence[str],
    environment: dict[str, str],
    accepted: tuple[int, ...] = (0,),
) -> None:
    # Use the snapshot's source before any installed/editable copy of the target package.
    bootstrap = "import sys; sys.path[:0] = ['src', '.']; "
    process = subprocess.run(
        [environment.get("PRINCIPLES_TEST_PYTHON", sys.executable), "-I", "-c", bootstrap + script, *args],
        cwd=tree,
        env=environment,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if process.returncode not in accepted:
        raise RuntimeError(f"Principles test command exited {process.returncode}: {process.stdout}{process.stderr}")


def _collect(tree: Path, args: Sequence[str], output: Path, environment: dict[str, str]) -> set[str]:
    _run_python(tree, _COLLECTION, [str(output), "--collect-only", "-qq", *args], environment, (0, 5))
    return set(cast(list[str], json.loads(output.read_text(encoding="utf-8"))))


def _unique_nodes(
    data: "CoverageData", files: dict[str, FileCoverage], tree: Path, added: set[str], test_files: set[str]
) -> set[str]:
    unique: set[str] = set()
    for relative, executed in files.items():
        path = Path(relative)
        if relative in test_files or path.name == "conftest.py" or "tests" in path.parts:
            continue
        filename = str(tree / path)
        data.set_query_contexts(None)
        contexts = data.contexts_by_lineno(filename)
        candidates: set[str] = set()
        for line in executed["executed_lines"]:
            phases = contexts.get(line, [])
            ran = {phase[:-4] for phase in phases if phase.endswith("|run")} & added
            owners = {phase.rpartition("|")[0] for phase in phases}
            if len(owners) == 1:
                unique.update(ran)
            candidates.update(ran)
        branches = {tuple(arc) for arc in executed["executed_branches"]}
        for node in candidates - unique:
            phases = re.escape(node) + r"\|(setup|run|teardown)$"
            data.set_query_contexts(["^" + re.escape(node) + r"\|run$"])
            owned = branches.intersection(data.arcs(filename) or ())
            data.set_query_contexts([f"^(?!{phases})"])
            if owned.difference(data.arcs(filename) or ()):
                unique.add(node)
    return unique


def _coverage(
    tree: Path,
    args: Sequence[str],
    scratch: Path,
    environment: dict[str, str],
    added: set[str],
    current: set[str],
) -> set[str]:
    # Import only for repos that enable this check.
    from coverage import CoverageData

    raw = scratch / ".coverage"
    report = scratch / "coverage.json"
    environment = {**environment, "COVERAGE_FILE": str(raw)}
    # The normal coverage run may use incompatible cores, contexts or thresholds.
    config = scratch / "coveragerc"
    config.write_text("[run]\n", encoding="utf-8")
    _run_python(
        tree,
        "import pytest; raise SystemExit(pytest.main())",
        ["-q", "--cov=.", "--cov-branch", "--cov-context=test", "--cov-report=", f"--cov-config={config}", *args],
        environment,
    )
    _run_python(
        tree,
        "from coverage.cmdline import main; raise SystemExit(main())",
        ["json", f"--rcfile={config}", "-o", str(report)],
        environment,
    )
    files = cast(dict[str, dict[str, FileCoverage]], json.loads(report.read_text(encoding="utf-8")))["files"]
    data = CoverageData(basename=str(raw))
    data.read()
    return _unique_nodes(data, files, tree, added, {node.partition("::")[0] for node in current})


def _new_tests(base: Path, head: Path, config: NewTests) -> set[str]:
    if os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("GITHUB_EVENT_NAME") not in {
        "pull_request",
        "merge_group",
        "push",
    }:
        raise RuntimeError("new_tests executes repository code and requires an unprivileged test job")
    suite = config["suite"]
    if not suite or any(Path(path).is_absolute() or ".." in Path(path).parts for path in suite):
        raise ValueError("new_tests.suite must contain checkout-relative paths")
    marker = ["-m", config.get("marker_expr", "")]
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"COVERAGE_CORE", "COVERAGE_FILE", "COVERAGE_PROCESS_START", "PYTEST_ADDOPTS"}
    }
    with TemporaryDirectory(prefix="principles-tests-") as directory:
        scratch = Path(directory)
        paths_at_base = [path for path in suite if (base / path).exists()]
        baseline: set[str] = (
            _collect(base, [*marker, "--", *paths_at_base], scratch / "base.json", environment)
            if paths_at_base
            else set()
        )
        current = _collect(head, [*marker, "--", *suite], scratch / "head.json", environment)
        # Folding parameters into subtests retains the existing test function.
        folded = {node.partition("[")[0] for node in baseline if "[" in node}
        added = current - baseline - folded
        if not added:
            print("new_tests: no new node IDs", file=sys.stderr)
            return set()
        duplicates = added - _coverage(head, [*marker, "--", *suite], scratch, environment, added, current)
    print(f"new_tests: {len(added) - len(duplicates)}/{len(added)} add coverage", file=sys.stderr)
    return duplicates


def check_repository_rules(
    rules: RepositoryRules,
    git: Callable[[Sequence[str]], str],
    base: str,
    head: str,
    base_tree: Path,
    head_tree: Path,
) -> Iterator[tuple[str, str, str]]:
    if "net_growth" in rules:
        reason = _growth(git, base, head, rules["net_growth"])
        if reason:
            yield "net_growth", ".principles.yaml", reason
    if "new_tests" in rules:
        for node in sorted(_new_tests(base_tree, head_tree, rules["new_tests"])):
            yield "new_tests", node.partition("::")[0], f"New test adds no unique line or branch coverage: {node}"
    else:
        print("new_tests: skipped (no new_tests in .principles.yaml)", file=sys.stderr)
