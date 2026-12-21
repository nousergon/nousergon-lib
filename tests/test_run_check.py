"""``run_check``: each test names the production failure it prevents."""

from __future__ import annotations

import json
import types
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from nousergon_lib import fleet_check_result as fcr
from nousergon_lib import run_check

NOW = datetime(2026, 7, 29, 20, 0, tzinfo=timezone.utc)


def _m(key="a", state="ok", detail="d", age=timedelta(0)):
    return run_check.Measurement(key=key, state=state, detail=detail, observed_at=NOW - age, max_age=timedelta(hours=1))


@pytest.mark.parametrize("measured, expected, status, keys", [
    pytest.param([_m("a"), _m("b")], ["a", "b"], "ok", [], id="everything-measured-and-ok"),
    pytest.param([], ["a"], "error", ["a"], id="nothing-measured"),
    pytest.param([_m("a")], ["a", "b"], "error", ["b"], id="declared-key-not-measured"),
    pytest.param([], [], "error", ["declaration"], id="nothing-declared"),
    pytest.param([_m("a"), _m("x")], ["a"], "error", ["x"], id="measured-key-not-declared"),
    pytest.param([_m("a", "attention"), _m("b")], ["a", "b"], "attention", ["a"], id="attention"),
    pytest.param([_m("a", "attention"), _m("b", "unknown")], ["a", "b"], "error", ["b", "a"],
                 id="unknown-is-an-error-and-keeps-the-attention"),
    pytest.param([_m("a", age=timedelta(hours=2))], ["a"], "error", ["a"], id="stale-input-that-says-ok"),
    pytest.param([_m("a", age=timedelta(hours=-1))], ["a"], "error", ["a"], id="input-from-the-future"),
    pytest.param([_m("a"), _m("a", "unknown")], ["a"], "error", ["a"], id="measured-twice-takes-the-worst"),
    pytest.param([_m("a").model_copy(update={"state": "error"})], ["a"], "error", ["measurement", "a"],
                 id="a-state-set-after-validation"),
    pytest.param([types.SimpleNamespace(**dict(_m("a")))], ["a"], "error", ["measurement", "a"], id="a-look-alike"),
])
def test_the_verdict_follows_the_table(measured, expected, status, keys):
    got, summary, findings = run_check.derive(measured, expected, NOW)
    assert (got, [finding["key"] for finding in findings]) == (status, keys)
    if status == "ok":
        assert summary.startswith(f"{len(expected)} of {len(expected)} ok. ")


KEY = fcr.key_for("c")


@pytest.fixture
def s3(monkeypatch):
    """Moto's S3, which honours If-Match and If-None-Match the way S3 does."""
    monkeypatch.setenv(fcr.ALLOW_TEST_WRITES_ENV, "1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        client = boto3.client("s3")
        client.create_bucket(Bucket="example-bucket")
        yield client


def _record(s3):
    return json.loads(s3.get_object(Bucket="example-bucket", Key=KEY)["Body"].read())


def _run(measure, expected=("a",), cadence_minutes=60, **kw):
    return run_check.run_check("c", measure, label="C", expected=expected, bucket="example-bucket",
                         cadence_minutes=cadence_minutes, **kw)


def _fresh(state):
    return [_m(state=state).model_copy(update={"observed_at": datetime.now(timezone.utc)})]


@pytest.mark.parametrize("state, code, status", [("ok", 0, "ok"), ("attention", 0, "attention"), ("unknown", 1, "error")])
def test_the_published_record_and_the_exit_status_agree(s3, state, code, status):
    assert _run(lambda: _fresh(state)) == code
    assert (_record(s3)["status"], _record(s3)["cadence_minutes"]) == (status, 60)


def test_a_check_that_breaks_publishes_an_error_without_the_exception_text(s3, capsys):
    def leaks():
        yield from _fresh("ok")
        raise ConnectionError("password=hunter2 host=db.internal")

    def exits():
        raise SystemExit(0)

    for measure, name in ((leaks, "ConnectionError"), (exits, "SystemExit")):
        assert _run(measure) == 1
        record = _record(s3)
        assert record["status"] == "error"
        assert f"{name} at test_run_check.py:" in record["summary"]
        assert "hunter2" not in json.dumps(record) + capsys.readouterr().out


def test_an_older_run_that_finishes_last_does_not_replace_a_newer_alert(s3, capsys):
    def older():
        fresh = _fresh("ok")
        assert _run(lambda: _fresh("attention")) == 0  # a second run starts later and finishes first
        return fresh

    assert _run(older) == 0
    assert _record(s3)["status"] == "attention"
    assert '"publish": "superseded"' in capsys.readouterr().out


def test_a_newer_run_that_finishes_last_replaces_an_older_one(s3, monkeypatch):
    """The older run lands between the newer run's read and its write, so the first write conflicts."""
    real, clash = run_check._publish_in_order, []

    class Racing:
        def __getattr__(self, name):
            return getattr(s3, name)

        def put_object(self, **kw):
            if not clash:
                clash.append(kw)
                older = json.dumps({"ran_at": "2026-07-29T20:00:00+00:00", "status": "ok"}).encode()
                s3.put_object(Bucket="example-bucket", Key=KEY, Body=older)
            return s3.put_object(**kw)

    for held in (False, True):  # first ever record, then a replaced one
        clash.clear()
        monkeypatch.setattr(run_check, "_publish_in_order", lambda _s3, *args: real(Racing(), *args))
        assert _run(lambda: _fresh("attention")) == 0
        assert clash[0]["IfMatch" if held else "IfNoneMatch"]
        assert _record(s3)["status"] == "attention"


@pytest.mark.parametrize("held", [b"not json", b"[]", b'{"ran_at": "2026-07-29T20:00:00"}', b'{"ran_at": "2999-01-01T00:00:00Z"}'])
def test_a_damaged_or_future_record_does_not_block_every_later_run(s3, held):
    s3.put_object(Bucket="example-bucket", Key=KEY, Body=held)
    assert _run(lambda: _fresh("attention")) == 0
    assert _record(s3)["status"] == "attention"


@pytest.mark.parametrize("failure", ["denied", "cut-off"])
def test_a_newer_alert_that_cannot_be_read_is_not_replaced(s3, monkeypatch, caplog, failure):
    assert _run(lambda: _fresh("attention")) == 0

    class Body:
        def read(self):
            raise ConnectionError("cut off at secret-host")

    class Unreadable:
        put_object = staticmethod(s3.put_object)

        def get_object(self, **_):
            if failure == "denied":
                raise ClientError({"Error": {"Code": "AccessDenied", "Message": "secret-host"}}, "GetObject")
            return {"Body": Body(), "ETag": '"x"'}

    monkeypatch.setattr("boto3.client", lambda _name: Unreadable())
    assert _run(lambda: _fresh("ok")) == 1
    assert _record(s3)["status"] == "attention"
    assert "secret-host" not in caplog.text


def test_a_failed_publish_exits_non_zero_and_the_old_record_still_expires(s3, monkeypatch, caplog):
    assert _run(lambda: _fresh("ok")) == 0
    before = _record(s3)

    class Down:
        def __getattr__(self, _name):
            raise ConnectionError("proxy-password")

    monkeypatch.setattr("boto3.client", lambda _name: Down())
    assert _run(lambda: _fresh("ok")) == 1
    assert "proxy-password" not in caplog.text
    assert _record(s3) == before
    assert before["cadence_minutes"] == 60
    for no_expiry in (None, 0, -1):
        with pytest.raises(ValueError, match="cadence"):
            _run(lambda: _fresh("ok"), cadence_minutes=no_expiry)


def test_a_dry_run_publishes_nothing_and_keeps_the_verdict(s3):
    assert _run(lambda: _fresh("ok"), dry_run=True) == 0
    assert _run(lambda: [], dry_run=True) == 1
    assert "Contents" not in s3.list_objects_v2(Bucket="example-bucket")
