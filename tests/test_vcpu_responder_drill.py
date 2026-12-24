from __future__ import annotations

import io
import json

import pytest

from nousergon_lib import run_check

ARGS = ["--function", "example-function", "--alarm", "example-alarm", "--bucket", "example-bucket",
        "--cadence-minutes", "60", "--grace-minutes", "5", "--publish"]
DECISION = {"drill": True, "mode": "dry-run", "state": "ALARM"}


def test_the_drill_invocation_does_not_request_a_live_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    from nousergon_lib.vcpu_responder import drill

    requests: list[tuple[str, str, object]] = []
    records: list[dict[str, object]] = []

    class Lambda:
        def invoke(self, *, FunctionName: str, InvocationType: str, Payload: bytes) -> dict[str, object]:
            requests.append((FunctionName, InvocationType, json.loads(Payload)))
            return {"StatusCode": 200, "Payload": io.BytesIO(json.dumps(DECISION).encode())}

    def emit(envelope: dict[str, object], *, bucket: str) -> str:
        assert bucket == "example-bucket"
        records.append(envelope)
        return "published"

    monkeypatch.setattr(drill, "lambda_client", Lambda)
    monkeypatch.setattr(run_check, "emit", emit)
    assert drill.main(ARGS) == 0
    assert requests == [("example-function", "RequestResponse",
                         {"drill": True, "alarmName": "example-alarm", "state": "ALARM"})]
    [record] = records
    assert (record["status"], record["check_id"]) == ("ok", "cost-drill")
    assert "drill: true" in str(record["summary"])


@pytest.mark.parametrize(("metadata", "payload"), [
    ({"FunctionError": "Unhandled"}, json.dumps(DECISION).encode()),
    ({"StatusCode": 202}, json.dumps(DECISION).encode()),
    ({}, b'{"drill":1,"mode":"dry-run","state":"ALARM"}'),
    ({}, b'{"drill":true,"state":"ALARM","declined":"private response"}'),
    ({}, b'{"drill":true,"mode":"enforce","state":"ALARM"}'),
    ({}, b'{"drill":true,"mode":"dry-run","state":"ALARM","outcome":{"results":[{"stopped":true}]}}'),
    ({}, b"private response"),
], ids=["handler-error", "asynchronous", "wrong-type-echo", "declined", "enforce", "stopped", "invalid-json"])
def test_a_faulty_responder_reply_cannot_publish_a_healthy_drill(
    monkeypatch: pytest.MonkeyPatch, metadata: dict[str, object], payload: bytes
) -> None:
    from nousergon_lib.vcpu_responder import drill

    records: list[dict[str, object]] = []

    class Lambda:
        def invoke(self, **_request: object) -> dict[str, object]:
            return {"StatusCode": 200, "Payload": io.BytesIO(payload), **metadata}

    def emit(envelope: dict[str, object], *, bucket: str) -> str:
        assert bucket == "example-bucket"
        records.append(envelope)
        return "published"

    monkeypatch.setattr(drill, "lambda_client", Lambda)
    monkeypatch.setattr(run_check, "emit", emit)
    assert drill.main(ARGS) == 1
    [record] = records
    assert record["status"] == "error"
    assert "private response" not in str(record)
