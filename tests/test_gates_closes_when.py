"""Refuse dropped clauses, false healthy readings, and published exception text."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone

import pytest
from botocore.exceptions import ClientError

from nousergon_lib import github_http
from nousergon_lib.gates.clause import Clause, ClauseMisconfiguredError
from nousergon_lib.gates.closes_when import KINDS, LINE, Condition, measure, parse, read_latest

NOW = datetime(2026, 7, 29, 16, tzinfo=timezone.utc)


class S3:
    def __init__(self, payload=None, *, modified=NOW, error=None):
        self.payload = payload
        self.modified = modified
        self.error = error
        self.calls = []

    def get_object(self, **kwargs):
        self.calls.append(("get_object", kwargs))
        if self.error:
            raise self.error
        return {"Body": io.BytesIO(json.dumps(self.payload).encode())}

    def head_object(self, **kwargs):
        self.calls.append(("head_object", kwargs))
        if self.error:
            raise self.error
        return {"LastModified": self.modified}


class CloudWatch:
    def __init__(self, **response):
        self.response = response
        self.calls = []

    def describe_alarms(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


class Sfn:
    def __init__(self, pages, executions):
        self.pages = pages
        self.executions = executions
        self.calls = []

    def list_state_machines(self, **kwargs):
        self.calls.append(("machines", kwargs))
        return self.pages[len(self.calls) - 1]

    def list_executions(self, **kwargs):
        self.calls.append(("executions", kwargs))
        return {"executions": self.executions}


def _one(c: Condition, **overrides) -> Clause:
    kwargs = {
        "s3": S3(),
        "cloudwatch": CloudWatch(),
        "sfn": Sfn([], []),
        "token": "",
        "checks_bucket": "checks",
        "now": NOW,
    }
    kwargs.update(overrides)
    clauses = measure([c], **kwargs)
    assert len(clauses) == 1
    clause = clauses[0]
    assert clause.name == c.render()
    assert clause.source == c.kind
    assert clause.requirement
    if clause.unmeasurable:
        assert not clause.met
    return clause


def _record(**overrides):
    record = {
        "schema_version": 1,
        "check_id": "example_check",
        "status": "ok",
        "ran_at": (NOW - timedelta(hours=1)).isoformat(),
        "cadence_minutes": 1440,
        "valid_until": (NOW + timedelta(days=1)).isoformat(),
    }
    record.update(overrides)
    return record


def _error(code):
    return ClientError({"Error": {"Code": code, "Message": "arn:aws:example:secret-text"}}, "HeadObject")


def test_an_unknown_kind_fails_parse():
    for token in ("drift-ok:x", "nope:x", "check-ok", "check-ok:", ""):
        with pytest.raises(ClauseMisconfiguredError) as caught:
            parse(f"Closes-when: {token}")
        assert str(caught.value) == f"unparseable clause {token!r}; kinds are {', '.join(KINDS)}"
    with pytest.raises(ClauseMisconfiguredError):
        parse("Closes-when: check-ok:example_check & nope:x")


def test_a_two_line_body_fails_parse():
    with pytest.raises(ClauseMisconfiguredError):
        parse("Closes-when: check-ok:example_check\nCloses-when: alarm-ok:example-alarm")


@pytest.mark.parametrize(
    "expression",
    [
        "s3-fresh:s3://b/k@6",
        "s3-fresh:s3://b@6h",
        "s3-fresh:s3:///k@6h",
        "s3-fresh:https://b/k@6h",
        "sf-succeeded:m@2026-01-01T00:00:00",
        "sf-succeeded:m@invalid",
        "sf-succeeded:@2026-01-01T00:00:00Z",
        "issue-closed:repo#1",
        "issue-closed:example/repo#0",
        "pr-landed:repo#1",
        "alarm-ok:a b",
        "alarm-ok:a@b",
        "check-ok:a b",
    ],
)
def test_a_malformed_parameter_fails_parse(expression):
    with pytest.raises(ClauseMisconfiguredError):
        parse(f"Closes-when: {expression}")


def test_a_body_without_the_line_is_none_and_a_good_line_parses_every_clause():
    assert parse("No line here") is None
    assert parse("see Closes-when: check-ok:example_check") is None
    body = (
        "Intro\nCloses-when:\t alarm-ok:example-alarm & `s3-fresh:s3://example-bucket/x.json@6h` & "
        "sf-succeeded:example-machine@2026-07-01T00:00:00Z & issue-closed:example/repo#12 & "
        "pr-landed:example/repo#13 & check-ok:example_check\r\nEnd"
    )
    expected = [
        Condition("alarm-ok", "example-alarm"),
        Condition("s3-fresh", "s3://example-bucket/x.json", "6h"),
        Condition("sf-succeeded", "example-machine", "2026-07-01T00:00:00Z"),
        Condition("issue-closed", "example/repo#12"),
        Condition("pr-landed", "example/repo#13"),
        Condition("check-ok", "example_check"),
    ]
    assert parse(body) == expected
    assert KINDS == tuple(c.kind for c in expected)
    assert expected[1].render() == "s3-fresh:s3://example-bucket/x.json@6h"
    assert LINE.search(body).group("expr").endswith("check-ok:example_check")


def test_an_access_denied_read_is_unmeasurable_not_met():
    for c in (Condition("s3-fresh", "s3://example-bucket/x.json", "6h"), Condition("check-ok", "example_check")):
        s3 = S3(error=_error("403"))
        clause = _one(c, s3=s3)
        assert clause.unmeasurable
        assert not clause.met
        assert s3.calls[0][0] == ("head_object" if c.kind == "s3-fresh" else "get_object")


@pytest.mark.parametrize("code", ["404", "NoSuchKey", "NotFound", "403", "AccessDenied", "SlowDown"])
def test_a_404_on_s3_fresh_is_unmet_while_a_403_is_unmeasurable(code):
    s3 = S3(error=_error(code))
    clause = _one(Condition("s3-fresh", "s3://example-bucket/x.json", "6h"), s3=s3)
    assert not clause.met
    assert clause.unmeasurable == (code not in ("404", "NoSuchKey", "NotFound"))
    if not clause.unmeasurable:
        assert clause.detail == "the object does not exist"
    assert s3.calls == [("head_object", {"Bucket": "example-bucket", "Key": "x.json"})]


@pytest.mark.parametrize("age,met", [(timedelta(hours=6), True), (timedelta(hours=6, seconds=1), False)])
def test_s3_fresh_does_not_extend_the_freshness_bound(age, met):
    clause = _one(Condition("s3-fresh", "s3://example-bucket/x.json", "6h"), s3=S3(modified=NOW - age))
    assert clause.met == met
    assert not clause.unmeasurable


def test_an_overdue_ok_record_is_unmeasurable():
    for record in (
        _record(valid_until=(NOW - timedelta(seconds=1)).isoformat()),
        _record(valid_until=None, ran_at=(NOW - timedelta(days=2, seconds=1)).isoformat()),
    ):
        clause = _one(Condition("check-ok", "example_check"), s3=S3(record))
        assert clause.unmeasurable
        assert clause.as_of == record["ran_at"]
    for record in (
        _record(),
        _record(valid_until=NOW.isoformat()),
        _record(valid_until=None, ran_at=(NOW - timedelta(days=2)).isoformat()),
        _record(valid_until=None, cadence_minutes=None, ran_at=(NOW - timedelta(days=100)).isoformat()),
    ):
        s3 = S3(record)
        clause = _one(Condition("check-ok", "example_check"), s3=s3)
        assert clause.met
        assert clause.as_of == record["ran_at"]
        assert s3.calls == [("get_object", {"Bucket": "checks", "Key": "ops/checks/example_check/latest.json"})]


@pytest.mark.parametrize("ran_at", ["2026-07-29T17:00:00+00:00", "2026-07-29T15:00:00", "not a time"])
def test_a_future_or_zoneless_ran_at_is_unmeasurable(ran_at):
    assert _one(Condition("check-ok", "example_check"), s3=S3(_record(ran_at=ran_at))).unmeasurable


@pytest.mark.parametrize(
    "override",
    [
        {"valid_until": "invalid"},
        {"valid_until": "2026-07-30T00:00:00"},
        {"valid_until": 12},
        {"valid_until": None, "cadence_minutes": "daily"},
        {"valid_until": None, "cadence_minutes": True},
    ],
)
def test_a_malformed_freshness_record_never_reads_healthy(override):
    assert _one(Condition("check-ok", "example_check"), s3=S3(_record(**override))).unmeasurable


@pytest.mark.parametrize("status", ["attention", "error"])
def test_a_current_failed_check_is_unmet_and_a_stale_one_is_unknown(status):
    c = Condition("check-ok", "example_check")
    clause = _one(c, s3=S3(_record(status=status)))
    assert not clause.met and not clause.unmeasurable
    assert clause.as_of == _record()["ran_at"]
    assert _one(c, s3=S3(_record(status=status, valid_until=(NOW - timedelta(seconds=1)).isoformat()))).unmeasurable


def test_a_published_clause_carries_no_exception_text(monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("arn:aws:example:secret-text")

    class Broken:
        head_object = get_object = describe_alarms = list_state_machines = fail

    monkeypatch.setattr(github_http, "api_json", fail)
    conditions = parse(
        "Closes-when: alarm-ok:example-alarm & s3-fresh:s3://example-bucket/x.json@6h & "
        "sf-succeeded:example-machine@2026-07-01T00:00:00Z & issue-closed:example/repo#12 & "
        "pr-landed:example/repo#12 & check-ok:example_check"
    )
    clauses = measure(
        conditions, s3=Broken(), cloudwatch=Broken(), sfn=Broken(), token="", checks_bucket="checks", now=NOW
    )
    assert [c.name for c in clauses] == [c.render() for c in conditions]
    for clause in clauses:
        assert clause.unmeasurable and not clause.met
        assert clause.detail.startswith("could not measure: RuntimeError at ")
        assert "secret-text" not in json.dumps(clause.to_dict())


def test_read_latest_refuses_a_record_of_another_check():
    with pytest.raises(ValueError):
        read_latest("example_check", s3=S3(_record(check_id="other_check")), bucket="checks")


@pytest.mark.parametrize(
    "payload", [[], None, _record(schema_version=2), _record(status="unknown"), _record(ran_at=None)]
)
def test_read_latest_refuses_an_invalid_envelope(payload):
    with pytest.raises(ValueError):
        read_latest("example_check", s3=S3(payload), bucket="checks")


def test_read_latest_preserves_storage_errors():
    error = _error("AccessDenied")
    with pytest.raises(ClientError) as caught:
        read_latest("example_check", s3=S3(error=error), bucket="checks")
    assert caught.value is error


@pytest.mark.parametrize(
    "kind,state,pull,met,unknown,detail",
    [
        ("issue-closed", "closed", None, True, False, "closed"),
        ("issue-closed", "open", None, False, False, "open"),
        ("issue-closed", "invalid", None, False, True, "recognized"),
        ("pr-landed", "closed", {"merged_at": "2026-07-01T00:00:00Z"}, True, False, "merged"),
        ("pr-landed", "closed", {}, True, False, "closed without merging"),
        ("pr-landed", "open", {}, False, False, "open"),
        ("pr-landed", "closed", None, False, True, "not a pull request"),
        ("pr-landed", "invalid", {}, False, True, "recognized"),
    ],
)
def test_github_states_do_not_confuse_closed_issues_and_landed_pulls(
    monkeypatch, kind, state, pull, met, unknown, detail
):
    calls = []

    def api(method, path, token):
        calls.append((method, path, token))
        payload = {"state": state}
        if pull is not None:
            payload["pull_request"] = pull
        return payload, ""

    monkeypatch.setattr(github_http, "api_json", api)
    clause = _one(Condition(kind, "example/repo#12"), token="example-token")
    assert (clause.met, clause.unmeasurable) == (met, unknown)
    assert detail in clause.detail
    assert calls == [("GET", "/repos/example/repo/issues/12", "example-token")]


@pytest.mark.parametrize(
    "alarms,met,unknown",
    [
        ([], False, True),
        ([{"StateValue": "OK"}], True, False),
        ([{"StateValue": "ALARM"}], False, False),
        ([{"StateValue": "INSUFFICIENT_DATA"}], False, False),
    ],
)
@pytest.mark.parametrize("alarm_type", ["MetricAlarms", "CompositeAlarms"])
def test_missing_alarms_are_unknown_and_non_ok_alarms_are_unmet(alarms, met, unknown, alarm_type):
    client = CloudWatch(**{alarm_type: alarms})
    clause = _one(Condition("alarm-ok", "example-alarm"), cloudwatch=client)
    assert (clause.met, clause.unmeasurable) == (met, unknown)
    assert client.calls == [{"AlarmNames": ["example-alarm"], "AlarmTypes": ["MetricAlarm", "CompositeAlarm"]}]


@pytest.mark.parametrize("offset,met", [(1, True), (0, False), (-1, False)])
def test_sf_succeeded_pages_names_and_requires_a_strictly_later_start(offset, met):
    arn = "arn:aws:states:example:machine"
    client = Sfn(
        [
            {"stateMachines": [], "nextToken": "page-two"},
            {"stateMachines": [{"name": "example-machine", "stateMachineArn": arn}]},
        ],
        [{"startDate": NOW + timedelta(seconds=offset)}],
    )
    clause = _one(Condition("sf-succeeded", "example-machine", NOW.isoformat()), sfn=client)
    assert clause.met == met and not clause.unmeasurable
    assert client.calls == [
        ("machines", {}),
        ("machines", {"nextToken": "page-two"}),
        ("executions", {"stateMachineArn": arn, "statusFilter": "SUCCEEDED", "maxResults": 20}),
    ]
    direct = Sfn([], [])
    assert not _one(Condition("sf-succeeded", arn, NOW.isoformat()), sfn=direct).met
    assert len(direct.calls) == 1 and direct.calls[0][0] == "executions"


@pytest.mark.parametrize("count", [0, 2])
def test_sf_succeeded_refuses_missing_or_ambiguous_names(count):
    machine = {"name": "example-machine", "stateMachineArn": "arn:aws:states:example:machine"}
    client = Sfn([{"stateMachines": [machine] * count}], [])
    assert _one(Condition("sf-succeeded", "example-machine", NOW.isoformat()), sfn=client).unmeasurable
    assert client.calls == [("machines", {})]
