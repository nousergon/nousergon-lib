import importlib.metadata
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from nousergon_lib import principles_review


def test_comparison_reports_only_new_findings_and_scans_both_trees(tmp_path, monkeypatch):
    base, head, reference = (tmp_path / name for name in ("base", "head", "reference"))
    for tree in (base, head, reference):
        tree.mkdir()
        (tree / "code.py").write_text("pin = 1\npin = 2\n", encoding="utf-8")
    rules = tmp_path / "rules.yaml"
    rules.touch()
    calls = []

    def tool(argv, cwd, codes=(0,)):
        command = argv[0]
        if command == "jscpd":
            tree = Path(argv[-2])
            calls.append((command, tree))
            assert Path(argv[-1]) == reference
            assert json.loads(Path(argv[argv.index("--config") + 1]).read_text()) == {"minTokens": 20}
            clones = [
                {
                    "firstFile": {"name": str(reference / "code.py"), "start": 1},
                    "secondFile": {"name": str(tree / "code.py"), "start": 2},
                    "fragment": "existing",
                }
            ]
            if tree == head:
                clones += [
                    dict(clones[0], fragment="new"),
                    dict(
                        clones[0],
                        fragment="irrelevant",
                        secondFile={
                            "name": str(tree / "unchanged.py"),
                            "start": 1,
                        },
                    ),
                ]
            (cwd / "jscpd-report.json").write_text(json.dumps({"duplicates": clones}), encoding="utf-8")
            return ""
        if command == "vulture":
            path = Path(argv[-1])
            calls.append((command, path.parent))
            assert argv[1:3] == ["--min-confidence", "80"]
            assert codes == (0, 3)
            previous = f"{path}:1: unused import 'previous' (90% confidence)\n"
            return previous + (f"{path}:2: unused import 'new' (90% confidence)\n" if path.parent == head else "")
        assert command == "semgrep"
        calls.append((command, cwd))
        assert str(rules) in argv
        match = {
            "check_id": "pin",
            "path": "code.py",
            "start": {"line": 1, "offset": 0},
            "end": {"offset": 7},
            "extra": {"message": "Use the pin file"},
        }
        matches = [match]
        if cwd == head:
            leak = {"message": "Report the type only", "metadata": {"condition": "no_leaks"}}
            matches.append(dict(match, start={"line": 2, "offset": 8}, end={"offset": 15}))
            matches.append(dict(match, check_id="leak", extra=leak))
        return json.dumps({"results": matches, "errors": []})

    monkeypatch.setattr(principles_review, "_run", tool)
    assert principles_review.compare(
        base,
        head,
        changed=["code.py"],
        rules=rules,
        references=[reference],
        jscpd={"minTokens": 20},
        vulture_confidence=80,
    ) == [
        principles_review.Finding("no_leaks", "code.py", 1, "Report the type only"),
        principles_review.Finding("delete_unused", "code.py", 2, "unused import 'new'"),
        principles_review.Finding("no_duplication", "code.py", 2, "Duplicates reference/code.py"),
        principles_review.Finding("one_home", "code.py", 2, "Use the pin file"),
    ]
    assert calls == [(name, tree) for name in ("jscpd", "semgrep", "vulture") for tree in (base, head)]


@pytest.fixture
def package_scan(tmp_path, monkeypatch):
    """Scan a one-package repository against an installed release of the package `acme_core`."""
    released = "shared = 1\nold = 2\n"

    def tool(argv, cwd, codes=(0,)):
        if argv[0] == "semgrep":
            return '{"results": [], "errors": []}'
        if argv[0] == "vulture":
            return ""
        roots = map(Path, argv[argv.index("--output") + 2 :])
        files = sorted(file for root in roots for file in root.rglob("*.py"))
        clones = [
            {
                "firstFile": {"name": str(first), "start": 1},
                "secondFile": {"name": str(second), "start": 1},
                "fragment": "\n".join(common),
            }
            for index, first in enumerate(files)
            for second in files[index + 1 :]
            if (common := sorted({*first.read_text().split("\n")} & {*second.read_text().split("\n")} - {""}))
        ]
        (cwd / "jscpd-report.json").write_text(json.dumps({"duplicates": clones}), encoding="utf-8")
        return ""

    monkeypatch.setattr(principles_review, "_run", tool)
    monkeypatch.setattr(importlib.metadata, "packages_distributions", lambda: {"acme_core": ["Acme.Core"]})
    installed = tmp_path / "site-packages" / "acme_core"
    installed.mkdir(parents=True)
    (installed / "env.py").write_text(released, encoding="utf-8")
    rules = tmp_path / "rules.yaml"
    rules.touch()

    def scan(base_files, head_files):
        for side, files in (("base", base_files), ("head", head_files)):
            for path, text in files.items():
                file = tmp_path / side / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(text, encoding="utf-8")
        findings = principles_review.compare(
            tmp_path / "base",
            tmp_path / "head",
            changed={path for path in {*base_files, *head_files} if path.endswith(".py")},
            rules=rules,
            references=[installed],
            jscpd={},
            vulture_confidence=80,
        )
        return [(row.file, row.reason) for row in findings]

    return scan


def _named(project):
    return {"pyproject.toml": f'[project]\nname = "{project}"\n'}


ENV = "src/acme_core/env.py"
SOURCE = {**_named("acme-core"), ENV: "shared = 1\nold = 2\n"}
COPY = [(ENV, "Duplicates acme_core/new.py"), ("src/acme_core/new.py", "Duplicates acme_core/env.py")]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        pytest.param({ENV: "shared = 1\nnew = 2\n"}, [], id="edit"),
        pytest.param({ENV: "new = 2\n", "src/acme_core/new.py": "shared = 1\n"}, [], id="move"),
        pytest.param({"src/acme_core/new.py": "shared = 1\n"}, COPY, id="copy"),
    ],
)
def test_source_repository_is_flagged_only_for_a_second_copy_in_its_own_tree(package_scan, change, expected):
    assert package_scan(SOURCE, {**SOURCE, **change}) == expected


def test_source_repository_may_restore_released_code_its_tree_no_longer_holds(package_scan):
    base = {**SOURCE, ENV: "new = 2\n"}
    assert package_scan(base, {**base, "src/acme_core/new.py": "old = 2\n"}) == []


@pytest.mark.parametrize("head_project", ["consumer", "acme-core"])
def test_consumer_copy_of_an_installed_package_is_flagged_even_if_it_takes_the_package_name(package_scan, head_project):
    # Same path and package directory as the source repository: only the trusted base's project name differs.
    head = {**_named(head_project), ENV: SOURCE[ENV]}
    assert package_scan(_named("consumer"), head) == [(ENV, "Duplicates acme_core/env.py")]


@pytest.mark.parametrize("metadata", [{}, {"pyproject.toml": "[tool.ruff]\nline-length = 120\n"}])
def test_consumer_without_a_project_table_is_still_compared_with_the_installed_package(package_scan, metadata, capsys):
    head = {**metadata, "lib/copy.py": "shared = 1\n"}
    assert package_scan({**metadata, "app.py": ""}, head) == [("lib/copy.py", "Duplicates acme_core/env.py")]
    rows = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [(row["tree"], row["compared_with"]) for row in rows] == [
        ("base", "installed_release"),
        ("head", "installed_release"),
    ]


@pytest.mark.parametrize(
    ("base", "reason"),
    [
        pytest.param({ENV: ""}, "No project name", id="package-source-without-pyproject"),
        pytest.param({ENV: "", "pyproject.toml": "[tool.ruff]\n"}, "No project name", id="package-source-unnamed"),
        pytest.param({"pyproject.toml": "[project]\nversion = '1'\n"}, "without a name", id="project-without-name"),
        pytest.param({"pyproject.toml": "[project\n"}, "Expected", id="unreadable-pyproject"),
        pytest.param(_named("acme-core"), "no Python source", id="source-repository-without-its-package"),
    ],
)
def test_unknown_source_repository_is_an_error_not_a_clean_scan(package_scan, base, reason):
    with pytest.raises((RuntimeError, ValueError), match=reason):
        package_scan({"app.py": "", **base}, {"app.py": "", **base})


@pytest.mark.parametrize("owners", [{}, {"krepis": ["one", "two"]}])
def test_reference_package_without_one_known_distribution_is_an_error_not_a_clean_scan(monkeypatch, owners):
    monkeypatch.setattr(importlib.metadata, "packages_distributions", lambda: owners)
    with pytest.raises(RuntimeError, match="exactly one installed distribution"):
        principles_review._reference_paths(["krepis"])


def test_reference_path_without_a_distribution_is_compared_and_logged(package_scan, monkeypatch, capsys):
    monkeypatch.setattr(importlib.metadata, "packages_distributions", dict)
    assert package_scan(SOURCE, {**SOURCE, "copy.py": "shared = 1\n"}) == [("copy.py", "Duplicates acme_core/env.py")]
    assert '"compared_with": "path_without_distribution"' in capsys.readouterr().err


def test_failed_tool_cannot_reuse_the_previous_report(tmp_path, monkeypatch):
    report = tmp_path / "jscpd-report.json"
    report.write_text('{"duplicates": []}', encoding="utf-8")
    monkeypatch.setattr(principles_review, "_run", lambda *_: "")
    with pytest.raises(FileNotFoundError):
        list(principles_review._jscpd(tmp_path / "head", [], {}, tmp_path))


def test_omitted_flags_load_shipped_rules_and_installed_reference_packages(tmp_path, monkeypatch, capsys):
    changed = tmp_path / "changed"
    changed.write_bytes(b"source.py\0")

    def compare(base, head, **options):
        assert base == head == tmp_path
        assert list(options["changed"]) == ["source.py"]
        rules = yaml.safe_load(options["rules"].read_text(encoding="utf-8"))
        assert {rule["id"]: rule.get("metadata", {}).get("condition") for rule in rules["rules"]} == {
            "fleet-dependency-pin-home": None,
            "workflow-cron-location": None,
            "hand-written-metric-beside-check-record": None,
            "library-error-text-in-published-check": "no_leaks",
            "rejected-config-value-in-traceback": "no_leaks",
        }
        assert [path.name for path in options["references"]] == ["nousergon_lib", "krepis"]
        assert options["jscpd"]["minTokens"] == 100
        assert options["vulture_confidence"] == 80
        assert "*/tests/*" in options["vulture_exclude"]
        assert "unreachable_code" in options["vulture_report"]
        return []

    monkeypatch.setattr(principles_review, "compare", compare)
    assert principles_review.main([str(tmp_path), str(tmp_path), "--changed", str(changed)]) == 0
    assert json.loads(capsys.readouterr().out) == []


@pytest.fixture
def git_scan(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = shutil.which("git")
    assert git

    def run(*args):
        return subprocess.check_output(
            [
                git,
                "-C",
                str(repo),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.hooksPath=/dev/null",
                *args,
            ],
            text=True,
        ).strip()

    run("init", "-b", "main")
    source = repo / "source.py"
    source.write_text("original = True\n", encoding="utf-8")
    run("add", "source.py")
    run("commit", "-m", "base")
    fork = run("rev-parse", "HEAD")
    (repo / "upstream.py").touch()
    run("add", "upstream.py")
    run("commit", "-m", "advance main")
    base = run("rev-parse", "HEAD")
    run("switch", "-c", "candidate", fork)

    reference = tmp_path / "reference"
    reference.mkdir()
    original = reference / "original.py"
    original.write_text("duplicated = True\n", encoding="utf-8")

    def tool(argv, cwd, codes=(0,)):
        if argv[0] == "jscpd":
            tree = Path(argv[-2])
            candidate = tree / "source.py"
            assert not (tree / "link.py").is_symlink()
            assert not (tree / "link.py").exists()
            assert not (tree / "upstream.py").exists()
            duplicates = []
            if candidate.read_bytes() == original.read_bytes():
                duplicates.append(
                    {
                        "firstFile": {"name": str(original), "start": 1},
                        "secondFile": {"name": str(candidate), "start": 1},
                        "fragment": candidate.read_text(encoding="utf-8"),
                    }
                )
            (cwd / "jscpd-report.json").write_text(json.dumps({"duplicates": duplicates}), encoding="utf-8")
            return ""
        if argv[0] == "semgrep":
            return '{"results": [], "errors": []}'
        assert argv[0] == "vulture"
        return ""

    monkeypatch.setattr(principles_review, "_run", tool)

    def scan(content, working_copy):
        source.write_text(content, encoding="utf-8")
        (repo / "link.py").symlink_to("source.py")
        run("add", "source.py", "link.py")
        run("commit", "-m", "candidate")
        head = run("rev-parse", "HEAD")
        source.write_text(working_copy, encoding="utf-8")
        status = principles_review.main(
            ["--repo", str(repo), "--base", base, "--head", head, "--reference", str(reference)]
        )
        assert source.read_text(encoding="utf-8") == working_copy
        assert run("rev-parse", "HEAD") == head
        return status

    return scan


def test_git_mode_fails_on_new_duplicate_in_commit_even_with_clean_working_copy(git_scan, capsys):
    assert git_scan("duplicated = True\n", "working_copy = True\n") == 1
    assert json.loads(capsys.readouterr().out) == [
        {"condition": "no_duplication", "file": "source.py", "line": 1, "reason": "Duplicates reference/original.py"}
    ]


def test_git_mode_passes_clean_diff_even_with_duplicate_in_working_copy(git_scan, capsys):
    assert git_scan("changed = True\n", "duplicated = True\n") == 0
    assert json.loads(capsys.readouterr().out) == []
