"""Each test is one way the only record of a run's outcome could lie."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace

import pytest

from nousergon_lib import fleet_check_result, unit_outcome

RUN, OLDER = "a" * 32, "b" * 32
KEY = fleet_check_result.key_for("example_job")
ARGV = ["example_job", "--namespace", "Example/Ops", "--region", "eu-west-1", "--bucket", "example-bucket",
        "--cadence-minutes", "60"]


class Aws:
    def __init__(self) -> None:
        self.points: list = []
        self.objects: dict = {}
        self.broken: set = set()

    def _call(self, name):
        if name in self.broken:
            raise ConnectionError("token=hunter2hunter2")

    def put_metric_data(self, *, Namespace, MetricData):
        self._call("put_metric_data")
        self.points += [(Namespace, p["MetricName"], p["Value"]) for p in MetricData]

    def get_object(self, *, Bucket, Key):
        self._call("get_object")
        return {"Body": io.BytesIO(self.objects[Bucket, Key])}

    def put_object(self, *, Bucket, Key, Body, ContentType):
        self._call("put_object")
        self.objects[Bucket, Key] = Body


@pytest.fixture
def aws(monkeypatch):
    fake = Aws()
    monkeypatch.setattr(unit_outcome, "aws_client", lambda service, region: fake)
    monkeypatch.setenv(fleet_check_result.ALLOW_TEST_WRITES_ENV, "1")
    monkeypatch.setattr(unit_outcome.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(unit_outcome.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=0, stdout="boom\nAPI_TOKEN=hunter2hunter2\n"))
    return fake


def stop_post(monkeypatch, result, code=None, status=None, run=RUN):
    """The environment systemd.exec(5) documents for ExecStopPost=."""
    for name, value in {"SERVICE_RESULT": result, "EXIT_CODE": code, "EXIT_STATUS": status, "INVOCATION_ID": run}.items():
        monkeypatch.delenv(name, raising=False) if value is None else monkeypatch.setenv(name, value)
    return unit_outcome.main(ARGV)


def envelope(aws):
    return json.loads(aws.objects["example-bucket", KEY])


def own_verdict(aws, status, run):
    body = fleet_check_result.build(check_id="example_job", label="x", status=status, summary="own", cadence_minutes=60)
    aws.objects["example-bucket", KEY] = json.dumps({**body, "invocation_id": run}).encode()


@pytest.mark.parametrize("result, code, status, shown", [
    ("timeout", "killed", "TERM", "killed TERM"),
    ("exit-code", "exited", "1", "exited 1"),
    ("resources", None, None, "never started"),
])
def test_a_run_that_died_without_a_verdict_is_reported(aws, monkeypatch, result, code, status, shown):
    own_verdict(aws, "ok", OLDER)
    assert stop_post(monkeypatch, result, code, status) == 0
    assert aws.points == [("Example/Ops", "example_job_ok", 0)]
    assert envelope(aws)["status"] == "error"
    assert result in envelope(aws)["summary"] and shown in envelope(aws)["summary"]
    assert envelope(aws)["invocation_id"] == RUN


def test_the_runs_own_finding_is_not_overwritten_by_a_generic_error(aws, monkeypatch):
    own_verdict(aws, "attention", RUN)
    stop_post(monkeypatch, "exit-code", "exited", "1")
    assert envelope(aws)["summary"] == "own"
    assert aws.points[0][2] == 0


def test_an_ok_from_a_run_that_then_failed_does_not_stay_green(aws, monkeypatch):
    own_verdict(aws, "ok", RUN)
    stop_post(monkeypatch, "signal", "killed", "KILL")
    assert envelope(aws)["status"] == "error"


def test_a_recovery_clears_the_error_this_module_wrote_and_nothing_else(aws, monkeypatch):
    stop_post(monkeypatch, "timeout", "killed", "TERM", run=OLDER)
    stop_post(monkeypatch, "success", "exited", "0")
    assert (envelope(aws)["status"], aws.points[-1][2]) == ("ok", 1)
    own_verdict(aws, "attention", RUN)
    stop_post(monkeypatch, "success", "exited", "0")
    assert envelope(aws)["summary"] == "own"


def test_a_declined_run_is_missing_data_not_a_success(aws, monkeypatch):
    assert stop_post(monkeypatch, "exec-condition") == 0
    assert (aws.points, aws.objects) == ([], {})


def test_unreachable_telemetry_never_fails_the_unit_and_is_logged(aws, monkeypatch, capsys):
    aws.broken = {"put_metric_data", "get_object", "put_object"}
    assert stop_post(monkeypatch, "success", "exited", "0") == 0
    assert stop_post(monkeypatch, "timeout", "killed", "TERM") == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(line["step"], line["outcome"]) for line in lines if line["step"] != "envelope_read"] == [
        ("metric", "failed"), ("envelope", "not_needed"), ("metric", "failed"), ("envelope", "failed")]
    assert "hunter2" not in json.dumps(lines)


def test_a_failure_can_be_diagnosed_from_the_envelope_without_its_secrets(aws, monkeypatch):
    log = "\n".join(["x" * 400] * 199 + ["Traceback: the cause", 'config {"password": "hunter2 hunter2"}'])
    monkeypatch.setattr(unit_outcome.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=log))
    stop_post(monkeypatch, "exit-code", "exited", "1")
    journal = envelope(aws)["findings"][1]["detail"]
    assert "the cause" in journal and "the cause" in envelope(aws)["summary"]
    assert 19_000 < len(journal) <= 20_000
    assert "hunter2" not in json.dumps(envelope(aws))


def test_a_call_outside_systemd_is_refused_not_counted_as_a_run(aws, monkeypatch):
    with pytest.raises(SystemExit) as refused:
        stop_post(monkeypatch, None)
    assert refused.value.code == 2 and aws.points == []
