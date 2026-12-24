"""The cost drill: one forced dry-run invocation of the responder, judged fail-closed."""

import io
import json
from datetime import datetime, timezone

import pytest

from nousergon_lib.run_check import ATTENTION_EXIT
from nousergon_lib.vcpu_responder import drill

START = datetime(2030, 4, 2, 15, tzinfo=timezone.utc)

CONFIG = {
    "check_id": "example-drill",
    "checks_bucket": "example-checks",
    "cadence_minutes": 44640,
    "grace_minutes": 1440,
    "function_name": "example-responder",
    "region": "us-east-1",
    "alarm_name": "example-watched-alarm",
}


class FakeLambda:
    def __init__(self, response=None, error=None):
        self.response, self.error, self.calls = response, error, []

    def invoke(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.response


def answer(body, **extra):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return {"StatusCode": 200, "Payload": io.BytesIO(raw), **extra}


DECIDED = {
    "alarm": "example-watched-alarm",
    "state": "ALARM",
    "mode": "dry-run",
    "drill": True,
    "counts": {"running": 3, "protected": 1, "on_policy": 1, "stop_candidates": 1},
    "outcome": {"mode": "dry-run", "drill": True},
}


def run(tmp_path, client, config=CONFIG):
    path = tmp_path / "drill.yaml"
    path.write_text(json.dumps(config))
    return drill.main(["--config", str(path)], client=client)


def config():
    return drill.DrillConfig.model_validate(CONFIG)


def test_a_forced_dry_run_that_echoes_the_drill_is_ok(tmp_path, capsys):
    client = FakeLambda(answer(DECIDED))
    assert run(tmp_path, client) == 1  # a dry run of the check itself: nothing published, so not 0
    out = capsys.readouterr().out
    assert '"status": "ok",' in out  # the printed record's own status, not a log line's
    assert "1 would-be stop candidate(s)" in out
    (call,) = client.calls
    assert call["FunctionName"] == "example-responder"
    assert call["InvocationType"] == "RequestResponse"
    sent = json.loads(call["Payload"])
    assert sent["drill"] is True
    assert sent["alarmName"] == "example-watched-alarm"
    assert sent["state"] == "ALARM"


def test_ok_measurement():
    (result,) = drill.measure(config(), FakeLambda(answer(DECIDED)), START, "example-run")
    assert result.state == "ok"
    assert result.key == drill.KEY


@pytest.mark.parametrize(
    ("response", "detail"),
    [
        (answer(DECIDED, FunctionError="Unhandled"), "raised an error"),
        ({**answer(DECIDED), "StatusCode": 500}, "status 200"),
        ({"StatusCode": 200}, "no payload"),
        (answer(b"not json"), "not JSON"),
        (answer([1, 2]), "not a JSON object"),
        (answer({**DECIDED, "drill": False}), "did not echo drill: true"),
        (answer({k: v for k, v in DECIDED.items() if k != "drill"}), "did not echo drill: true"),
        (answer({**DECIDED, "drill": "true"}), "did not echo drill: true"),
        (answer({"alarm": "x", "state": "ALARM", "drill": True, "declined": "private reason"}), "declined"),
        (answer({**DECIDED, "mode": "enforce"}), "was not dry-run"),
        (answer({**DECIDED, "mode": None}), "was not dry-run"),
        (
            answer({**DECIDED, "outcome": {"mode": "dry-run", "results": [{"instance_id": "i-0"}]}}),
            "stop attempt",
        ),
    ],
)
def test_every_unproven_drill_is_attention_and_exits_non_zero(tmp_path, capsys, response, detail):
    (result,) = drill.measure(config(), FakeLambda(response), START, "example-run")
    assert result.state == "attention"
    assert detail in result.detail
    assert "private reason" not in result.detail
    capsys.readouterr()
    response = (
        {**response, "Payload": io.BytesIO(response["Payload"].getvalue())} if "Payload" in response else response
    )
    assert run(tmp_path, FakeLambda(response)) != 0
    assert '"status": "attention",' in capsys.readouterr().out


def test_an_invoke_error_is_attention_without_its_text(tmp_path, capsys):
    client = FakeLambda(error=RuntimeError("private endpoint text"))
    (result,) = drill.measure(config(), client, START, "example-run")
    assert result.state == "attention"
    assert result.detail == "the invocation failed (RuntimeError)"
    capsys.readouterr()
    assert run(tmp_path, FakeLambda(error=RuntimeError("private endpoint text"))) != 0
    assert "private endpoint text" not in capsys.readouterr().out


def test_a_published_attention_exits_with_the_attention_status(monkeypatch, tmp_path):
    monkeypatch.setattr("nousergon_lib.run_check.emit", lambda envelope, bucket: {"ok": True})
    path = tmp_path / "drill.yaml"
    path.write_text(json.dumps(CONFIG))
    client = FakeLambda(answer({**DECIDED, "mode": "enforce"}))
    assert drill.main(["--config", str(path), "--publish"], client=client) == ATTENTION_EXIT


def test_a_published_ok_exits_zero(monkeypatch, tmp_path):
    published = []
    monkeypatch.setattr(
        "nousergon_lib.run_check.emit", lambda envelope, bucket: published.append((envelope, bucket)) or {}
    )
    path = tmp_path / "drill.yaml"
    path.write_text(json.dumps(CONFIG))
    assert drill.main(["--config", str(path), "--publish"], client=FakeLambda(answer(DECIDED))) == 0
    ((envelope, bucket),) = published
    assert bucket == "example-checks"
    assert envelope["status"] == "ok"


@pytest.mark.parametrize(
    "change",
    [{"extra": 1}, {"function_name": ""}, {"region": "nowhere"}, {"cadence_minutes": "1"}, {"alarm_name": " "}],
)
def test_a_bad_config_is_refused_without_its_values(tmp_path, capsys, change):
    client = FakeLambda(answer(DECIDED))
    assert run(tmp_path, client, {**CONFIG, **change}) == 1
    assert client.calls == []
    out = capsys.readouterr().out
    assert '"step": "config"' in out
    assert "nowhere" not in out
