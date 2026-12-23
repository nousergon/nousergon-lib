"""Failures of the SF recovery request path that would reach production, one test each."""

from __future__ import annotations

import fnmatch
import io
import json
from datetime import datetime, timezone

import pytest

from nousergon_lib import sf_recovery as sfr

ACCT, REGION = "123456789012", "us-east-1"
SM = "ne-example-pipeline"
SM_ARN = f"arn:aws:states:{REGION}:{ACCT}:stateMachine:{SM}"
FAILED = f"arn:aws:states:{REGION}:{ACCT}:execution:{SM}:run-1"
NOW = datetime(2026, 12, 23, 23, 0, tzinfo=timezone.utc)
CLOSED = {"verdict": "proceed", "is_market_hours": False, "reason": "after-close", "now_et": "2026-12-23T18:00:00"}
ENV = {
    "ACCOUNT_ID": ACCT,
    "AWS_REGION": REGION,
    "ALLOWED_STATE_MACHINE_PREFIXES": "ne-,alpha-engine-",
    "RECOVERY_BUCKET": "bucket",
    "DECISION_PREFIX": "ops/sf-recovery/decisions/",
    "ALERT_TOPIC_ARN": f"arn:aws:sns:{REGION}:{ACCT}:alerts",
    "MARKET_GATE_FUNCTION": "gate:live",
    "GITHUB_PAT_SSM_PARAM": "/pat",
    "DRILL_STATE_MACHINE": SM,
}
CFG = sfr.Settings.from_env(ENV)


class Fake:
    """All five clients; `calls` keeps their order."""

    def __init__(self, gate: object = CLOSED, fail_put: bool = False) -> None:
        self.calls: list[str] = []
        self.gate = gate
        self.fail_put = fail_put
        self.puts: dict[str, dict[str, object]] = {}
        self.sent: list[str] = []

    def describe_execution(self, *, executionArn: str) -> dict[str, object]:
        return {
            "status": "FAILED",
            "stateMachineArn": SM_ARN,
            "startDate": datetime(2026, 12, 23, 22, 0, tzinfo=timezone.utc),
            "input": json.dumps({"run_date": "2026-12-23"}),
        }

    def list_executions(self, **_: object) -> dict[str, object]:
        return {"executions": []}

    def start_execution(self, *, stateMachineArn: str, name: str, input: str) -> dict[str, object]:
        self.calls.append(f"start {stateMachineArn} {name}")
        return {"executionArn": f"{stateMachineArn.replace('stateMachine', 'execution')}:{name}"}

    def get_object(self, **_: object) -> dict[str, object]:
        raise AssertionError("no marker read on a FAILED run")

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:
        if self.fail_put:
            raise RuntimeError("AccessDenied")
        self.calls.append(f"put {Key}")
        self.puts[Key] = json.loads(Body)

    def get_parameter(self, **_: object) -> dict[str, object]:
        return {"Parameter": {"Value": "token"}}

    def publish(self, *, TopicArn: str, Subject: str, Message: str) -> None:
        self.calls.append("publish")
        self.sent.append(Subject)

    def invoke(self, *, FunctionName: str, Payload: bytes) -> dict[str, object]:
        if isinstance(self.gate, Exception):
            raise self.gate
        return {"Payload": io.BytesIO(json.dumps(self.gate).encode())}


def merged(path: str) -> dict[str, object]:
    if path == "repos/nousergon/nousergon-data":  # the drill's read
        return {"full_name": "nousergon/nousergon-data"}
    assert path == "repos/nousergon/nousergon-data/pulls/2130"
    return {"merged": True, "base": {"ref": "main"}}


def request(**over: object) -> dict[str, object]:
    req: dict[str, object] = {
        "state_machine": SM,
        "failed_execution_arn": FAILED,
        "fix_ref": "https://github.com/nousergon/nousergon-data/pull/2130",
        "input": {"run_date": "2026-12-23"},
    }
    return {**req, **over}


def go(fake: Fake, event: dict[str, object]) -> dict[str, object]:
    clients = sfr.Clients(sfn=fake, s3=fake, ssm=fake, sns=fake, lam=fake)
    return sfr.run(event, CFG, clients, NOW, gh_get=merged)


def started(fake: Fake) -> list[str]:
    return [c for c in fake.calls if c.startswith("start")]


def test_accepted_request_records_then_starts_the_deployed_definition_once() -> None:
    fake = Fake()
    out = go(fake, request())
    assert out["verdict"] == sfr.ACCEPTED, out["reasons"]
    assert [c.split()[0] for c in fake.calls] == ["put", "start", "put", "publish"]
    assert started(fake) == [f"start {SM_ARN} {out['execution_name']}"]
    assert out["execution_name"] == go(Fake(), request())["execution_name"]  # a re-sent request gets the same name


@pytest.mark.parametrize(
    "state_machine",
    ["other-pipeline", f"{SM_ARN}:live", f"arn:aws:states:{REGION}:999999999999:stateMachine:{SM}"],
    ids=["outside-prefixes", "qualified-arn", "other-account"],
)
def test_state_machine_outside_the_allowed_pattern_is_refused_and_nothing_starts(state_machine: str) -> None:
    fake = Fake()
    out = go(fake, request(state_machine=state_machine))
    assert out["verdict"] == sfr.REFUSED
    assert any("outside the allowed pattern" in str(r) for r in out["reasons"])
    assert started(fake) == []
    assert fake.sent == [f"SF recovery REFUSED: {state_machine.rsplit(':', 1)[-1]}"]


@pytest.mark.parametrize(
    "gate",
    [
        {"verdict": "halt", "is_market_hours": True, "reason": "regular-session", "now_et": "2026-12-23T10:00:00"},
        {"verdict": "proceed", "is_market_hours": False, "reason": "pre-open", "now_et": "2026-12-23T08:15:00"},
        {"unexpected": "shape"},
        TimeoutError("gate did not answer"),
    ],
    ids=["in-session", "pre-session-window", "unreadable-answer", "gate-down"],
)
def test_request_the_market_gate_does_not_clear_is_refused(gate: object) -> None:
    fake = Fake(gate=gate)
    out = go(fake, request())
    assert out["verdict"] == sfr.REFUSED
    assert started(fake) == []


def test_failed_decision_record_write_raises_and_starts_nothing() -> None:
    fake = Fake(fail_put=True)
    with pytest.raises(RuntimeError, match="AccessDenied"):
        go(fake, request())
    assert started(fake) == []


def test_eventbridge_event_is_refused_not_retried() -> None:
    fake = Fake()
    out = go(fake, request(source="aws.states", **{"detail-type": "Step Functions Execution Status Change"}))
    assert out["verdict"] == sfr.REFUSED
    assert started(fake) == []


def test_drill_key_starts_records_and_alerts_nothing() -> None:
    fake = Fake()
    out = go(fake, request(drill=True))
    assert out["drill"] is True and out["ok"] is True
    assert fake.calls == []


@pytest.mark.parametrize(
    "name", [SM, "alpha-engine-example", "ne-", "nebula-x", "x-ne-y", f"{SM}:live", "alpha-enginex"]
)
def test_code_admits_no_state_machine_the_iam_grant_built_from_the_same_prefixes_denies(name: str) -> None:
    """system-ops builds the grant as stateMachine:<prefix>* from the list it also passes here."""
    arn = CFG.sm_arn(name)
    iam = any(fnmatch.fnmatchcase(arn, f"arn:aws:states:{REGION}:{ACCT}:stateMachine:{p}*") for p in CFG.prefixes)
    assert not CFG.allowed(arn) or iam


@pytest.mark.parametrize("missing", sorted(ENV))
def test_missing_deployment_setting_fails_before_any_call(missing: str) -> None:
    with pytest.raises(RuntimeError, match=missing):
        sfr.Settings.from_env({k: v for k, v in ENV.items() if k != missing})
