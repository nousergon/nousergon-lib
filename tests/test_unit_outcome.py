"""Each test is one way the record of a unit's run could lie, leak or hang."""

import io
import json
import subprocess
import sys

import pytest
from botocore.exceptions import ClientError

from nousergon_lib import fleet_check_result, rehearsal, unit_outcome

RUN, OLDER, BUCKET = "a" * 32, "b" * 32, "example-bucket"
ARGV = ["example_job", "--unit", "example-job.service", "--region", "eu-west-1", "--bucket", BUCKET]


class S3:
    def __init__(self) -> None:
        self.objects: dict = {}
        self.refuse = None

    def get_object(self, *, Bucket, Key):
        code = self.refuse or (None if (Bucket, Key) in self.objects else "NoSuchKey")
        if code:
            raise ClientError({"Error": {"Code": code, "Message": "token=hunter2"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Bucket, Key])}

    def put_object(self, *, Bucket, Key, Body, ContentType):
        self.objects[Bucket, Key] = Body

    def stored(self):
        return json.loads(self.objects[BUCKET, fleet_check_result.record_key("example_job")])

    def store(self, status, run):
        body = fleet_check_result.build(
            check_id="example_job", label="x", status=status, summary="own", cadence_minutes=60
        )
        key = fleet_check_result.record_key("example_job")
        self.objects[BUCKET, key] = json.dumps({**body, "invocation_id": run}).encode()


@pytest.fixture
def s3(monkeypatch):
    fake = S3()
    monkeypatch.setattr(unit_outcome, "aws_client", lambda service, region: fake)
    monkeypatch.setenv(fleet_check_result.ALLOW_TEST_WRITES_ENV, "1")
    return fake


@pytest.fixture
def stop(monkeypatch):
    """One ExecStopPost= call, in the environment systemd.exec(5) documents for it."""
    # The real alarm would outlive the call and end the test run.
    monkeypatch.setattr(unit_outcome, "die_after", lambda seconds: None)

    def call(result, code="exited", status="0", run=RUN, argv=()):
        values = {"SERVICE_RESULT": result, "EXIT_CODE": code, "EXIT_STATUS": status, "INVOCATION_ID": run}
        for name, value in values.items():
            monkeypatch.delenv(name, raising=False) if value is None else monkeypatch.setenv(name, value)
        return unit_outcome.main([*ARGV, "--cadence-minutes", "60", *argv])

    return call


@pytest.mark.parametrize("older", ["ok", "attention", "error"])
@pytest.mark.parametrize(
    ("result", "code", "status", "expected"),
    [
        ("success", "exited", "0", "ok"),
        ("timeout", "killed", "TERM", "error"),
        ("exit-code", "exited", "1", "error"),
        ("resources", None, None, "error"),
    ],
)
def test_every_run_replaces_what_an_older_run_recorded(s3, stop, older, result, code, status, expected):
    s3.store(older, OLDER)
    assert stop(result, code, status) == 0
    record = s3.stored()
    assert (record["status"], record["invocation_id"], record["cadence_minutes"]) == (expected, RUN, 60)
    how = f"{code} {status}" if code else "main process never started"
    assert record["summary"].startswith("example-job.service") and f"({result}, {how})" in record["summary"]
    assert RUN in record["findings"][1]["detail"]


@pytest.mark.parametrize(
    ("own", "result", "kept"),
    [
        ("attention", "success", True),
        ("attention", "exit-code", True),
        ("ok", "success", True),
        ("ok", "signal", False),
    ],
)
def test_the_runs_own_verdict_is_kept_unless_it_said_ok_and_then_failed(s3, stop, own, result, kept):
    s3.store(own, RUN)
    stop(result)
    assert (s3.stored()["summary"] == "own") is kept


def test_a_good_run_never_hides_a_verdict_it_could_not_read_but_a_failure_is_always_recorded(s3, stop, capsys):
    s3.refuse = "AccessDenied"
    assert stop("success") == 0
    assert s3.objects == {}
    assert stop("timeout", "killed", "TERM") == 0
    assert s3.stored()["status"] == "error"
    out, err = capsys.readouterr()
    assert [json.loads(line)["outcome"] for line in out.splitlines()] == ["failed", "written"]
    assert "hunter2" not in out + err


def test_a_malformed_record_does_not_stop_the_next_one(s3, stop):
    s3.objects[BUCKET, fleet_check_result.record_key("example_job")] = b"[1, "
    stop("success")
    assert s3.stored()["status"] == "ok"


def test_a_rehearsal_reads_and_writes_only_its_own_record(s3, stop, monkeypatch):
    s3.store("ok", OLDER)
    live = dict(s3.objects)
    monkeypatch.setenv(rehearsal.PIPELINE_ROLE_ENV, "rehearsal")
    s3.store("attention", RUN)
    stop("success")
    assert s3.stored()["summary"] == "own"
    assert live.items() <= s3.objects.items() and len(s3.objects) == 2


def test_a_declined_run_goes_stale_instead_of_healthy(s3, stop):
    assert stop("exec-condition") == 0
    assert s3.objects == {}


@pytest.mark.parametrize("wrong", [{"result": None}, {"result": "success", "run": None}])
def test_a_call_outside_systemd_is_refused_not_recorded_as_a_run(s3, stop, wrong):
    with pytest.raises(SystemExit) as refused:
        stop(**wrong)
    assert refused.value.code == 2 and s3.objects == {}


def test_a_blocked_hook_is_killed_at_its_deadline():
    # A handler installed by the caller must not survive: only the kernel's default action is certain.
    code = (
        "import signal, time; from nousergon_lib import unit_outcome\n"
        "signal.signal(signal.SIGALRM, lambda *_: None); unit_outcome.die_after(1); time.sleep(30)"
    )
    assert subprocess.run([sys.executable, "-c", code], timeout=20).returncode == -14
