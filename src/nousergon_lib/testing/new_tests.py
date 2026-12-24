"""List the new tests that run no line of the package that another test does not also run.

    python -m nousergon_lib.testing.new_tests --run              # before a push: two complementary runs
    python -m nousergon_lib.testing.new_tests --data .coverage   # in CI: after a finished run of the whole suite

This is a question for the author, not a check. Coverage shows that a line ran, not that a result was checked, so
a listed test can still be the only one to catch a bug. The exit status is 0 whatever is listed.

A new test is a ``test*`` function in a test file that the merge base with ``--base`` lacks; a new case of an old
parametrized test is not one. ``--run`` discovers these from source before starting pytest; no unmarked new
tests means no run. Otherwise it runs the old tests without contexts, then only unmarked new tests with
``--cov-context=test`` and ``COVERAGE_CORE=ctrace``. Exact function node IDs select all parametrized cases,
including in xdist workers. Each run writes coverage's usual file, which is moved aside after it finishes;
no temporary ``COVERAGE_FILE`` is inherited by tests that themselves run coverage in child processes.
A new test is listed if the old run or other new tests ran all its lines (fixtures included). Only lines are
compared: recording branches would lower the coverage total that a repository's floor is set against.

Without a usable record, or when a Python file is newer than the record, the report says "Not measured". Whether
``--data`` came from the whole suite is not in the file: it is refused when under half of the test files ran package
code, and is otherwise the caller's to know.
Code run in a child process is not seen. On Python 3.14 the run behind ``--data`` needs ``COVERAGE_CORE=ctrace``;
without it the report lists nothing, wrongly. Needs ``pytest-cov``. Run it from the directory pytest ran in.

Mark a test with ``@pytest.mark.regression("what broke")`` to have it counted and not listed.

In GitHub Actions, check out with ``fetch-depth: 2``, so that ``HEAD^1``, the base of the pull request, is there.
``.github/workflows/new-tests.yml`` of this repository has the steps.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator
from fnmatch import fnmatch
from pathlib import Path
from typing import TYPE_CHECKING, cast

from coverage import Coverage, CoverageData
from coverage.exceptions import CoverageException

if TYPE_CHECKING:
    import pytest

#: ``--maxfail=0`` undoes an ``-x`` in the project's own options.
SUITE = ("--cov", "--cov-fail-under=0", "--cov-report=", "--maxfail=0")
#: coverage.py's ``sysmon`` core, its default from Python 3.14, credits a line only to the first test that ran it.
CORE = {"COVERAGE_CORE": "ctrace"}
SELECTION = "NOUSERGON_NEW_TESTS"
SELECTION_MODE = "NOUSERGON_NEW_TESTS_MODE"

Line = tuple[str, int]


class NotMeasured(Exception):
    """The record cannot answer the question; the message is written here and quotes no input."""


def git(repo: Path, *args: str) -> str:
    """Run git in ``repo`` and return its output."""
    return subprocess.check_output([shutil.which("git") or "git", "-C", str(repo), *args], text=True, encoding="utf-8")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Select exact test functions, with the same environment available to xdist workers."""
    mode = os.environ.get(SELECTION_MODE)
    if mode not in ("keep", "drop"):
        return
    selected = set(cast(list[str], json.loads(os.environ[SELECTION])))
    items[:] = [item for item in items if (item.nodeid.split("[", 1)[0] in selected) == (mode == "keep")]


def _is_test_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return fnmatch(name, "test_*.py") or fnmatch(name, "*_test.py")


def _marks(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef, marker: str) -> bool:
    return any(ast.unparse(d).split("(")[0].endswith(f"mark.{marker}") for d in node.decorator_list)


def defined_tests(node: ast.AST, prefix: str, marker: str, marked: bool = False) -> Iterator[tuple[str, bool]]:
    """Each test function below ``node`` as pytest names it, and whether it or its class carries the marker."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if child.name.startswith("test"):
                yield f"{prefix}::{child.name}", marked or _marks(child, marker)
        elif isinstance(child, ast.ClassDef):
            yield from defined_tests(child, f"{prefix}::{child.name}", marker, marked or _marks(child, marker))
        else:
            yield from defined_tests(child, prefix, marker, marked)


def tests_by_line(data_file: Path, *, allow_empty: bool = False) -> dict[Line, set[str]]:
    """The test functions that ran each package line."""
    if not data_file.is_file():
        raise NotMeasured("there is no coverage file")
    data = CoverageData(str(data_file))
    data.read()
    ran: dict[Line, set[str]] = {}
    for file in data.measured_files():
        if _is_test_file(file):
            continue
        for line, contexts in data.contexts_by_lineno(file).items():
            # "path::Class::test[case]|phase"; "" is code that ran outside any test.
            if tests := {c.rsplit("|", 1)[0].split("[")[0] for c in contexts if c}:
                ran[file, line] = tests
    if not ran and not allow_empty:
        raise NotMeasured("the coverage file does not say which test ran which line (--cov-context=test)")
    return ran


def source_tests(root: Path, base: str, marker: str) -> tuple[list[str], set[str], dict[str, bool]]:
    """Discover Python files, test files and new test functions without running pytest."""
    fork = git(root, "merge-base", base, "HEAD").strip()
    at_fork = set(git(root, "ls-tree", "-rz", "--name-only", fork).split("\0"))
    python = [p for p in git(root, "ls-files", "-zco", "--exclude-standard").split("\0") if p.endswith(".py")]
    now = [p for p in python if (root / p).is_file()]
    defined: set[str] = set()
    new: dict[str, bool] = {}
    for path in sorted(filter(_is_test_file, now)):
        tests = dict(defined_tests(ast.parse((root / path).read_text(encoding="utf-8")), path, marker))
        if tests:
            defined.add(path)
        old = ast.parse(git(root, "show", f"{fork}:./{path}")) if path in at_fork else ast.Module([], [])
        known = {test for test, _ in defined_tests(old, path, marker)}
        new.update((test, marked) for test, marked in tests.items() if test not in known)
    return now, defined, new


def report(root: Path, base: str, data_file: Path, marker: str) -> str:
    """The Markdown report on the tests that ``root`` has and its merge base with ``base`` lacks."""
    ran = tests_by_line(data_file)
    now, defined, new = source_tests(root, base, marker)
    lines = {test for tests in ran.values() for test in tests}
    recorded = {file for file, _ in ran} | {test.split("::")[0] for test in lines}
    written = data_file.stat().st_mtime_ns
    if any(not (root / p).is_file() or (root / p).stat().st_mtime_ns > written for p in recorded.union(now)):
        raise NotMeasured("a Python file changed since the run")
    seen = defined & {test.split("::")[0] for test in lines}
    if 2 * len(seen) < len(defined):
        raise NotMeasured(f"only {len(seen)} of {len(defined)} test files ran package code; is this a partial run?")
    return format_report(new, ran, marker)


def format_report(new: dict[str, bool], ran: dict[Line, set[str]], marker: str, *, split_run: bool = False) -> str:
    """Render either named full-suite contexts or an anonymous old-suite baseline."""
    lines: dict[str, set[Line]] = {}
    for line, tests in ran.items():
        for test in tests - {""}:
            lines.setdefault(test, set()).add(line)

    marked = {test for test, is_marked in new.items() if is_marked}
    idle = new.keys() - marked - lines.keys()
    listed = [t for t in new if t not in marked | idle and all(len(ran[line]) > 1 for line in lines[t])]
    out = ["### New-test coverage", ""]
    if listed:
        out += ["These new tests run no new code. That is fine if they check a new input or result.", ""]
        for test in listed:
            if split_run:
                entry = f"- `{test}`: other tests already run its {len(lines[test])} lines"
            else:
                shared = Counter(other for line in lines[test] for other in ran[line] if other != test)
                closest, count = min(shared.items(), key=lambda item: (-item[1], item[0]))
                entry = f"- `{test}`: `{closest}` runs {count} of its {len(lines[test])} lines"
            out.append(" ".join(entry.splitlines()))  # a file name may hold a line break
        alternative = "an existing test." if split_run else "the test named beside it."
        out += ["", f'For each: keep it; mark it `@pytest.mark.{marker}("what broke")`; or make it a case of '
                f"{alternative}", ""]
    out.append(f"{len(new)} new tests: {len(listed)} listed, {len(new) - len(marked) - len(idle) - len(listed)} run "
               f"a line no other test runs, {len(marked)} marked, {len(idle)} ran no package code or were skipped. "
               + ("Compared with the old suite and other new tests, by line and not by branch." if split_run else
                  f"Compared with every test that ran package code ({len(lines)}), by line and not by branch."))
    return "\n".join(out)


def run_report(root: Path, base: str, marker: str, temporary: Path) -> str:
    """Run the baseline cheaply, then record contexts only for unmarked new tests."""
    _, _, new = source_tests(root, base, marker)
    unmarked = [test for test, marked in new.items() if not marked]
    if not unmarked:
        return format_report(new, {}, marker, split_run=True)
    data_file = Path(Coverage().config.data_file)
    for mode, selected in (("drop", list(new)), ("keep", unmarked)):
        env = {**os.environ, SELECTION: json.dumps(selected), SELECTION_MODE: mode}
        options = ["--cov-context=test"] if mode == "keep" else []
        if mode == "keep":
            env.update(CORE)
        code = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "nousergon_lib.testing.new_tests", *SUITE, *options],
            check=False, env=env,
        ).returncode
        if code not in (0, 1, 5):  # 5: no tests collected in this partition
            raise NotMeasured("the test run did not finish")
        if code == 1:
            print("Some tests failed; what they did not reach counts as not run.\n")
        if not data_file.is_file():
            raise NotMeasured("there is no coverage file")
        shutil.move(str(data_file), temporary / mode)
    ran = tests_by_line(temporary / "keep", allow_empty=True)
    baseline = CoverageData(str(temporary / "drop"))
    baseline.read()
    for file in baseline.measured_files():
        if not _is_test_file(file):
            for line in baseline.lines(file) or []:
                ran.setdefault((file, line), set()).add("")
    return format_report(new, ran, marker, split_run=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.testing.new_tests", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--run", action="store_true", help="run the whole suite now")
    source.add_argument("--data", type=Path, help="the coverage file of a finished run of the whole suite")
    parser.add_argument("--base", default="origin/main", help="a test this lacks is new (default: %(default)s)")
    parser.add_argument("--marker", default="regression", help="tests with this pytest marker are only counted")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory() as temporary:
        try:
            if args.run:
                print(run_report(Path.cwd(), args.base, args.marker, Path(temporary)))
            else:
                print(report(Path.cwd(), args.base, args.data, args.marker))
        except NotMeasured as why:
            print(f"### New-test coverage\n\nNot measured: {why}.")
        except (CoverageException, sqlite3.Error, subprocess.CalledProcessError, OSError, SyntaxError, ValueError) as error:
            print(f"### New-test coverage\n\nNot measured: {type(error).__name__}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
