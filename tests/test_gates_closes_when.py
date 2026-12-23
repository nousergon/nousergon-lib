"""Offline checks of the ask grammar, API contracts, and failure containment."""

from __future__ import annotations

import datetime as dt
import io
import json

import pytest

from nousergon_lib import github_http
from nousergon_lib.fleet_check_result import SCHEMA_VERSION, key_for
from nousergon_lib.gates.clause import ClauseMisconfiguredError
from nousergon_lib.gates.closes_when import KINDS, Condition, measure, parse, read_latest

NOW = dt.datetime(2026, 7, 29, 15, tzinfo=dt.timezone.utc)


def record(**overrides: object) -> str:
    fields = {
        "schema_version": SCHEMA_VERSION,
        "check_id": "example_check",
        "status": "ok",
        "ran_at": (NOW - dt.timedelta(hours=1)).isoformat(),
        "cadence_minutes": 1440,
        "valid_until": None,
    }
    fields.update(overrides)
    return json.dumps(fields)


class ClientError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__("arn:aws:example:secret-text")
        self.response = {"Error": {"Code": code}}


class S3:
    def __init__(self, body: str | None = None, error: Exception | None = None, hours: int = 1) -> None:
        self.body = record() if body is None else body
        self.error = error
        self.hours = hours

    def get_object(self, *, Bucket: str, Key: str) -> dict:
        assert (Bucket, Key) == ("example-bucket", key_for("example_check"))
        if self.error:
            raise self.error
        return {"Body": io.BytesIO(self.body.encode())}

    def head_object(self, *, Bucket: str, Key: str) -> dict:
        assert (Bucket, Key) == ("example-bucket", "x.json")
        if self.error:
            raise self.error
        return {"LastModified": NOW - dt.timedelta(hours=self.hours)}


class CloudWatch:
    def __init__(self, state: str | None = "OK", composite: bool = False) -> None:
        self.state = state
        self.composite = composite

    def describe_alarms(self, *, AlarmNames: list[str], AlarmTypes: list[str]) -> dict:
        assert AlarmNames == ["example-alarm"]
        assert AlarmTypes == ["MetricAlarm", "CompositeAlarm"]
        return {
            "CompositeAlarms" if self.composite else "MetricAlarms": (
                [] if self.state is None else [{"StateValue": self.state}]
            )
        }


class SFN:
    def __init__(self, starts: list[dt.datetime] | None = None, matches: int = 1) -> None:
        self.starts = [NOW] if starts is None else starts
        self.matches = matches
        self.pages: list[str] = []

    def list_state_machines(self, *, nextToken: str = "") -> dict:
        self.pages.append(nextToken)
        if not nextToken:
            return {"stateMachines": [], "nextToken": "example-page"}
        assert nextToken == "example-page"
        return {
            "stateMachines": [
                {"name": "example-machine", "stateMachineArn": "arn:aws:states:example:machine"}
                for _ in range(self.matches)
            ]
        }

    def list_executions(self, *, stateMachineArn: str, statusFilter: str, maxResults: int) -> dict:
        assert stateMachineArn == "arn:aws:states:example:machine"
        assert (statusFilter, maxResults) == ("SUCCEEDED", 20)
        return {"executions": [{"startDate": start} for start in self.starts]}


def measured(text: str, *, s3: object | None = None, cloudwatch: object | None = None, sfn: object | None = None):
    conditions = parse(f"Closes-when: {text}")
    assert conditions is not None
    return measure(
        conditions,
        s3=S3() if s3 is None else s3,
        cloudwatch=CloudWatch() if cloudwatch is None else cloudwatch,
        sfn=SFN() if sfn is None else sfn,
        token="example-token",
        checks_bucket="example-bucket",
        now=NOW,
    )


def test_an_unknown_kind_fails_parse() -> None:
    for token in ("drift-ok:x", "nope:x", "alarm-ok", "alarm-ok:", ""):
        with pytest.raises(ClauseMisconfiguredError) as caught:
            parse(f"Closes-when: check-ok:example_check & {token}")
        assert str(caught.value) == f"unparseable clause {token!r}; kinds are {', '.join(KINDS)}"


def test_a_two_line_body_fails_parse() -> None:
    with pytest.raises(ClauseMisconfiguredError):
        parse("Closes-when: alarm-ok:example-alarm\nCloses-when: check-ok:example_check")


@pytest.mark.parametrize(
    "text",
    [
        "s3-fresh:s3://b/k@6",
        "sf-succeeded:m@2026-01-01T00:00:00",
        "issue-closed:repo#1",
        "alarm-ok:two words",
        "alarm-ok:name@param",
        "pr-landed:example/repo#0",
        "check-ok:a/b",
        "sf-succeeded:m@nonsense",
        "sf-succeeded:@2026-01-01T00:00:00Z",
        "s3-fresh:s3://b@6h",
    ],
)
def test_a_malformed_parameter_fails_parse(text: str) -> None:
    with pytest.raises(ClauseMisconfiguredError):
        parse(f"Closes-when: {text}")


def test_a_body_without_the_line_is_none_and_a_good_line_parses_every_clause(monkeypatch) -> None:
    assert parse("no line\n Closes-when: check-ok:example_check") is None
    assert KINDS == ("alarm-ok", "s3-fresh", "sf-succeeded", "issue-closed", "pr-landed", "check-ok")
    tokens = [
        "alarm-ok:example-alarm",
        "s3-fresh:s3://example-bucket/x.json@6h",
        "sf-succeeded:example-machine@2026-07-01T00:00:00Z",
        "issue-closed:example/repo#12",
        "pr-landed:example/repo#12",
        "check-ok:example_check",
    ]
    monkeypatch.setattr(
        github_http,
        "api_json",
        lambda *args: ({"state": "closed", "pull_request": {"merged_at": "2026-07-01T00:00:00Z"}}, ""),
    )
    text = " & ".join(f"`{token}`" for token in tokens)
    parsed = parse(f"Introduction\nCloses-when: {text}\r\nOther text")
    assert parsed is not None
    assert [cond.render() for cond in parsed] == tokens
    assert parsed[-1] == Condition("check-ok", "example_check")
    clauses = measured(text)
    assert [clause.name for clause in clauses] == tokens
    assert [clause.source for clause in clauses] == list(KINDS)
    assert all(clause.met and not clause.unmeasurable for clause in clauses)


def test_an_access_denied_read_is_unmeasurable_not_met() -> None:
    for text in ("s3-fresh:s3://example-bucket/x.json@6h", "check-ok:example_check"):
        clause = measured(text, s3=S3(error=ClientError("403")))[0]
        assert (clause.met, clause.unmeasurable) == (False, True)


def test_a_404_on_s3_fresh_is_unmet_while_a_403_is_unmeasurable() -> None:
    text = "s3-fresh:s3://example-bucket/x.json@6h"
    for code in ("404", "NoSuchKey", "NotFound", "403", "AccessDenied"):
        clause = measured(text, s3=S3(error=ClientError(code)))[0]
        assert (clause.met, clause.unmeasurable) == (False, code in ("403", "AccessDenied"))
    for hours, expected in ((1, True), (6, True), (7, False)):
        clause = measured(text, s3=S3(hours=hours))[0]
        assert (clause.met, clause.unmeasurable) == (expected, False)


def test_an_overdue_ok_record_is_unmeasurable() -> None:
    for overrides in (
        {"valid_until": (NOW - dt.timedelta(seconds=1)).isoformat()},
        {"cadence_minutes": 29},
        {"cadence_minutes": 29, "status": "attention"},
    ):
        clause = measured("check-ok:example_check", s3=S3(record(**overrides)))[0]
        assert (clause.met, clause.unmeasurable) == (False, True)
        assert "overdue" in clause.detail
    for overrides in (
        {},
        {"cadence_minutes": None, "ran_at": "2020-01-01T00:00:00Z"},
        {"cadence_minutes": 30},
        {"valid_until": NOW.isoformat(), "cadence_minutes": 1},
    ):
        body = record(**overrides)
        clause = measured("check-ok:example_check", s3=S3(body))[0]
        assert (clause.met, clause.unmeasurable) == (True, False)
        assert clause.as_of == json.loads(body)["ran_at"]
    for status in ("attention", "error"):
        clause = measured("check-ok:example_check", s3=S3(record(status=status)))[0]
        assert (clause.met, clause.unmeasurable) == (False, False)


def test_a_future_or_zoneless_ran_at_is_unmeasurable() -> None:
    for stamp in ("2026-07-30T00:00:00Z", "2026-07-29T14:00:00", "invalid"):
        clause = measured("check-ok:example_check", s3=S3(record(ran_at=stamp)))[0]
        assert (clause.met, clause.unmeasurable) == (False, True)


def test_a_published_clause_carries_no_exception_text(monkeypatch) -> None:
    def fail(*args, **kwargs):
        raise RuntimeError("arn:aws:example:secret-text")

    monkeypatch.setattr(CloudWatch, "describe_alarms", fail)
    monkeypatch.setattr(SFN, "list_state_machines", fail)
    monkeypatch.setattr(github_http, "api_json", fail)
    for text in (
        "alarm-ok:example-alarm",
        "sf-succeeded:example-machine@2026-01-01T00:00:00Z",
        "issue-closed:example/repo#12",
        "pr-landed:example/repo#12",
        "s3-fresh:s3://example-bucket/x.json@6h",
        "check-ok:example_check",
    ):
        clause = measured(text, s3=S3(error=RuntimeError("arn:aws:example:secret-text")))[0]
        assert (clause.met, clause.unmeasurable) == (False, True)
        assert "secret-text" not in json.dumps(clause.to_dict())
        assert "RuntimeError" in clause.detail
    clauses = measured("alarm-ok:example-alarm & check-ok:example_check")
    assert clauses[0].unmeasurable and clauses[1].met


def test_read_latest_refuses_a_record_of_another_check() -> None:
    for body in (
        record(check_id="other_check"),
        record(schema_version=999),
        record(status="unknown"),
        record(ran_at=None),
        "[]",
        "null",
        "invalid json",
    ):
        with pytest.raises(ValueError):
            read_latest("example_check", s3=S3(body), bucket="example-bucket")
        assert measured("check-ok:example_check", s3=S3(body))[0].unmeasurable
    assert read_latest("example_check", s3=S3(), bucket="example-bucket")["status"] == "ok"
    error = ClientError("403")
    with pytest.raises(ClientError) as caught:
        read_latest("example_check", s3=S3(error=error), bucket="example-bucket")
    assert caught.value is error


@pytest.mark.parametrize("kind", ["issue-closed", "pr-landed"])
@pytest.mark.parametrize("state,expected", [("open", False), ("closed", True), ("unknown", None)])
@pytest.mark.parametrize("merged", [None, "2026-07-01T00:00:00Z"])
def test_github_object_response_is_measured_without_a_list_wrapper(monkeypatch, kind, state, expected, merged):
    calls = []

    def api_json(method, path, token):
        calls.append((method, path, token))
        return {"state": state, "pull_request": {"merged_at": merged}}, ""

    monkeypatch.setattr(github_http, "api_json", api_json)
    clause = measured(f"{kind}:example/repo#12")[0]
    assert calls == [("GET", "/repos/example/repo/issues/12", "example-token")]
    assert (clause.met, clause.unmeasurable) == (expected is True, expected is None)
    if kind == "pr-landed" and state == "closed":
        assert clause.detail == ("merged" if merged else "closed without merging")


@pytest.mark.parametrize("payload", [None, [], [{"state": "closed"}], "closed", 1])
def test_malformed_github_payload_never_counts_as_closed(monkeypatch, payload):
    monkeypatch.setattr(github_http, "api_json", lambda *args: (payload, ""))
    for kind in ("issue-closed", "pr-landed"):
        assert measured(f"{kind}:example/repo#12")[0].unmeasurable
    monkeypatch.setattr(github_http, "api_json", lambda *args: ({"state": "closed"}, ""))
    assert measured("pr-landed:example/repo#12")[0].detail == "not a pull request"


def test_state_machine_name_requires_one_match_across_pages_and_a_strictly_later_start():
    text = f"sf-succeeded:example-machine@{NOW.isoformat()}"
    for starts, expected in (([], False), ([NOW], False), ([NOW + dt.timedelta(seconds=1)], True)):
        sfn = SFN(starts)
        clause = measured(text, sfn=sfn)[0]
        assert (clause.met, clause.unmeasurable) == (expected, False)
        assert sfn.pages == ["", "example-page"]
    for count in (0, 2):
        assert measured(text, sfn=SFN(matches=count))[0].unmeasurable
    sfn = SFN()
    assert measured("sf-succeeded:arn:aws:states:example:machine@2026-01-01T00:00:00Z", sfn=sfn)[0].met
    assert sfn.pages == []


def test_alarm_state_and_composite_alarm_are_read_now():
    for state, expected in (("OK", True), ("ALARM", False), ("INSUFFICIENT_DATA", False), (None, None)):
        for composite in (False, True):
            clause = measured("alarm-ok:example-alarm", cloudwatch=CloudWatch(state, composite))[0]
            assert (clause.met, clause.unmeasurable) == (expected is True, expected is None)
