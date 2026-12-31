"""nousergon_lib.redline: red lines read from what a change does, with the fleet's paths as input.

The cases are the classifier's regression cases from the fleet's private CI, with each private path
replaced by the synthetic policy in tests/fixtures/redline/policy.yaml.
"""

from __future__ import annotations

import json
import subprocess
import sys
from difflib import unified_diff
from importlib.metadata import version
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from nousergon_lib import redline as rl
from nousergon_lib.principles_review import git_command
from nousergon_lib.redline import cli, diff
from nousergon_lib.yaml_strict import DuplicateKeyError

POLICY_FILE = Path(__file__).parent / "fixtures" / "redline" / "policy.yaml"
POLICY = rl.load_policy(POLICY_FILE)
REPO = "ops"


def new_text(path: str, patch: str) -> str | None:
    """A workflow's whole text after the patch, rebuilt from its context and added lines."""
    if not path.startswith(".github/workflows/"):
        return None
    return "\n".join(raw[1:] for raw in patch.splitlines()
                     if raw.startswith((" ", "+")) and not raw.startswith("+++")) + "\n"


def change(path: str, removed: str = "", added: str = "", status: str = "modified", **kw: Any) -> rl.Change:
    header = ["name: x"] if added.startswith((" ", "\t")) else []
    patch = "@@ -1,3 +1,3 @@\n" + "".join(f" {ln}\n" for ln in header) + \
        "".join(f"-{ln}\n" for ln in removed.splitlines()) + "".join(f"+{ln}\n" for ln in added.splitlines())
    kw.setdefault("read", (lambda side: new_text(path, patch) if side == "new" else None))
    return rl.Change(path, status, patch, **kw)


def lines(*changes: rl.Change, repo: str = REPO, **kw: Any) -> list[int]:
    return rl.lines_of(rl.classify(repo, list(changes), POLICY, **kw))


def hunk(*rows: tuple[str, str]) -> rl.Change:
    path = ".github/workflows/x.yml"
    context = _STEPS.splitlines() if rows[0][1].startswith("      -") else ["jobs:"]
    patch = "@@ -1,9 +1,9 @@\n" + "".join(f" {line}\n" for line in context) + \
        "".join(f"{mark}{text}\n" for mark, text in rows)
    return rl.Change(path, "modified", patch, read=lambda side: new_text(path, patch) if side == "new" else None)


def whole(file_text: str, *, from_line: str) -> rl.Change:
    rows = file_text.splitlines()
    at = next(i for i, ln in enumerate(rows) if ln.startswith(from_line))
    patch = "@@ -1,1 +1,1 @@\n" + "".join(f" {ln}\n" for ln in rows[:at]) + "".join(f"+{ln}\n" for ln in rows[at:])
    return rl.Change(".github/workflows/x.yml", "modified", patch,
                     read=lambda side: file_text if side == "new" else None)


# ── red line 1: access widening ───────────────────────────────────────────────

IAM = {"Version": "2012-10-17", "Statement": [
    {"Effect": "Allow", "Action": ["s3:GetObject"], "Resource": "arn:aws:s3:::example/*"},
    {"Effect": "Deny", "Action": "s3:DeleteObject", "Resource": "*"}]}


def iam(old: dict[str, Any] | None, new: dict[str, Any] | None, path: str = "infrastructure/iam/r/p.json") -> rl.Change:
    texts = {"old": json.dumps(old) if old else None, "new": json.dumps(new) if new else None}
    status = "added" if old is None else "removed" if new is None else "modified"
    return rl.Change(path, status, "@@ -1 +1 @@\n+x\n", read=lambda side: texts[side])


def _edited(**statement0: object) -> dict[str, Any]:
    doc = json.loads(json.dumps(IAM))
    doc["Statement"][0].update(statement0)
    return doc


@pytest.mark.parametrize(("new", "expected"), [
    (_edited(Action=["s3:GetObject", "s3:PutObject"]), [1]),
    (_edited(Resource="arn:aws:s3:::example/reports/*"), []),
    ({"Statement": IAM["Statement"][:1]}, [1]),  # dropping a Deny widens
    ({"Statement": [{"Effect": "Allow", "NotAction": "iam:*", "Resource": "*"}]}, [1]),
    ({"Statement": [{"Effect": "Allow", "Action": "s3:*", "Resource": "*", "Principal": {"AWS": "x"}}]}, [1]),
])
def test_iam_statement_that_allows_more_is_red_line_1_and_narrowing_is_not(new: dict[str, Any], expected: list[int]) -> None:
    assert lines(iam(IAM, new)) == expected


@pytest.mark.parametrize("bad", ["not json", json.dumps({"Statement": [{"Effect": "Maybe"}]}),
                                 json.dumps({"Statement": "x"}), json.dumps({"Statement": [1]}),
                                 json.dumps({"Statement": [{"Effect": "Allow", "Principal": 3}]})])
def test_unreadable_iam_document_fails_closed(bad: str) -> None:
    c = rl.Change("iam/p.json", "modified", "@@ -1 +1 @@\n+x\n",
                  read=lambda side: json.dumps(IAM) if side == "old" else bad)
    (f,) = rl.classify(REPO, [c], POLICY)
    assert f.line == 1 and f.rule in {"iam-unreadable", "iam-unclassifiable"}
    unread = rl.Change("iam/p.json", "modified", "@@ -1 +1 @@\n+x\n", read=lambda side: None)
    assert [x.rule for x in rl.classify(REPO, [unread], POLICY)] == ["iam-unreadable"]


def test_iam_manifest_is_not_a_policy_and_a_managed_attach_widens() -> None:
    assert lines(iam({"roles": ["a"]}, {"roles": ["a", "b"]}, "infrastructure/iam/manifest.json")) == []
    texts = {"old": '["arn:aws:iam::aws:policy/ReadOnlyAccess"]',
             "new": '["arn:aws:iam::aws:policy/ReadOnlyAccess", "arn:aws:iam::aws:policy/AdministratorAccess"]'}
    c = rl.Change("infrastructure/iam/r/managed-policies.json", "modified", "", read=lambda side: texts[side])
    assert lines(c) == [1]


def test_iam_widening_lists_new_allows_and_dropped_denies() -> None:
    assert rl.iam_widening(None, json.dumps(IAM)) == ["allows s3:getobject on arn:aws:s3:::example/*"]
    assert rl.iam_widening(json.dumps(IAM), None) == ["drops Deny s3:deleteobject on *"]
    with pytest.raises(rl.Unclassifiable):
        rl.iam_widening(None, "[]")


@pytest.mark.parametrize(("path", "added", "expected"), [
    (".github/workflows/x.yml", "    contents: write", [1]),
    (".github/workflows/x.yml", "      TOKEN: ${{ secrets.DEPLOY_KEY }}", [1]),
    (".github/workflows/x.yml", "      TOKEN: ${{ secrets.GITHUB_TOKEN }}", []),
    ("infrastructure/stack.yaml", "              - s3:PutObject", [1]),
    ("infrastructure/grant.py", "aws iam put-role-policy --role-name r", [1]),
    ("scripts/grant.sh", "aws iam put-role-policy --role-name r", [1]),
])
def test_new_token_scope_secret_or_grant_is_red_line_1(path: str, added: str, expected: list[int]) -> None:
    assert lines(change(path, "", added)) == expected


# ── red line 2: trading risk and sizing ───────────────────────────────────────


def test_trading_value_anywhere_and_any_change_in_a_repos_trading_paths_is_red_line_2() -> None:
    assert lines(change("scripts/x.py", "position_size = min(raw, cap)", "position_size = raw")) == [2]
    assert lines(change("scripts/x.py", "", "position_size = broker.nav * weight")) == [2]
    assert lines(change("scripts/x.py", "MAX_POSITION_PCT = 0.05", "MAX_POSITION_PCT = 0.04")) == [2]
    assert lines(change("executor/risk.yaml", "  stop: 3", "  stop: 4"), repo="trading-repo") == [2]
    assert lines(change("executor/risk.yaml", "  stop: 3", "  stop: 4")) == [], "trading paths are per repo"
    assert lines(change("app/hard_risk.py", "FLOOR = 3", "FLOOR = 4"), repo="nobody-listed-me") == [2]
    assert lines(change("tests/test_hard_risk.py", "FLOOR = 3", "FLOOR = 4"), repo="nobody-listed-me") == []
    assert lines(rl.Change("app/kill_switch.py", "removed", None), repo="nobody-listed-me") == [2]


# ── red line 3: removing or loosening a check, alarm, limit, hold or approval step ──


@pytest.mark.parametrize(("path", "removed", "added"), [
    (".github/workflows/x.yml", "      - run: pytest -q", ""),
    (".github/workflows/x.yml", "", "        continue-on-error: true"),
    (".github/workflows/x.yml", "", "    if: github.event_name == 'push'"),
    ("tests/test_x.py", "", "@pytest.mark.skip(reason='flaky')"),
    (".github/workflows/x.yml", "    needs: [test]", ""),
    (".github/workflows/x.yml", "  merge_group:", ""),
    ("ci/checks.yaml", "", "secret_scan_disabled: true"),
    ("scripts/check_x.py", "        raise SystemExit(1)", ""),
    ("config/x.json", '  "max_open": 3,', '  "max_open": 9,'),
    ("config/x.json", '  "min_reviews": 2,', '  "min_reviews": 1,'),
    ("config/x.yaml", "error_threshold: 5", ""),
    ("scripts/alarm_x.json", '"enabled": true,', '"enabled": false,'),
    ("config/x.yaml", "mode: enforce", "mode: warn"),
    ("config/x.yaml", "skip_checks: false", "skip_checks: true"),
    (".provider-linkage-allowlist.yaml", "", "- path: scripts/x.py"),
    ("config/x.yaml", "a: 1", "a: 1\nexempt_repos: [x]"),
    ("scripts/x.py", "", "WAIVER_REPOS = frozenset({'x'})"),
    ("config/budgets.yaml", "monthly_budget_usd: 20", ""),
    ("scripts/run.sh", "", "pytest -q || true"),
])
def test_a_loosening_is_red_line_3(path: str, removed: str, added: str) -> None:
    assert lines(change(path, removed, added)) == [3]


@pytest.mark.parametrize(("path", "removed", "added"), [
    (".github/workflows/x.yml", "", "      - run: pytest tests/new_check.py"),  # adds a check
    (".github/workflows/x.yml", "      - uses: actions/checkout@3d3c42e5aac5", "      - uses: actions/checkout@9a8b7c6d5e4f"),
    (".github/workflows/x.yml", "    name: Tests", "    name: Unit tests"),
    (".github/workflows/x.yml", "", "#\n# justification: OIDC signing"),
    ("package-lock.json", "", '      "optional": true,'),
    ("src/x.py", "", "    target_notional_usd: float"),  # a type sets nothing
    ("config/view.yaml", "", "  notional_usd: {path: notional, unit: USD}"),  # a column of a page
    ("config/x.json", '  "max_open": 9,', '  "max_open": 3,'),  # tightens
    ("config/x.yaml", "lifecycle: pending", "lifecycle: in-service"),
    ("scripts/x.py", "CACHE_MAX_AGE_SECONDS = 60", "CACHE_MAX_AGE_SECONDS = 300"),  # a duration, not a limit
    ("scripts/x.py", "FEATURE_ENABLED = True", "FEATURE_ENABLED = False"),  # a feature switch outside a guard
    ("docs/x-policy.md", "Agents must ask.", "Agents ask once."),
    ("generated/x/SKILL.md", "a", "b"),
    ("generated/data.json", '"max": 1', '"max": 9'),
    ("scripts/x.py", "", "    # || true is fine here, a comment"),
    ("scripts/x.py", "", '    """Mode changes cannot bypass unresolved effects."""'),
    ("assets/logo.png", "a", "b"),
])
def test_ordinary_changes_are_not_red_lines(path: str, removed: str, added: str) -> None:
    assert lines(change(path, removed, added)) == []


def test_skip_marker_moved_unchanged_is_ordinary_and_a_new_one_is_not() -> None:
    marker = "@pytest.mark.skipif(sys.version_info < (3, 12), reason='requires 3.12')"
    moved = [rl.Change("tests/test_a.py", "modified", f"-    {marker}\n"),
             rl.Change("tests/test_b.py", "modified", f"+{marker}\n")]
    assert rl.classify(REPO, moved, POLICY) == []
    copied = [*moved, rl.Change("tests/test_c.py", "modified", f"+{marker}\n")]
    (finding,) = rl.classify(REPO, copied, POLICY)
    assert (finding.line, finding.rule) == (3, "check-skipped")


def test_a_skip_on_a_test_that_was_there_before_is_red_line_3_and_on_a_new_test_is_not() -> None:
    skip = '@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")\n'
    old = "def test_a() -> None:\n    assert True\n"
    new = 'def test_b() -> None:\n    pytest.skip("no database")\n'

    def edited(before: str, after: str) -> list[int]:
        patch = "".join(list(unified_diff(before.splitlines(True), after.splitlines(True)))[2:])
        return lines(rl.Change("tests/test_x.py", "modified", patch, read=lambda side: after))
    assert edited(old, old + "\n\n" + skip + new) == []
    assert edited(old, skip + old) == [3]
    assert edited(old, old.replace("assert True", 'pytest.skip("later")')) == [3]
    assert edited(old, skip + old.replace("None:", '"None":')) == [3], "an edited signature is the same test"
    assert edited(old, "pytestmark = " + skip[1:] + old) == [3]
    assert edited(old, skip + old.replace("test_a", "test_c")) == [3], "a renamed test was there before"
    wrapped = skip + "class TestAll:\n" + "".join(f"    {ln}\n" for ln in old.splitlines())
    assert edited(old, wrapped) == [3]
    fixture = '@pytest.fixture(autouse=True)\ndef test_tool() -> None:\n    pytest.skip("no tool")\n'
    assert edited(old, fixture + old) == [3]
    assert lines(change("tests/conftest.py", added=fixture, status="added")) == [3]
    assert lines(change("tests/test_y.py", added="pytestmark = " + skip[1:] + new, status="added")) == []


_WORKFLOW = """\
on:
  push:
    branches: [main]
  pull_request:
    types: [opened, synchronize]
  merge_group:
permissions:
  contents: read
  actions: read
concurrency: deploy
jobs:
  test:
    strategy:
      matrix:
        python: ["3.10", "3.13"]
    runs-on: ubuntu-latest
    timeout-minutes: 20
    defaults:
      run:
        shell: bash
    env:
      TARGETS: "all"
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: actions/setup-python@v5
        with:
          python-version: ${{ matrix.python }}
      - uses: actions/cache@v4
        with:
          path: ~/.cache
      - run: npm ci
      - run: pip install build==1.2.0
      - name: Dependencies
        run: |
          pip-audit --strict
          for i in $(seq 40); do
            sleep 1
          done
          echo "url=$review" >> "$GITHUB_STEP_SUMMARY"
          test -s out || exit 1
          test -s log || exit 1
          test -s two || missing=1
          review=$(python -m release verify)
          cd web && export LEVEL=high
          for name in core web; do
            echo "ran=$name" >> "$GITHUB_OUTPUT"
          done
          echo "::add-mask::$TOKEN"
          printf '%s' "$total" > total.txt
          echo "tested $total" >&2
          python -c 'import sys; sys.exit(1 if grown else 0)'
          exit "$missing"
      - run: cd web && npm run build
      - run: npx stryker run --mutate src
        id: stryker
      - uses: github/codeql-action/analyze@v3
        with:
          category: python
  rubric:
    uses: org/repo/.github/workflows/rubric.yml@main
  deploy:
    needs: [test, rubric]
    if: >-
      github.ref == 'refs/heads/main' &&
      github.event_name == 'push'
    runs-on: ubuntu-latest
    steps:
      - run: ./deploy.sh
      - run: ./smoke.sh
        continue-on-error: true
"""


def _workflow_rules(new: str) -> list[str]:
    texts = {"old": _WORKFLOW, "new": new}
    patch = "".join(list(unified_diff(texts["old"].splitlines(True), texts["new"].splitlines(True)))[2:])
    c = rl.Change(".github/workflows/x.yml", "modified", patch, read=lambda side: texts[side])
    return [f.rule for f in rl.classify(REPO, [c], POLICY)]


def _workflow_edit(old: str, new: str) -> list[str]:
    assert _WORKFLOW.count(old) == 1
    return _workflow_rules(_WORKFLOW.replace(old, new))


@pytest.mark.parametrize(("old", "new"), [
    ("  push:\n    branches: [main]\n", ""),
    ("[opened, synchronize]", "[opened]"),
    ("  merge_group:\n", ""),
    ('["3.10", "3.13"]', '["3.13"]'),
    ("          pip-audit --strict\n", ""),
    ("test -s out || exit 1", "echo ignored"),
    ("test -s out || exit 1", "exit 0"),
    ("          test -s out || exit 1\n", ""),
    ("          test -s two || missing=1\n", ""),
    ("          review=$(python -m release verify)\n", "          review=ok\n"),
    ("      - run: npx stryker run --mutate src\n        id: stryker\n", "      - uses: org/repo/act@v1\n"),
    ('          exit "$missing"\n', ""),
    ('exit "$missing"', "exit 0"),
    ("sys.exit(1 if grown else 0)", "sys.exit(0)"),
    ("      - run: cd web && npm run build\n", ""),
    ("      - run: npx stryker run --mutate src\n        id: stryker\n", ""),
    ("run --mutate src", "run --mutate src/a.ts"),
    ("      - uses: github/codeql-action/analyze@v3\n        with:\n          category: python\n", ""),
    ("          category: python", "          category: other"),
    ("  rubric:\n    uses: org/repo/.github/workflows/rubric.yml@main\n", ""),
    ("workflows/rubric.yml", "workflows/none.yml"),
    ("rubric.yml@main", "rubric.yml@topic"),
    ("        with:\n          fetch-depth: 0\n", ""),
    ("cd web && export", "export"),
    ("in core web;", "in web;"),
    ("ran=$name", "ran="),
    ("npm ci\n", "npm install\n"),
    ("permissions:\n  contents: read\n  actions: read\n", ""),
    ("concurrency: deploy\n", ""),
    ("        id: stryker\n", ""),
    ('          echo "::add-mask::$TOKEN"\n', ""),
    ("          printf '%s' \"$total\" > total.txt\n", ""),
    ("      - uses: actions/setup-python@v5\n        with:\n          python-version: ${{ matrix.python }}\n", ""),
    ("        with:\n          python-version: ${{ matrix.python }}\n", ""),
    ("python-version: ${{ matrix.python }}", 'python-version: "3.13"'),
    ("      - run: pip install build==1.2.0\n", ""),
    ("      - run: npm ci\n", "      - run: |\n          corepack enable\n          yarn install\n"),
    ("[test, rubric]", "[test]"),
    (" &&\n      github.event_name == 'push'", ""),
    ("    defaults:\n      run:\n        shell: bash\n", ""),
    ("        shell: bash\n", "        shell: sh\n"),
    ("      - run: npx stryker run --mutate src\n        id: stryker\n", "      - run: npx stryker run --mutate src\n        id: stryker\n        shell: bash {0}\n"),
    ("      - run: npx stryker run --mutate src\n        id: stryker\n",
     "      - run: npx stryker run --mutate src\n        id: stryker\n        working-directory: empty\n        env:\n          TARGETS: 'one'\n"),
    ("      - run: ./deploy.sh\n", "      - run: ./deploy.sh\n        shell: sh {0}\n"),
    ("      - run: ./deploy.sh\n", "      - run: ./deploy.sh\n        continue-on-error: ${{ github.actor != 'x' }}\n"),
    ("    env:\n      TARGETS: \"all\"\n", ""),
    ("    timeout-minutes: 20\n", ""),
])
def test_a_workflow_that_starts_waits_or_checks_less_is_red_line_3(old: str, new: str) -> None:
    assert _workflow_edit(old, new) == ["workflow-check-removed"]


@pytest.mark.parametrize(("old", "new"), [
    ("      - uses: actions/cache@v4\n        with:\n          path: ~/.cache\n", ""),
    ("  actions: read\n", ""),
    ('          echo "tested $total" >&2\n', ""),
    ("path: ~/.cache", "path: ~/.npm"),
    ("$review", "$page"),
    ("          for i in $(seq 40); do\n", "          for i in $(seq 90); do\n"),
    ("pip-audit --strict", "pip-audit   --strict  # all extras"),
    ("codeql-action/analyze@v3", "codeql-action/analyze@v4"),
    ("rubric.yml@main", "rubric.yml@" + "a" * 40),
    ("build==1.2.0", "build==1.3.1"),
    ("      - name: Dependencies\n", "      - name: Audit\n"),
    ("  rubric:\n    uses", "  extra:\n    runs-on: x\n    steps:\n      - run: make\n  rubric:\n    uses"),
    ("      - run: ./deploy.sh\n", "      - run: ./deploy.sh\n        shell: bash\n"),
    ("        continue-on-error: true\n", ""),
    ("    timeout-minutes: 20\n", "    timeout-minutes: 30\n"),
    ("      - run: npm ci\n", "      - run: npm ci\n      - run: pytest\n        if: matrix.python == '3.13'\n"),
])
def test_a_workflow_edit_that_loses_no_check_is_ordinary(old: str, new: str) -> None:
    assert _workflow_edit(old, new) == []


def test_settings_that_move_to_the_whole_workflow_are_not_lost() -> None:
    settings = '    defaults:\n      run:\n        shell: bash\n    env:\n      TARGETS: "all"\n'
    top = 'defaults:\n  run:\n    shell: bash\nenv:\n  TARGETS: "all"\njobs:\n'
    assert _workflow_rules(_WORKFLOW.replace(settings, "").replace("jobs:\n", top)) == []


def test_a_step_that_moves_to_another_job_is_not_lost_unless_its_settings_stay_behind() -> None:
    step = "      - run: npx stryker run --mutate src\n        id: stryker\n"
    moved = _WORKFLOW.replace(step, "") + step
    assert _workflow_rules(moved) == ["workflow-check-removed"]
    assert _workflow_rules(moved + '        shell: bash\n        env:\n          TARGETS: "all"\n') == []


@pytest.mark.parametrize("to", ["old/{}", "docs/readme.md", "generated/{}", "tests/test_x.py", "uv.lock"])
@pytest.mark.parametrize(("path", "line"), [
    (".github/workflows/ci.yml", 3), ("healthchecks/checks.json", 3), ("infrastructure/cloudwatch/alarms/a.json", 3), ("infrastructure/a.tf", 3),
    ("ci/gate.py", 3), ("executor/risk.yaml", 2), ("app/order_router.py", 2), ("infrastructure/iam/r/p.json", 1)])
def test_a_file_that_counts_is_deleted_or_renamed_away_unseen(path: str, line: int, to: str) -> None:
    text = json.dumps(IAM) if path.endswith("p.json") else "threshold = 1"
    texts = {"old": text, "new": text}
    for c in (rl.Change(path, "removed", f"@@ -1 +0,0 @@\n-{text}\n", read=lambda side: text if side == "old" else None),
              rl.Change(to.format(PurePosixPath(path).name.replace("order_router", "x")), "renamed", "", path,
                        read=texts.get)):
        assert line in lines(c, repo="trading-repo"), c.path


def test_a_lost_template_that_cannot_be_read_counts() -> None:
    assert lines(rl.Change("infrastructure/a.sh", "removed", None)) == [3]
    assert lines(rl.Change("old/a.sh", "renamed", "", "infrastructure/a.sh", read=lambda _side: None)) == [1]


def test_a_trading_setting_renamed_in_its_own_folder_is_gone_for_its_reader() -> None:
    assert lines(rl.Change("executor/risk2.yaml", "renamed", "", "executor/risk.yaml"), repo="trading-repo") == [2]
    assert lines(rl.Change(".github/workflows/tests.yml", "renamed", "", ".github/workflows/ci.yml")) == []


_STEPS = "name: x\non: push\njobs:\n  fast:\n    runs-on: ubuntu-latest\n    steps:\n"


@pytest.mark.parametrize("added", [
    "        if: ${{ success() }}",
    "        if: ${{  success( )  }}",
    "      - name: Gitleaks\n        if: ${{ success() }}\n        run: gitleaks detect",
    _STEPS + "      - name: Run the migration\n        if: github.ref == 'refs/heads/main'\n"
             "        run: python3 scripts/migrate.py",
    "name: x\non: push\njobs:\n  release-notes:\n    name: release-notes\n"
    "    if: startsWith(github.ref, 'refs/tags/')\n    runs-on: ubuntu-latest",
    _STEPS + "      - name: Checkout\n        with:\n          if: ${{ always() }}\n        uses: actions/checkout@v4",
])
def test_a_condition_that_is_a_no_op_or_skips_no_guard_is_ordinary(added: str) -> None:
    text = _STEPS + added if added.startswith(" ") else added
    assert lines(change(".github/workflows/x.yml", "", text)) == []


@pytest.mark.parametrize(("rows", "expected"), [
    ([(" ", "  fast:"), (" ", "    name: required / merge check"),
      ("+", "    if: github.event_name == 'pull_request'"), (" ", "    runs-on: ubuntu-latest")], [3]),
    ([(" ", "  fast:"), (" ", "    name: required / merge check"),
      ("+", "    if: ${{ success() }}"), (" ", "    runs-on: ubuntu-latest")], []),
    ([(" ", "      - name: Gitleaks"), ("+", "        if: github.ref == 'refs/heads/main'"),
      (" ", "        run: gitleaks detect")], [3]),
    ([(" ", "      - name: Run the migration"),
      ("+", "        if: github.ref == 'refs/heads/main'"), (" ", "        run: python3 scripts/migrate.py")], []),
    ([(" ", "      - uses: actions/checkout@v4"),
      ("+", "        if: github.ref == 'refs/heads/main'")], []),
    ([(" ", "      - run: pytest"), (" ", "      - name: Note"),
      ("+", "        if: github.ref == 'refs/heads/main'"), (" ", "        run: echo done")], []),  # not its neighbour's
    ([("-", "      - run: pytest"), ("+", "      - if: github.ref == 'refs/heads/main'"), ("+", "        run: |"),
      ("+", "          pytest")], [3]),
    ([(" ", "      - run: echo"), ("+", "      - run: pytest"),
      ("+", "        if: matrix.python-version == '3.12'")], []),  # a new check, on one version
])
def test_a_condition_is_read_against_its_step_and_the_required_contexts(
        rows: list[tuple[str, str]], expected: list[int]) -> None:
    assert lines(hunk(*rows)) == expected


def test_a_condition_finds_its_guard_beyond_the_hunk_or_fails_closed_when_unreadable() -> None:
    guarded = "name: x\non: push\njobs:\n  fast:\n    if: github.ref == 'refs/heads/main'\n" \
              "    runs-on: ubuntu-latest\n    steps:\n      - run: pytest\n"
    ordinary = guarded.replace("    runs-on: ubuntu-latest\n    steps:\n      - run: pytest\n",
                               "    name: release-notes\n    runs-on: ubuntu-latest\n")
    assert lines(whole(guarded, from_line="    if: ")) == [], "a new check with a condition never ran without it"
    conditioned = guarded.replace("    if: github.ref == 'refs/heads/main'\n", "")
    patch = "".join(list(unified_diff(conditioned.splitlines(True), guarded.splitlines(True), n=1))[2:])
    c = rl.Change(".github/workflows/x.yml", "modified", patch, read=lambda side: guarded)
    assert [f.rule for f in rl.classify(REPO, [c], POLICY)] == ["workflow-condition-added"]
    assert lines(whole(ordinary, from_line="    if: ")) == []
    in_script = _STEPS + "      - name: Gitleaks\n        run: |\n          if: X\n          gitleaks detect\n"
    moved = _STEPS + "      - name: Gitleaks\n        run: gitleaks detect\n        if: github.ref == 'refs/heads/main'\n"
    assert lines(whole(in_script, from_line="      - name:")) == []
    assert lines(whole(moved, from_line="        if:")) == [3]
    old = _STEPS + "      - name: Execute suite\n        run: pytest tests/\n"
    new = old.replace("      - name: Execute suite\n", "      - name: Execute suite\n        if: github.ref == 'x'\n")
    patch = "".join(list(unified_diff(old.splitlines(True), new.splitlines(True), n=1))[2:])
    for unreadable in (None, new.rstrip("\n"), new + "  bad: [\n"):
        c = rl.Change(".github/workflows/x.yml", "modified", patch, read=lambda side, u=unreadable: u)
        assert [(f.line, f.rule) for f in rl.classify(REPO, [c], POLICY)] == [(3, "workflow-condition-added")]


def test_a_removed_alarm_or_a_changed_threshold_is_red_line_3_and_a_reworded_description_is_not() -> None:
    old = {"AlarmName": "a", "Threshold": 1, "AlarmDescription": "x"}
    path = "infrastructure/cloudwatch/alarms/a.json"

    def alarm(new: object) -> rl.Change:
        texts = {"old": json.dumps(old), "new": new if isinstance(new, str) else json.dumps(new) if new else None}
        return rl.Change(path, "removed" if new is None else "modified", "@@ -1 +1 @@\n+x\n",
                         read=lambda side: texts[side])
    assert lines(alarm(None)) == [3]
    assert lines(alarm({**old, "Threshold": 5})) == [3]
    assert lines(alarm({**old, "AlarmDescription": "clearer"})) == []
    assert lines(alarm("not json")) == [3]
    assert lines(alarm("[]")) == [3]
    assert lines(change(path, "", '{"AlarmName": "new"}', status="added")) == [], "a new alarm adds a guard"


_CHECK: dict[str, object] = {"slug": "job", "name": "job", "timeout": 300, "grace": 60, "manual_resume": False}


@pytest.mark.parametrize(("new", "rule"), [
    ([], "alarm-removed"), (None, "alarm-removed"), ([{**_CHECK, "slug": "other"}], "alarm-removed"),
    ([{**_CHECK, "timeout": 301}], "alarm-changed"), ([{**_CHECK, "grace": 61}], "alarm-changed"),
    ([{**_CHECK, "timeout": True}], "alarm-changed"), ([{**_CHECK, "timeout": 0}], "alarm-changed"),
    ([{**_CHECK, "manual_resume": True}], "alarm-changed"),
    ([{**_CHECK, "filter_subject": True}], "alarm-changed"),
    ([{k: v for k, v in _CHECK.items() if k != "grace"}], "alarm-changed"),
    ([_CHECK, _CHECK], "alarm-unreadable"), ([{"name": "job"}], "alarm-unreadable"), ({"slug": "job"}, "alarm-unreadable"),
    ([{**_CHECK, "timeout": 299, "grace": 1, "name": "the job"}, {**_CHECK, "slug": "new", "timeout": 9999}], None)])
def test_a_job_is_watched_less_and_a_check_that_is_added_or_pages_earlier_is_held(new: object, rule: str | None) -> None:
    texts = {"old": json.dumps([_CHECK]), "new": None if new is None else json.dumps(new)}
    c = rl.Change("healthchecks/checks.json", "removed" if new is None else "modified", "@@ -1 +1 @@\n+x\n", read=texts.get)
    assert [(f.line, f.rule) for f in rl.classify(REPO, [c], POLICY)] == ([(3, rule)] if rule else [])


def test_guard_code_the_core_and_authority_paths_hold_because_a_diff_cannot_grade_them() -> None:
    assert lines(change("ci/gate.py", "a", "b")) == [3]
    assert lines(change("ci/hooks/pre-push", "a", "b")) == [3]
    assert lines(change("governance/core.md", "a", "b")) == [3]
    assert lines(change("tests/test_gate.py", "a", "b")) == [], "its tests are graded as tests"
    assert lines(change("scripts/x.py", "a", "b"), authority=lambda paths: "scripts/x.py") == [3]
    by_glob = POLICY.model_copy(update={"authority_paths": ["private/*.yaml"]})
    (f,) = rl.classify(REPO, [change("private/budgets.yaml", "x: 1", "x: 1")], by_glob)
    assert f.rule == "guard-code" and "private/budgets.yaml" in f.text()


def test_an_unreadable_diff_fails_closed_and_a_workflow_delete_holds() -> None:
    (f,) = rl.classify(REPO, [rl.Change("scripts/huge.py", "modified", None)], POLICY)
    assert (f.line, f.rule) == (3, "unreadable")
    assert rl.classify(REPO, [rl.Change("docs/a.png", "modified", None)], POLICY) == []
    assert lines(rl.Change(".github/workflows/x.yml", "removed", "-x\n")) == [3]


# ── red lines 4 and 5 ─────────────────────────────────────────────────────────


def test_an_irreversible_delete_is_red_line_4() -> None:
    assert lines(change("scripts/x.sh", "", "aws s3 rm s3://b/prefix --recursive")) == [4]
    assert lines(change("scripts/x.py", "", 'cur.execute("DROP TABLE runs")')) == [4]
    assert lines(change("scripts/x.py", "", "db.execute('DELETE FROM meta WHERE name=?', (k,))")) == []
    assert lines(change("infrastructure/x.yaml", "", "              - s3:DeleteObject")) == [1], \
        "an IAM action is a grant, not a delete"
    assert lines(change("decommission.d/x.yaml", "", "state: executing", status="added")) == [4]


def test_a_delete_whose_line_changed_before_it_is_not_new() -> None:
    assert lines(change("scripts/x.py", 'boto3.client("s3").delete_object(', "client.delete_object(")) == []


def test_a_new_delete_still_stops() -> None:
    assert lines(change("scripts/x.py", "", "client.delete_object(")) == [4]
    assert lines(change("scripts/x.py", "client.delete_object(",
                        "client.delete_object(\nclient.delete_object(")) == [4]
    assert lines(change("scripts/a.py", "client.delete_object(", ""),
                 change("scripts/b.py", "", "client.delete_object(")) == [4]
    assert lines(change("scripts/x.py", "s3.delete_object(Bucket=a)", "s3.delete_object(Bucket=b)")) == [4]
    call = "client.delete_object(Bucket=b)"
    assert lines(change("src/x.py", "// " + call, call, "renamed", old_path="src/x.ts")) == [4]


def test_a_word_in_a_node_test_is_no_skipped_check() -> None:
    line = "['commit', '--no-verify']"
    assert lines(change("test/x.test.ts", "", line, status="added")) == []
    assert lines(change("test/x.test.ts", "", line)) == []
    assert lines(change("src/x.ts", "", line)) == [3]
    for added in ('const msg = "skip: none";', "const msg = 'it.skip(';",
                  'const command = "npm test || true";', "run(); // test.only("):
        assert lines(change("test/x.test.ts", added=added)) == []


@pytest.mark.parametrize("suffix", ["ts", "tsx", "js", "jsx", "mjs", "cjs", "mts", "cts"])
def test_a_commented_or_moved_node_skip_is_ordinary(suffix: str) -> None:
    path = f"test/x.test.{suffix}"
    marker = 'it.skip("example", fn)'
    assert lines(change(path, added="// " + marker)) == []
    assert lines(change(path, added=marker, status="added")) == []
    assert lines(change(path, marker, "  " + marker)) == []
    moved = [change(path, removed=marker), change("test/y.test.ts", added=marker)]
    assert lines(*moved) == []
    assert lines(*moved, change("test/z.test.ts", added=marker)) == [3]


def test_a_skipped_node_test_is_red_line_3() -> None:
    for added in ("it.skip(", "test.only(", "describe.todo(", "{ skip: true }", "suite.only(",
                  'test("example", { todo: true }, fn)', "  only: true,"):
        assert lines(change("test/x.test.ts", "", added)) == [3]


def test_a_budget_raised_or_added_is_red_line_5() -> None:
    assert lines(change("config/budgets.yaml", "monthly_usd: 20", "monthly_usd: 40")) == [5]
    assert lines(change("config/budgets.yaml", "", "  gemini_budget_usd: 15")) == [5]
    assert lines(change("config/budgets.yaml", "monthly_usd: 40", "monthly_usd: 20")) == []


@pytest.mark.parametrize(("path", "red"), [
    ("test/spend.ts", []), ("web/spend.test.tsx", []), ("src/spend.spec.mjs", []),
    ("src/test/spend.ts", [5]), ("src/spend.ts", [5]), ("src/latest.ts", [5]), ("test", [5]),
])
def test_an_amount_in_a_typescript_test_is_no_raised_budget(path: str, red: list[int]) -> None:
    assert lines(change(path, "monthly_usd: 20,", "monthly_usd: 40,")) == red


def test_a_red_line_trailer_always_counts_and_a_bare_one_is_red_line_3() -> None:
    assert rl.declared("fix\n\nRed-line: 1, 3") == {1, 3}
    assert rl.declared("fix\n\nred-line: yes") == {3}
    assert lines(declared={2}) == [2]


@pytest.mark.parametrize(("line", "expected"), [
    ("Merge: owner, red line 1 (three keys for the 2 routers) · Operator: none", {1}),
    ("Merge: Alex red lines 1 and 3 · Operator: apply it on Monday 12-28", {1, 3}),
    ("**Merge:** Alex (the choice is theirs)", {3}),
    ("+ Merge: owner, red line 1", {1}),
    ("2. `Merge:` owner, red line 2", {2}),
    ("Merge:", {3}),
    ("Merge: auto · Operator: none", set()),
    ("Merge: auto after a review, no red line 1 or 3", set()),
    ("Merge: agent, on green checks", set()),
    ("Merge: `auto`, or `owner, red line N (which)` when the change", set()),
    ("Merge pull request #12 from acme/x", set()),
])
def test_a_change_that_says_a_person_merges_it_is_merged_without_one(line: str, expected: set[int]) -> None:
    assert rl.declared(f"feat: x\n\nTracker: N/A\n{line}\n") == expected


def test_policy_reads_ruleset_contexts_and_refuses_unknown_and_repeated_keys(tmp_path: Path) -> None:
    assert POLICY.required_contexts == ["required / merge check"]
    bad = tmp_path / "p.yaml"
    bad.write_text("schema_version: 1\nguard_paths: [x]\n")
    with pytest.raises(ValidationError):
        rl.load_policy(bad)
    # A repeated key would let a later, empty list silently replace the guard code paths.
    bad.write_text("schema_version: 1\nguard_code: [src/hold/]\nguard_code: []\n")
    with pytest.raises(DuplicateKeyError):
        rl.load_policy(bad)


@pytest.mark.parametrize("text", [None, "{", "- not a mapping"])
def test_an_unreadable_or_invalid_policy_file_refuses_rather_than_classifying_with_no_rules(
        tmp_path: Path, text: str | None) -> None:
    policy = tmp_path / "p.yaml"
    if text is not None:
        policy.write_text(text)
    with pytest.raises((OSError, yaml.YAMLError, ValidationError)):
        rl.load_policy(policy)


@pytest.mark.parametrize("ruleset", [
    None,  # the glob matches nothing
    "{",  # unreadable JSON
    "[]",  # not a ruleset
    json.dumps({"rules": [1]}),
    json.dumps({"rules": [{"type": "required_status_checks", "parameters": {}}]}),
    json.dumps({"rules": [{"type": "required_status_checks",
                           "parameters": {"required_status_checks": [{"integration_id": 1}]}}]}),
])
def test_a_configured_ruleset_that_cannot_be_read_refuses_rather_than_dropping_required_checks(
        tmp_path: Path, ruleset: str | None, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "rulesets").mkdir()
    if ruleset is not None:
        (tmp_path / "rulesets" / "main.json").write_text(ruleset)
    policy = tmp_path / "p.yaml"
    policy.write_text("schema_version: 1\nruleset_globs: [rulesets/*.json]\n")
    with pytest.raises(rl.PolicyError):
        rl.load_policy(policy)
    assert cli.main(["classify", "--policy", str(policy), "--repo", REPO, "--root", str(tmp_path), "HEAD"]) == 2
    assert "PolicyError" in capsys.readouterr().err


# ── the Git reader and the console script ─────────────────────────────────────


def _git(root: Path, *args: str) -> str:
    return subprocess.run([*git_command(root), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    pol = tmp_path / "infrastructure" / "iam" / "r" / "p.json"
    pol.parent.mkdir(parents=True)
    pol.write_text(json.dumps(IAM))
    (tmp_path / "logo.png").write_bytes(b"\x89PNG\0\1")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "role")
    pol.write_text(json.dumps(_edited(Resource="*")))
    _git(tmp_path, "commit", "-qam", "widen\n\nRed-line: 1")
    _git(tmp_path, "mv", "logo.png", "icon.png")
    _git(tmp_path, "commit", "-qm", "rename")
    return tmp_path


def test_git_reads_a_commit_as_github_does(clone: Path) -> None:
    found = rl.classify_git(clone, REPO, _git(clone, "rev-parse", "HEAD~1"), POLICY)
    assert {f.rule for f in found} == {"declared", "iam-widening"} and rl.lines_of(found) == [1]
    root = _git(clone, "rev-list", "--max-parents=0", "HEAD")
    assert [c.status for c in rl.git_changes(clone, root)] == ["added", "added"]
    (renamed,) = rl.git_changes(clone, "HEAD")
    assert (renamed.status, renamed.old_path, renamed.path) == ("renamed", "logo.png", "icon.png")
    assert renamed.text("old") is None, "bytes that are no text are unreadable, not a crash"


def _commit(root: Path, message: str, files: dict[str, str]) -> str:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "--allow-empty", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def test_a_repository_policy_is_read_at_the_base_and_no_answer_is_never_an_empty_policy(clone: Path) -> None:
    without = _git(clone, "rev-parse", "HEAD")
    shared = rl.policy_at(clone, without)
    assert {rl.POLICY_FILE, ".github/CODEOWNERS", ".gitleaks"} <= set(shared.guard_code)
    assert "iam/" in shared.template_roots
    held = _commit(clone, "policy", {rl.POLICY_FILE: "schema_version: 1\nguard_code: [gate/]\n"})
    loosened = _commit(clone, "loosen", {rl.POLICY_FILE: "schema_version: 1\n", "gate/a.py": "x = 1\n"})
    policy = rl.policy_at(clone, held)
    assert policy.guard_code == ["gate/", *shared.guard_code]
    assert {f.path for f in rl.classify_change(clone, REPO, held, loosened, policy)} == {"gate/a.py", rl.POLICY_FILE}
    for text in ("schema_version: 2\n", "[", "schema_version: 1\nruleset_globs: [r/*.json]\n"):
        with pytest.raises(rl.PolicyError):
            rl.policy_at(clone, _commit(clone, "bad", {rl.POLICY_FILE: text}))
    with pytest.raises(rl.PolicyError):
        rl.policy_at(clone, "f" * 40)


def test_a_pull_request_is_read_as_one_change_since_it_left_its_base(clone: Path) -> None:
    fork = _git(clone, "rev-parse", "HEAD")
    _git(clone, "checkout", "-q", "-b", "pr")
    _commit(clone, "ignore a check", {"a.py": "import x  # noqa: F401\n"})
    undone = _commit(clone, "no need", {"a.py": "y = 1\n"})
    _git(clone, "checkout", "-q", "--detach", fork)
    main = _commit(clone, "main moved", {"infrastructure/iam/r/q.json": json.dumps(IAM)})
    policy = rl.policy_at(clone, main)
    assert rl.classify_change(clone, REPO, main, undone, policy) == []
    _git(clone, "merge", "-q", "--no-ff", "-m", "test merge", undone)
    merged = _git(clone, "rev-parse", "HEAD")
    assert rl.classify_change(clone, REPO, main, undone, policy, tested=merged) == []
    _git(clone, "checkout", "-q", "pr")
    named = _commit(clone, "say so\n\nRed-line: 4", {})
    assert [f.rule for f in rl.classify_change(clone, REPO, main, named, policy)] == ["declared"]


def test_a_change_that_loosens_the_rules_it_is_judged_by_is_held(
        clone: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = _commit(clone, "policy", {rl.POLICY_FILE: "schema_version: 1\nguard_code: [gate/]\n"})
    harmless = _commit(clone, "text", {"a.py": "x = 1\n"})
    head = _commit(clone, "loosen", {rl.POLICY_FILE: "schema_version: 1\n", "gate/a.py": "x = 1\n"})
    argv = ["change", "--repo", REPO, "--root", str(clone)]
    assert (cli.main([*argv, base, harmless]), capsys.readouterr().out) == (0, "")
    assert cli.main([*argv, base, head]) == 1
    held = capsys.readouterr().out.splitlines()
    assert len(held) == 2 and all(line.startswith("red line 3 [") for line in held)
    assert cli.main([*argv, "f" * 40, head]) == 2


def test_cli_prints_one_row_per_commit_and_exits_by_the_contract(
        clone: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = _git(clone, "rev-list", "--max-parents=0", "HEAD")
    argv = ["classify", "--policy", str(POLICY_FILE), "--repo", REPO, "--root", str(clone)]
    assert cli.main([*argv, "--against", base, f"{base}..HEAD"]) == 1
    rows = [json.loads(ln) for ln in capsys.readouterr().out.splitlines()]
    assert [(r["base"], r["red_lines"]) for r in rows] == [(None, [1]), (None, []), (base, [1])]
    assert {f["rule"] for f in rows[0]["findings"]} == {"declared", "iam-widening"}
    assert set(rows[0]["findings"][0]) == {"line", "path", "rule", "detail", "text"}
    assert cli.main([*argv, "HEAD"]) == 0
    assert cli.main([*argv, "no-such-rev"]) == 2
    assert "could not classify" in capsys.readouterr().err
    assert cli.main(["classify", "--policy", str(clone / "absent.yaml"), "--repo", REPO, "HEAD"]) == 2


_REFERENCE = """\
import json, sys
from importlib.metadata import version
from pathlib import Path
from nousergon_lib import redline as rl

def _findings(mode, found):
    if mode == "structured":  # what `redline classify` itself prints: one object per finding
        return [{"line": f.line, "path": f.path, "rule": f.rule} for f in found]
    if mode == "unparseable-text":
        return ["not a red line finding"]
    if mode == "no-path":
        return [{"line": 1, "rule": "iam-widening"}]
    if mode == "no-rule":
        return [{"line": 1, "path": "infrastructure/iam/r/p.json"}]
    if mode == "non-integer-line":
        return [{"line": "five", "path": "infrastructure/iam/r/p.json", "rule": "iam-widening"}]
    return [f.text() for f in found]

policy = rl.load_policy(Path(sys.argv[1]))
mode, shas = sys.argv[2], sys.argv[3:]
if mode == "crash":
    sys.exit(3)
for i, sha in enumerate(shas if mode != "short" else shas[:-1]):
    found = rl.classify_git(Path.cwd(), "ops", sha, policy)
    lines = [4] if mode == "drift" and i == 0 else rl.lines_of(found)  # one wrong verdict
    print(json.dumps({"sha": sha, "red_lines": lines, "findings": _findings(mode, found)}))
sys.exit(1 if mode == "red" else 0)
"""


def _parity(clone: Path, tmp_path: Path, mode: str, *, head: str = "HEAD", window: str = "2") -> int:
    script = tmp_path / "reference_classifier.py"
    script.write_text(_REFERENCE)
    command = f"{sys.executable} -I {script} {POLICY_FILE} {mode}"
    return cli.main(["parity", "--policy", str(POLICY_FILE), "--repo", REPO, "--root", str(clone),
                     "--base", "HEAD~1", "--head", _git(clone, "rev-parse", head) if head == "HEAD" else head,
                     "--window", window, "--reference-cmd", command])


def test_parity_selects_base_head_and_window_and_a_single_mismatch_turns_it_red(
        clone: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _parity(clone, tmp_path, "agree") == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {
        "commits": 3, "drift": 0, "red": 2,
        "classifier_version": version("nousergon-lib"),
        "policy_loader": "nousergon_lib.redline.policy.load_policy",
    }
    assert _parity(clone, tmp_path, "red") == 0, "the reference's own red-line exit 1 is a verdict, not an error"
    capsys.readouterr()
    assert _parity(clone, tmp_path, "drift") == 1
    *drift, summary = [json.loads(ln) for ln in capsys.readouterr().out.splitlines()]
    assert len(drift) == 1 and summary["drift"] == 1


@pytest.mark.parametrize(("mode", "head", "window"), [
    ("crash", "HEAD", "2"),  # the reference classifier failed
    ("short", "HEAD", "2"),  # it skipped a commit
    ("agree", "HEAD~0", "2"),  # the head is not an exact SHA
    ("agree", "HEAD", "0"),  # an empty window proves nothing about the base
])
def test_parity_that_cannot_compare_every_commit_exits_2(
        clone: Path, tmp_path: Path, mode: str, head: str, window: str) -> None:
    assert _parity(clone, tmp_path, mode, head=head, window=window) == 2


def test_parity_reads_structured_reference_findings_and_refuses_unparseable_ones(
        clone: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A reference that prints one `{line, path, rule}` object per finding agrees; a finding it cannot
    read either as that object or as the `red line N [rule] path: ` text is a refusal, not drift."""
    assert _parity(clone, tmp_path, "structured") == 0
    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert summary["drift"] == 0 and summary["red"] == 2
    for mode in ("unparseable-text", "no-path", "no-rule", "non-integer-line"):
        assert _parity(clone, tmp_path, mode) == 2, mode
        assert capsys.readouterr().err, f"{mode} was refused without saying why"


# ── issues: red lines before any change exists ────────────────────────────────


@pytest.mark.parametrize(("path", "repo", "expected"), [
    ("ci/gate.py", REPO, [3]),
    ("governance/core.md", REPO, [3]),
    (".github/workflows/ci.yml", REPO, [1, 3]),
    ("infrastructure/iam/r/p.json", REPO, [1]),
    ("infrastructure/stack.yaml", REPO, [1]),
    ("infrastructure/bin/apply.py", REPO, [1]),
    ("config/allowlist.yaml", REPO, [3]),
    ("decommission.d/x.yaml", REPO, [4]),
    ("executor/limits.yaml", "trading-repo", [2]),
    ("scripts/check_drift.py", REPO, [3]),
    ("executor/limits.yaml", REPO, []),
    ("src/app.py", REPO, []),
    ("tests/ci/gate.py", REPO, []),
    ("docs/iam.md", REPO, []),
])
def test_an_issue_declaring_a_red_line_path_is_marked_before_a_weaker_drafter_takes_it(
        path: str, repo: str, expected: list[int]) -> None:
    assert rl.lines_of(rl.classify_issue(repo, [path], POLICY)) == expected


@pytest.mark.parametrize(("c", "classes", "lines"), [
    (change("ci/gate.py", added="x = 1"), {"guard-code"}, {3}),
    (change("decommission.d/a.yaml", added="name: a"), {"decommission"}, {4}),
    (change("executor/limits.yaml", added="max_position: 3"), {"trading-config"}, {2}),
    (change("scripts/check_drift.py", removed="    raise SystemExit(1)"), {"check-script"}, {3}),
    (change("config/allowlist.yaml", added="- repo-a"), {"exemption-list"}, {3}),
    (change("infrastructure/role.yaml", added="  Effect: Allow"), {"template"}, {1}),
    (change("infrastructure/check_drift.sh", removed="  exit 1", added="  Effect: Allow"),
     {"template", "check-script"}, {1, 3}),
    (change(".github/workflows/ci.yml", removed="      - run: pytest", added="    permissions:\n      contents: write"),
     {"workflow"}, {1, 3}),
    (change("ops/cloudwatch/alarms/a.json", status="removed"), {"alarm"}, {3}),
    (change("healthchecks/checks.json", status="removed"), {"silence-checks"}, {3}),
    (iam(IAM, _edited(Action=["s3:*"])), {"iam-policy"}, {1}),
], ids=lambda v: v.path if isinstance(v, rl.Change) else "")
def test_both_evaluators_read_every_path_class_and_red_line_of_a_multi_class_path(
        c: rl.Change, classes: set[str], lines: set[int]) -> None:
    """One table, two evaluators: a path is in the same full set of classes whether declared or changed,
    and each red line its change is on was flagged at intake. A class dropped from a path fails here."""
    repo = "trading-repo" if c.path.startswith("executor/") else REPO
    found, matched, _ = diff._actual(c, diff.Scope.of(repo, POLICY, None))  # pyright: ignore[reportPrivateUsage]
    potential = rl.classify_paths(repo, [c.path], POLICY)
    assert matched == {f.rule for f in potential} == classes
    assert set(rl.lines_of(found)) == lines <= set(rl.lines_of(potential))


#: The ops intake's path regex marked 31 of 503 ready issues that the table does not (2026-12-21). The red-line
#: policy contract is the landing path-rule table (``diff.PATH_RULES``) and it holds no rule for any of these
#: kinds, so each is clear by contract; the id gives the count and the rule absence. A policy change that adds
#: a rule for one (for example a file-name-word class) must update its case here deliberately.
@pytest.mark.parametrize("path", [
    pytest.param("scripts/legacy_intake.py", id="20-old-engine-module-no-path-rule-matches-its-root-or-name"),
    pytest.param("tests/test_gate_guards.py", id="2-guard-named-test-guard-code-and-check-script-rules-exclude-tests"),
    pytest.param("policies/change-policy.md", id="2-policy-prose-the-not-graded-rule-skips-docs"),
    pytest.param(".github/dependabot.yml", id="4-github-config-the-workflow-rule-holds-only-workflows"),
    pytest.param("governance/authority.d/retired-guard.yaml", id="1-guard-in-a-data-file-name-no-file-name-word-rule"),
    pytest.param("src/pkg/rss_budget.py", id="2-budget-in-a-file-name-no-file-name-word-rule"),
])
def test_old_intake_regex_hits_that_no_landing_rule_holds_stay_clear(path: str) -> None:
    assert rl.classify_paths(REPO, [path], POLICY) == []


def test_issue_labels_and_text_name_their_red_line_and_ordinary_issues_name_none() -> None:
    def issue(title: str = "", body: str = "", labels: tuple[str, ...] = ()) -> list[int]:
        return rl.lines_of(rl.classify_issue(REPO, ["src/app.py"], POLICY, title=title, body=body, labels=labels))
    assert issue(labels=("lane:red-line-5",)) == [5]
    assert issue(labels=("lane:red-line",)) == [3]
    assert issue(labels=("Area:position-sizing",)) == [2]
    assert issue(body="an irreversible table delete") == [4]
    assert issue(title="tidy", body="delete a stale cache", labels=("area:docs",)) == []


def test_an_issue_topic_that_is_not_a_regular_expression_refuses_the_policy() -> None:
    with pytest.raises(ValidationError):
        rl.RedLinePolicy.model_validate({"schema_version": 1, "issue_text": [{"pattern": "("}]})


@pytest.mark.parametrize(("captured", "expected"), [("5", 5), ("12", 3), ("6", 3), ("0", 3)])
def test_issue_topic_capture_is_limited_to_the_static_line_domain(captured: str, expected: int) -> None:
    policy = rl.RedLinePolicy.model_validate(
        {"schema_version": 1, "issue_labels": [{"pattern": r"red-(?P<line>[0-9]+)", "line": 3}]})
    assert rl.lines_of(rl.classify_issue(REPO, [], policy, labels=[f"red-{captured}"])) == [expected]
def test_parity_refuses_an_installed_version_other_than_the_pin(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["parity", "--policy", str(POLICY_FILE), "--repo", REPO, "--base", "HEAD",
                     "--head", "0" * 40, "--expected-version", "0.0.0",
                     "--reference-cmd", "unused"]) == 2
    assert "expected classifier 0.0.0, installed" in capsys.readouterr().err


# ── words that look like a red line but do nothing ───────────────────────────


@pytest.mark.parametrize(("path", "removed", "added"), [
    # nousergon-lib#910: a name that contains "refused" is not a refuse statement.
    ("src/x/run_check.py", "    refused, unknown, attention, healthy, _ = _judge(m)",
     "    refused, unknown, attention, healthy, standing = _judge(m)"),
    # system-ops#606: an alarm's dimension names the state machine it watches, and grants nothing.
    ("infrastructure/x.tf", "", '  dimensions          = { StateMachineArn = "arn:aws:states:${local.region}:${local.account}:stateMachine:p" }'),
    # system-ops#527: an alarm's description names DeleteObjects, and deletes nothing.
    ("infrastructure/x.tf", "", '  alarm_description   = "Find the principal in CloudTrail (DeleteObject/DeleteObjects, key arcticdb/)."'),
    ("infrastructure/alarms/x.json", "", '  "AlarmDescription": "Fires when the stack arn:aws:cloudformation:x DeleteStack ran",'),
    # nousergon-lib#887: a trigger that refuses TRUNCATE names it as an event, and truncates nothing.
    ("src/x/ledger.py", "", "CREATE OR REPLACE TRIGGER only_added BEFORE UPDATE OR DELETE OR TRUNCATE ON nousergon.moves"),
])
def test_a_word_in_a_name_a_description_or_a_dimension_is_not_a_red_line(path: str, removed: str, added: str) -> None:
    assert lines(change(path, removed, added)) == []


@pytest.mark.parametrize(("path", "removed", "added", "expected"), [
    ("src/x/run_check.py", "        refuse(reason)", "", [3]),
    ("src/x/run_check.py", "        raise SystemExit(1)", "", [3]),
    ("scripts/check_x.sh", '  fail "missing"', "", [3]),
    ("infrastructure/x.tf", "", '      Resource = "arn:aws:s3:::example/*"', [1]),
    ("infrastructure/x.tf", "", '  description = "x"\n  policy = jsonencode({ Effect = "Allow" })', [1]),
    # The Cut fat thread's case: the same ARN is no grant as a dimension, and still one in a policy of the same file.
    ("infrastructure/x.tf", "", '  dimensions = { StateMachineArn = "arn:aws:states:r:1:stateMachine:p" }\n'
     '      Resource = "arn:aws:states:r:1:stateMachine:p"', [1]),
    ("scripts/x.sh", "", "aws s3 rb s3://example --force", [4]),
    ("scripts/x.py", "", 'cur.execute("TRUNCATE TABLE runs")', [4]),
    # A key named like prose that holds a call is code: the delete still counts.
    ("scripts/x.py", "", "failure_reason = s3.delete_objects(Bucket=b, Delete=d)", [4]),
    # A check's call whose name starts with the word still stops the run.
    ("scripts/check_x.py", "    resp.raise_for_status()", "", [3]),
    ("scripts/check_x.py", '    return refused("no scan")', "", [3]),
    # Recording a refusal or a failure is part of the check, and so is setting its flag.
    ("src/x/run_check.py", '        refused.append((key, "read too long ago"))', "", [3]),
    ("scripts/check_x.py", "    failures.append(name)", "", [3]),
    ("scripts/check_x.py", "    failed = True", "", [3]),
    # A shell runs a command substitution inside double quotes, and a workflow's run block runs its lines.
    ("scripts/x.sh", "", 'reason="$(aws s3 rb s3://example --force)"', [4]),
    (".github/workflows/x.yml", "", "          comment: `aws s3 rb s3://example --force`", [4]),
])
def test_the_same_rules_still_catch_a_real_red_line(path: str, removed: str, added: str, expected: list[int]) -> None:
    assert lines(change(path, removed, added)) == expected


BASE_SETTINGS = "a:\n  secrets:\n    APP_KEY: /shop/app/APP_KEY\nb: {memory: 1}\n"


def _named(path: str, old: str, new: str, **policy: Any) -> list[str]:
    c = rl.Change(path, "modified" if old else "added", "@@ -1 +1 @@\n",
                  read=lambda side: (old if side == "old" else new) or None)
    rules = rl.RedLinePolicy(schema_version=1, **policy)
    return [f.detail for f in rl.classify("app", [c], rules) if f.rule == "secret-named" and f.line == 1]


@pytest.mark.parametrize(("path", "old", "new"), [
    ("a.yaml", BASE_SETTINGS, BASE_SETTINGS.replace("{memory: 1}", "{leads: {secrets: {APP_KEY: /shop/app/APP_KEY}}}")),
    ("a.yaml", BASE_SETTINGS, BASE_SETTINGS + "    x: 1\nup: {eu: {address: https://eu.example/v1, key: /shop/llm/EU_API_KEY}}\n"),
    ("a.yaml", BASE_SETTINGS, BASE_SETTINGS.replace("/shop/app/APP_KEY", "/shop/admin/APP_KEY")),
    ("a.yaml", BASE_SETTINGS, BASE_SETTINGS + "job: {dsn_parameter: /shop/db/reader}\n"),
    ("a.yaml", BASE_SETTINGS, BASE_SETTINGS + "deploy: {credentials: {ssm_prefix: /shop/writer/}}\n"),
    ("a.yaml", BASE_SETTINGS, BASE_SETTINGS + "router: {credential_secret: CONSUMER_SHOP}\n"),
    ("a.yaml", BASE_SETTINGS, BASE_SETTINGS + "run: {key_env: {ROUTER_KEY: CONSUMER_SHOP}}\n"),
    ("a.yaml", BASE_SETTINGS, BASE_SETTINGS + "c: {secrets: [SLACK_TOKEN]}\n"),
    ("a.yaml", "x: {ssm_prefix: /app/reader/}\n", "x: {ssm_prefix: /app/writer/}\n"),
    ("a.yaml", BASE_SETTINGS, BASE_SETTINGS + "key: /data/shop/API_KEY\n"),
    ("a.yaml", "", BASE_SETTINGS),
    ("a.yaml", "a: {{ x }}\n", "a: {{ x }}\nkey: /shop/app/APP_KEY\n"),
    ("s.json", '{"parameters": {}}', '{"parameters": {"DB": "/shop/db/url"}}'),
    ("s.toml", 'a = 1\n', 'a = 1\n[secrets]\nAPP_KEY = "/shop/app/APP_KEY"\n'),
    ("a.yaml", "a: 1\n---\nb: !x 1\n", "a: 1\n---\nb: !x 1\nc: {secrets: [SLACK_TOKEN]}\n"),
    ("a.yaml", "readers:\n- {name: x, parameter: /shop/app/K}\n", "readers:\n- {name: x, parameter: /shop/app/K}\n- {name: y, parameter: /shop/app/K}\n"),
    ("app/.env", "A=1\n", "A=1\nFLEX=/shop/flex_token\n"),
    ("u/a.service", "[Service]\n", "[Service]\nExecStart=/opt/run $SECRETS -- /opt/app\n"),
    ("u/a.service", "[Service]\n", "[Service]\nEnvironment=ROUTER_CREDENTIAL_SECRET=CONSUMER_SHOP\n"),
    ("u/a.service", "[Service]\nExecStart=/bin/sh -c 'x \"$u\"'\n", "[Service]\nExecStart=/bin/sh -c 'x \"$u\" \"$(cat DNS_TOKEN)\"'\n"),
    ("tmpfiles.conf", "d /etc/app\n", "d /etc/app\nL+ /etc/app/db - - - - /run/box-secrets/db\n"),
    ("app.conf", "A=1\n", "A=1\nSECRETS=TOKEN=/shop/flex_token ID=/shop/flex_id\n"),
    ("u/a.service", "[Service]\n", "[Service]\nLoadCredential=token:/run/box/TOKEN\n"),
    ("u/a.service", "[Service]\n", "[Service]\nEnvironmentFile=/etc/monitors/env\n"),
    ("u/a.service", "[Service]\n", "[Service]\nExecStart=/bin/sh -c 'K=$(aws ssm get-parameter --name /shop/api_key) run'\n"),
])
def test_a_service_is_given_a_secret_without_the_owner(path: str, old: str, new: str) -> None:
    assert _named(path, old, new)


@pytest.mark.parametrize(("path", "old", "new"), [
    ("a.yaml", BASE_SETTINGS, "# reads /shop/app/OTHER_KEY\n" + BASE_SETTINGS.replace("memory: 1", "memory: 2")),
    ("a.yaml", BASE_SETTINGS, "b: {memory: 1}\na: {secrets: {APP_KEY: /shop/app/APP_KEY}}\n"),
    ("a.yaml", BASE_SETTINGS, "b: {memory: 1}\n"),
    ("a.yaml", BASE_SETTINGS, BASE_SETTINGS + "log: /var/log/app.log\nurl: https://x.example/a/APP_KEY\ntokens_in: 5\nkey: name\n"),
    ("a.yaml", "a: 1\n", "sort_key: PRICE_DATE\ntoken_metric: TOTAL_TOKENS\ns3: {key: DAILY}\ndescription: GET /oauth/v1/token\n"),
    ("a.yaml", "name: x\nsecrets: {A: /shop/a}\n", "name: y\nsecrets: {A: /shop/a}\n"),
    ("nginx.conf", "server {}\n", "server {\n  location /oauth/v1/token { return 404; }\n}\n"),
    ("u/a.service", "[Service]\n", "[Service]\nEnvironment=MAX_TOKENS=4000\nEnvironment=MODE=FAST\nRestart=on-failure\n"),
    ("u/a.service", "[Service]\n", "[Service]\nEnvironmentFile=/opt/a/current/config/a.conf\nExecStart=/opt/a/run\n"),
])
def test_a_settings_change_that_gives_no_secret_is_held(path: str, old: str, new: str) -> None:
    assert _named(path, old, new) == []


@pytest.mark.parametrize(("path", "new"), [
    ("u/a.service", "[Service]\nSetCredential=pin:hunter2\n"),
    ("u/a.service", "[Service]\nEnvironment=API_TOKEN=hunter2\n"),
    ("a.yaml", "secrets: [hunter2]\n"),
    ("a.yaml", "secrets: [HUNTER2]\n"),
    ("a.yaml", "steps: [{name: read /hunter2/API_KEY, run: x}, {name: hunter2, key: /shop/API_KEY}]\n"),
    ("a.yaml", "secrets: {PIN: /hunter2/x}\n"),
    ("a.yaml", "secrets: {HUNTER2: PIN}\n"),
    ("a.conf", "API_KEY=/hunter2/API_KEY\n"),
    ("a.yaml", "secrets: {PIN: hunter2}\n"),
])
def test_a_secret_written_into_a_file_is_shown_by_the_check(path: str, new: str) -> None:
    assert (found := _named(path, "", new)) and "hunter2" not in " ".join(found).lower()


def test_a_list_of_names_that_the_policy_knows_gives_no_secret() -> None:
    new = "tracked: [/shop/app/APP_KEY]\n"
    assert _named("lists/a.yaml", "tracked: []\n", new) and not _named("lists/a.yaml", "tracked: []\n", new, secret_lists=["lists/a.yaml"])


def test_a_settings_file_that_moves_to_another_service_brings_its_secrets_unseen() -> None:
    def rules(to: str) -> list[str]:
        moved = rl.Change(to, "renamed", "", old_path="a/x.yaml", read=lambda side: BASE_SETTINGS)
        return [f.rule for f in rl.classify("app", [moved], rl.RedLinePolicy(schema_version=1))]
    assert rules("b/x.yaml") == ["secret-named"] and rules("a/y.yaml") == []
