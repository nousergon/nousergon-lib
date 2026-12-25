"""What must not go wrong between a session and the function that opens and merges for it."""

from __future__ import annotations

import base64
import io
import json
from types import SimpleNamespace

import boto3
import pytest
from pydantic import ValidationError

from nousergon_lib import agent_pr, agent_pr_lambda

MERGE = {"action": "merge", "repo": "app", "pull": 7, "head": "a" * 40}
OPEN = {"action": "open", "repo": "app", "head": "fix", "title": "Fix it", "body": "Why.\n", "draft": True}
CONTEXT = SimpleNamespace(aws_request_id="request-1", client_context=None)


@pytest.fixture
def asked(monkeypatch):
    """Runs the handler; ``asked.argv`` is what the real command was given, ``asked.last`` what it answers."""
    monkeypatch.setenv("AGENT_PR_CONFIG", "app.yaml")
    monkeypatch.setenv("GITHUB_RUN_ID", "")
    seen = SimpleNamespace(last={"outcome": "ok", "step": "merge"})

    def main(argv):
        seen.args = agent_pr._arguments(argv)
        seen.body = open(seen.args.body_file).read() if argv[0] == "open" else None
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
    context = SimpleNamespace(aws_request_id="request-2", client_context=sent and SimpleNamespace(**sent))
    agent_pr_lambda.handler(MERGE, context)
    assert agent_pr.Log().run == {"component": "agent-pr", "run_id": "request-2", "actor": logged}


def test_a_value_cannot_become_another_option(asked):
    agent_pr_lambda.handler({**OPEN, "head": "--config=other.yaml", "title": "--draft"}, CONTEXT)
    assert (asked.args.config, asked.args.head, asked.args.title) == ("app.yaml", "--config=other.yaml", "--draft")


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
    assert as_role == ["arn:aws:iam::123:role/asker" if role else None]
