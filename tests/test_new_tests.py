"""The new-test report on a real repository, a real pytest run and a real coverage file."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from nousergon_lib.private_repo_check import git
from nousergon_lib.testing import new_tests

SETTINGS = '[tool.pytest.ini_options]\npythonpath = ["."]\nmarkers = ["regression"]\n[tool.coverage.run]\nsource = ["pkg"]\n'
PACKAGE = "def sign(n):\n    if n < 0:\n        return -1\n    if n == 0:\n        return 0\n    return 1\n"
OLD = "import pytest\nfrom pkg import sign\n\n@pytest.mark.parametrize('n', [1])\ndef test_positive(n):\n    assert sign(n) == 1\n"
NEW = """
@pytest.mark.parametrize('n', [2, 3])
def test_larger(n):
    assert sign(n) == 1

class TestSign:
    def test_zero(self):
        assert sign(0) == 0

@pytest.mark.regression("a large number was refused")
def test_large():
    assert sign(10**9) == 1

def test_of_nothing():
    pass
"""


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """One old test on the base; four new ones, and a new case of the old one, not committed yet."""
    monkeypatch.chdir(tmp_path)
    for name, text in {"pyproject.toml": SETTINGS, "pkg.py": PACKAGE, "test_a.py": OLD}.items():
        Path(name).write_text(text)
    for args in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                               "-c", "commit.gpgsign=false", "commit", "-qm", "base"]):
        git(tmp_path, *args)
    Path("test_a.py").write_text(OLD.replace("[1]", "[1, 4]") + NEW)
    return tmp_path


def test_a_new_test_of_only_covered_lines_is_not_named_or_a_useful_one_is(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The default core on Python 3.14; it hides every repeated line from the second test on.
    monkeypatch.setenv("COVERAGE_CORE", "sysmon")
    # test_b.py is not in git at all yet, and holds no line of its own.
    Path("test_b.py").write_text("from pkg import sign\n\ndef test_again():\n    assert sign(5) == 1\n")
    assert new_tests.main(["--run", "--base", "HEAD"]) == 0
    out = capsys.readouterr().out
    assert [line for line in out.splitlines() if line.startswith("- ")] == [
        "- `test_a.py::test_larger`: `test_a.py::test_large` runs 3 of its 3 lines",
        "- `test_b.py::test_again`: `test_a.py::test_large` runs 3 of its 3 lines",
    ]
    assert "5 new tests: 2 listed, 1 run a line no other test runs, 1 marked, 1 ran no package code" in out


@pytest.mark.parametrize(
    ("run", "why"),
    [
        (None, "there is no coverage file"),
        (["--cov"], "does not say which test ran which line"),
        (["--cov", "--cov-context=test", "test_a.py"], "only 1 of 3 test files ran package code"),
    ],
)
def test_a_missing_or_partial_record_is_reported_as_nothing_found(
    repo: Path, capsys: pytest.CaptureFixture[str], run: list[str] | None, why: str
) -> None:
    for name in ("test_b.py", "test_c.py"):
        Path(name).write_text(OLD)
    if run is not None:
        subprocess.run([sys.executable, "-m", "pytest", "-q", *run], check=True, capture_output=True)
    assert new_tests.main(["--data", ".coverage", "--base", "HEAD"]) == 0
    out = capsys.readouterr().out
    assert "Not measured" in out and why in out and "new tests:" not in out


@pytest.mark.parametrize("change", [lambda: os.utime("pkg.py", (2**32, 2**32)), lambda: os.remove("test_b.py")])
def test_a_record_from_before_an_edit_is_reported_on(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, change: Callable[[], None]
) -> None:
    monkeypatch.setenv("COVERAGE_CORE", "ctrace")
    Path("test_b.py").write_text(OLD)
    subprocess.run([sys.executable, "-m", "pytest", "-q", "--cov", "--cov-context=test"], check=True, capture_output=True)
    new_tests.main(["--data", ".coverage", "--base", "HEAD"])
    assert "5 new tests: " in capsys.readouterr().out
    change()
    new_tests.main(["--data", ".coverage", "--base", "HEAD"])
    assert "Not measured: a Python file changed since the run." in capsys.readouterr().out


def test_a_suite_that_did_not_finish_is_reported_on(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    Path("test_b.py").write_text("def broken(:\n")
    new_tests.main(["--run", "--base", "HEAD"])
    assert "Not measured: the test run did not finish." in capsys.readouterr().out
