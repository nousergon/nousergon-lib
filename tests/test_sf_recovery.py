"""Failures of the SF recovery request path that would reach production, one test each."""

from __future__ import annotations

import fnmatch
import io
import json
import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import cast

import pytest

from nousergon_lib import sf_recovery as sfr

ACCT, REGION = "123456789012", "us-east-1"
SM = "ex-example-pipeline"
SM_ARN = f"arn:aws:states:{REGION}:{ACCT}:stateMachine:{SM}"
FAILED = f"arn:aws:states:{REGION}:{ACCT}:execution:{SM}:run-1"
NOW = datetime(2026, 12, 23, 23, 0, tzinfo=timezone.utc)
CLOSED = {"verdict": "proceed", "is_market_hours": False, "reason": "after-close", "now_et": "2026-12-23T18:00:00"}
ENV = {
    "ACCOUNT_ID": ACCT,
    "AWS_REGION": REGION,
    "ALLOWED_STATE_MACHINE_PREFIXES": "ex-,demo-",
    "RECOVERY_BUCKET": "bucket",
    "DECISION_PREFIX": "ops/sf-recovery/decisions/",
    "ALERT_TOPIC_ARN": f"arn:aws:sns:{REGION}:{ACCT}:alerts",
    "MARKET_GATE_FUNCTION": "gate:live",
    "GITHUB_PAT_SSM_PARAM": "/pat",
    "DRILL_STATE_MACHINE": SM,
}
CFG = sfr.Settings.from_env(ENV)
T0 = datetime(2026, 12, 23, 22, 0, tzinfo=timezone.utc)


def execution(
    arn: str = FAILED, status: str = "FAILED", start: datetime = T0, run_date: str = "2026-12-23", **over: object
) -> dict[str, object]:
    return {
        "executionArn": arn,
        "status": status,
        "stateMachineArn": SM_ARN,
        "startDate": start,
        "input": json.dumps({"run_date": run_date}),
        **over,
    }


class NoSuchKey(Exception):
    """What boto3 raises for a missing S3 object: a ClientError carrying the code."""

    response = {"Error": {"Code": "NoSuchKey"}}


class Fake:
    """All five clients; `calls` keeps their order."""

    def __init__(
        self,
        gate: object = CLOSED,
        fail_put: Exception | None = None,
        others: tuple[dict[str, object], ...] = (),
        marker: dict[str, object] | None = None,
        **failed: object,
    ) -> None:
        self.calls: list[str] = []
        self.gate = gate
        self.fail_put = fail_put
        self.marker = marker
        self.fail_start: Exception | None = None
        self.fail_publish: Exception | None = None
        self.puts: dict[str, dict[str, object]] = {}
        self.sent: list[str] = []
        self.messages: list[str] = []
        self.runs = {e["executionArn"]: e for e in (execution(**failed), *others)}

    def describe_execution(self, *, executionArn: str) -> dict[str, object]:
        return self.runs[executionArn]

    def list_executions(self, *, statusFilter: str | None = None, **_: object) -> dict[str, object]:
        runs = sorted(self.runs.values(), key=lambda e: cast("datetime", e["startDate"]), reverse=True)
        return {"executions": [e for e in runs if statusFilter in (None, e["status"])]}

    def start_execution(self, *, stateMachineArn: str, name: str, input: str) -> dict[str, object]:
        if self.fail_start:
            raise self.fail_start
        self.calls.append(f"start {stateMachineArn} {name}")
        return {"executionArn": f"{stateMachineArn.replace('stateMachine', 'execution')}:{name}"}

    def get_object(self, **_: object) -> dict[str, object]:
        if self.marker is None:
            raise NoSuchKey
        return {"Body": io.BytesIO(json.dumps(self.marker).encode())}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:
        if self.fail_put:
            raise self.fail_put
        self.calls.append(f"put {Key}")
        self.puts[Key] = json.loads(Body)

    def get_parameter(self, **_: object) -> dict[str, object]:
        return {"Parameter": {"Value": "token"}}

    def publish(self, *, TopicArn: str, Subject: str, Message: str) -> None:
        if self.fail_publish:
            raise self.fail_publish
        self.calls.append("publish")
        self.sent.append(Subject)
        self.messages.append(Message)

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


def go(
    fake: Fake, event: dict[str, object], gh: Callable[[str], Mapping[str, object]] = merged, cfg: sfr.Settings = CFG
) -> dict[str, object]:
    clients = sfr.Clients(sfn=fake, s3=fake, ssm=fake, sns=fake, lam=fake)
    return sfr.run(event, cfg, clients, NOW, gh_get=gh)


def refused_with(fake: Fake, out: dict[str, object], text: str) -> None:
    assert out["verdict"] == sfr.REFUSED
    assert any(text in r for r in cast("list[str]", out["reasons"])), out["reasons"]
    assert started(fake) == []


def started(fake: Fake) -> list[str]:
    return [c for c in fake.calls if c.startswith("start")]


def test_accepted_request_records_then_starts_the_deployed_definition_once() -> None:
    fake = Fake()
    out = go(fake, request())
    assert [c.split()[0] for c in fake.calls] == ["put", "start", "put", "publish"]
    assert out["verdict"] == sfr.STARTED
    names = {str(r["execution_name"]) for r in fake.puts.values()}
    assert started(fake) == [f"start {SM_ARN} {n}" for n in names]
    again = Fake()
    go(again, request())
    assert {str(r["execution_name"]) for r in again.puts.values()} == names  # an identical request gets the same name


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
    assert fake.sent == ["SF recovery REFUSED"]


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
    fake = Fake(fail_put=RuntimeError("AccessDenied"))
    with pytest.raises(RuntimeError, match=sfr.FAILED_CODE):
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
    assert out["verdict"] == "DRILL_OK", out["reasons"]
    assert fake.calls == []


def test_failed_drill_raises_so_the_error_alarm_pages(caplog: pytest.LogCaptureFixture) -> None:
    fake = Fake(gate=TimeoutError("gate did not answer"))
    with caplog.at_level(logging.INFO), pytest.raises(RuntimeError, match=f"{sfr.FAILED_CODE}: DrillFailed at "):
        go(fake, {"drill": True})
    assert fake.calls == []
    assert sfr.DRILL_FAILED in caplog.text and "market_gate" in caplog.text


@pytest.mark.parametrize("name", [SM, "demo-example", "ex-", "exa-x", "x-ex-y", f"{SM}:live", "demox"])
def test_code_admits_no_state_machine_the_iam_grant_built_from_the_same_prefixes_denies(name: str) -> None:
    """system-ops builds the grant as stateMachine:<prefix>* from the list it also passes here."""
    arn = CFG.sm_arn(name)
    iam = any(fnmatch.fnmatchcase(arn, f"arn:aws:states:{REGION}:{ACCT}:stateMachine:{p}*") for p in CFG.prefixes)
    assert not CFG.allowed(arn) or iam


@pytest.mark.parametrize("missing", sorted(ENV))
def test_missing_deployment_setting_fails_before_any_call(missing: str) -> None:
    with pytest.raises(RuntimeError, match=missing):
        sfr.Settings.from_env({k: v for k, v in ENV.items() if k != missing})


def _github_down(_: str) -> Mapping[str, object]:
    raise OSError("network down")


@pytest.mark.parametrize(
    ("fix_ref", "gh", "text"),
    [
        (None, lambda _: {"merged": False, "base": {"ref": "main"}}, "is not merged"),
        (None, lambda _: {"merged": True, "base": {"ref": "release"}}, "other than 'main'"),
        ("nousergon-data@" + "c" * 40, lambda _: {"status": "diverged"}, "is not on main"),
        ("https://github.com/someone/else/pull/1", merged, "is not 'nousergon'"),
        (None, _github_down, "could not be verified: OSError at"),
    ],
    ids=["unmerged-pr", "non-main-base", "off-main-commit", "foreign-owner", "github-error"],
)
def test_an_unverified_fix_ref_never_restarts_a_run(
    fix_ref: str | None, gh: Callable[[str], Mapping[str, object]], text: str
) -> None:
    fake = Fake()
    refused_with(fake, go(fake, request(**({"fix_ref": fix_ref} if fix_ref else {})), gh), text)


def test_a_run_that_has_not_failed_is_never_restarted() -> None:
    fake = Fake(status="RUNNING")
    refused_with(fake, go(fake, request()), "failed execution is not FAILED")


@pytest.mark.parametrize(
    "marker",
    [{"status": "SUCCEEDED", "execution_arn": FAILED}, {"status": "DEGRADED", "execution_arn": FAILED + "-other"}],
    ids=["clean-success", "marker-of-another-execution"],
)
def test_a_clean_success_is_never_restarted(marker: dict[str, object]) -> None:
    fake = Fake(status="SUCCEEDED", output=json.dumps({"ok": True}), marker=marker)
    refused_with(fake, go(fake, request()), "SUCCEEDED clean")


@pytest.mark.parametrize(
    "other",
    [
        execution(FAILED + "-rerun", start=T0 + timedelta(hours=1)),
        execution(FAILED + "-live", status="RUNNING", start=T0 - timedelta(hours=1)),
    ],
    ids=["newer-execution", "running-execution"],
)
def test_a_run_superseded_for_its_run_date_is_never_restarted(other: dict[str, object]) -> None:
    fake = Fake(others=(other,))
    refused_with(fake, go(fake, request()), "not the latest execution for its run_date")


@pytest.mark.parametrize(
    ("run_input", "text"),
    [
        ({"run_date": "2026-12-23", "market_hours_override": {"reason": "x"}}, "market_hours_override"),
        ({"run_date": "2026-12-22"}, "differs from the failed run's"),
        ({"run_date": "2026-12-23", "pad": "x" * sfr.MAX_INPUT_BYTES}, "256 KiB"),
    ],
    ids=["market-hours-override", "other-run-date", "oversized"],
)
def test_an_input_that_changes_the_run_never_starts(run_input: dict[str, object], text: str) -> None:
    fake = Fake()
    refused_with(fake, go(fake, request(input=run_input)), text)


def test_an_execution_described_on_another_machine_is_never_restarted() -> None:
    fake = Fake(stateMachineArn=SM_ARN.replace(SM, "ex-other-pipeline"))
    refused_with(fake, go(fake, request()), "failed execution runs on")


def test_an_execution_arn_of_another_machine_is_never_restarted() -> None:
    fake = Fake()
    refused_with(fake, go(fake, request(failed_execution_arn=FAILED.replace(SM, "ex-other-pipeline"))), "belongs to")


def test_a_failed_start_is_recorded_alerted_and_fails_the_invocation() -> None:
    fake = Fake()
    fake.fail_start = RuntimeError("ExecutionAlreadyExists")
    with pytest.raises(RuntimeError, match=sfr.FAILED_CODE):
        go(fake, request())
    outcome = next(v for k, v in fake.puts.items() if k.endswith("-outcome.json"))
    assert str(outcome["start_error"]).startswith("RuntimeError at")
    assert fake.sent == ["SF recovery START_FAILED"]


def test_a_missing_completion_marker_does_not_block_a_degraded_run() -> None:
    fake = Fake(status="SUCCEEDED", output=json.dumps({"degraded": True}))
    out = go(fake, request())
    assert out["verdict"] == sfr.STARTED, out["reasons"]


SENTINEL = "zz-sentinel"
SENTINEL_CFG = sfr.Settings.from_env(
    {
        **ENV,
        "RECOVERY_BUCKET": f"{SENTINEL}-bucket",
        "DECISION_PREFIX": f"{SENTINEL}-prefix/",
        "ALERT_TOPIC_ARN": f"arn:aws:sns:{REGION}:{ACCT}:{SENTINEL}-topic",
        "MARKET_GATE_FUNCTION": f"{SENTINEL}-gate",
        "GITHUB_PAT_SSM_PARAM": f"/{SENTINEL}-pat",
        "DRILL_STATE_MACHINE": f"ex-{SENTINEL}-drill",
    }
)


def _sdk_error() -> Exception:
    """What an AWS SDK error looks like: it names the principal and the resource."""
    return RuntimeError(f"{SENTINEL} denied arn:aws:iam::{ACCT}:role/{SENTINEL}-role")


def _github_names_a_resource(_: str) -> Mapping[str, object]:
    raise _sdk_error()


def _said(value: BaseException | None, seen: set[int]) -> list[str]:
    """str and repr of an exception and of everything chained to it."""
    if value is None or id(value) in seen:
        return []
    seen.add(id(value))
    return [str(value), repr(value), *_said(value.__cause__, seen), *_said(value.__context__, seen)]


@pytest.mark.parametrize(
    ("event", "failing", "gh", "fails"),
    [
        (request(fix_ref=f"{SENTINEL}-ref", input={"run_date": f"{SENTINEL}-date"}), "", merged, False),
        (request(), "", merged, False),
        (request(), "", _github_names_a_resource, False),
        (request(), "gate", merged, False),
        ({"drill": True}, "gate", _github_names_a_resource, True),
        (request(), "fail_put", merged, True),
        (request(), "fail_publish", merged, True),
        (request(), "fail_start", merged, True),
    ],
    ids=["refuse", "accept", "github-error", "gate-error", "drill", "s3-failure", "sns-failure", "start-failure"],
)
def test_nothing_but_codes_and_the_decision_id_leaves_the_module(
    event: dict[str, object],
    failing: str,
    gh: Callable[[str], Mapping[str, object]],
    fails: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = Fake(gate=_sdk_error() if failing == "gate" else CLOSED)
    if failing != "gate" and failing:
        setattr(fake, failing, _sdk_error())
    with caplog.at_level(logging.DEBUG):
        try:
            out = go(fake, event, gh, cfg=SENTINEL_CFG)
        except RuntimeError as exc:
            assert fails, _said(exc, set())
            said = _said(exc, set())
        else:
            assert not fails and set(out) == {"verdict", "reasons", "decision_id"}
            said = [json.dumps(out)]
    said += [*fake.sent, *fake.messages, caplog.text]
    leaked = [t for t in said if SENTINEL in t or "arn:" in t or ACCT in t]
    assert leaked == []
