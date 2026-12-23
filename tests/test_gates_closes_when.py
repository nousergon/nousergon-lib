"""Tests for the ``Closes-when:`` grammar and its measurements.

Each test is named for the production failure it prevents: a dropped clause reading
as held, an unreadable record rendering as met, or an exception's text carrying an
ARN or token into a published clause.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from nousergon_lib import github_http
from nousergon_lib.gates.clause import ClauseMisconfiguredError
from nousergon_lib.gates.closes_when import KINDS, LINE, Condition, measure, parse, read_latest

NOW = datetime(2026, 7, 29, 16, 0, tzinfo=timezone.utc)


class _Body:
    def __init__(self, payload: object) -> None:
        self._raw = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self._raw


class RecordingS3:
    """``get_object`` over one payload, or raising one error."""

    def __init__(self, payload: object = None, error: BaseException | None = None) -> None:
        self.payload = payload
        self.error = error
        self.calls: list[tuple[str, str]] = []

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, object]:
        self.calls.append((Bucket, Key))
        if self.error is not None:
            raise self.error
        return {"Body": _Body(self.payload)}


class FakeS3:
    """``head_object`` over one in-memory object table; a value may be an error to raise."""

    def __init__(self, objects: dict[tuple[str, str], object]) -> None:
        self.objects = objects
        self.calls: list[tuple[str, str]] = []

    def head_object(self, *, Bucket: str, Key: str) -> object:
        self.calls.append((Bucket, Key))
        value = self.objects[(Bucket, Key)]
        if isinstance(value, Exception):
            raise value
        return value


class FakeCloudWatch:
    def __init__(self, alarms: list[dict[str, object]]) -> None:
        self.alarms = alarms
        self.calls: list[dict[str, object]] = []

    def describe_alarms(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(kwargs)
        return {"MetricAlarms": self.alarms}


class FakeSfn:
    def __init__(self, machines: list[dict[str, str]], executions: list[dict[str, object]]) -> None:
        self.machines = machines
        self.executions = executions

    def list_state_machines(self, **kwargs: object) -> dict[str, object]:
        return {"stateMachines": self.machines}

    def list_executions(self, **kwargs: object) -> dict[str, object]:
        return {"executions": self.executions}


class ClientError(Exception):
    """A boto3-shaped error: its text is what must never be published."""

    def __init__(self, code: str, text: str = "arn:aws:example:secret-text") -> None:
        super().__init__(text)
        self.response = {"Error": {"Code": code}}


def _measure_one(condition: Condition, **kwargs: object):
    defaults: dict[str, object] = {
        "s3": FakeS3({}),
        "cloudwatch": FakeCloudWatch([]),
        "sfn": FakeSfn([], []),
        "token": "",
        "checks_bucket": "checks",
        "now": NOW,
    }
    defaults.update(kwargs)
    clauses = measure([condition], **defaults)  # type: ignore[arg-type]
    assert len(clauses) == 1
    return clauses[0]


def _record(**overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "schema_version": 1,
        "check_id": "example_check",
        "label": "Example",
        "ran_at": "2026-07-29T15:00:00+00:00",
        "status": "ok",
        "summary": "one line",
        "cadence_minutes": 1440,
        "valid_until": "2026-07-30T16:00:00+00:00",
        "deep_link": None,
        "findings": [],
    }
    record.update(overrides)
    return record


def test_an_unknown_kind_fails_parse() -> None:
    for expression in ("drift-ok:x", "nope:x"):
        with pytest.raises(ClauseMisconfiguredError):
            parse(f"Closes-when: {expression}")
    assert "drift-ok" not in KINDS


def test_a_two_line_body_fails_parse() -> None:
    body = "Closes-when: issue-closed:example/repo#12\n\nCloses-when: check-ok:example_check\n"
    with pytest.raises(ClauseMisconfiguredError):
        parse(body)


def test_a_malformed_parameter_fails_parse() -> None:
    for expression in (
        "s3-fresh:s3://b/k@6",
        "sf-succeeded:m@2026-01-01T00:00:00",
        "issue-closed:repo#1",
    ):
        with pytest.raises(ClauseMisconfiguredError):
            parse(f"Closes-when: {expression}")


def test_a_body_without_the_line_is_none_and_a_good_line_parses_every_clause() -> None:
    assert parse("No line here.\n") is None
    body = (
        "Closes-when: alarm-ok:example-alarm & "
        "`s3-fresh:s3://example-bucket/x.json@6h` & "
        "sf-succeeded:example-machine@2026-07-01T00:00:00Z & "
        "issue-closed:example/repo#12 & "
        "pr-landed:example/repo#13 & "
        "check-ok:example_check\n"
    )
    conditions = parse(body)
    assert conditions == [
        Condition("alarm-ok", "example-alarm"),
        Condition("s3-fresh", "s3://example-bucket/x.json", "6h"),
        Condition("sf-succeeded", "example-machine", "2026-07-01T00:00:00Z"),
        Condition("issue-closed", "example/repo#12"),
        Condition("pr-landed", "example/repo#13"),
        Condition("check-ok", "example_check"),
    ]
    assert KINDS == ("alarm-ok", "s3-fresh", "sf-succeeded", "issue-closed", "pr-landed", "check-ok")
    assert conditions is not None
    assert conditions[1].render() == "s3-fresh:s3://example-bucket/x.json@6h"


def test_an_access_denied_read_is_unmeasurable_not_met() -> None:
    fresh = _measure_one(
        Condition("s3-fresh", "s3://example-bucket/x.json", "6h"),
        s3=RecordingS3(error=ClientError("403")),
    )
    assert fresh.unmeasurable is True
    assert fresh.met is False

    check = _measure_one(Condition("check-ok", "example_check"), s3=RecordingS3(error=ClientError("AccessDenied")))
    assert check.unmeasurable is True
    assert check.met is False


def test_a_404_on_s3_fresh_is_unmet_while_a_403_is_unmeasurable() -> None:
    missing = _measure_one(
        Condition("s3-fresh", "s3://example-bucket/x.json", "6h"),
        s3=FakeS3({("example-bucket", "x.json"): ClientError("404")}),
    )
    assert missing.met is False
    assert missing.unmeasurable is False
    assert "does not exist" in missing.detail

    denied = _measure_one(
        Condition("s3-fresh", "s3://example-bucket/x.json", "6h"),
        s3=FakeS3({("example-bucket", "x.json"): ClientError("403")}),
    )
    assert denied.unmeasurable is True
    assert "secret-text" not in repr(denied.to_dict())

    fresh = _measure_one(
        Condition("s3-fresh", "s3://example-bucket/x.json", "6h"),
        s3=FakeS3({("example-bucket", "x.json"): {"LastModified": NOW - timedelta(hours=1)}}),
    )
    assert fresh.met is True
    assert fresh.unmeasurable is False


def test_an_overdue_ok_record_is_unmeasurable() -> None:
    past_valid = _measure_one(
        Condition("check-ok", "example_check"),
        s3=RecordingS3(_record(valid_until="2026-07-29T15:30:00+00:00")),
    )
    assert past_valid.unmeasurable is True

    # The cadence rule: 2 x a small cadence has already elapsed since `ran_at`.
    # The default fixture's cadence is 1440 minutes (a 48h window), which a `ran_at`
    # one hour before NOW has not passed, so the cadence here is one hour.
    past_cadence = _measure_one(
        Condition("check-ok", "example_check"),
        s3=RecordingS3(_record(valid_until=None, cadence_minutes=1, ran_at="2026-07-29T15:00:00+00:00")),
    )
    assert past_cadence.unmeasurable is True
    assert past_cadence.met is False

    fresh = _measure_one(Condition("check-ok", "example_check"), s3=RecordingS3(_record()))
    assert fresh.met is True
    assert fresh.as_of == "2026-07-29T15:00:00+00:00"

    no_cadence = _measure_one(
        Condition("check-ok", "example_check"),
        s3=RecordingS3(_record(cadence_minutes=None, valid_until=None)),
    )
    assert no_cadence.met is True


def test_a_future_or_zoneless_ran_at_is_unmeasurable() -> None:
    future = _measure_one(
        Condition("check-ok", "example_check"),
        s3=RecordingS3(_record(ran_at="2026-07-29T17:00:00+00:00")),
    )
    assert future.unmeasurable is True

    zoneless = _measure_one(
        Condition("check-ok", "example_check"),
        s3=RecordingS3(_record(ran_at="2026-07-29T15:00:00")),
    )
    assert zoneless.unmeasurable is True


def test_a_published_clause_carries_no_exception_text() -> None:
    s3 = RecordingS3(error=RuntimeError("arn:aws:example:secret-text"))
    clause = _measure_one(Condition("check-ok", "example_check"), s3=s3)
    assert clause.unmeasurable is True
    assert "secret-text" not in repr(clause.to_dict())


def test_read_latest_refuses_a_record_of_another_check() -> None:
    with pytest.raises(ValueError):
        read_latest("example_check", s3=RecordingS3(_record(check_id="other_check")), bucket="checks")


def test_the_github_kinds_call_the_patched_api_json(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str, str]] = []

    def fake_api_json(method: str, path: str, token: str, body: object = None) -> tuple[object, str]:
        seen.append((method, path, token))
        return [{"state": "closed", "pull_request": {"merged_at": "2026-07-01T00:00:00Z"}}], ""

    monkeypatch.setattr(github_http, "api_json", fake_api_json)
    landed = _measure_one(Condition("pr-landed", "example/repo#12"), token="example-token")
    assert landed.met is True
    assert "merged" in landed.detail
    assert seen == [("GET", "/repos/example/repo/issues/12", "example-token")]

    closed = _measure_one(Condition("issue-closed", "example/repo#12"), token="example-token")
    assert closed.met is True


def test_an_alarm_not_in_ok_state_is_unmet_and_an_absent_one_is_unmeasurable() -> None:
    unmet = _measure_one(
        Condition("alarm-ok", "example-alarm"),
        cloudwatch=FakeCloudWatch([{"StateValue": "ALARM"}]),
    )
    assert unmet.met is False
    assert unmet.unmeasurable is False

    absent = _measure_one(Condition("alarm-ok", "example-alarm"), cloudwatch=FakeCloudWatch([]))
    assert absent.unmeasurable is True


def test_sf_succeeded_resolves_a_name_and_compares_start_dates() -> None:
    sfn = FakeSfn(
        [{"name": "example-machine", "stateMachineArn": "arn:aws:states:example:machine"}],
        [{"startDate": NOW - timedelta(days=1)}],
    )
    met = _measure_one(Condition("sf-succeeded", "example-machine", "2026-07-01T00:00:00+00:00"), sfn=sfn)
    assert met.met is True

    stale = _measure_one(Condition("sf-succeeded", "example-machine", "2026-07-29T00:00:00+00:00"), sfn=sfn)
    assert stale.met is False

    unknown = _measure_one(Condition("sf-succeeded", "other-machine", "2026-07-01T00:00:00+00:00"), sfn=sfn)
    assert unknown.unmeasurable is True


def test_a_clause_with_a_space_or_a_bare_repo_refuses() -> None:
    for expression in ("check-ok:a b", "alarm-ok:a b", "pr-landed:repo#1"):
        with pytest.raises(ClauseMisconfiguredError):
            parse(f"Closes-when: {expression}")


def test_the_line_is_found_only_at_the_start_of_a_line() -> None:
    found = LINE.search("Closes-when: check-ok:example_check")
    assert found is not None
    assert found.group("expr") == "check-ok:example_check"
    assert parse("see Closes-when: check-ok:example_check\n") is None
