"""``run_check``: each test names the production failure it prevents."""

from __future__ import annotations

import json
import types
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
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
    pytest.param([_m("a").model_copy(update={"state": "error"})], ["a"], "error", ["a", "measurement"],
                 id="a-state-set-after-validation"),
    pytest.param([types.SimpleNamespace(**dict(_m("a")))], ["a"], "error", ["a", "measurement"], id="a-look-alike"),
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


KEYS = st.lists(st.text("abcdé: ", min_size=1, max_size=4), min_size=1, max_size=5, unique=True)
#: Each turns one healthy measurement into what a real fault leaves behind.
FAULTS = {
    "missing": lambda _item: [],
    "repeated": lambda item: [item, item],
    "stale": lambda item: [item.model_copy(update={"observed_at": NOW - timedelta(hours=1, microseconds=1)})],
    "from the future": lambda item: [item.model_copy(update={"observed_at": NOW + timedelta(minutes=6)})],
    "early": lambda item: [item.model_copy(update={"final_at": NOW + timedelta(microseconds=1)})],
    "unknown": lambda item: [item.model_copy(update={"state": "unknown"})],
    "attention": lambda item: [item.model_copy(update={"state": "attention"})],
    "renamed": lambda item: [item.model_copy(update={"key": item.key + "x"})],
    "invalid": lambda item: [item.model_copy(update={"observed_at": "2026-07-29"})],
    "not a measurement": lambda item: [dict(item)],
}


@settings(deadline=None)  # a slow CI runner is not a failure
@given(KEYS, st.lists(st.tuples(st.integers(0, 4), st.sampled_from(sorted(FAULTS))), max_size=3), st.randoms())
def test_no_faulty_input_is_ok_and_the_order_never_matters(keys, faults, random):
    by_key = {key: [_m(key)] for key in keys}
    for index, fault in faults:
        key = keys[index % len(keys)]
        by_key[key] = FAULTS[fault](_m(key))
    items = [item for found in by_key.values() for item in found]
    broken = {fault for fault, key in ((fault, keys[index % len(keys)]) for index, fault in faults)}
    verdict = run_check.derive(items, frozenset(keys), NOW)
    assert (verdict[0] == "ok") == (not broken)
    if broken == {"attention"}:
        assert verdict[0] == "attention"
    random.shuffle(items)
    assert run_check.derive(items, frozenset(keys), NOW) == verdict


@pytest.fixture
def s3(monkeypatch):
    monkeypatch.setenv(fcr.ALLOW_TEST_WRITES_ENV, "1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        client = boto3.client("s3")
        client.create_bucket(Bucket="example-bucket")
        yield client


def _record(s3):
    return json.loads(s3.get_object(Bucket="example-bucket", Key=fcr.key_for("c"))["Body"].read())


def _run(measure, **changes):
    settings = {"label": "C", "expected": ("a",), "bucket": "example-bucket", "cadence_minutes": 60,
                "grace_minutes": 30, "publish": True}
    return run_check.run_check("c", measure, **(settings | changes))


def _fresh(state):
    return [_m(state=state).model_copy(update={"observed_at": datetime.now(timezone.utc)})]


@pytest.mark.parametrize("state, code, status", [("ok", 0, "ok"), ("attention", 1, "attention"), ("unknown", 1, "error")])
def test_only_a_published_ok_exits_zero_and_the_record_says_when_it_goes_stale(s3, state, code, status):
    assert _run(lambda: _fresh(state)) == code
    record = _record(s3)
    assert record["status"] == status
    life = datetime.fromisoformat(record["valid_until"]) - datetime.fromisoformat(record["ran_at"])
    assert life == timedelta(minutes=90)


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


def test_a_failed_publish_exits_non_zero_and_keeps_the_old_record(s3, monkeypatch, caplog):
    assert _run(lambda: _fresh("ok")) == 0
    before = _record(s3)

    class Down:
        def __getattr__(self, _name):
            raise ConnectionError("invented-secret")

    monkeypatch.setattr("boto3.client", lambda _name: Down())
    assert _run(lambda: _fresh("ok")) == 1
    assert "invented-secret" not in caplog.text
    assert _record(s3) == before


def test_a_direct_run_writes_nothing_and_a_unit_without_the_flag_cannot_look_healthy(s3, capsys):
    assert _run(lambda: _fresh("ok"), publish=False) == 1
    assert '"status": "ok"' in capsys.readouterr().out
    assert "Contents" not in s3.list_objects_v2(Bucket="example-bucket")


@pytest.mark.parametrize("bad", [
    {"cadence_minutes": None}, {"cadence_minutes": 0}, {"cadence_minutes": True}, {"grace_minutes": None},
    {"grace_minutes": -1}, {"expected": ["a"]}, {"expected": "a"}, {"bucket": ""},
])
def test_a_setting_that_would_hide_a_dead_check_is_refused_before_measuring(bad):
    with pytest.raises(ValueError, match="required|expected must|bucket must"):
        _run(lambda: pytest.fail("measured"), **bad)


def test_a_refused_argument_is_not_echoed(s3, caplog, capsys):
    """Botocore refuses this bucket name and repeats it in its message."""
    assert _run(lambda: _fresh("ok"), bucket="rejected value") == 1
    with pytest.raises(ValueError, match="one path segment") as refused:
        run_check.run_check("rejected/value", list, label="C", expected=("a",), bucket="b", cadence_minutes=1,
                            grace_minutes=1)
    assert "rejected" not in caplog.text + capsys.readouterr().out + str(refused.value)


def test_an_event_is_marked_as_reported_only_after_its_record_is_stored(s3, monkeypatch, capsys):
    marked = []
    assert _run(lambda: _fresh("attention"), on_published=lambda: marked.append(_record(s3)["status"])) == 1
    assert marked == ["attention"]

    def broken():
        raise RuntimeError("secret-text")

    assert _run(lambda: _fresh("ok"), on_published=broken) == 1
    assert "secret-text" not in capsys.readouterr().out
    monkeypatch.setattr(run_check, "emit", lambda *_args, **_kwargs: None)
    assert _run(lambda: _fresh("attention"), on_published=lambda: marked.append("lost")) == 1
    assert _run(lambda: _fresh("attention"), publish=False, on_published=lambda: marked.append("dry")) == 1
    assert marked == ["attention"]
