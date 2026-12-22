"""Synthetic-fixture tests for nousergon_lib.private_repo_check."""

from __future__ import annotations

import copy
import json
import time
from pathlib import Path

import pytest
import yaml

from nousergon_lib import private_repo_check as check
from tests.test_env import registry_document

WORKFLOW = ".github/workflows/audit.yml"
REGISTRY = registry_document()
REGISTRY["environments"]["prod"].update(
    account="123456789012", buckets={"research": "fixture-org-data", "crucible": "b-one"}, ssm_prefixes={"app": "/fixture-app/"},
)
REGISTRY["environments"]["staging"]["account"] = "210987654321"
CATALOG = {
    "resource_names": ["fixture-dispatcher", "single"],
    "hostname_suffixes": ["fixture.example"],
    "ruling_authors": ["Alex"],
}


@pytest.fixture
def registry(tmp_path: Path) -> Path:
    path = tmp_path / "environments.yaml"
    path.write_text(yaml.safe_dump(REGISTRY), encoding="utf-8")
    return path


@pytest.fixture
def facts(registry: Path, tmp_path: Path) -> check.Facts:
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps(CATALOG), encoding="utf-8")
    return check.load_facts(registry, catalog)


@pytest.mark.parametrize(
    ("path", "source", "expected", "fact"),
    [
        ("generic.py", "def budget_used(records):\n    return sum(records)\n", "generic", ""),
        ("settings.py", "MONTHLY_BUDGET_USD = 70\n", "private", "prices or budgets"),
        ("client.py", 'PARAMETER_NAME = "/fixture/router/DATABASE_URL"\ndef build():\n    return 1\n',
         "split", "deployment resource, hostname, IP or instance ID"),
        ("client.py", 'NAME = "/fixture-app/synthetic/token"\ndef build():\n    return 1\n',
         "split", "SSM parameter path or prefix"),
        ("client.py", 'def load(agent):\n    return f"/fixture-app/{agent}/token"\n',
         "split", "SSM parameter path or prefix"),
        ("logs.py", 'def query():\n    return "/aws/lambda/sample-dispatcher"\n', "split", "Lambda log group"),
        ("resource.py", 'def invoke(client):\n    return client.invoke(FunctionName="sample-dispatcher")\n',
         "split", "AWS resource name"),
        ("client.py", 'ROOT = "/home/someone/sample"\ndef build():\n    return ROOT\n',
         "split", "deployment home path"),
        ("client.py", "# Alex approved the private exception\ndef build():\n    return 1\n",
         "split", "private ruling"),
        ("client.py", 'def target():\n    return "fixture-dispatcher"\n', "split", "registered AWS resource name"),
        ("client.py", 'def target():\n    return "single"\n', "generic", ""),
        ("client.py", 'def host():\n    return "db.fixture.example"\n', "split", "deployment hostname"),
        ("client.py", 'def host():\n    return "box.sample-tailnet.ts.net"\n', "split", "deployment hostname"),
        ("client.py", 'def account():\n    return "210987654321"\n', "split", "account ID"),
        ("client.py", 'def bucket():\n    return "fixture-org-data"\n', "split", "deployment bucket name"),
        ("experiments/audit.py", "W1_TARGET_MEAN = 0.14\ndef compare():\n    return 1\n",
         "split", "experiment strategy or performance measurement"),
        ("notes.py", "# contact: someone@gmail.com\ndef run():\n    return 1\n", "private", "personal email address"),
        (WORKFLOW, "on: push\njobs:\n  audit:\n    uses: ./.github/workflows/shared.yml\n"
         "    secrets:\n      credential: ${{ secrets.DEPLOY_CREDENTIAL }}\n",
         "split", "GitHub configuration secret reference"),
        (WORKFLOW, "on: push\njobs:\n  audit:\n    steps:\n    - run: echo ${{ secrets.GITHUB_TOKEN }}\n",
         "generic", ""),
    ],
)
def test_classification_names_the_private_fact(
    path: str, source: str, expected: str, fact: str, facts: check.Facts,
) -> None:
    classification, findings, parsed = check.private_findings(path, source, facts)
    assert parsed
    assert classification == expected
    assert (fact in {finding.fact for finding in findings}) if fact else not findings


def test_a_bare_ts_net_label_names_no_deployment(facts: check.Facts) -> None:
    # A Tailscale host is <host>.<tailnet>.ts.net; one label before ts.net is Tailscale's own domain.
    source = 'def docs():\n    return "https://login.ts.net/start"\n'
    assert check.private_findings("client.py", source, facts) == ("generic", [], True)


def test_a_credential_line_makes_the_file_private(facts: check.Facts) -> None:
    source = "def token():\n    return 'redacted'\n"
    assert check.private_findings("client.py", source, facts, {2})[0] == "private"


def test_without_a_catalog_only_catalog_facts_are_skipped(registry: Path) -> None:
    facts = check.load_facts(registry)
    assert not facts.catalog_loaded
    assert check.private_findings("c.py", 'def t():\n    return "fixture-dispatcher"\n', facts)[0] == "generic"
    assert check.private_findings("c.py", 'def a():\n    return "123456789012"\n', facts)[0] == "split"


def test_a_malformed_catalog_or_registry_is_refused(registry: Path, tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"resource_name": ["typo"]}), encoding="utf-8")
    with pytest.raises(check.InputError, match="unknown keys resource_name"):
        check.load_facts(registry, catalog)
    catalog.write_text(json.dumps({"resource_names": "not-a-list"}), encoding="utf-8")
    with pytest.raises(check.InputError, match="list of non-empty strings"):
        check.load_facts(registry, catalog)
    misspelled = copy.deepcopy(REGISTRY)
    misspelled["environments"]["prod"]["bucket"] = misspelled["environments"]["prod"].pop("buckets")
    registry.write_text(yaml.safe_dump(misspelled), encoding="utf-8")
    with pytest.raises(check.InputError, match="buckets: missing"):
        check.load_facts(registry)


@pytest.mark.parametrize(
    ("line", "fact"),
    [
        ('ACCOUNT = "987654321098"', "account ID"),
        ("# aws://987654321098/us-east-1/example", "account ID"),
        ("url = 'https://sqs.us-east-1.amazonaws.com/987654321098/example'", "account ID"),
        ('token = read("/example-app/API_TOKEN")', "SSM parameter path or prefix"),
        ('key = f"/example-app/workers/{name}/{field}"', "SSM parameter path or prefix"),
        ('"DRILL_PARAM", "/example-app/power/drill-window"', "SSM parameter path or prefix"),
        ('BUCKET = os.environ.get("STORE_BUCKET", "acme-data-lake")', "deployment bucket name"),
        ('ACCOUNT = "123456789012"', None),
        ("measured on job `100074071115`", None),
        ('path = "/etc/app/settings.json"', None),
        ('if "/check-suites/" in path:', None),
        ('config = "/opt/routing/MODEL_REGISTRY.yaml"', None),
        ('ami = "/aws/service/ami-amazon-linux-latest/"', None),
        ('{"bucket": "b"}', None),
    ],
)
def test_without_a_registry_a_module_with_a_private_fact_is_still_not_generic(line: str, fact: str | None) -> None:
    """A private repository that runs the check with no registry would otherwise refuse such a module."""
    kind, findings, _ = check.private_findings("module.py", f"{line}\n", check.load_facts())
    assert [finding.fact for finding in findings] == ([fact] if fact else [])
    assert (kind == "generic") == (fact is None)


@pytest.mark.parametrize("start", ["", "bucket=", "Bucket='", "param"])
def test_a_very_long_line_is_searched_in_linear_time(start: str) -> None:
    """A generated file with one long line would otherwise hang the check past its job's limit."""
    began = time.process_time()
    for unit in ("ssm /a/ ", "bucket", "a-", 'f"/a-b/', "/A_"):
        check.private_findings(WORKFLOW, start + unit * (120_000 // len(unit)), check.load_facts())
    assert time.process_time() - began < 10


def test_a_registry_replaces_the_shapes(registry: Path) -> None:
    line = 'ACCOUNT = "987654321098"\n'
    assert check.private_findings("module.py", line, check.load_facts(registry))[0] == "generic"


def commit_all(root: Path, message: str) -> str:
    check.git(root, "add", "-A")
    check.git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", "commit", "-qm", message)
    return check.git(root, "rev-parse", "HEAD").strip()


def test_inventory_reads_tracked_python_and_workflows_only(tmp_path: Path) -> None:
    check.git(tmp_path, "init", "-q")
    fixtures = {"audit.py": "CODE = 1\n", WORKFLOW: "on: workflow_call\n", "README.md": "fixture\n",
                ".github/actions/local/action.yml": "name: local\n"}
    for path, source in fixtures.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(source, encoding="utf-8")
    head = commit_all(tmp_path, "base")
    (tmp_path / "scratch.py").write_text("raise AssertionError\n", encoding="utf-8")
    assert check.source_inventory(tmp_path, head) == {"audit.py": "CODE = 1\n", WORKFLOW: "on: workflow_call\n"}


def test_refuse_generic_reads_only_the_three_dot_changed_files(
    tmp_path: Path, facts: check.Facts, monkeypatch: pytest.MonkeyPatch,
) -> None:
    check.git(tmp_path, "init", "-q")
    (tmp_path / "existing.py").write_text("VALUE = 1\n", encoding="utf-8")
    base = commit_all(tmp_path, "base")
    (tmp_path / "existing.py").unlink()
    (tmp_path / "changed.py").write_text("VALUE = 2\n", encoding="utf-8")
    (tmp_path / "private.py").write_text('PATH = "/fixture-app/synthetic/token"\n', encoding="utf-8")
    commit_all(tmp_path, "change")

    def scan(sources: dict[str, str], _config: Path | None = None) -> dict[str, set[int]]:
        assert set(sources) == {"changed.py", "private.py"}
        return {}

    monkeypatch.setattr(check, "credential_hits", scan)
    assert check.refuse_generic(tmp_path, base, "HEAD", facts).refused == ["changed.py"]


def test_adding_a_generic_module_is_refused_editing_one_is_only_warned(
    tmp_path: Path, registry: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    check.git(tmp_path, "init", "-q")
    moved = "".join(f"def helper_{n}(text):\n    return text.strip() + {n!r}\n\n" for n in range(12))
    (tmp_path / "existing.py").write_text("def slug(text):\n    return text.lower()\n", encoding="utf-8")
    (tmp_path / "moved.py").write_text(moved, encoding="utf-8")
    base = commit_all(tmp_path, "base")
    (tmp_path / "existing.py").write_text("def slug(text):\n    return text.lower().strip()\n", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "moved.py").rename(tmp_path / "pkg/moved.py")
    (tmp_path / "pkg/__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "new_helper.py").write_text("def title(text):\n    return text.title()\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_new_helper.py").write_text("def test_title():\n    assert True\n", encoding="utf-8")
    commit_all(tmp_path, "change")
    monkeypatch.setattr(check, "credential_hits", lambda sources, config=None: {})

    changes = check.refuse_generic(tmp_path, base, "HEAD", check.load_facts(registry))
    assert changes.refused == ["new_helper.py"]
    assert changes.warned == ["existing.py", "pkg/__init__.py", "pkg/moved.py", "tests/test_new_helper.py"]

    args = ["--root", str(tmp_path), "--base", base, "--environments", str(registry)]
    assert check.main(args) == 1
    out = capsys.readouterr().out
    assert "::error file=new_helper.py::" in out
    assert "::warning file=existing.py::" in out and "::error file=existing.py" not in out
    assert "no --resource-catalog given" in out
    assert json.loads(out.strip().splitlines()[-1])["refused"] == 1

    # A reviewed exemption (reason + re-exam date) turns the refusal into a notice.
    (tmp_path / "governance").mkdir()
    exemptions = tmp_path / check.DEFAULT_EXEMPTIONS
    exemptions.write_text(json.dumps({"new_helper.py": {"reason": "holds strategy logic", "reexam": "2027-01-15"}}))
    commit_all(tmp_path, "exempt")
    assert check.main(args) == 0
    assert "::notice file=new_helper.py::" in capsys.readouterr().out
    # ...but an exemption without a reason, or for a file that is gone, cannot be graded.
    exemptions.write_text(json.dumps({"new_helper.py": {"reason": " ", "reexam": "2027-01-15"}}))
    commit_all(tmp_path, "no reason")
    assert check.main(args) == 2
    assert "written reason" in capsys.readouterr().out
    exemptions.write_text(json.dumps({"gone.py": {"reason": "x", "reexam": "2027-01-15"}}))
    commit_all(tmp_path, "stale")
    with pytest.raises(check.InputError, match="stale exemption"):
        check.refuse_generic(tmp_path, base, "HEAD", check.load_facts(registry))

    exemptions.write_text("{}")
    check.git(tmp_path, "rm", "-q", "new_helper.py")
    commit_all(tmp_path, "edit only")
    assert check.main(args) == 0
    assert "::error" not in capsys.readouterr().out


def test_an_unreadable_input_exits_2_not_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    check.git(tmp_path, "init", "-q")
    (tmp_path / "a.py").write_text("A = 1\n", encoding="utf-8")
    commit_all(tmp_path, "base")
    assert check.main(["--root", str(tmp_path), "--base", "HEAD", "--resource-catalog", str(tmp_path / "no")]) == 2
    assert "could not grade" in capsys.readouterr().out
    assert check.main(["--root", str(tmp_path / "missing")]) == 2

