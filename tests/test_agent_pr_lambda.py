"""What must not go wrong between a session and the function that opens and merges for it."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
from pydantic import ValidationError

from nousergon_lib import agent_pr, agent_pr_lambda

MERGE = {"action": "merge", "repo": "app", "pull": 7, "head": "a" * 40}
OPEN = {"action": "open", "repo": "app", "head": "fix", "title": "Fix it", "body": "Why.\n", "draft": True}
PUSH = {"action": "push", "repo": "app", "head": "claude/fix", "bundle": base64.b64encode(b"\x00commits").decode()}
REVIEW = {"action": "review", "repo": "app", "pull": 7, "head": "a" * 40, "verdict": "FAIL", "reviewer": "openai",
          "writer": "anthropic", "body": "Why.\n"}
CONTEXT = SimpleNamespace(aws_request_id="request-1", client_context=None, invoked_function_arn="arn:aws:lambda:r:1:function:ask")


@pytest.fixture
def asked(monkeypatch):
    """Runs the handler; ``asked.argv`` is what the real command was given, ``asked.last`` what it answers."""
    monkeypatch.setenv("AGENT_PR_CONFIG", "app.yaml")
    monkeypatch.setenv("GITHUB_RUN_ID", "")
    seen = SimpleNamespace(last={"outcome": "ok", "step": "merge"})

    def main(argv):
        seen.args = agent_pr._arguments(argv)
        seen.body = (Path(seen.args.body_file).read_text() if getattr(seen.args, "body_file", None)
                     else Path(seen.args.bundle).read_bytes() if argv[0] == "push" else None)
        print('{"step": "token", "outcome": "ok"}')
        print(json.dumps(seen.last))
        return 0

    monkeypatch.setattr(agent_pr, "main", main)
    return seen


def test_the_request_reaches_the_command_whole(asked):
    assert agent_pr_lambda.handler(MERGE, CONTEXT) == asked.last
    assert (asked.args.command, asked.args.repo, asked.args.pull, asked.args.head) == ("merge", "app", 7, "a" * 40)
    agent_pr_lambda.handler(OPEN, CONTEXT)
    assert (asked.args.head, asked.args.title, asked.body, asked.args.draft) == ("fix", "Fix it", "Why.\n", True)
    agent_pr_lambda.handler(PUSH, CONTEXT)
    assert (asked.args.command, asked.args.head, asked.body) == ("push", "claude/fix", b"\x00commits")
    agent_pr_lambda.handler(REVIEW, CONTEXT)
    assert (asked.args.pull, asked.args.head, asked.args.verdict, asked.args.reviewer, asked.args.writer, asked.body) == (
        7, "a" * 40, "FAIL", "openai", ["anthropic"], "Why.\n")
    agent_pr_lambda.handler({**REVIEW, "writer": ["anthropic", "deepseek"]}, CONTEXT)
    assert asked.args.writer == ["anthropic", "deepseek"]


@pytest.mark.parametrize("event", [{**MERGE, "config": "other.yaml"}, {**MERGE, "action": "request"}, {"action": "merge"}, {}])
def test_an_event_that_is_no_request_reaches_nothing(asked, event):
    with pytest.raises(ValidationError):
        agent_pr_lambda.handler(event, CONTEXT)
    assert not hasattr(asked, "args")


@pytest.mark.parametrize(
    ("sent", "logged"), [(None, "unnamed"), ({"custom": None}, "unnamed"), ({"custom": {"asked_by": "cse_1"}}, "cse_1")]
)
def test_every_log_line_can_name_who_asked(asked, monkeypatch, sent, logged):
    monkeypatch.setenv("GITHUB_ACTOR", "the asker before")
    context = SimpleNamespace(**{**vars(CONTEXT), "aws_request_id": "request-2", "client_context": sent and SimpleNamespace(**sent)})
    agent_pr_lambda.handler(MERGE, context)
    assert agent_pr.Log().run == {"component": "agent-pr", "run_id": "request-2", "actor": logged}


def test_a_value_cannot_become_another_option(asked):
    agent_pr_lambda.handler({**OPEN, "head": "--config=other.yaml", "title": "--draft"}, CONTEXT)
    assert (asked.args.config, asked.args.head, asked.args.title) == ("app.yaml", "--config=other.yaml", "--draft")


def test_a_caller_of_the_merging_function_or_a_lead_starts_a_pass_over_the_approvals(asked, monkeypatch):
    passed = {"outcome": "ok", "step": "approvals"}
    monkeypatch.setattr(agent_pr_lambda.owner_approval, "confirm", lambda: passed)
    assert agent_pr_lambda.handler({"action": "approvals"}, CONTEXT) == passed
    monkeypatch.setenv("AGENT_PR_ALIASES", '{"$LATEST": {"commands": ["push", "open", "merge"]}}')
    assert agent_pr_lambda.handler({"action": "approvals"}, CONTEXT)["reason"] == "not_for_this_caller"


@pytest.mark.parametrize(("alias", "answered"), [("leads", ["push", "open"]), ("other", []), ("$LATEST", ["push", "open", "merge"])])
def test_a_caller_that_may_only_push_and_open_merges(asked, monkeypatch, alias, answered):
    monkeypatch.setenv("AGENT_PR_ALIASES", '{"leads": {"commands": ["push", "open"], "branches": ["claude/", "fix"]}}')
    context = SimpleNamespace(**{**vars(CONTEXT), "invoked_function_arn": f"{CONTEXT.invoked_function_arn}:{alias}"})
    said = {event["action"]: agent_pr_lambda.handler(event, context) for event in (PUSH, OPEN, MERGE)}
    assert [action for action, last in said.items() if last["outcome"] == "ok"] == answered
    assert all(last == asked.last or last["reason"] == "not_for_this_caller" for last in said.values())


def test_a_session_writes_under_the_name_of_another_model_family(asked, monkeypatch):
    monkeypatch.setenv("AGENT_PR_ALIASES", '{"$LATEST": {"commands": ["push", "open", "merge"], "branches": ["claude/"]}}')
    assert agent_pr_lambda.handler({**PUSH, "head": "claude/fix"}, CONTEXT)["outcome"] == "ok"
    assert agent_pr_lambda.handler({**PUSH, "head": "codex/fix"}, CONTEXT)["reason"] == "not_for_this_caller"
    assert agent_pr_lambda.handler(MERGE, CONTEXT)["outcome"] == "ok"


@pytest.mark.parametrize("event", ["push", "open"])
def test_a_lead_writes_the_branch_of_another_agent(asked, monkeypatch, event):
    monkeypatch.setenv("AGENT_PR_ALIASES", '{"leads": {"commands": ["push", "open"], "branches": ["claude/lead-"]}}')
    context = SimpleNamespace(**{**vars(CONTEXT), "invoked_function_arn": f"{CONTEXT.invoked_function_arn}:leads"})
    sent = {"push": PUSH, "open": OPEN}[event]
    assert agent_pr_lambda.handler({**sent, "head": "claude/lead-1/fix"}, context)["outcome"] == "ok"
    assert agent_pr_lambda.handler({**sent, "head": "claude/session"}, context)["reason"] == "not_for_this_caller"


@pytest.mark.parametrize(
    ("last", "alarms"),
    [
        ({"outcome": "refused", "reason": "red_line_needs_a_person", "red_lines": [3]}, False),
        ({"outcome": "failed", "reason": "github_http_502"}, False),
        ({"outcome": "failed", "reason": "secret_unavailable", "status": None}, True),
        ({"outcome": "failed", "reason": "unexpected_KeyError"}, True),
    ],
)
def test_only_a_fault_of_the_function_itself_fails_the_call(asked, last, alarms):
    asked.last = last
    if alarms:
        with pytest.raises(RuntimeError, match=last["reason"]):
            agent_pr_lambda.handler(MERGE, CONTEXT)
    else:
        assert agent_pr_lambda.handler(MERGE, CONTEXT) == last


@pytest.mark.parametrize(
    ("answer", "code", "printed"),
    [
        ({"Payload": {"outcome": "ok", "step": "merge"}}, 0, {"outcome": "ok", "step": "merge"}),
        ({"Payload": {"outcome": "refused", "reason": "draft"}}, 1, {"outcome": "refused", "reason": "draft"}),
        ({"Payload": {"errorMessage": "mint"}, "FunctionError": "Unhandled"}, 1, {"outcome": "failed", "reason": "mint"}),
    ],
)
@pytest.mark.parametrize("role", ["asker", None])
def test_a_caller_hears_how_it_ended(monkeypatch, capsys, tmp_path, answer, code, printed, role):
    calls = []

    def invoke(**request):
        calls.append(request)
        return {**answer, "Payload": io.BytesIO(json.dumps(answer["Payload"]).encode())}

    lent = {"AccessKeyId": "id", "SecretAccessKey": "secret", "SessionToken": "token"}
    sts = SimpleNamespace(get_caller_identity=lambda: {"Account": "123"},
                          assume_role=lambda **request: {"Credentials": {**lent, "SessionToken": request["RoleArn"]}})
    as_role = []

    def client(service, **settings):
        if service == "sts":
            return sts
        as_role.append(settings["aws_session_token"])
        return SimpleNamespace(invoke=invoke)

    monkeypatch.setattr(boto3, "client", client)
    monkeypatch.delenv("AGENT_PR_ASKED_BY", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_REMOTE_SESSION_ID", "cse_1")
    (tmp_path / "body.md").write_text("Why.\n")
    where = ["--function=ask", "--region=here", *([f"--role={role}"] if role else [])]
    opening = ["open", "--repo=app", "--head=fix", "--title=Fix it", f"--body-file={tmp_path}/body.md", "--draft"]
    assert agent_pr_lambda.main([*where, *opening]) == code
    assert json.loads(capsys.readouterr().out) == printed
    assert [(call["FunctionName"], json.loads(call["Payload"])) for call in calls] == [("ask", OPEN)]
    assert json.loads(base64.b64decode(calls[0]["ClientContext"])) == {"custom": {"asked_by": "cse_1"}}
    (tmp_path / "sent").write_bytes(b"\x00commits")
    assert agent_pr_lambda.main([*where, "push", "--repo=app", "--head=claude/fix", f"--bundle={tmp_path}/sent"]) == code
    assert json.loads(calls[1]["Payload"]) == PUSH
    review = ["review", "--repo=app", f"--head={REVIEW['head']}", f"--pull={REVIEW['pull']}", f"--verdict={REVIEW['verdict']}",
              f"--reviewer={REVIEW['reviewer']}", f"--body-file={tmp_path}/body.md", "--writer=anthropic"]
    assert agent_pr_lambda.main([*where, *review]) == code
    assert json.loads(calls[2]["Payload"]) == REVIEW, "a function of an earlier release takes only this form"
    _ = agent_pr_lambda.main([*where, *review, "--writer=deepseek"])
    assert json.loads(calls[3]["Payload"]) == {**REVIEW, "writer": ["anthropic", "deepseek"]}
    del as_role[1:]
    assert as_role == ["arn:aws:iam::123:role/asker" if role else None]


@pytest.mark.parametrize(("action", "options", "fields"), [
    ("issue-create", ["--title=Fix", "--label=bug", "--label=task"], {"title": "Fix", "labels": ["bug", "task"], "body": "Why."}),
    ("issue-edit", ["--number=7", "--label-add=bug", "--label-remove=task"],
     {"number": 7, "labels_add": ["bug"], "labels_remove": ["task"]}),
    ("issue-create", ["--title=Fix", "--milestone=Week", "--parent=acme/plans#8"],
     {"title": "Fix", "body": "Why.", "labels": [], "milestone": "Week", "parent": "acme/plans#8"}),
    ("issue-edit", ["--number=7", "--milestone=", "--parent=acme/plans#8"],
     {"number": 7, "labels_add": [], "labels_remove": [], "milestone": "", "parent": "acme/plans#8"}),
    ("issue-edit", ["--number=7", "--state=closed", "--reason=not_planned"],
     {"number": 7, "labels_add": [], "labels_remove": [], "state": "closed", "reason": "not_planned", "body": "Why."}),
    ("issue-edit", ["--number=7", "--state=open"], {"number": 7, "labels_add": [], "labels_remove": [], "state": "open"}),
    ("issue-blocked-by", ["--number=7", "--by=8", "--by-repo=plans"], {"number": 7, "by": 8, "by_repo": "plans"}),
    ("issue-comment", ["--number=7"], {"number": 7, "body": "Why."}),
    ("issue-blocked-by", ["--number=7", "--by=8"], {"number": 7, "by": 8}),
])
def test_only_an_explicit_grant_lets_an_issue_command_through(asked, monkeypatch, tmp_path, action, options, fields):
    event = {"action": action, "repo": "app", **fields}
    context = SimpleNamespace(**{**vars(CONTEXT), "invoked_function_arn": f"{CONTEXT.invoked_function_arn}:leads"})
    monkeypatch.setenv("AGENT_PR_ALIASES", '{"leads": {"commands": ["open"], "branches": ["fix"]}}')
    for caller in (CONTEXT, context):
        refused = agent_pr_lambda.handler(event, caller)
        assert (refused["reason"], refused["number"]) == ("not_for_this_caller", fields.get("number"))
    assert not hasattr(asked, "args")

    def ask(function, region, role, asked_by, request):
        assert request == event
        return agent_pr_lambda.handler(request, context)

    monkeypatch.setattr(agent_pr_lambda, "ask", ask)
    monkeypatch.setenv("AGENT_PR_ALIASES", json.dumps({"leads": {"commands": [action]}}))
    if "body" in fields:
        (tmp_path / "body.md").write_text(fields["body"])
        options = [*options, f"--body-file={tmp_path}/body.md"]
    assert agent_pr_lambda.main(["--function=ask:leads", "--region=here", action, "--repo=app", *options]) == 0
    assert (asked.args.command, asked.args.repo) == (action, "app")
    for name, value in fields.items():
        assert (asked.body if name == "body" else getattr(asked.args, name)) == value


@pytest.mark.parametrize("field", ["state", "reason"])
def test_issue_edit_validation_does_not_echo_malformed_values(asked, field):
    event = {"action": "issue-edit", "repo": "app", "number": 7, field: ["private"]}
    with pytest.raises(ValidationError) as caught:
        agent_pr_lambda.handler(event, CONTEXT)
    assert "private" not in str(caught.value)
    assert not hasattr(asked, "args")
