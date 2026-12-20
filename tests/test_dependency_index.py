"""Exercise static dependency claims against temporary Git repositories."""

from __future__ import annotations

import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

from nousergon_lib.dependency_index import Index, IndexBuildError

_GIT = shutil.which("git")


def _git(root: Path, *args: str) -> str:
    assert _GIT is not None
    return subprocess.run([_GIT, *args], cwd=root, check=True, capture_output=True, text=True).stdout


def _repo(root: Path, files: dict[str, str]) -> Path:
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body))
    _git(root, "init", "-q", "-b", "main")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "c")
    return root


def _claims(index: Index, path: str) -> tuple[str, ...]:
    """The test modules whose closure specifically claims ``path`` (the guard's peer rule)."""
    return tuple(sorted(t for t in index.tests if path == t or index.deps(t).specific(path)))


def _claim(root: Path, path: str) -> tuple[str, ...]:
    return _claims(Index.from_git(root), path)


_BASE = {
    "conftest.py": "",
    "pytest.ini": "[pytest]\n",
    "src/alpha.py": "def f():\n    return 1\n",
    "src/beta.py": "import alpha\n",
    "tests/test_alpha.py": "import sys\nsys.path.insert(0, 'src')\nimport alpha\n",
    "tests/test_beta.py": "from beta import alpha\n",
    "tests/test_unrelated.py": "def test_x():\n    assert True\n",
}


# ── claim mechanisms ─────────────────────────────────────────────────────────


def test_a_direct_import_claims_only_its_importers(tmp_path: Path) -> None:
    root = _repo(tmp_path, _BASE)
    assert _claim(root, "src/alpha.py") == ("tests/test_alpha.py", "tests/test_beta.py")


def test_a_transitive_import_is_followed(tmp_path: Path) -> None:
    root = _repo(tmp_path, _BASE)
    assert _claim(root, "src/beta.py") == ("tests/test_beta.py",)


def test_a_test_module_claims_itself(tmp_path: Path) -> None:
    root = _repo(tmp_path, _BASE)
    assert _claim(root, "tests/test_unrelated.py") == ("tests/test_unrelated.py",)


def test_a_sys_path_insert_of_another_directory_resolves_its_imports(tmp_path: Path) -> None:
    """A static import root: ``sys.path.insert(0, str(ROOT / "tools" / "formatters"))``."""
    root = _repo(
        tmp_path,
        {
            **_BASE,
            "tools/formatters/apply.py": "X = 1\n",
            "tools/archives/apply.py": "X = 2\n",
            "tests/test_formatter.py": (
                "import sys\nfrom pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n"
                'sys.path.insert(0, str(ROOT / "tools" / "formatters"))\nimport apply\n'
            ),
        },
    )
    assert _claim(root, "tools/formatters/apply.py") == ("tests/test_formatter.py",)
    # Resolved exactly through sys.path, so the namesake elsewhere is not claimed.
    assert _claim(root, "tools/archives/apply.py") == ()


def test_an_unresolvable_bare_import_claims_every_namesake_module(tmp_path: Path) -> None:
    """When the static read cannot find the sys.path entry, over-claim, never miss."""
    root = _repo(
        tmp_path,
        {
            **_BASE,
            "tools/formatters/widget.py": "X = 1\n",
            "tools/archives/widget.py": "X = 2\n",
            "tests/test_widget.py": "import os, sys\nsys.path.insert(0, os.environ['SOMEWHERE'])\nimport widget\n",
        },
    )
    assert _claim(root, "tools/formatters/widget.py") == ("tests/test_widget.py",)
    assert _claim(root, "tools/archives/widget.py") == ("tests/test_widget.py",)


def test_a_test_beside_its_handler_is_collected_and_claims_it(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {
            **_BASE,
            "extensions/probe-a/index.py": "X = 1\n",
            "extensions/probe-a/test_handler.py": (
                "import importlib.util\nfrom pathlib import Path\n"
                '_SPEC = importlib.util.spec_from_file_location("p", Path(__file__).parent / "index.py")\n'
            ),
            "extensions/probe-b/index.py": "X = 2\n",
            "extensions/probe-b/test_handler.py": "import index\n",
        },
    )
    index = Index.from_git(root, test_roots=("tests", "extensions/"))
    assert "extensions/probe-a/test_handler.py" in index.tests
    assert _claims(index, "extensions/probe-a/index.py") == (
        "extensions/probe-a/test_handler.py",
    )
    assert _claims(index, "extensions/probe-b/index.py") == (
        "extensions/probe-b/test_handler.py",
    )


def test_excluded_test_roots_are_not_collected(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {**_BASE, "tests/integration/test_slow.py": "import alpha\n", "standalone_test.py": "import alpha\n"},
    )
    index = Index.from_git(root, test_roots=(".",), excluded_test_roots=("tests/integration",))
    assert "tests/integration/test_slow.py" not in index.tests
    assert "standalone_test.py" in index.tests


def test_a_quoted_repo_path_and_a_join_chain_claim_their_files(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {
            **_BASE,
            "data/settings/a.yaml": "a: 1\n",
            "tools/boot.sh": "echo\n",
            "tests/test_reg.py": 'PATH = "data/settings/a.yaml"\n',
            "tests/test_chain.py": 'from pathlib import Path\nB = Path(__file__).parents[1] / "tools" / "boot.sh"\n',
        },
    )
    assert _claim(root, "data/settings/a.yaml") == ("tests/test_reg.py",)
    assert _claim(root, "tools/boot.sh") == ("tests/test_chain.py",)


def test_an_enumerated_subdirectory_claims_new_files_beneath_it(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {
            **_BASE,
            "data/settings/a.yaml": "a: 1\n",
            "tests/test_rows.py": (
                'from pathlib import Path\nD = Path(__file__).parents[1] / "data" / "settings"\n'
                'ROWS = sorted(D.glob("*.yaml"))\n'
            ),
        },
    )
    assert _claim(root, "data/settings/new.yaml") == ("tests/test_rows.py",)


def test_an_enumerated_top_level_directory_maps_but_a_named_one_does_not(tmp_path: Path) -> None:
    """Enumeration claims the directory; a literal name does not."""
    root = _repo(
        tmp_path,
        {
            **_BASE,
            "docs/a.yaml": "x\n",
            "manuals/a.yaml": "x\n",
            "tests/test_docs.py": (
                'from pathlib import Path\nP = Path(__file__).parents[1] / "docs"\nALL = sorted(P.glob("*.yaml"))\n'
            ),
            "tests/test_manuals.py": 'from pathlib import Path\ndef load(n):\n    return Path("manuals") / n\n',
        },
    )
    assert _claim(root, "docs/new.yaml") == ("tests/test_docs.py",)
    assert _claim(root, "manuals/new.yaml") == ()


def test_a_shell_script_a_test_runs_is_followed_to_the_files_it_reads(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {
            **_BASE,
            "data/templates/item.yaml": "value: 1\n",
            "src/helper_params.py": "X = 1\n",
            "src/apply.sh": (
                '#!/bin/bash\nREPO="$(cd "$(dirname "$0")/.." && pwd)"\n'
                'TEMPLATE="${REPO}/data/templates/item.yaml"\n'
                'python3 "${REPO}/src/helper_params.py"\n'
            ),
            "tests/test_apply.py": (
                'import subprocess\nfrom pathlib import Path\n'
                'SCRIPT = Path(__file__).parents[1] / "src" / "apply.sh"\n'
                'subprocess.run(["bash", str(SCRIPT)])\n'
            ),
        },
    )
    assert _claim(root, "data/templates/item.yaml") == ("tests/test_apply.py",)
    assert _claim(root, "src/helper_params.py") == ("tests/test_apply.py",)


def test_an_explicit_import_root_takes_precedence_over_suffix_matching(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {
            "tools/alpha.py": "X = 1\n",
            "examples/alpha.py": "X = 2\n",
            "tests/test_alpha.py": "import alpha\n",
        },
    )
    index = Index.from_git(root, import_roots=("tools",))
    assert _claims(index, "tools/alpha.py") == ("tests/test_alpha.py",)
    assert _claims(index, "examples/alpha.py") == ()


@pytest.mark.parametrize("directory", ("../other", "/other"))
def test_invalid_import_roots_are_rejected(tmp_path: Path, directory: str) -> None:
    root = _repo(tmp_path, _BASE)
    with pytest.raises(ValueError, match="relative to the repository"):
        Index.from_git(root, import_roots=(directory,))


def test_an_index_of_no_repository_refuses(tmp_path: Path) -> None:
    with pytest.raises(IndexBuildError):
        Index.from_git(tmp_path)
