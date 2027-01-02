"""``run_check``: each test names the production failure it prevents."""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
import types
from datetime import datetime, timedelta, timezone

import boto3
import botocore.session
import pytest
from botocore.credentials import RefreshableCredentials
from hypothesis import given, settings
from hypothesis import strategies as st
from moto import mock_aws

from nousergon_lib import actions_billing, repo_lines, run_check
from nousergon_lib import fleet_check_result as fcr

NOW = datetime(2026, 7, 29, 20, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("module, base, extra", [
    (actions_billing, ["--bucket", "example-bucket", "--cadence-minutes", "1440", "--grace-minutes", "120"],
     ["--org", "example", "--daily-cap", "100"]),
    (repo_lines, ["--org", "example", "--bucket", "example-bucket", "--cadence-minutes", "1440", "--grace-minutes", "120"],
     []),
])
@pytest.mark.parametrize("bad", [["--cadence-minutes", "0"], ["--grace-minutes", "-1"]])
def test_a_schedule_argument_that_cannot_be_right_is_refused_by_every_check(module, base, extra, bad, monkeypatch):
    monkeypatch.setattr(module, "run_check", lambda *a, **kw: pytest.fail("started the check"))
    monkeypatch.setattr(module, "measure", lambda *a, **kw: pytest.fail("measured"))
    monkeypatch.setattr(repo_lines, "active_repos", lambda *a: pytest.fail("listed repositories"))
    with pytest.raises(SystemExit) as refused:
        module.main([*base, *extra, *bad])
    assert refused.value.code == 2


def _m(key="a", state="ok", detail="d", age=timedelta(0), final_in=timedelta(0)):
    return run_check.Measurement(key=key, state=state, detail=detail, observed_at=NOW - age, max_age=timedelta(hours=1),
                                 final_at=NOW + final_in)


@pytest.mark.parametrize("measured, expected, status, keys", [
    pytest.param([_m("a"), _m("b")], ["a", "b"], "ok", [], id="everything-measured-and-ok"),
    pytest.param([], ["a"], "error", ["a"], id="nothing-measured"),
    pytest.param([_m("a")], ["a", "b"], "error", ["b"], id="declared-key-not-measured"),
    pytest.param([], [], "error", ["declaration"], id="nothing-declared"),
    pytest.param([_m("a"), _m("x")], ["a"], "error", ["measurement"], id="measured-key-not-declared"),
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
    got, summary, findings = run_check.derive(measured, expected, NOW, NOW)
    assert (got, [finding["key"] for finding in findings]) == (status, keys)
    if status == "ok":
        assert summary.startswith(f"{len(expected)} of {len(expected)} ok. ")


def test_a_measurement_that_forgets_when_it_is_final_is_refused():
    fields = dict(_m()) | {"max_age": timedelta(hours=1)}
    del fields["final_at"]
    with pytest.raises(ValueError, match="final_at"):
        run_check.Measurement(**fields)


ENDED = NOW + timedelta(minutes=10)
KEYS = st.lists(st.text("abcdé: ", min_size=1, max_size=4), min_size=1, max_size=5, unique=True)
#: Each turns one healthy measurement into what a real fault leaves behind.
FAULTS = {
    "missing": lambda _item: [],
    "repeated": lambda item: [item, item],
    "stale": lambda item: [item.model_copy(update={"observed_at": ENDED - timedelta(hours=1, microseconds=1)})],
    "from the future": lambda item: [item.model_copy(update={"observed_at": ENDED + timedelta(minutes=6)})],
    "early": lambda item: [item.model_copy(update={"final_at": NOW + timedelta(microseconds=1)})],
    "final only when the run ended": lambda item: [item.model_copy(update={"observed_at": ENDED, "final_at": ENDED})],
    "unknown": lambda item: [item.model_copy(update={"state": "unknown"})],
    "attention": lambda item: [item.model_copy(update={"state": "attention"})],
    "renamed": lambda item: [item.model_copy(update={"key": item.key + "refused"})],
    "invalid": lambda item: [item.model_copy(update={"observed_at": "2026-07-29"})],
    "not a measurement": lambda item: [dict(item)],
}


#: These are accepted: what they say is the check's own words.
SPOKEN = {"attention", "unknown"}


def _without_positions(verdict):
    status, _, findings = verdict
    return status, sorted((f["key"], re.sub(r"number \d+", "number", f["detail"])) for f in findings)


@settings(deadline=None)  # a slow CI runner is not a failure
@given(KEYS, st.lists(st.tuples(st.integers(0, 4), st.sampled_from(sorted(FAULTS))), max_size=3), st.randoms())
def test_no_faulty_input_is_ok_or_repeated_and_the_order_never_matters(keys, faults, random):
    by_key = {key: [_m(key)] for key in keys}
    for index, fault in faults:
        key = keys[index % len(keys)]
        by_key[key] = FAULTS[fault](_m(key, detail="said" if fault in SPOKEN else "refused"))
    items = [item for found in by_key.values() for item in found]
    verdict = run_check.derive(items, frozenset(keys), NOW, ENDED)
    broken = {fault for _, fault in faults}
    assert (verdict[0] == "ok") == (not broken)
    if broken == {"attention"}:
        assert verdict[0] == "attention"
    assert "refused" not in json.dumps(verdict)
    random.shuffle(items)
    assert _without_positions(run_check.derive(items, frozenset(keys), NOW, ENDED)) == _without_positions(verdict)


@settings(deadline=None)
@given(st.integers(-90, 20), st.integers(-120, 30))
def test_an_ok_was_final_when_it_was_read_and_is_fresh_when_the_run_ends(read, final):
    """Minutes from the start of a run that takes ten."""
    item = _m().model_copy(update={"observed_at": NOW + timedelta(minutes=read), "final_at": NOW + timedelta(minutes=final)})
    status, _, _ = run_check.derive([item], ["a"], NOW, ENDED)
    assert (status == "ok") == (final <= min(read, 0) and -50 <= read <= 15)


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


@pytest.mark.parametrize("state, code, status", [("ok", 0, "ok"), ("attention", run_check.ATTENTION_EXIT, "attention"), ("unknown", 1, "error")])
def test_only_a_published_ok_exits_zero_and_only_a_published_attention_exits_three_and_the_record_says_when_it_goes_stale(s3, state, code, status):
    assert _run(lambda: _fresh(state)) == code
    record = _record(s3)
    assert record["status"] == status
    life = datetime.fromisoformat(record["valid_until"]) - datetime.fromisoformat(record["ran_at"])
    assert life == timedelta(minutes=90)


def test_a_finding_that_pages_fails_the_unit_whose_other_findings_only_reach_the_record(s3):
    quiet = _fresh("attention")
    loud = [quiet[0].model_copy(update={"key": "b", "pages": True})]
    assert _run(lambda: quiet + loud, expected=("a", "b")) == run_check.PAGING_EXIT
    assert _record(s3)["status"] == "attention"
    # Beside a key that could not be measured the check broke, and says so.
    assert _run(lambda: loud, expected=("a", "b")) == 1
    # What it says about an ok is nothing: only a finding pages.
    assert _run(lambda: [_fresh("ok")[0].model_copy(update={"pages": True})]) == 0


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
    assert _run(lambda: _fresh("attention")) == 1  # nobody can see what it found, so it did not work
    assert "invented-secret" not in caplog.text
    assert _record(s3) == before


def test_a_library_that_logs_raw_exception_text_does_not_reach_the_journal(monkeypatch, caplog, capsys):
    """Botocore's own refresh path: it logs the exception with its traceback before it raises."""
    def refresh():
        raise ConnectionError("invented-secret example.invalid")

    session = botocore.session.get_session()
    session._credentials = RefreshableCredentials("k", "s", "t", datetime.now(timezone.utc), refresh, "assume-role")
    client = session.create_client("s3", region_name="us-east-1")
    monkeypatch.setenv(fcr.ALLOW_TEST_WRITES_ENV, "1")
    monkeypatch.setattr("boto3.client", lambda _name: client)

    assert _run(lambda: _fresh("ok")) == 1
    assert "botocore.credentials logged at level WARNING; its text is withheld" in caplog.text
    assert "could not publish the check result (ConnectionError at" in caplog.text
    assert "invented-secret" not in caplog.text + "".join(capsys.readouterr())
    logging.getLogger("botocore.credentials").warning("after the run")  # other users keep their logs
    assert "after the run" in caplog.text


ROUTES = {
    "library log": ("logging.getLogger('lib').error('%s', SECRET)", "lib logged at level ERROR"),
    "library log with a traceback": ("""
try: fail()
except ValueError: logging.getLogger('lib').exception('x')""", "lib logged at level ERROR"),
    "failing log handler": ("""
class Bad(logging.Handler):
    def emit(self, record):
        try: fail()
        except ValueError: self.handleError(record)
logging.getLogger('lib').addHandler(Bad()); logging.getLogger('lib').error('x')""", "lib logged at level ERROR"),
    "warning": ("warnings.warn(SECRET)", "warning UserWarning; its text is withheld"),
    "thread": ("t = threading.Thread(target=fail); t.start(); t.join()", "uncaught ValueError at"),
    "finalizer": ("""
class Bad:
    def __del__(self): fail()
Bad()""", "uncaught ValueError at"),
    "library calls the hook": ("""
try: fail()
except ValueError: sys.excepthook(*sys.exc_info())""", "uncaught ValueError at"),
    "forgotten task": ("""
import asyncio, gc
async def forget():
    asyncio.ensure_future(later()); await asyncio.sleep(0.01); gc.collect()
async def later(): fail()
asyncio.run(forget())""", "asyncio logged at level ERROR"),
    "error": ("fail()", "measure: ValueError at"),
    "exit": ("raise SystemExit(SECRET)", "measure: SystemExit at"),
    "cancelled": ("import asyncio; raise asyncio.CancelledError(SECRET)", "measure: CancelledError at"),
    "interrupt": ("raise KeyboardInterrupt(SECRET)", "measure: KeyboardInterrupt at"),
    "interrupt while the error is handled": ("""
def interrupted(_exc): raise KeyboardInterrupt(SECRET)
module.failure_location, real = interrupted, module.failure_location
module.build = None
def restore(exc):
    return real(exc)
calls = iter([interrupted, restore])
module.failure_location = lambda exc: next(calls)(exc)
fail()""", "failed: KeyboardInterrupt at"),
    "second run": ("run()", "measure: RuntimeError at"),
    "exception group": ("raise BaseExceptionGroup(SECRET, [KeyboardInterrupt(SECRET)])",
                        "measure: BaseExceptionGroup at"),
}

SCRIPT = """
import logging, sys, threading, warnings
from nousergon_lib import run_check as module
SECRET = "invented" + "-secret"
CODE = compile(ROUTE, "route", "exec")  # exec of a string makes Python 3.13 die of SIGINT later, even if caught
def fail(): raise ValueError(SECRET)
def run(): return module.run_check("c", lambda: exec(CODE, globals()) or [], label="C", expected=("a",),
                                   bucket="example-bucket", cadence_minutes=1, grace_minutes=1)
def state(): return (logging.getLogRecordFactory(), logging.raiseExceptions, warnings.showwarning, sys.excepthook,
                     threading.excepthook, sys.unraisablehook, module._RUNNING.locked())
logging.basicConfig()
before = state()
code = run()
print("restored", state() == before)
sys.exit(code)
"""


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_no_route_to_the_journal_carries_exception_text(route, tmp_path):
    """A real process, because pytest replaces the hooks and handlers a scheduled run would use."""
    code, says = ROUTES[route]
    done = subprocess.run([sys.executable, "-c", f"ROUTE = {code!r}\n{SCRIPT}"], capture_output=True, text=True,
                          check=False, timeout=60, cwd=tmp_path)
    output = done.stdout + done.stderr
    assert "invented-secret" not in output
    assert "Traceback" not in output
    assert says in output
    assert "restored True" in output
    assert done.returncode == (130 if "interrupt" in route else 1)


def test_a_value_read_while_it_could_still_change_is_not_final_when_the_run_ends(s3):
    def measure():
        return [item.model_copy(update={"final_at": datetime.now(timezone.utc)}) for item in _fresh("ok")]

    assert _run(measure) == 1
    assert _record(s3)["findings"] == [{"key": "a", "detail": "not final yet when it was read"}]


def test_a_direct_run_writes_nothing_and_a_unit_without_the_flag_cannot_look_healthy(s3, capsys):
    assert _run(lambda: _fresh("ok"), publish=False) == 1
    assert _run(lambda: _fresh("attention"), publish=False) == 1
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


def test_an_event_is_marked_as_reported_only_after_its_record_is_stored(s3, monkeypatch, capsys, caplog):
    marked = []
    assert _run(lambda: _fresh("attention"), on_published=lambda: marked.append(_record(s3)["status"])) == run_check.ATTENTION_EXIT
    assert marked == ["attention"]

    def broken():
        raise RuntimeError("secret-text")

    def interrupted():
        logging.getLogger("lib").error("secret-text")
        raise KeyboardInterrupt("secret-text")

    assert _run(lambda: _fresh("attention"), on_published=broken) == 1  # not 3: the run did not finish its work
    assert (_run(lambda: _fresh("ok"), on_published=broken), _run(lambda: _fresh("ok"), on_published=interrupted)) == (1, 130)
    assert "secret-text" not in "".join(capsys.readouterr()) + caplog.text
    # An error record may lack the event, so it is not marked.
    assert _run(lambda: _fresh("unknown"), on_published=lambda: marked.append("error")) == 1
    monkeypatch.setattr(run_check, "emit", lambda *_args, **_kwargs: None)
    assert _run(lambda: _fresh("attention"), on_published=lambda: marked.append("lost")) == 1
    assert _run(lambda: _fresh("attention"), publish=False, on_published=lambda: marked.append("dry")) == 1
    assert marked == ["attention"]


def test_a_document_of_a_check_replaces_its_verdict(s3, capsys):
    assert _run(lambda: _fresh("ok"), document=lambda: {"as_of": "2030-01-02", "resources": []}) == 0
    assert (_record(s3)["as_of"], _record(s3)["resources"], _record(s3)["status"]) == ("2030-01-02", [], "ok")
    assert _run(lambda: _fresh("attention"), document=lambda: {"status": "ok"}) == 1
    assert "failed: ValueError" in capsys.readouterr().out


def test_a_measured_value_is_published_as_a_day_row(capsys):
    def measure():
        now = datetime.now(timezone.utc)
        return [_m("a").model_copy(update={"observed_at": now, "value": 3.5}),
                _m("b", "attention").model_copy(update={"observed_at": now, "value": 2})]

    started = datetime.now(timezone.utc).date().isoformat()
    assert _run(measure, expected=("a", "b"), publish=False) == 1
    envelope = json.loads(capsys.readouterr().out.split("\n{\"component\"")[0])
    assert envelope["rows"] == [{"day": started, "a": 3.5, "b": 2.0}]
