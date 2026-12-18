import json
from pathlib import Path

import pytest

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
