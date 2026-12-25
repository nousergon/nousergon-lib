"""Reject underscored requested extras, including when the fix is reverted.

Pip <23.3 does not normalize `_` to `-` in requested extras, while setuptools
normalizes declarations: `krepis[flow_doctor]` misses `Provides-Extra:
flow-doctor` with only a warning and a successful exit. Pip 23.2.1 resolves
18 packages without flow-doctor; 23.3.2 / 24.0 / 25.0 resolve 30 with it.
Amazon Linux 2023 ships pip 23.2.1.

Most tests call ``main()`` in-process for coverage; one uses a subprocess
because CI depends on the CLI exit-code contract.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
LINTER = REPO_ROOT / "scripts" / "lint_extras.py"

# Packaged Lambda images omit scripts/, so importing this repo-hygiene linter
# there would fail collection; skip only when it is absent, with a reason.
# The required `pyright` job checks the real tree, where
# `test_this_repo_is_clean` must catch a deleted or broken linter.
if not LINTER.exists():  # pragma: no cover - image-context guard
    pytest.skip(
        f"{LINTER} absent — running inside a packaged image, not a checkout. "
        "The linter is exercised against the real tree by the `pyright` CI job.",
        allow_module_level=True,
    )

_spec = importlib.util.spec_from_file_location("lint_extras", LINTER)
assert _spec and _spec.loader
lint_extras = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lint_extras)


def _rc(target: Path) -> int:
    """Run the checker in-process against `target`."""
    return lint_extras.main(["lint_extras.py", str(target)])


def _write(tmp_path: Path, name: str, body: str) -> None:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def test_this_repo_is_clean():
    """The real tree passes — the fix is in place and stays in place."""
    assert _rc(REPO_ROOT) == 0


def test_cli_contract_holds_out_of_process():
    """CI invokes this as a subprocess and gates on its exit code."""
    result = subprocess.run(
        [sys.executable, str(LINTER), str(REPO_ROOT)], capture_output=True, text=True
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


def test_rejects_the_reverted_spelling(tmp_path, capsys):
    """Reverting to an underscored extra must fail the guard."""
    _write(tmp_path, "requirements.txt", "krepis[flow_doctor]==0.38.0\n")
    assert _rc(tmp_path) == 1, "the guard PASSED on the spelling that was the defect"
    err = capsys.readouterr().err
    assert "flow_doctor" in err
    assert "flow-doctor" in err, "the message must name the correct spelling"


def test_rejects_an_underscore_among_several_extras(tmp_path):
    """The live defect had the underscore mid-list, not alone in the bracket."""
    _write(
        tmp_path,
        "requirements.txt",
        "nousergon-lib[arcticdb,flow_doctor,contracts] @ git+https://example/x@v1\n",
    )
    assert _rc(tmp_path) == 1


def test_accepts_the_hyphenated_form(tmp_path):
    """The correct spelling on every pip version must not be flagged."""
    _write(
        tmp_path,
        "requirements.txt",
        "krepis[flow-doctor]==0.38.0\n"
        "nousergon-lib[arcticdb,flow-doctor,quant-xs,contracts] @ git+https://example/x@v1\n",
    )
    assert _rc(tmp_path) == 0


def test_ignores_commented_out_requirements(tmp_path):
    """A commented example must not fail the build."""
    _write(
        tmp_path,
        "requirements.txt",
        "# historical: krepis[flow_doctor] used to be written this way\n"
        "krepis[flow-doctor]==0.38.0\n",
    )
    assert _rc(tmp_path) == 0


def test_declaration_table_key_is_not_a_requester(tmp_path):
    """`flow_doctor = [...]` in optional-dependencies is a KEY, not a requester.

    setuptools normalises it on publish, so the key is legitimate either way —
    but the requester inside the VALUE is still a defect and must be caught.
    An earlier revision skipped the whole line and missed it.
    """
    _write(tmp_path, "requirements.txt", "krepis[flow-doctor]==0.38.0\n")
    _write(
        tmp_path,
        "pyproject.toml",
        '[project.optional-dependencies]\nflow_doctor = ["krepis[flow-doctor]"]\n',
    )
    assert _rc(tmp_path) == 0, "a declaration KEY must not be flagged"

    _write(
        tmp_path,
        "pyproject.toml",
        '[project.optional-dependencies]\nflow_doctor = ["krepis[flow_doctor]"]\n',
    )
    assert _rc(tmp_path) == 1, "the requester inside the VALUE must be flagged"


def test_scans_dockerfiles_including_nested(tmp_path):
    """Scan top-level and nested Dockerfiles: their base image pins pip,
    and moving that pin back can silently break underscored extras.
    """
    _write(tmp_path, "requirements.txt", "krepis[flow-doctor]==0.38.0\n")
    _write(
        tmp_path,
        "Dockerfile",
        'RUN pip install "nousergon-lib[arcticdb,flow_doctor,rag] @ git+https://e/x@v1"\n',
    )
    assert _rc(tmp_path) == 1, "a top-level Dockerfile requester must be caught"

    (tmp_path / "Dockerfile").unlink()
    _write(
        tmp_path,
        "lambda_health/Dockerfile",
        'RUN pip install "nousergon-lib[flow_doctor] @ git+https://e/x@v1"\n',
    )
    assert _rc(tmp_path) == 1, "a nested Dockerfile requester must be caught"


def test_dockerfile_variants_are_scanned(tmp_path):
    """Dockerfile suffix variants must also be scanned."""
    _write(tmp_path, "requirements.txt", "krepis[flow-doctor]==0.38.0\n")
    _write(
        tmp_path,
        "Dockerfile.alerts",
        'RUN pip install "nousergon-lib[flow_doctor] @ git+https://e/x@v1"\n',
    )
    assert _rc(tmp_path) == 1


def test_scanning_nothing_is_an_error_not_a_pass(tmp_path):
    """A checker that opened no files must not report clean."""
    assert _rc(tmp_path) == 2, "a check with nothing to check is not a passing check"


# Recursive coverage must include workflow installs and nested requirements;
# scanning only root requirements can report success while missing defects.


def test_nested_requirements_files_are_scanned(tmp_path):
    """A nested Lambda requirements file uses the same resolver and must
    reject any underscored extra, including `github_app`.
    """
    _write(tmp_path, "requirements.txt", "krepis[flow-doctor]==0.38.0\n")
    _write(
        tmp_path,
        "infrastructure/lambdas/scheduled-groom-dispatcher/requirements.txt",
        "nousergon-lib[flow-doctor,github_app] @ git+https://e/x@v1\n",
    )
    assert _rc(tmp_path) == 1, "a nested requirements file must be scanned"


def test_workflow_install_steps_are_scanned(tmp_path):
    """CI installs resolve on the runner's pip and are requesters like any other."""
    _write(tmp_path, "requirements.txt", "krepis[flow-doctor]==0.38.0\n")
    _write(
        tmp_path,
        ".github/workflows/deploy.yml",
        "jobs:\n  deploy:\n    steps:\n"
        '      - run: pip install "krepis[flow_doctor]>=0.7.0"\n',
    )
    assert _rc(tmp_path) == 1, "a workflow install step must be scanned"


def test_workflow_lines_that_are_not_installs_are_left_alone(tmp_path):
    """A checker that flags matrix entries and expressions gets switched off."""
    _write(tmp_path, "requirements.txt", "krepis[flow-doctor]==0.38.0\n")
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        "on:\n  push:\n"
        "jobs:\n  test:\n"
        "    steps:\n"
        "      - run: echo ${{ matrix.py_ver }}\n"
        "      - run: pytest tests/test_a[case_one]\n"
        '      - run: pip install "krepis[flow-doctor]>=0.7.0"\n',
    )
    assert _rc(tmp_path) == 0


def test_vendored_trees_are_not_scanned(tmp_path):
    """Third-party requirements this repo cannot fix must not fail its CI.

    The prune list is the only thing standing between a recursive walk and a
    permanently red check on a developer machine with a .venv in the tree.
    """
    _write(tmp_path, "requirements.txt", "krepis[flow-doctor]==0.38.0\n")
    _write(
        tmp_path,
        ".venv/lib/python3.12/site-packages/somepkg/requirements.txt",
        "somepkg[bad_extra]==1.0\n",
    )
    _write(tmp_path, "node_modules/x/requirements.txt", "y[bad_extra]==1.0\n")
    assert _rc(tmp_path) == 0


def test_the_walk_is_wider_than_the_repo_root(tmp_path):
    """Counts the denominator directly, so a silent narrowing is visible."""
    _write(tmp_path, "requirements.txt", "krepis[flow-doctor]==0.38.0\n")
    _write(tmp_path, "infrastructure/lambdas/a/requirements.txt", "requests==2.0\n")
    _write(tmp_path, "sub/pyproject.toml", "[project]\nname='x'\n")
    _write(tmp_path, ".github/workflows/ci.yml", "jobs: {}\n")
    files = set()
    for globs in (
        lint_extras._REQUIREMENTS_GLOBS,
        lint_extras._INLINE_GLOBS,
        lint_extras._WORKFLOW_GLOBS,
    ):
        files.update(lint_extras._walk(tmp_path, globs))
    assert len(files) == 4, sorted(str(f) for f in files)
