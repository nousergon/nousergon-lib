import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from nousergon_lib import principles_review

CONFIG = yaml.safe_load((principles_review._DEFAULTS / "config.yaml").read_text(encoding="utf-8"))
JSCPD = CONFIG["jscpd"]
RUN = principles_review._run


def done(stdout="", code=0, stderr=""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def semgrep(tree, results=()):
    """Semgrep's report when it read every file."""
    scanned = [path.relative_to(tree).as_posix() for path in tree.rglob("*") if path.is_file()]
    return done(json.dumps({"results": list(results), "errors": [], "paths": {"scanned": scanned}}))


def release(root, package, distribution, files):
    """Install a package the way pip lays out a wheel."""
    for name, text in {
        **{f"{package}/{name}": text for name, text in files.items()},
        f"{package}-1.0.dist-info/METADATA": f"Metadata-Version: 2.1\nName: {distribution}\nVersion: 1.0\n",
        f"{package}-1.0.dist-info/RECORD": "".join(f"{package}/{name},,\n" for name in files),
    }.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    return root / package


@pytest.fixture(scope="session")
def jscpd():
    """The real tool: which copies it pairs decides every duplicate finding, so no fake stands in for it."""
    if shutil.which("jscpd") is None:
        if os.environ.get("CI"):
            pytest.fail("jscpd is not installed; see .github/actions/test-setup")
        pytest.skip("jscpd is not installed")
    return RUN


def block(name, lines=30):
    return "".join(f"{name}_{n} = compute({name}, {n}) + offset[{n * 7}]\n" for n in range(lines))


def _unused(cwd, line, name):
    message = f"`{name}` imported but unused"
    return {"code": "F401", "filename": str(cwd / "code.py"), "location": {"row": line}, "message": message}


def test_comparison_reports_only_new_findings_and_scans_both_trees(tmp_path, monkeypatch, jscpd):
    base, head, reference = (tmp_path / name for name in ("base", "head", "reference"))
    for tree in (base, head, reference):
        tree.mkdir()
        (tree / "code.py").write_text("pin = 1\npin = 2\n", encoding="utf-8")
    (reference / "code.py").write_text(block("old") + "\n\n" + block("new"), encoding="utf-8")
    for tree, text in ((base, block("old")), (head, block("old") + "x = 1\n" + block("new"))):
        (tree / "copies.py").write_text(text, encoding="utf-8")
    (head / "unchanged.py").write_text(block("new"), encoding="utf-8")
    rules = tmp_path / "rules.yaml"
    rules.write_text("rules: []", encoding="utf-8")
    calls = []

    def tool(argv, cwd, codes=(0,)):
        command = argv[0]
        if command == "jscpd":
            calls.append((command, base if len(calls) == 0 else head))
            return jscpd(argv, cwd, codes)
        if command in ("vulture", "ruff"):
            assert [Path(name).name for name in argv[-2:]] == ["code.py", "copies.py"]
            tree = head if "x = 1" in (cwd / "copies.py").read_text(encoding="utf-8") else base
            calls.append((command, tree))
            if command == "vulture":
                assert argv[1:3] == ["--min-confidence", "80"]
                return done("code.py:1: unreachable code after 'return' (100% confidence)\n", 3)
            return done(json.dumps([_unused(cwd, 1, "previous"), *([_unused(cwd, 2, "new")] if tree == head else [])]))
        assert command == "semgrep"
        calls.append((command, cwd))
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
            leak = {"message": "Report the type only", "metadata": {"condition": "no_leaks"}}
            matches.append(dict(match, check_id="leak", extra=leak))
        return semgrep(cwd, matches)

    monkeypatch.setattr(principles_review, "_run", tool)
    assert principles_review.compare(
        base,
        head,
        changed=["code.py", "copies.py"],
        rules=rules,
        references=[reference],
        jscpd=JSCPD,
            actionlint=CONFIG["actionlint"],
        vulture_confidence=80,
    ) == [
        principles_review.Finding("no_leaks", "code.py", 1, "Report the type only"),
        principles_review.Finding("delete_unused", "code.py", 2, "Unused code: import"),
        principles_review.Finding("one_home", "code.py", 2, "Use the pin file"),
        principles_review.Finding("no_duplication", "copies.py", 32, "Duplicates reference/code.py; also in unchanged.py"),
    ]
    assert calls == [(name, tree) for name in ("jscpd", "semgrep") for tree in (base, head)] + [
        (name, tree) for tree in (base, head) for name in ("vulture", "ruff")
    ]


@pytest.fixture
def package_scan(tmp_path, monkeypatch, jscpd):
    """Scan two trees against an installed release of `acme_core`, whose modules are env.py and util.py."""

    def tool(argv, cwd, codes=(0,)):
        if argv[0] == "jscpd":
            return jscpd(argv, cwd, codes)
        return semgrep(cwd) if argv[0] == "semgrep" else done("[]" if argv[0] == "ruff" else "")

    monkeypatch.setattr(principles_review, "_run", tool)
    installed = release(tmp_path / "site-packages", "acme_core", "Acme.Core", {"env.py": ENV, "util.py": UTIL})
    rules = tmp_path / "rules.yaml"
    rules.write_text("rules: [{id: any}]", encoding="utf-8")

    def scan(base_files, head_files, reasons=False):
        for side, files in (("base", base_files), ("head", head_files)):
            (tmp_path / side).mkdir(exist_ok=True)
            for path, text in files.items():
                file = tmp_path / side / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
        findings = principles_review.compare(
            tmp_path / "base",
            tmp_path / "head",
            changed=[path for path in {**base_files, **head_files} if base_files.get(path) != head_files.get(path)],
            rules=rules,
            references=[installed],
            jscpd=JSCPD,
            actionlint=CONFIG["actionlint"],
            vulture_confidence=80,
            vulture_exclude=CONFIG["vulture"]["exclude"],
            vulture_report=CONFIG["vulture"]["report"],
        )
        if reasons:
            return [(row.file, row.line, row.reason) for row in findings]
        return [(row.file, row.reason.removeprefix("Duplicates acme_core/").split(";")[0]) for row in findings]

    return scan


def _named(project):
    return {"pyproject.toml": f'[project]\nname = "{project}"\n'}


A, B = block("alpha"), block("beta")
ENV, UTIL = A + "\n\n" + B, block("util", 60)
HOME = "src/acme_core/env.py"
SOURCE = {**_named("acme-core"), HOME: ENV, "src/acme_core/util.py": UTIL}
WITHOUT_ENV = {path: text for path, text in SOURCE.items() if path != HOME}
OLD_COPY = {**SOURCE, "scripts/old.py": ENV}
SPLIT = A + "\n\ninserted = other_call(1, 2, 3)\n\n" + B


@pytest.mark.parametrize(
    ("base", "head", "expected"),
    [
        pytest.param(SOURCE, {**SOURCE, HOME: SPLIT}, [], id="edit"),
        pytest.param(SOURCE, {**WITHOUT_ENV, "src/acme_core/aa.py": ENV}, [], id="move-inside-package"),
        pytest.param(SOURCE, {**WITHOUT_ENV, "scripts/env.py": ENV}, [], id="move-out-of-package"),
        pytest.param(SOURCE, {**SOURCE, HOME: A, "src/acme_core/zz.py": B}, [], id="move-part"),
        pytest.param(
            SOURCE,
            {**WITHOUT_ENV, "scripts/a.py": ENV, "tests/b.py": ENV},
            [("scripts/a.py", "env.py"), ("tests/b.py", "env.py")],
            id="move-to-two-places",
        ),
        pytest.param(SOURCE, {**SOURCE, "src/acme_core/zz.py": B}, [("src/acme_core/zz.py", "env.py")], id="copy"),
        pytest.param(SOURCE, {**SOURCE, "aa.py": ENV}, [("aa.py", "env.py")], id="copy-sorted-before-the-original"),
        pytest.param(SOURCE, {**SOURCE, HOME: ENV + "\n\n" + B}, [(HOME, "env.py")] * 2, id="second-paste-in-one-file"),
        pytest.param(
            OLD_COPY,
            {**OLD_COPY, "src/acme_core/zz.py": ENV},
            [("src/acme_core/zz.py", "env.py")],
            id="copy-beside-an-older-copy",
        ),
        pytest.param(
            {**WITHOUT_ENV, "scripts/env.py": ENV},
            {**WITHOUT_ENV, "scripts/env.py": ENV, HOME: ENV},
            [(HOME, "env.py")],
            id="original-restored-beside-its-moved-copy",
        ),
        pytest.param(OLD_COPY, {**OLD_COPY, "scripts/old.py": SPLIT}, [], id="insertion-in-an-old-copy"),
        pytest.param(OLD_COPY, {**OLD_COPY, HOME: SPLIT}, [], id="insertion-in-the-original-of-an-old-copy"),
    ],
)
def test_source_repository_is_flagged_only_for_a_new_second_place(package_scan, base, head, expected):
    assert package_scan(base, head) == expected


def test_duplicate_inside_the_source_repository_names_the_other_place(package_scan):
    assert package_scan(SOURCE, {**SOURCE, "scripts/new.py": "x = 1\n\n" + B}, reasons=True) == [
        ("scripts/new.py", 3, f"Duplicates acme_core/env.py; also in {HOME}")
    ]


REPEATED = """\
    if client is None:
        import vendor
        if not place:
            from acme_core.places import find_place
            place = find_place()
        client = vendor.client("jobs", place=place)
    try:
        client.get_waiter("job_updated").wait(Name=name)
    except Exception as exc:
        LOG.debug("waiter skipped for %s: %s", name, exc)
    try:
        config = client.get_configuration(Name=name)
    except Exception as exc:
        raise MergeError(
            f"could not read the settings of {name}: {exc}"
        ) from exc
    values = dict((config.get("Settings") or {}).get("Values") or {})
"""


@pytest.mark.parametrize("line", [1, 2, 9])
def test_source_repository_edit_in_a_block_its_release_repeats_is_not_flagged(package_scan, tmp_path, line):
    # The second copy breaks one call over three lines. After the edit jscpd pairs its lines with both copies.
    rows = REPEATED.replace("LOG.debug(", "LOG.debug(\n            ").replace("name, exc)\n", "name, exc\n        )\n")
    repeated, tail = rows.splitlines(keepends=True), "    absent = sorted(k for k in names if k not in values)\n"
    before = REPEATED + rows + tail
    after = REPEATED + "".join([*repeated[:line], "added = other_call(1, 2, 3)\n", *repeated[line:]]) + tail
    (tmp_path / "site-packages/acme_core/env.py").write_text(before, encoding="utf-8")
    assert package_scan({**SOURCE, HOME: before}, {**SOURCE, HOME: after}) == []


CONSUMER = {**_named("consumer"), "app.py": "x = 1\n"}


@pytest.mark.parametrize(
    ("base", "path"),
    [
        pytest.param(CONSUMER, HOME, id="named-same-path"),
        pytest.param(CONSUMER, "acme_core/env.py", id="named-flat-path"),
        pytest.param(CONSUMER, "lib/copy.py", id="named-other-path"),
        pytest.param({"app.py": "x = 1\n"}, HOME, id="no-pyproject"),
        pytest.param({"pyproject.toml": "[tool.ruff]\nline-length = 120\n"}, HOME, id="no-project-table"),
    ],
)
def test_consumer_copy_of_an_installed_package_is_flagged(package_scan, base, path):
    assert package_scan(base, {**base, path: B}) == [(path, "env.py")]


def test_consumer_insertion_in_an_old_copy_with_other_line_breaks_is_not_flagged(package_scan, tmp_path):
    wrapped = B.replace("(", "(\n    ").replace(", ", ",\n    ")
    (tmp_path / "site-packages/acme_core/env.py").write_text(wrapped, encoding="utf-8")
    rows = B.splitlines(keepends=True)
    edited = "".join([*rows[:15], "added = other_call(1, 2, 3)\n", *rows[15:]])
    assert package_scan({**CONSUMER, "old.py": B}, {**CONSUMER, "old.py": edited}) == []


@pytest.mark.parametrize(
    ("path", "text", "extra"),
    [
        pytest.param("lib/copy.py", B, {".ignore": "*.py\n"}, id="root-ignore-file"),
        pytest.param("lib/copy.py", B, {"lib/.ignore": "*.py\n"}, id="folder-ignore-file"),
        pytest.param("lib/copy.py", "# jscpd:ignore-start\n" + B + "# jscpd:ignore-end\n", {}, id="ignore-marker"),
        pytest.param("lib/copy.py", B.replace("\n", "\r"), {}, id="carriage-return-line-ends"),
        pytest.param("lib/copy.pyw", B, {}, id="extension-jscpd-does-not-know"),
        pytest.param("bin/copy", "#!/usr/bin/env python3\n" + B, {}, id="script-without-extension"),
        pytest.param("bin/copy.cgi", "#!/usr/bin/python3 -u\n" + B, {}, id="script-with-another-extension"),
    ],
)
def test_a_change_cannot_hide_its_copy_from_the_scan(package_scan, path, text, extra):
    assert package_scan(CONSUMER, {**CONSUMER, path: text, **extra}) == [(path, "env.py")]


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        pytest.param(b"# caf\xe9\n" + B.encode(), "copy.py is not UTF-8", id="not-utf-8"),
        pytest.param(B.encode() + b"#" * (1 << 20), "copy.py is over the", id="too-large"),
    ],
)
def test_a_file_jscpd_would_skip_is_an_error_not_a_clean_scan(package_scan, data, reason):
    with pytest.raises(RuntimeError, match=reason):
        package_scan(CONSUMER, {**CONSUMER, "copy.py": data})


BROKEN = {"broken.py": "secret = (\n", "latin.py": b"# caf\xe9\n", "pyproject.toml": "[project\n", "text.sh": "%PDF-1.4\n"}


@pytest.fixture
def real_scan(package_scan, monkeypatch):
    """Scan with the real vulture and ruff."""
    for name in ("vulture", "ruff"):
        if shutil.which(name) is None:
            if os.environ.get("CI"):
                pytest.fail(f"{name} is not installed; see .github/actions/test-setup")
            pytest.skip(f"{name} is not installed")
    others = principles_review._run

    def run(argv, cwd, codes=(0,)):
        return (RUN if argv[0] in ("vulture", "ruff") else others)(argv, cwd, codes)

    monkeypatch.setattr(principles_review, "_run", run)
    return package_scan


@pytest.fixture
def unused_scan(real_scan):
    return lambda name, text: real_scan({"app.py": "x = 1\n"}, {"app.py": "x = 1\n", name: text}, reasons=True)


@pytest.fixture
def broken_scan(real_scan, monkeypatch):
    """Scan trees whose BROKEN files the tools cannot read. Only Semgrep's report is made up."""
    others = principles_review._run

    def run(argv, cwd, codes=(0,)):
        if argv[0] == "semgrep":
            payload = json.loads(semgrep(cwd).stdout)
            read = [name for name in payload["paths"]["scanned"] if not (cwd / name).read_bytes().startswith(b"%PDF")]
            payload["paths"]["scanned"] = read
            return done(json.dumps(payload))
        return others(argv, cwd, codes)

    monkeypatch.setattr(principles_review, "_run", run)
    return real_scan


@pytest.mark.parametrize(
    "head",
    [
        pytest.param({**BROKEN, "app.py": "x = 2\n"}, id="untouched"),
        pytest.param({"app.py": "x = 1\n"}, id="deleted"),
        pytest.param({**dict.fromkeys(BROKEN, "y = 1\n"), "pyproject.toml": "[project]\nname = 'app'\n"}, id="repaired"),
    ],
)
def test_old_unreadable_file_does_not_block_other_changes_or_its_own_repair(broken_scan, head):
    assert broken_scan({**BROKEN, "app.py": "x = 1\n"}, head) == []


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("broken.py", "vulture could not read broken.py: syntax error on line 1"),
        ("latin.py", "latin.py is not UTF-8; save it as UTF-8"),
        ("pyproject.toml", "pyproject.toml is not valid TOML"),
        ("text.sh", "Semgrep did not read text.sh: it takes this text file for a binary one"),
    ],
)
def test_new_unreadable_file_is_an_error_that_names_the_file_and_reason_only(broken_scan, name, reason):
    with pytest.raises(RuntimeError) as error:
        broken_scan({"app.py": "x = 1\n"}, {"app.py": "x = 1\n", name: BROKEN[name]})
    assert str(error.value) == reason


def test_honest_file_that_no_rule_or_tool_reads_is_not_an_error(broken_scan, tmp_path):
    (tmp_path / "rules.yaml").write_text("rules: [{id: pin, paths: {include: ['*.yaml']}}]", encoding="utf-8")
    zipapp = b"#!/usr/bin/env python3\nPK\x03\x04\x00\xff"
    assert broken_scan(CONSUMER, {**CONSUMER, "text.sh": BROKEN["text.sh"], "tool": zipapp}) == []


UNREACHABLE = "def f():\n    return 1\n    print()\n"


@pytest.mark.parametrize("comment", ["# type: a note, not a type", "#type: xpub=BIP44, old", "x = []  # type: list of names"])
def test_words_after_a_type_comment_do_not_stop_the_scan_or_hide_unused_code(unused_scan, comment):
    assert unused_scan("note.py", f"import os\n{comment}\n{UNREACHABLE}") == [
        ("note.py", 1, "Unused code: import"),
        ("note.py", 5, "Unused code: unreachable_code"),
    ]


def test_import_used_only_in_a_quoted_type_is_used(unused_scan):
    text = """\
from __future__ import annotations
from typing import TYPE_CHECKING, SupportsFloat, cast
if TYPE_CHECKING:
    from email.message import Message, Unused
def f(message: "Message") -> float:
    return float(cast("str | SupportsFloat", message))
"""
    assert unused_scan("quoted.py", text) == [("quoted.py", 4, "Unused code: import")]


def test_import_that_asks_whether_a_package_is_installed_is_used(unused_scan):
    assert unused_scan("probe.py", "try:\n    import boto3\nexcept ImportError:\n    print('no boto3')\n") == []


@pytest.mark.parametrize("name", ["pkg/__init__.py", "tests/helper.py", "test_it.py"])
def test_unused_import_is_not_reported_in_a_package_file_or_a_test(unused_scan, name):
    assert unused_scan(name, "import os\n") == []


def test_tool_warning_about_the_code_it_reads_is_not_mistaken_for_a_read_error(tmp_path):
    warn = "import ast; ast.parse(chr(34) + chr(92) + 'd' + chr(34))"  # A string that holds an invalid escape.
    assert "invalid escape" in RUN([sys.executable, "-W", "default", "-c", warn], tmp_path).stderr
    assert RUN([sys.executable, "-c", warn], tmp_path).stderr == ""


def test_consumer_insertion_in_an_old_copy_is_not_flagged_but_a_second_copy_is(package_scan):
    base = {**CONSUMER, "old.py": ENV}
    assert package_scan(base, {**base, "old.py": SPLIT, "new.py": A}) == [("new.py", "env.py")]


@pytest.mark.parametrize(
    ("base", "head", "reason"),
    [
        pytest.param(_named("consumer"), _named("acme_core"), "changes the project name", id="takes-the-package-name"),
        pytest.param({"app.py": ""}, _named("acme-core"), "changes the project name", id="adds-the-package-name"),
        pytest.param(_named("acme-core"), _named("consumer"), "changes the project name", id="drops-the-package-name"),
        pytest.param({}, {"pyproject.toml": "[project]\nversion = '1'\n"}, "without a name", id="project-without-name"),
        pytest.param({}, {"pyproject.toml": "[project\n"}, "not valid TOML", id="unreadable-pyproject"),
    ],
)
def test_unknown_or_changed_package_ownership_is_an_error_not_a_clean_scan(package_scan, base, head, reason):
    with pytest.raises(RuntimeError, match=reason) as error:
        package_scan(base, head)
    assert not any(name in str(error.value) for name in ("consumer", "acme", "Expected"))  # No rejected value.


def test_reference_package_without_one_known_distribution_is_an_error_not_a_clean_scan(tmp_path):
    (tmp_path / "acme_core").mkdir()
    with pytest.raises(RuntimeError, match="exactly one released distribution"):
        principles_review._reference_paths(tmp_path, ["acme_core"])


def test_reference_package_without_python_files_is_an_error_not_a_clean_scan(package_scan, tmp_path):
    for name in ("env.py", "util.py"):
        (tmp_path / "site-packages/acme_core" / name).unlink()
    with pytest.raises(RuntimeError, match="acme_core holds no Python files"):
        package_scan(CONSUMER, CONSUMER)


def test_reference_path_without_a_distribution_is_compared_as_a_consumer_and_logged(package_scan, tmp_path, capsys):
    (tmp_path / "site-packages/acme_core-1.0.dist-info/METADATA").unlink()
    (tmp_path / "site-packages/acme_core-1.0.dist-info/RECORD").unlink()
    assert package_scan(WITHOUT_ENV, {**WITHOUT_ENV, "copy.py": ENV}) == [("copy.py", "env.py")]
    row = json.loads(capsys.readouterr().err)
    assert (row["distribution"], row["places_allowed"]) == ([], 0)


def test_failed_tool_cannot_reuse_the_previous_report(tmp_path, monkeypatch):
    report = tmp_path / "jscpd-report.json"
    report.write_text('{"duplicates": []}', encoding="utf-8")
    (tmp_path / "head").mkdir()
    monkeypatch.setattr(principles_review, "_run", lambda *_: done())
    with pytest.raises(FileNotFoundError):
        principles_review._jscpd(tmp_path / "head", [], {}, tmp_path, set())


def _partial_jscpd(change):
    def tool(argv, cwd, jscpd):
        jscpd(argv, cwd)
        path = cwd / "jscpd-report.json"
        report = json.loads(path.read_text(encoding="utf-8"))
        report["duplicates"] = []
        change(report)
        path.write_text(json.dumps(report), encoding="utf-8")
        return done()

    return tool


@pytest.mark.parametrize(
    ("name", "tool"),
    [
        pytest.param("jscpd", _partial_jscpd(lambda row: row["statistics"]["total"].update(sources=2)), id="jscpd-partial"),
        pytest.param("jscpd", _partial_jscpd(lambda row: row.pop("statistics")), id="jscpd-no-statistics"),
        pytest.param(
            "semgrep",
            lambda *_: done(json.dumps({"results": [], "errors": [], "paths": {"scanned": ["app.py"]}})),
            id="semgrep-partial",
        ),
        pytest.param(
            "vulture",
            lambda argv, *_: done(f"{argv[-1]}:1: unused import 'os' (90% confidence)\n", 3, "bad.py:1: invalid syntax"),
            id="vulture-partial",
        ),
        pytest.param(
            "ruff",
            lambda argv, cwd, _: done(json.dumps([{**_unused(cwd, 1, "x"), "code": None, "filename": str(cwd / "lib/copy.py")}])),
            id="ruff-partial",
        ),
    ],
)
def test_tool_that_read_only_part_is_an_error_not_a_clean_scan(package_scan, monkeypatch, jscpd, name, tool):
    others = principles_review._run

    def run(argv, cwd, codes=(0,)):
        return tool(argv, cwd, jscpd) if argv[0] == name else others(argv, cwd, codes)

    monkeypatch.setattr(principles_review, "_run", run)
    with pytest.raises((RuntimeError, KeyError), match="(did|could) not read|names no changed|statistics"):
        package_scan(CONSUMER, {**CONSUMER, "lib/copy.py": B})


JOBS = "jobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n"
GOOD = "on: push\n" + JOBS
OLD_KEY = "on: push\nsekret: 1\n" + JOBS


@pytest.fixture
def workflow_scan(package_scan, monkeypatch):
    """Scan one workflow file with the real actionlint."""
    if shutil.which("actionlint") is None:
        if os.environ.get("CI"):
            pytest.fail("actionlint is not installed; see .github/actions/test-setup")
        pytest.skip("actionlint is not installed")
    others = principles_review._run
    monkeypatch.setattr(
        principles_review, "_run", lambda argv, *rest: (RUN if argv[0] == "actionlint" else others)(argv, *rest)
    )

    def scan(base, head, path=".github/workflows/ci.yml"):
        trees = ({**CONSUMER, **({path: text} if text else {})} for text in (base, head))
        return package_scan(*trees, reasons=True)

    return scan


def _run_step(text):
    return GOOD.replace("echo hi", text)


NEED = "  test:\n    needs: {}\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n"


@pytest.mark.parametrize(
    ("text", "line", "kind"),
    [
        pytest.param("on: push\njobs: [\n", 2, "syntax-check", id="parse-error"),
        pytest.param(OLD_KEY, 2, "syntax-check", id="unknown-key"),
        pytest.param(_run_step("${{ github.ref == }}"), 6, "expression", id="expression-syntax"),
        pytest.param(_run_step('${{ github.ref == "a" }}'), 6, "expression", id="expression-double-quotes"),
        pytest.param(_run_step("${{ nothing(1) }}"), 6, "expression", id="unknown-function"),
        pytest.param(_run_step("${{ nothing.x }}"), 6, "expression", id="unknown-context"),
        pytest.param(GOOD.replace("ubuntu-latest", "${{ env.X }}"), 4, "expression", id="context-not-allowed"),
        pytest.param(_run_step("hi\n        name: ${{ success() }}"), 7, "expression", id="function-not-allowed"),
        pytest.param("on: {schedule: [{cron: '0 0 * *'}]}\n" + JOBS, 1, "events", id="invalid-cron"),
        pytest.param("on: pushed\n" + JOBS, 1, "events", id="unknown-event"),
        pytest.param(GOOD + NEED.format("nothing"), 7, "job-needs", id="needs-a-missing-job"),
        pytest.param(GOOD + NEED.format("test"), 7, "job-needs", id="needs-itself"),
    ],
)
def test_new_workflow_that_github_refuses_is_flagged(workflow_scan, text, line, kind):
    found = [(".github/workflows/ci.yml", line, f"Workflow error: {kind}")]
    assert workflow_scan(None, text) == found
    assert workflow_scan(GOOD, text) == found


CALL = "on: {workflow_call: {inputs: {a: {type: string, required: true, default: b}}}}\n"


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(GOOD, id="valid"),
        pytest.param(_run_step("echo ${{ github.head_ref }}"), id="branch-name-in-a-script"),
        pytest.param(_run_step("echo ${{ github.event.pull_request.title }}"), id="title-in-a-script"),
        pytest.param(_run_step("echo ${{ github.event }}"), id="object-in-a-script"),
        pytest.param(_run_step("echo ${{ github.newer }}"), id="unknown-property"),
        pytest.param(_run_step("echo ${{ github.ref.name }}"), id="receiver-of-object-dereference"),
        pytest.param(_run_step("echo ${{ format('{0}', 1, 2) }}"), id="unused-format-argument"),
        pytest.param("on: {schedule: [{cron: '*/1 * * * *'}]}\n" + JOBS, id="frequent-cron"),
        pytest.param(CALL + JOBS, id="required-input-with-a-default"),
        pytest.param(GOOD.replace("ubuntu-latest", "own-runner"), id="own-runner-label"),
        pytest.param("on: push\nconcurrency: {group: a, queue: max}\n" + JOBS, id="key-newer-than-actionlint"),
        pytest.param("on: push\nenv: &unused {A: b}\n" + JOBS, id="unused-anchor"),
    ],
)
def test_workflow_that_github_accepts_is_not_flagged(workflow_scan, text):
    assert workflow_scan(None, text) == []


@pytest.mark.parametrize("head", [pytest.param("# A comment.\n" + OLD_KEY, id="edited"), pytest.param(None, id="deleted")])
def test_old_workflow_finding_does_not_block_a_change_to_its_file(workflow_scan, head):
    assert workflow_scan(OLD_KEY, head) == []


@pytest.mark.parametrize("head", [{"app.py": "x = 2\n", ".github/workflows/ci.yml": OLD_KEY}, {"app.py": "x = 1\n"}])
def test_change_that_adds_or_edits_no_workflow_does_not_need_actionlint(package_scan, head):
    # The fixture gives no actionlint report, so a call to it is an error.
    assert package_scan({"app.py": "x = 1\n", ".github/workflows/ci.yml": OLD_KEY}, head) == []


@pytest.mark.parametrize(
    ("script", "error"),
    [
        pytest.param("exit 3", "actionlint exited 3", id="crash"),
        pytest.param("echo '[]'; exit 1", "does not match its exit code", id="failed-without-a-finding"),
        pytest.param(None, "actionlint", id="missing"),
    ],
)
def test_actionlint_failure_is_an_error_not_a_clean_scan(tmp_path, monkeypatch, script, error):
    (tmp_path / "bin").mkdir()
    if script:
        (tmp_path / "bin/actionlint").write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
        (tmp_path / "bin/actionlint").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    name = ".github/workflows/ci.yml"
    (tmp_path / name).parent.mkdir(parents=True)
    (tmp_path / name).write_text(GOOD, encoding="utf-8")
    with pytest.raises((RuntimeError, FileNotFoundError), match=error):
        list(principles_review._actionlint(tmp_path, {name}, CONFIG["actionlint"], tmp_path))


def test_omitted_flags_load_shipped_rules_and_installed_reference_packages(tmp_path, monkeypatch, capsys):
    release(tmp_path / "references", "nousergon_lib", "nousergon-lib", {"env.py": ENV})
    release(tmp_path / "references", "krepis", "krepis", {"env.py": ENV})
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
    assert principles_review.main(
        [str(tmp_path), str(tmp_path), "--changed", str(changed), "--references", str(tmp_path / "references")]
    ) == 0
    assert json.loads(capsys.readouterr().out) == []


@pytest.fixture
def git_scan(tmp_path, monkeypatch, jscpd):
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

    release(tmp_path / "references", "acme_core", "acme-core", {"original.py": block("duplicated")})
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({**CONFIG, "reference_packages": ["acme_core"]}), encoding="utf-8")

    def tool(argv, cwd, codes=(0,)):
        if argv[0] == "jscpd":
            assert len(list(Path(argv[-1]).iterdir())) == 2  # The reference and source.py: no link.py or upstream.py.
            return jscpd(argv, cwd, codes)
        if argv[0] == "semgrep":
            return semgrep(cwd)
        assert argv[0] in ("vulture", "ruff")
        return done("[]" if argv[0] == "ruff" else "")

    monkeypatch.setattr(principles_review, "_run", tool)

    def scan(content, working_copy):
        source.write_text(content, encoding="utf-8")
        (repo / "link.py").symlink_to("source.py")
        (repo / os.fsdecode(b"caf\xe9.txt")).touch()  # A name that is not UTF-8.
        run("add", "--all")
        run("commit", "-m", "candidate")
        head = run("rev-parse", "HEAD")
        source.write_text(working_copy, encoding="utf-8")
        inputs = ["--references", str(tmp_path / "references"), "--config", str(config)]
        status = principles_review.main(["--repo", str(repo), "--base", base, "--head", head, *inputs])
        assert source.read_text(encoding="utf-8") == working_copy
        assert run("rev-parse", "HEAD") == head
        return status

    return scan


def test_git_mode_fails_on_new_duplicate_in_commit_even_with_clean_working_copy(git_scan, capsys):
    assert git_scan(block("duplicated"), "working_copy = True\n") == 1
    assert json.loads(capsys.readouterr().out) == [
        {"condition": "no_duplication", "file": "source.py", "line": 1, "reason": "Duplicates acme_core/original.py"}
    ]


def test_git_mode_passes_clean_diff_even_with_duplicate_in_working_copy(git_scan, capsys):
    assert git_scan("changed = True\n", block("duplicated")) == 0
    assert json.loads(capsys.readouterr().out) == []


EIGHT = "".join(f"Setting{n}=one two three four {n}\n" for n in range(8))
UNIT = "[Service]\n" + "".join(f"Setting{n}=value {n}\n" for n in range(12))


@pytest.mark.parametrize(
    ("before", "after", "found"),
    [
        ({"a.service": UNIT}, {"a.service": UNIT, "b/b.service": UNIT}, ["b/b.service"]),
        ({"a.service": UNIT, "b/b.service": UNIT}, {"a.service": UNIT, "b/b.service": UNIT + "User=x\n"}, []),
        ({"a.service": UNIT, "b/b.service": UNIT}, {"a.service": UNIT, "c/c.service": UNIT}, []),  # a moved copy
        ({"a.service": UNIT, "b/b.service": UNIT}, dict.fromkeys(("a.service", "b/b.service", "c.service"), UNIT), ["c.service"]),
        ({"a.service": UNIT}, {"a.service": UNIT, "data/b.service": UNIT}, []),  # left out by its pattern
        ({"a.service": EIGHT}, {"a.service": EIGHT, ".env": EIGHT.replace("\n", "\n\n")}, [".env"]),  # just long enough
        ({"a.service": UNIT}, {"a.service": UNIT, "b.service": UNIT[:90]}, []),  # too short to be worth one home
    ],
)
def test_a_new_copy_of_a_configuration_block_is_reported_and_an_old_one_is_not(
    package_scan, tmp_path, before, after, found
):
    trees = [tmp_path / "configuration" / side for side in ("base", "head")]
    for tree, files in zip(trees, (before, after)):
        for name, text in files.items():
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / name).write_text(text, encoding="utf-8")
    (scratch := tmp_path / "scratch").mkdir()
    held = [principles_review._repeated(t, ["*", "!data/*"], CONFIG["repeats"], scratch, set(after)) for t in trees]
    rows = [row for row in principles_review._new_repeats(*held, CONFIG["repeats"]["minLines"]) if after[row.file] != before.get(row.file)]
    assert [row.file for row in rows] == found


@pytest.mark.parametrize("name", ["env", "notes.txt"])
def test_a_configuration_file_of_unknown_format_is_refused_not_skipped(name):
    with pytest.raises(ValueError, match="no configuration format"):
        principles_review._configuration([".env", name], ["*"])
