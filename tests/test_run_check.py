"""``run_check``: each test names the production failure it prevents."""

from __future__ import annotations

import hashlib
import io
import itertools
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


def _m(key="a", state="ok", detail="d", age=timedelta(0), final_in=timedelta(0)):
    return run_check.Measurement(key=key, state=state, detail=detail, observed_at=NOW - age, max_age=timedelta(hours=1),
                                 final_at=NOW + final_in)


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
    pytest.param([_m("a"), _m("a")], ["a"], "error", ["a"], id="measured-twice"),
    pytest.param([_m("a", final_in=timedelta(seconds=1))], ["a"], "error", ["a"], id="ok-while-it-can-still-change"),
    pytest.param([_m("a", "attention", final_in=timedelta(days=1))], ["a"], "attention", ["a"],
                 id="attention-does-not-wait-to-be-final"),
    pytest.param([_m("a").model_copy(update={"state": "error"})], ["a"], "error", ["measurement", "a"],
                 id="a-state-set-after-validation"),
    pytest.param([types.SimpleNamespace(**dict(_m("a")))], ["a"], "error", ["measurement", "a"], id="a-look-alike"),
])
def test_the_verdict_follows_the_table(measured, expected, status, keys):
    got, summary, findings = run_check.derive(measured, expected, NOW)
    assert (got, [finding["key"] for finding in findings]) == (status, keys)
    if status == "ok":
        assert summary.startswith(f"{len(expected)} of {len(expected)} ok. ")


def test_a_measurement_that_forgets_when_it_is_final_is_refused():
    fields = dict(_m()) | {"max_age": timedelta(hours=1)}
    del fields["final_at"]
    with pytest.raises(ValueError, match="final_at"):
        run_check.Measurement(**fields)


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
    return [_m(state=state).model_copy(update={"observed_at": datetime.now(timezone.utc), "final_at": NOW})]


@pytest.mark.parametrize("state, code, status", [("ok", 0, "ok"), ("attention", 0, "attention"), ("unknown", 1, "error")])
def test_the_published_record_and_the_exit_status_agree(s3, state, code, status):
    assert _run(lambda: _fresh(state)) == code
    assert (_record(s3)["status"], _record(s3)["cadence_minutes"]) == (status, 60)


def test_an_early_alert_added_while_measuring_is_an_attention_not_an_undeclared_key(s3):
    expected = ["a"]

    def measure():
        expected.append("early")
        return [*_fresh("ok"), _fresh("attention")[0].model_copy(update={"key": "early"})]

    assert _run(measure, expected=expected) == 0
    assert (_record(s3)["status"], [f["key"] for f in _record(s3)["findings"]]) == ("attention", ["early"])


def test_a_check_that_breaks_publishes_an_error_without_the_exception_text(s3, capsys):
    def leaks():
        yield from _fresh("ok")
        raise ConnectionError("invented-secret example.invalid")

    def exits():
        raise SystemExit(0)

    for measure, name in ((leaks, "ConnectionError"), (exits, "SystemExit")):
        assert _run(measure) == 1
        record = _record(s3)
        assert record["status"] == "error"
        assert f"{name} at test_run_check.py:" in record["summary"]
        assert "invented-secret" not in json.dumps(record) + capsys.readouterr().out


def _skewed(monkeypatch, *offsets):
    """Each run's host clock is off by the next offset."""
    left = [timedelta(hours=hours) for hours in offsets]

    class Clock(datetime):
        offset = timedelta(0)

        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + cls.offset

    monkeypatch.setattr(run_check, "datetime", Clock)
    real = run_check.run_check

    def start(*args, **kw):
        outer, Clock.offset = Clock.offset, left.pop(0)
        try:
            return real(*args, **kw)
        finally:
            Clock.offset = outer

    monkeypatch.setattr(run_check, "run_check", start)
    monkeypatch.setattr(f"{__name__}._fresh", lambda state: [
        _m(state=state).model_copy(update={"observed_at": Clock.now(timezone.utc), "final_at": NOW})])


@pytest.mark.parametrize("skew", [(0, 0), (0, -1), (0, 1)], ids=["same-clock", "second-host-slow", "second-host-fast"])
@pytest.mark.parametrize("first, second", [("ok", "unknown"), ("unknown", "ok"), ("ok", "attention"), ("attention", "ok")])
def test_overlapping_runs_keep_the_worse_verdict_whichever_finishes_first(s3, monkeypatch, capsys, first, second, skew):
    """The second run starts and finishes while the first one is measuring."""
    _skewed(monkeypatch, *skew, 0)

    def measure():
        facts = _fresh(first)
        _run(lambda: _fresh(second))
        return facts

    _run(measure)
    assert _record(s3)["status"] == ("error" if "unknown" in (first, second) else "attention")
    lost = '"publish": "superseded"' in capsys.readouterr().out
    assert lost == (first == "ok")
    # The next run that starts after the record settles it.
    assert _run(lambda: _fresh("ok")) == 0
    assert _record(s3)["status"] == "ok"


def test_runs_that_always_overlap_cannot_hold_an_old_error_for_ever(s3):
    """Four runs are always in flight and finish in start order, so none ever runs alone. One reports an error."""
    in_flight, kept = [], []
    for number in range(30):
        in_flight.append(run_check._read(s3, "example-bucket", KEY)[1])
        if len(in_flight) == 4:
            status = "error" if number == 10 else "ok"
            record = {"status": status, "run": number}
            kept.append(run_check._publish(s3, "example-bucket", KEY, record, in_flight.pop(0)))
            if number == 10:
                error_at = len(kept)
    after = kept[error_at:]
    assert after.index(True) == 3  # the three runs already in flight lose; the first to start afterwards wins
    assert all(after[3:])
    assert _record(s3)["status"] == "ok"


class _MemoryS3:
    """S3's conditional writes on one object, fast enough for thousands of cases. Its ETag is a content hash."""

    def __init__(self):
        self.body = None

    def _etag(self):
        return hashlib.md5(self.body, usedforsecurity=False).hexdigest()

    def get_object(self, **_):
        if self.body is None:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.body), "ETag": self._etag()}

    def put_object(self, *, Body, IfMatch=None, IfNoneMatch=None, **_):  # noqa: N803 - S3's names
        if IfNoneMatch and self.body is not None:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        if IfMatch and self.body is None:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "PutObject")
        if IfMatch and IfMatch != self._etag():
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.body = Body


@pytest.mark.parametrize("first_ever", [True, False], ids=["no-record-yet", "over-an-old-error"])
def test_no_order_of_three_runs_loses_an_alert_or_keeps_one_too_long(first_ever):
    """Every order of three starts and finishes, with every verdict: 90 x 27 cases.

    An ``ok`` is published exactly when every alert since the last ``ok`` finished before that run
    began. So it never follows an alert it overlapped, and losing ``ok`` runs never hold one back.
    """
    orders = set(itertools.permutations([0, 0, 1, 1, 2, 2]))
    cases = list(itertools.product(sorted(orders), itertools.product(["ok", "attention", "error"], repeat=3)))
    assert len(cases) == 2430
    for order, statuses in cases:
        s3, noted, began, alerts = _MemoryS3(), {}, {}, []
        if not first_ever:
            run_check._publish(s3, "b", KEY, {"status": "error"}, {"IfNoneMatch": "*"})
        for at, run in enumerate(order):
            if run not in noted:
                noted[run], began[run] = run_check._read(s3, "b", KEY)[1], at
                continue
            # The same content from two runs, which must still count as two versions.
            published = run_check._publish(s3, "b", KEY, {"status": statuses[run]}, noted[run])
            held = json.loads(s3.body)["status"]
            if statuses[run] == "ok":
                assert published == all(alert < began[run] for alert in alerts), (order, statuses)
                if published:
                    alerts = []
            else:
                alerts.append(at)
            assert (held == "ok") == (not alerts), (order, statuses)


def test_a_losing_attention_changes_only_the_version_of_the_record_that_stays(s3):
    def measure():
        assert _run(lambda: _fresh("unknown")) == 1
        before.update(_record(s3))
        return _fresh("attention")

    before: dict[str, object] = {}
    assert _run(measure) == 0
    after = _record(s3)
    assert before.pop("write_id") != after.pop("write_id")
    assert before == after  # its age and findings too


@pytest.mark.parametrize("raced", [b"not json", b"[]", b'{"status": "fine"}', None])
def test_a_damaged_or_deleted_record_does_not_block_a_run_that_raced_it(s3, raced):
    def measure():
        if raced is None:
            s3.delete_object(Bucket="example-bucket", Key=KEY)
        else:
            s3.put_object(Bucket="example-bucket", Key=KEY, Body=raced)
        return _fresh("ok")

    assert _run(lambda: _fresh("attention")) == 0
    assert _run(measure) == 0
    assert _record(s3)["status"] == "ok"


def test_a_write_whose_answer_was_lost_is_not_reported_as_lost(s3, monkeypatch, capsys):
    class Retried:
        get_object = staticmethod(s3.get_object)

        def put_object(self, **kw):
            s3.put_object(**kw)
            return s3.put_object(**kw)  # the SDK's own retry of a request that had succeeded

    monkeypatch.setattr("boto3.client", lambda _name: Retried())
    assert _run(lambda: _fresh("ok")) == 0
    assert '"publish": "published"' in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["denied", "cut-off"])
def test_a_newer_alert_that_cannot_be_read_is_not_replaced(s3, monkeypatch, caplog, failure):
    assert _run(lambda: _fresh("attention")) == 0

    class Body:
        def read(self):
            raise ConnectionError("cut off at example.invalid")

    class Unreadable:
        put_object = staticmethod(s3.put_object)

        def get_object(self, **_):
            if failure == "denied":
                raise ClientError({"Error": {"Code": "AccessDenied", "Message": "example.invalid"}}, "GetObject")
            return {"Body": Body(), "ETag": '"x"'}

    monkeypatch.setattr("boto3.client", lambda _name: Unreadable())
    assert _run(lambda: _fresh("ok")) == 1
    assert _record(s3)["status"] == "attention"
    assert "example.invalid" not in caplog.text


def test_a_failed_publish_exits_non_zero_and_the_old_record_still_expires(s3, monkeypatch, caplog):
    assert _run(lambda: _fresh("ok")) == 0
    before = _record(s3)

    class Down:
        def __getattr__(self, _name):
            raise ConnectionError("invented-secret")

    monkeypatch.setattr("boto3.client", lambda _name: Down())
    assert _run(lambda: _fresh("ok")) == 1
    assert "invented-secret" not in caplog.text
    assert _record(s3) == before
    assert before["cadence_minutes"] == 60
    for no_expiry in (None, 0, -1, True):
        with pytest.raises(ValueError, match="cadence"):
            _run(lambda: _fresh("ok"), cadence_minutes=no_expiry)


def test_a_dry_run_publishes_nothing_and_keeps_the_verdict(s3):
    assert _run(lambda: _fresh("ok"), dry_run=True) == 0
    assert _run(lambda: [], dry_run=True) == 1
    assert "Contents" not in s3.list_objects_v2(Bucket="example-bucket")


def test_a_refused_argument_is_not_echoed(s3, caplog, capsys):
    """Botocore refuses this bucket name and repeats it in its message."""
    args = {"label": "C", "expected": ["a"], "cadence_minutes": 60}
    assert run_check.run_check("c", lambda: _fresh("ok"), bucket="rejected value", **args) == 1
    with pytest.raises(ValueError, match="one path segment") as refused:
        run_check.run_check("rejected/value", lambda: _fresh("ok"), bucket="example-bucket", **args)
    assert "rejected" not in caplog.text + capsys.readouterr().out + str(refused.value)
