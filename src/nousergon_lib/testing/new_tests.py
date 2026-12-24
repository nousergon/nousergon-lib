"""List the new tests that run no line of the package that another test does not also run.

    python -m nousergon_lib.testing.new_tests --run              # before a push: runs the whole suite
    python -m nousergon_lib.testing.new_tests --data .coverage   # in CI: after a finished run of the whole suite

This is a question for the author, not a check. Coverage shows that a line ran, not that a result was checked, so
a listed test can still be the only one to catch a bug. The exit status is 0 whatever is listed.

A new test is a ``test*`` function in a test file that the merge base with ``--base`` lacks; a new case of an old
parametrized test is not one. Which test ran which line comes from the contexts that ``pytest --cov
--cov-context=test`` records (a line counts once per test function, its fixtures included). Only lines are
compared: recording branches would lower the coverage total that a repository's floor is set against.

Without a usable record, or when a Python file is newer than the record, the report says "Not measured". Whether
``--data`` came from the whole suite is not in the file: it is refused when under half of the test files ran package
code, and is otherwise the caller's to know.
Code run in a child process is not seen. On Python 3.14 the run behind ``--data`` needs ``COVERAGE_CORE=ctrace``;
without it the report lists nothing, wrongly. Needs ``pytest-cov``. Run it from the directory pytest ran in.

Mark a test with ``@pytest.mark.regression("what broke")`` to have it counted and not listed.

In GitHub Actions, check out with ``fetch-depth: 2``, so that ``HEAD^1``, the base of the pull request, is there::

    - run: python -m pytest --cov --cov-context=test
      env: {COVERAGE_CORE: ctrace}
    - run: python -m nousergon_lib.testing.new_tests --data .coverage --base HEAD^1 | tee -a "$GITHUB_STEP_SUMMARY"
      if: github.event_name == 'pull_request'
      continue-on-error: true
"""

from __future__ import annotations

import argparse
import ast
import os
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator
from fnmatch import fnmatch
from pathlib import Path

from coverage import CoverageData
from coverage.exceptions import CoverageException

from nousergon_lib.private_repo_check import git

#: The whole suite with contexts. ``--maxfail=0`` undoes an ``-x`` in the project's own options.
SUITE = ("--cov", "--cov-context=test", "--cov-fail-under=0", "--cov-report=", "--maxfail=0")
#: coverage.py's ``sysmon`` core, its default from Python 3.14, credits a line only to the first test that ran it.
CORE = {"COVERAGE_CORE": "ctrace"}

Line = tuple[str, int]


class NotMeasured(Exception):
    """The record cannot answer the question; the message is written here and quotes no input."""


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


def tests_by_line(data_file: Path) -> dict[Line, set[str]]:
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
    if not ran:
        raise NotMeasured("the coverage file does not say which test ran which line (--cov-context=test)")
    return ran


def report(root: Path, base: str, data_file: Path, marker: str) -> str:
    """The Markdown report on the tests that ``root`` has and its merge base with ``base`` lacks."""
    ran = tests_by_line(data_file)
    lines: dict[str, set[Line]] = {}
    for line, tests in ran.items():
        for test in tests:
            lines.setdefault(test, set()).add(line)

    fork = git(root, "merge-base", base, "HEAD").strip()
    at_fork = set(git(root, "ls-tree", "-rz", "--name-only", fork).split("\0"))
    python = [p for p in git(root, "ls-files", "-zco", "--exclude-standard").split("\0") if p.endswith(".py")]
    now = [p for p in python if (root / p).is_file()]
    recorded = {file for file, _ in ran} | {test.split("::")[0] for test in lines}
    written = data_file.stat().st_mtime_ns
    if any(not (root / p).is_file() or (root / p).stat().st_mtime_ns > written for p in recorded.union(now)):
        raise NotMeasured("a Python file changed since the run")
    defined: set[str] = set()
    new: dict[str, bool] = {}
    for path in sorted(filter(_is_test_file, now)):
        tests = dict(defined_tests(ast.parse((root / path).read_text(encoding="utf-8")), path, marker))
        if tests:
            defined.add(path)
        old = ast.parse(git(root, "show", f"{fork}:./{path}")) if path in at_fork else ast.Module([], [])
        known = {test for test, _ in defined_tests(old, path, marker)}
        new.update((test, marked) for test, marked in tests.items() if test not in known)
    seen = defined & {test.split("::")[0] for test in lines}
    if 2 * len(seen) < len(defined):
        raise NotMeasured(f"only {len(seen)} of {len(defined)} test files ran package code; is this a partial run?")

    marked = {test for test, is_marked in new.items() if is_marked}
    idle = new.keys() - marked - lines.keys()
    listed = [t for t in new if t not in marked | idle and all(len(ran[line]) > 1 for line in lines[t])]
    out = ["### New-test coverage", ""]
    if listed:
        out += ["These new tests run no new code. That is fine if they check a new input or result.", ""]
        for test in listed:
            shared = Counter(other for line in lines[test] for other in ran[line] if other != test)
            closest, count = min(shared.items(), key=lambda item: (-item[1], item[0]))
            entry = f"- `{test}`: `{closest}` runs {count} of its {len(lines[test])} lines"
            out.append(" ".join(entry.splitlines()))  # a file name may hold a line break
        out += ["", f'For each: keep it; mark it `@pytest.mark.{marker}("what broke")`; or make it a case of the '
                "test named beside it.", ""]
    out.append(f"{len(new)} new tests: {len(listed)} listed, {len(new) - len(marked) - len(idle) - len(listed)} run "
               f"a line no other test runs, {len(marked)} marked, {len(idle)} ran no package code or were skipped. "
               f"Compared with every test that ran package code ({len(lines)}), by line and not by branch.")
    return "\n".join(out)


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
        data_file: Path = args.data or Path(temporary, "coverage")
        try:
            if args.run:
                code = subprocess.run([sys.executable, "-m", "pytest", "-q", *SUITE], check=False,
                                      env={**os.environ, "COVERAGE_FILE": str(data_file), **CORE}).returncode
                if code not in (0, 1):  # 1: some tests failed, but all of them ran
                    raise NotMeasured("the test run did not finish")
                if code:
                    print("Some tests failed; what they did not reach counts as not run.\n")
            print(report(Path.cwd(), args.base, data_file, args.marker))
        except NotMeasured as why:
            print(f"### New-test coverage\n\nNot measured: {why}.")
        except (CoverageException, sqlite3.Error, subprocess.CalledProcessError, OSError, SyntaxError, ValueError) as error:
            print(f"### New-test coverage\n\nNot measured: {type(error).__name__}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
