"""Tests for the ``Closes-when:`` grammar and its measurements.

Each test is named for the production failure it prevents. Every fake is a small
class defined here, and every name in it — ``example-alarm``, the example bucket
and key ``s3://example-bucket/x.json``, ``example/repo#12``, ``example_check`` —
is invented, so nothing here depends on a real account, bucket or issue.
"""

from __future__ import annotations

import datetime as dt
import json

import pytest

from nousergon_lib import github_http
from nousergon_lib.fleet_check_result import SCHEMA_VERSION, key_for
from nousergon_lib.gates import closes_when
from nousergon_lib.gates.clause import Clause, ClauseMisconfiguredError
from nousergon_lib.gates.closes_when import Condition, measure, parse, read_latest

NOW = dt.datetime(2026, 7, 29, 15, 0, tzinfo=dt.timezone.utc)

LINE_TEXT = (
    "An ask.\n"
    "Closes-when: check-ok:example_check & `alarm-ok:example-alarm`"
    " & s3-fresh:s3://example-bucket/x.json@6h & sf-succeeded:example-machine@2026-07-01T00:00:00Z"
    " & issue-closed:example/repo#12 & pr-landed:example/repo#13\n"
)


# --------------------------------------------------------------------------- #
# Small fakes — boto3-shaped, and nothing more
# --------------------------------------------------------------------------- #


class _Body:
    """An S3 object body: ``read()`` returns the stored bytes."""

    def __init__(self, text: str) -> None:
        self._raw = text.encode("utf-8")

    def read(self) -> bytes:
        return self._raw


def _client_error(code: str) -> Exception:
    """A botocore ``ClientError``-shaped exception, without importing botocore."""
    error = type("ClientError", (Exception,), {})("an S3 call failed")
    error.response = {"Error": {"Code": code, "Message": "an S3 call failed"}}  # type: ignore[attr-defined]
    return error


def _record(**overrides: object) -> str:
    """One published check record as JSON text, with the envelope's required fields."""
    fields: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "check_id": "example_check",
        "label": "Example",
        "ran_at": "2026-07-29T14:00:00+00:00",
        "status": "ok",
        "summary": "one line",
        "cadence_minutes": 1440,
        "valid_until": None,
        "deep_link": None,
        "findings": [],
    }
    fields.update(overrides)
    return json.dumps(fields)


class _S3:
    """``get_object`` over a key -> text map, and ``head_object`` over an error map.

    ``errors`` names a key whose read raises that exception instead, so a test can
    ask what a refused read becomes without inventing a second fake.
    """

    def __init__(
        self,
        objects: dict[str, str] | None = None,
        errors: dict[str, Exception] | None = None,
        modified: dt.datetime | None = None,
    ) -> None:
        self.objects = objects or {}
        self.errors = errors or {}
        self.modified = modified or NOW - dt.timedelta(hours=1)
        self.calls: list[tuple[str, str]] = []

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, object]:  # noqa: N803 - boto3's names
        self.calls.append((Bucket, Key))
        if Key in self.errors:
            raise self.errors[Key]
        return {"Body": _Body(self.objects[Key])}

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, object]:  # noqa: N803 - boto3's names
        self.calls.append((Bucket, Key))
        if Key in self.errors:
            raise self.errors[Key]
        return {"LastModified": self.modified}


class _CloudWatch:
    """``describe_alarms`` returning one alarm with the state a test chose."""

    def __init__(self, state: str | None = "OK") -> None:
        self.state = state

    def describe_alarms(self, *, AlarmNames: list[str], AlarmTypes: list[str]) -> dict[str, object]:  # noqa: N803
        if self.state is None:
            return {"MetricAlarms": [], "CompositeAlarms": []}
        return {"MetricAlarms": [{"StateValue": self.state}], "CompositeAlarms": []}


class _StepFunctions:
    """``list_state_machines`` over one page, and ``list_executions`` over one page."""

    def __init__(self, name: str = "example-machine", started: dt.datetime | None = None) -> None:
        self.name = name
        self.started = started or NOW - dt.timedelta(hours=1)

    def list_state_machines(self, *, nextToken: str | None = None) -> dict[str, object]:  # noqa: N803
        return {"stateMachines": [{"name": self.name, "stateMachineArn": "arn:aws:states:example:machine"}]}

    def list_executions(
        self,
        *,
        stateMachineArn: str,  # noqa: N803 - boto3's names
        statusFilter: str,  # noqa: N803 - boto3's names
        maxResults: int,  # noqa: N803 - boto3's names
    ) -> dict[str, object]:
        return {"executions": [{"startDate": self.started}]}


def _measured(
    condition: Condition,
    *,
    s3: object,
    cloudwatch: object | None = None,
    sfn: object | None = None,
    now: dt.datetime = NOW,
) -> Clause:
    """The one clause that measuring ``condition`` yields, with the other clients filled in."""
    clauses = measure(
        [condition],
        s3=s3,
        cloudwatch=_CloudWatch() if cloudwatch is None else cloudwatch,
        sfn=_StepFunctions() if sfn is None else sfn,
        token="example-token",
        checks_bucket="example-bucket",
        now=now,
    )
    assert len(clauses) == 1
    return clauses[0]


def _answer_github(monkeypatch: pytest.MonkeyPatch, item: dict[str, object]) -> None:
    """Make ``github_http.api_json`` answer with a one-element list holding ``item``."""

    def fake(method: str, path: str, token: str, body: object = None) -> tuple[object, str]:
        return [item], ""

    monkeypatch.setattr(github_http, "api_json", fake)


def _issue(**fields: object) -> dict[str, object]:
    """One issue object, open unless a test says otherwise."""
    item: dict[str, object] = {"state": "open", "pull_request": None}
    item.update(fields)
    return item


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


def test_an_unknown_kind_fails_parse() -> None:
    """A kind the table does not name must raise, not be dropped and read as held."""
    for body in ("Closes-when: drift-ok:x", "Closes-when: nope:x"):
        with pytest.raises(ClauseMisconfiguredError) as caught:
            parse(body)
        assert "unparseable clause" in str(caught.value)
    assert "drift-ok" not in closes_when.KINDS


def test_a_two_line_body_fails_parse() -> None:
    """Two lines cannot both be the line, so neither is read."""
    body = "Closes-when: alarm-ok:example-alarm\nCloses-when: alarm-ok:other-alarm\n"
    with pytest.raises(ClauseMisconfiguredError):
        parse(body)

    # One line, one clause: the same words parse, so the failure is the count.
    assert parse("Closes-when: alarm-ok:example-alarm\n") == [Condition("alarm-ok", "example-alarm")]


def test_a_malformed_parameter_fails_parse() -> None:
    """A parameter that cannot be measured fails here, not as a silent UNMET later."""
    for clause in (
        "s3-fresh:s3://b/k@6",
        "sf-succeeded:m@2026-01-01T00:00:00",
        "issue-closed:repo#1",
        "pr-landed:example/repo#0",
        "alarm-ok:two words",
    ):
        with pytest.raises(ClauseMisconfiguredError):
            parse(f"Closes-when: {clause}")


def test_a_body_without_the_line_is_none_and_a_good_line_parses_every_clause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No line is ``None``; a good line yields every clause, in order, rendered as written."""
    assert parse("no line here") is None
    parsed = parse(LINE_TEXT)
    assert parsed is not None
    assert list(closes_when.KINDS) == [
        "alarm-ok",
        "s3-fresh",
        "sf-succeeded",
        "issue-closed",
        "pr-landed",
        "check-ok",
    ]
    assert [c.kind for c in parsed] == [
        "check-ok",
        "alarm-ok",
        "s3-fresh",
        "sf-succeeded",
        "issue-closed",
        "pr-landed",
    ]
    assert parsed[0] == Condition("check-ok", "example_check")
    assert parsed[0].render() == "check-ok:example_check"
    assert parsed[1].render() == "alarm-ok:example-alarm"
    assert parsed[2].render() == "s3-fresh:s3://example-bucket/x.json@6h"
    assert parsed[3].render() == "sf-succeeded:example-machine@2026-07-01T00:00:00Z"
    assert parsed[3].target == "example-machine"
    assert parsed[3].param == "2026-07-01T00:00:00Z"
    assert parsed[4].target == "example/repo#12"
    assert parsed[5].target == "example/repo#13"
    assert parsed[5].kind == "pr-landed"

    # Measuring that whole line: each clause is measured, in order, once.
    _answer_github(monkeypatch, _issue(state="closed", pull_request={"merged_at": "2026-07-01T00:00:00Z"}))
    clauses = measure(
        parsed,
        s3=_S3(objects={key_for("example_check"): _record()}),
        cloudwatch=_CloudWatch(),
        sfn=_StepFunctions(),
        token="example-token",
        checks_bucket="example-bucket",
        now=NOW,
    )
    assert [c.name for c in clauses] == [c.render() for c in parsed]
    assert [c.met for c in clauses] == [True, True, True, True, True, True]
    assert all(c.source == c.name.split(":")[0] for c in clauses)


# --------------------------------------------------------------------------- #
# Measuring
# --------------------------------------------------------------------------- #


def test_an_access_denied_read_is_unmeasurable_not_met() -> None:
    """A read refused for permission says nothing, so it is UNMEASURABLE in both kinds."""
    denied = _client_error("403")
    fresh = _measured(Condition("s3-fresh", "s3://example-bucket/x.json", "6h"), s3=_S3(errors={"x.json": denied}))
    assert fresh.unmeasurable is True
    assert fresh.met is False
    assert fresh.source == "s3-fresh"

    unreadable = _S3(objects={}, errors={key_for("example_check"): denied})
    check = _measured(Condition("check-ok", "example_check"), s3=unreadable)
    assert check.unmeasurable is True
    assert check.met is False
    assert check.source == "check-ok"


def test_a_404_on_s3_fresh_is_unmet_while_a_403_is_unmeasurable() -> None:
    """A missing object is a fact; a refused one is not."""
    condition = Condition("s3-fresh", "s3://example-bucket/x.json", "6h")
    missing = _measured(condition, s3=_S3(errors={"x.json": _client_error("404")}))
    assert (missing.met, missing.unmeasurable) == (False, False)
    assert "does not exist" in missing.detail

    gone = _measured(condition, s3=_S3(errors={"x.json": _client_error("NoSuchKey")}))
    assert (gone.met, gone.unmeasurable) == (False, False)

    denied = _measured(condition, s3=_S3(errors={"x.json": _client_error("403")}))
    assert (denied.met, denied.unmeasurable) == (False, True)

    # The honest measurement, for contrast: a fresh object is MET, a stale one UNMET.
    fresh = _measured(condition, s3=_S3(modified=NOW - dt.timedelta(hours=1)))
    assert (fresh.met, fresh.unmeasurable) == (True, False)
    stale = _measured(condition, s3=_S3(modified=NOW - dt.timedelta(hours=9)))
    assert (stale.met, stale.unmeasurable) == (False, False)


def test_an_overdue_ok_record_is_unmeasurable() -> None:
    """An ``ok`` record that is overdue is stale, not evidence that the check holds."""
    passed = _record(valid_until="2026-07-29T14:30:00+00:00")
    clause = _measured(Condition("check-ok", "example_check"), s3=_S3(objects={key_for("example_check"): passed}))
    assert clause.unmeasurable is True
    assert clause.met is False
    assert "overdue" in clause.detail

    slow = _record(ran_at="2026-07-29T10:00:00+00:00", cadence_minutes=60, valid_until=None)
    clause = _measured(Condition("check-ok", "example_check"), s3=_S3(objects={key_for("example_check"): slow}))
    assert clause.unmeasurable is True
    assert "overdue" in clause.detail

    attention = _record(status="attention")
    clause = _measured(Condition("check-ok", "example_check"), s3=_S3(objects={key_for("example_check"): attention}))
    assert (clause.met, clause.unmeasurable) == (False, False)

    fresh = _record(ran_at="2026-07-29T14:00:00+00:00", cadence_minutes=1440)
    clause = _measured(Condition("check-ok", "example_check"), s3=_S3(objects={key_for("example_check"): fresh}))
    assert (clause.met, clause.unmeasurable) == (True, False)
    assert clause.as_of == "2026-07-29T14:00:00+00:00"

    never = _record(ran_at="2026-01-01T00:00:00+00:00", cadence_minutes=None, valid_until=None)
    clause = _measured(Condition("check-ok", "example_check"), s3=_S3(objects={key_for("example_check"): never}))
    assert (clause.met, clause.unmeasurable) == (True, False)

    # A cadence that is not a number is not a cadence either.
    vague = _record(ran_at="2026-01-01T00:00:00+00:00", cadence_minutes="daily", valid_until=None)
    clause = _measured(Condition("check-ok", "example_check"), s3=_S3(objects={key_for("example_check"): vague}))
    assert (clause.met, clause.unmeasurable) == (True, False)


def test_a_future_or_zoneless_ran_at_is_unmeasurable() -> None:
    """A record stamped in the future or with no zone cannot be placed in time."""
    for ran_at in ("2026-07-30T00:00:00+00:00", "2026-07-29T14:00:00"):
        record = _record(ran_at=ran_at, cadence_minutes=None)
        clause = _measured(
            Condition("check-ok", "example_check"), s3=_S3(objects={key_for("example_check"): record})
        )
        assert clause.unmeasurable is True
        assert clause.met is False


def test_a_published_clause_carries_no_exception_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The exception's message can hold an ARN or a token, so it is never published."""

    class _Exploding:
        def describe_alarms(self, **kwargs: object) -> dict[str, object]:
            raise RuntimeError("arn:aws:example:secret-text")

    clause = _measured(Condition("alarm-ok", "example-alarm"), s3=_S3(), cloudwatch=_Exploding())
    assert clause.unmeasurable is True
    assert "secret-text" not in json.dumps(clause.to_dict())

    # The same rule for an S3 refusal, whose botocore message can name the bucket.
    def refuse(**kwargs: object) -> dict[str, object]:
        raise _client_error("403 but the bucket is secret-text")

    monkeypatch.setattr(_S3, "head_object", refuse)
    clause = _measured(Condition("s3-fresh", "s3://example-bucket/x.json", "6h"), s3=_S3())
    assert clause.unmeasurable is True
    assert "secret-text" not in json.dumps(clause.to_dict())

    # And a GitHub refusal, whose HTTPError message names the repository.
    def github_refuse(method: str, path: str, token: str, body: object = None) -> tuple[object, str]:
        raise RuntimeError("arn:aws:example:secret-text")

    monkeypatch.setattr(github_http, "api_json", github_refuse)
    clause = _measured(Condition("issue-closed", "example/repo#12"), s3=_S3())
    assert clause.unmeasurable is True
    assert "secret-text" not in json.dumps(clause.to_dict())

    # The alarm's honest verdicts: OK is MET, ALARM is UNMET, absent is unmeasurable.
    ok = _measured(Condition("alarm-ok", "example-alarm"), s3=_S3())
    assert (ok.met, ok.unmeasurable) == (True, False)
    firing = _measured(Condition("alarm-ok", "example-alarm"), s3=_S3(), cloudwatch=_CloudWatch("ALARM"))
    assert (firing.met, firing.unmeasurable) == (False, False)
    absent = _measured(Condition("alarm-ok", "example-alarm"), s3=_S3(), cloudwatch=_CloudWatch(None))
    assert absent.unmeasurable is True


# --------------------------------------------------------------------------- #
# read_latest
# --------------------------------------------------------------------------- #


def test_read_latest_refuses_a_record_of_another_check() -> None:
    """A record filed under this check's key but naming another check is refused."""
    other = _record(check_id="another_check")
    with pytest.raises(ValueError):
        read_latest("example_check", s3=_S3(objects={key_for("example_check"): other}), bucket="example-bucket")

    good = _record()
    read = read_latest("example_check", s3=_S3(objects={key_for("example_check"): good}), bucket="example-bucket")
    assert read["check_id"] == "example_check"

    for bad in (
        _record(schema_version=999),
        _record(status="unknown"),
        _record(ran_at=None),
        "[]",
    ):
        with pytest.raises(ValueError):
            read_latest("example_check", s3=_S3(objects={key_for("example_check"): bad}), bucket="example-bucket")
