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
            matches.append(dict(match, start={"line": 2, "offset": 8}, end={"offset": 15}))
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
        principles_review.Finding("delete_unused", "code.py", 2, "unused import 'new'"),
        principles_review.Finding("no_duplication", "code.py", 2, "Duplicates reference/code.py"),
        principles_review.Finding("one_home", "code.py", 2, "Use the pin file"),
    ]
    assert calls == [(name, tree) for name in ("jscpd", "semgrep", "vulture") for tree in (base, head)]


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
        assert {rule["id"] for rule in rules["rules"]} == {"fleet-dependency-pin-home", "workflow-cron-location"}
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


@pytest.fixture
def rules_repo(tmp_path, monkeypatch):
    repo = tmp_path.resolve()
    git = shutil.which("git")
    assert git

    def command(*args):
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

    def commit(message):
        command("add", "-A")
        command("commit", "-m", message)

    def scan(base="main"):
        return principles_review.main(["--repo", str(repo), "--base", base, "--head", "HEAD", "--reference", str(repo)])

    command("init", "-b", "main")
    monkeypatch.setattr(principles_review, "compare", lambda *_args, **_kwargs: [])
    return repo, command, commit, scan


def test_net_growth_prevents_unexplained_code_expansion(rules_repo, capsys):
    repo, git, commit, scan = rules_repo
    (repo / "old.sh").write_text("obsolete\nsecond\n")
    commit("base")
    git("switch", "-c", "candidate")
    (repo / "old.sh").unlink()
    (repo / "source.py").write_text("one\ntwo\nthree\n")
    (repo / "vendor").mkdir()
    (repo / "vendor" / "generated.ts").write_text("extra\n" * 10)
    (repo / "notes.md").write_text("extra\n" * 10)
    (repo / "binary.js").write_bytes(b"\0\xff")
    commit("unconfigured")
    assert scan() == 0
    assert "net_growth:" not in capsys.readouterr().err

    config = repo / ".principles.yaml"
    config.write_text("net_growth: {max_added_lines: 1, exclude: ['vendor/**']}\n")
    commit("opt in")
    assert scan() == 0
    assert "net_growth: +1 code lines (limit +1)" in capsys.readouterr().err

    git("switch", "main")
    (repo / "upstream.sql").write_text("extra\n" * 10)
    commit("advance base independently")
    git("switch", "candidate")
    (repo / "more\tcode.sql").write_text("extra\n")
    commit("exceed the limit\n\nPrinciples-Net-Growth: live-break")
    assert scan() == 1
    assert json.loads(capsys.readouterr().out) == [
        {
            "condition": "net_growth",
            "rule": "net_growth",
            "file": ".principles.yaml",
            "line": 0,
            "reason": "Net code growth +2 exceeds limit +1",
        }
    ]

    (repo / "notes.md").write_text("describe the break\n")
    commit("record an exception\n\nPrinciples-Net-Growth: live-break replace the broken runtime")
    (repo / "notes.md").write_text("document the replacement\n")
    commit("follow-up")
    assert scan() == 0
    result = capsys.readouterr()
    assert json.loads(result.out) == []
    assert "live-break replace the broken runtime" in result.err


def test_new_test_rule_prevents_tests_that_add_no_unique_line_or_branch(rules_repo, monkeypatch, capsys):
    repo, git, commit, scan = rules_repo
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    (repo / "code_under_test.py").write_text(
        "def choose(values):\n"
        "    for value in values:\n"
        "        if value:\n"
        "            break\n"
        "    return 1\n\n"
        "def extra():\n"
        "    return 2\n\n"
        "def shared():\n"
        "    return 3\n"
    )
    (repo / "pytest.ini").write_text("[pytest]\nmarkers = nightly: long run\n")
    suite = repo / "test_cases.py"
    original = "import pytest\nfrom code_under_test import choose, extra, shared\n\ndef test_old():\n    assert choose([True]) == 1\n"
    suite.write_text(original)
    commit("base")
    git("switch", "-c", "candidate")
    assert scan() == 0
    assert "new_tests: skipped" in capsys.readouterr().err

    config = repo / ".principles.yaml"
    config.write_text("new_tests: {suite: [test_cases.py], marker_expr: 'not nightly'}\n")
    commit("opt in")
    assert scan() == 0
    assert "no new node IDs" in capsys.readouterr().err

    good = (
        "\ndef test_branch():\n    assert choose([]) == 1\n"
        "\ndef test_line():\n    assert extra() == 2\n"
        "\n@pytest.mark.nightly\ndef test_excluded():\n    assert False\n"
    )
    suite.write_text(
        original
        + good
        + "\ndef test_duplicate_old():\n    assert choose([True]) == 1\n"
        + "\ndef test_duplicate_new_a():\n    assert shared() == 3\n"
        + "\ndef test_duplicate_new_b():\n    assert shared() == 3\n"
    )
    commit("add new cases")
    assert scan() == 1
    result = capsys.readouterr()
    assert "new_tests: 2/5 add coverage" in result.err
    assert json.loads(result.out) == [
        {
            "condition": "new_tests",
            "rule": "new_tests",
            "file": "test_cases.py",
            "line": 0,
            "reason": f"New test adds no unique line or branch coverage: test_cases.py::{name}",
        }
        for name in ("test_duplicate_new_a", "test_duplicate_new_b", "test_duplicate_old")
    ]

    suite.write_text(original + good)
    commit("keep unique cases")
    assert scan() == 0
    assert "new_tests: 2/2 add coverage" in capsys.readouterr().err

    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request_target")
    with pytest.raises(RuntimeError, match="requires an unprivileged test job"):
        scan()
    monkeypatch.delenv("GITHUB_ACTIONS")
    config.write_text("new_tests: {suite: [../outside]}\n")
    commit("invalid suite path")
    with pytest.raises(ValueError, match="checkout-relative paths"):
        scan()

    config.write_text("new_tests: {suite: [new_cases.py]}\n")
    (repo / "new_cases.py").write_text(
        "from code_under_test import extra\n\ndef test_new_file():\n    assert extra() == 2\n"
    )
    commit("add a suite absent on base")
    assert scan() == 0
    assert "new_tests: 1/1 add coverage" in capsys.readouterr().err

    (repo / "new_cases.py").write_text("def test_failing():\n    assert False\n")
    commit("broken suite")
    with pytest.raises(RuntimeError, match="Principles test command exited 1"):
        scan()
