"""A missing or incomplete scan cannot authorize publication."""

import json
import subprocess

import pytest

from nousergon_lib import issue_rules


@pytest.fixture
def names(tmp_path, monkeypatch):
    path = tmp_path / "names"
    path.write_text("example")
    monkeypatch.setenv("AGENT_PR_PRIVATE_NAMES", str(path))
    return path


@pytest.mark.parametrize("contents", [None, "", "valid\n\n", "valid\n["])
def test_an_unreadable_or_invalid_names_file_blocks_publication(names, contents):
    if contents is None:
        names.unlink()
    else:
        names.write_text(contents)
    with pytest.raises(issue_rules.Stopped) as caught:
        issue_rules.check_text("text")
    assert (caught.value.outcome, caught.value.reason) == ("failed", "scan_unavailable")


@pytest.mark.parametrize("answer", [
    FileNotFoundError(), subprocess.TimeoutExpired("gitleaks", 20), (1, "[]"), (0, "{}"), (2, "bad"),
    (2, "[]"), (2, "[{}]"), (2, '[{"RuleID":"rule","StartLine":true}]'),
    (2, '[{"RuleID":"private-reference","StartLine":2}]'),
])
def test_no_scanner_answer_is_not_clean(names, monkeypatch, answer):
    def scan(command, **kwargs):
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(command, *answer)

    monkeypatch.setattr(subprocess, "run", scan)
    with pytest.raises(issue_rules.Stopped) as caught:
        issue_rules.check_text("text")
    assert (caught.value.outcome, caught.value.reason) == ("failed", "scan_unavailable")


def test_both_scans_and_the_names_file_contribute_only_rule_and_line(names, monkeypatch):
    calls = []

    def scan(command, **kwargs):
        calls.append(command)
        assert kwargs["timeout"] == 20 and kwargs["input"] == "secret\nexample\n"
        if len(calls) == 1:
            assert kwargs["env"]["GITLEAKS_CONFIG_TOML"] == "extend.useDefault = true"
            rule = "generic-api-key"
        else:
            assert command[command.index("--config") + 1].endswith("/publication.toml")
            rule = "account-number"
        report = [{"RuleID": rule, "StartLine": 1, "Secret": "secret"}]
        return subprocess.CompletedProcess(command, 2, json.dumps(report))

    monkeypatch.setattr(subprocess, "run", scan)
    with pytest.raises(issue_rules.Stopped) as caught:
        issue_rules.check_text("secret\nexample")
    assert caught.value.fields == {"found": ["generic-api-key in line 1", "account-number in line 1", "private-name in line 2"]}


def test_empty_text_needs_no_scanner_configuration(monkeypatch):
    monkeypatch.delenv("AGENT_PR_PRIVATE_NAMES", raising=False)
    issue_rules.check_text("")


def test_a_timeout_on_the_second_scan_withholds_partial_results(names, monkeypatch):
    def scan(command, **kwargs):
        if "--config" in command:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return subprocess.CompletedProcess(command, 2, '[{"RuleID":"generic-api-key","StartLine":1}]')

    monkeypatch.setattr(subprocess, "run", scan)
    with pytest.raises(issue_rules.Stopped) as caught:
        issue_rules.check_text("secret")
    assert (caught.value.outcome, caught.value.reason, caught.value.fields) == ("failed", "scan_unavailable", {})


STEP = "Your step: Choose the prices."
END = "Closes-when: issue-closed:acme/app#7"


@pytest.mark.parametrize(("body", "issue", "reason"), [
    (None, True, "ask_step_missing"),
    (f"<!-- {STEP} -->\n{END}", True, "ask_step_missing"),
    (f"Your step: {'x' * 301}\n{END}", True, "ask_step_too_long"),
    (f"Your step: {'x' * 301}", False, "ask_step_too_long"),
    (STEP, True, "ask_end_missing"),
    (f"{STEP}\nCloses-when: private words", True, "ask_end_missing"),
    (f"{STEP}\n{END}\n{END}", True, "ask_end_missing"),
])
def test_an_ask_reaches_the_owner_without_its_step_or_its_end(body, issue, reason):
    with pytest.raises(issue_rules.Stopped) as caught:
        issue_rules.check_ask(body, issue=issue)
    assert (caught.value.outcome, caught.value.reason) == ("refused", reason)
    assert "private" not in str(caught.value.fields)
    assert ("300" in str(caught.value.fields["needs"])) is (reason == "ask_step_too_long")


@pytest.mark.parametrize(("body", "issue"), [(f"{STEP}\r\n{END}\r\n", True), (STEP, False), (f"Your step: {'x' * 300}\n{END}", True)])
def test_a_complete_ask_is_refused(body, issue):
    issue_rules.check_ask(body, issue=issue)
