"""The new-test report on a real repository, a real pytest run and a real coverage file."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from coverage import CoverageData

from nousergon_lib.testing import new_tests
from nousergon_lib.testing.new_tests import git

SETTINGS = '[tool.pytest.ini_options]\npythonpath = ["."]\nmarkers = ["regression"]\n[tool.coverage.run]\nsource = ["pkg"]\n'
PACKAGE = "def sign(n):\n    if n < 0:\n        return -1\n    if n == 0:\n        return 0\n    return 1\n"
OLD = "import pytest\nfrom pkg import sign\n\n@pytest.mark.parametrize('n', [1])\ndef test_positive(n):\n    assert sign(n) == 1\n\ndef test_larger_old():\n    assert sign(-1) == -1\n"
NEW = """
@pytest.mark.parametrize('n', [2, 3])
def test_larger(n):
    assert sign(n) == 1
    assert sign(-n) == -1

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
    contexts: dict[str, set[str]] = {}
    move = new_tests.shutil.move

    def record_contexts(source: str, destination: Path) -> str:
        result = move(source, destination)
        data = CoverageData(str(destination))
        data.read()
        contexts[destination.name] = data.measured_contexts()
        return result

    monkeypatch.setattr(new_tests.shutil, "move", record_contexts)
    # test_b.py is not in git at all yet, and holds no line of its own.
    Path("test_b.py").write_text("from pkg import sign\n\ndef test_again():\n    assert sign(5) == 1\n")
    assert new_tests.main(["--run", "--base", "HEAD"]) == 0
    out = capsys.readouterr().out
    assert [line for line in out.splitlines() if line.startswith("- ")] == [
        "- `test_a.py::test_larger`: other tests already run its 4 lines",
        "- `test_b.py::test_again`: other tests already run its 3 lines",
    ]
    assert "5 new tests: 2 listed, 1 run a line no other test runs, 1 marked, 1 ran no package code" in out
    assert contexts["drop"] == {""}
    recorded = {context.split("[", 1)[0].split("|", 1)[0] for context in contexts["keep"] if context}
    assert recorded and recorded <= {
        "test_a.py::test_larger", "test_a.py::TestSign::test_zero", "test_b.py::test_again", "test_a.py::test_of_nothing",
    }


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
    assert "6 new tests: " in capsys.readouterr().out
    change()
    new_tests.main(["--data", ".coverage", "--base", "HEAD"])
    assert "Not measured: a Python file changed since the run." in capsys.readouterr().out


def test_a_suite_that_did_not_finish_is_reported_on(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    Path("test_b.py").write_text("raise RuntimeError('collection failed')\n")
    new_tests.main(["--run", "--base", "HEAD"])
    assert "Not measured: the test run did not finish." in capsys.readouterr().out


@pytest.mark.parametrize("marked", [False, True])
def test_no_unmarked_new_tests_starts_no_pytest(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, marked: bool
) -> None:
    Path("test_a.py").write_text(OLD + ('\n@pytest.mark.regression("kept")\ndef test_new():\n    pass\n' if marked else ""))
    # Git discovery still uses subprocess; replace only this module's pytest runner.
    class NoPytest:
        CalledProcessError = subprocess.CalledProcessError
        check_output = staticmethod(subprocess.check_output)

        @staticmethod
        def run(*args: object, **kwargs: object) -> None:
            pytest.fail("pytest must not start without an unmarked new test")

    monkeypatch.setattr(new_tests, "subprocess", NoPytest)
    assert new_tests.main(["--run", "--base", "HEAD"]) == 0
    assert f"{int(marked)} new tests: 0 listed, 0 run a line no other test runs, {int(marked)} marked" in capsys.readouterr().out


def test_nested_pytest_coverage_does_not_erase_the_baseline(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    Path("test_child.py").write_text(
        "import os\nimport subprocess\nimport sys\n\n"
        "def test_child(tmp_path):\n"
        "    (tmp_path / 'child.py').write_text('def value(): return 1\\n')\n"
        "    (tmp_path / 'test_inner.py').write_text('from child import value\\ndef test_inner(): assert value() == 1\\n')\n"
        "    assert 'COVERAGE_FILE' not in os.environ\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', '-q', '--cov=child'], cwd=tmp_path, check=True)\n"
    )
    git(repo, "add", "test_child.py")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "-qm", "old nested coverage test")
    assert new_tests.main(["--run", "--base", "HEAD"]) == 0
    out = capsys.readouterr().out
    assert "- `test_a.py::test_larger`: other tests already run its 4 lines" in out
    assert "4 new tests: 1 listed, 1 run a line no other test runs, 1 marked, 1 ran no package code" in out
    assert "Not measured" not in out and "Some tests failed" not in out
