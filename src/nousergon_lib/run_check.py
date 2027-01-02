"""Run one scheduled check: measure, derive the verdict, publish it, return the exit status.

A check states :class:`Measurement` values and the keys its configuration declares. :func:`derive`
alone turns them into ``ok``, ``attention`` or ``error``, so a check cannot call itself healthy.
The record is :mod:`nousergon_lib.fleet_check_result`'s. This is a separate module because it needs
pydantic, and callers of ``emit`` install that one without dependencies.
"""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import math
import re
import sys
import threading
import warnings
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Literal, Protocol, cast

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, field_validator

from nousergon_lib import rehearsal
from nousergon_lib.fleet_check_result import (
    CHECKS_PREFIX,
    STATUS_ATTENTION,
    STATUS_ERROR,
    STATUS_OK,
    build,
    emit,
    failure_location,
    key_for,
)

#: Clock difference allowed before an ``observed_at`` in the future is refused.
CLOCK_SKEW = timedelta(minutes=5)

#: Exit status of a published ``attention`` of which nothing ``pages``: the check worked and found something, and
#: whoever reads the records tells people.
ATTENTION_EXIT = 3

#: Exit status of a published ``attention`` with a finding that ``pages``.
PAGING_EXIT = 4

#: What a unit lists in ``SuccessExitStatus=`` where a reader of the records tells people: both, because that reader
#: sends a paging finding too, and a failed unit then means that the check broke or could not publish.
UNIT_SUCCESS_EXITS = (ATTENTION_EXIT, PAGING_EXIT)

#: Longest summary :func:`run_check` publishes. Problems come first, and findings are never cut.
SUMMARY_LIMIT = 1000


def _positive_minutes(text: str) -> int:
    try:
        minutes = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive whole number") from None
    if minutes <= 0:
        raise argparse.ArgumentTypeError("must be a positive whole number")
    return minutes


def add_arguments(parser: argparse.ArgumentParser, *, check_id: str, require_bucket: bool = True) -> None:
    """A module calls this instead of declaring the five scheduled-check arguments itself."""
    _ = parser.add_argument("--bucket", required=require_bucket, help="S3 bucket the check is published to")
    _ = parser.add_argument("--check-id", default=check_id, help="fleet check to publish (default %(default)s)")
    _ = parser.add_argument("--cadence-minutes", type=_positive_minutes, required=True,
                            help="minutes between scheduled runs")
    _ = parser.add_argument("--grace-minutes", type=_positive_minutes, required=True,
                            help="minutes a run may be late before the record is stale")
    _ = parser.add_argument("--publish", action="store_true",
                            help="store and publish; only the scheduled unit passes this")


class Measurement(BaseModel):
    """One measured fact. ``unknown`` means it could not be measured, never that it looks fine."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    key: str = Field(min_length=1)
    state: Literal["ok", "attention", "unknown"]
    #: One line an operator can act on. It is published as it is, so what it says is the check's own
    #: responsibility: never put a secret, exception text or a refused input value here.
    detail: str
    #: When the data was read or produced, not when the check ran.
    observed_at: AwareDatetime
    #: Older than this, the measurement counts as ``unknown`` whatever its state.
    max_age: timedelta = Field(gt=timedelta(0))
    #: When this can no longer change: the end of the period plus its settling time. A value read
    #: before then may be provisional, so an ``ok`` needs this to be no later than both
    #: ``observed_at`` and the start of the run. For a statement about now, use a time the caller
    #: noted before it called ``run_check``.
    final_at: AwareDatetime
    #: The measured figure for the day of the run, or ``None``. It is published in the record's day
    #: row only when the measurement is accepted with state ``ok`` or ``attention``.
    value: float | None = None
    #: For an ``attention``: the short name of what was found, such as ``security_dependabot``. It is published on
    #: the finding, so that whatever routes alerts can route this one apart from the check's other findings.
    condition: str | None = Field(default=None, min_length=1)
    #: For an ``attention``: a person must act on it now. The run then exits with :data:`PAGING_EXIT`, which fails a
    #: unit that does not list :data:`UNIT_SUCCESS_EXITS`.
    pages: bool = False

    @field_validator("value")
    @classmethod
    def _finite(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("value must be a finite number")
        return value


def _checked(item: object) -> Measurement | None:
    """``item`` validated again, or ``None``: ``model_copy`` and ``model_construct`` skip validation."""
    if type(item) is not Measurement:
        return None
    try:
        return Measurement.model_validate(dict(vars(item)))
    except ValidationError:
        return None


def _judge(
    measured: Collection[object], expected: Collection[str], started: datetime, ended: datetime
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]], list[Measurement]]:
    """``(refused, unknown, attention, healthy, standing)`` by the rules :func:`derive` documents.

    ``standing`` holds the accepted measurements whose state is ``ok`` or ``attention``.
    """
    declared = frozenset(expected)
    refused = [] if declared else [("declaration", "no expected key is declared")]
    accepted: dict[str, list[Measurement]] = {key: [] for key in declared}
    for position, item in enumerate(measured, start=1):
        checked = _checked(item)
        if checked is None:
            refused.append(("measurement", f"number {position} is not a valid Measurement"))
        elif checked.key not in declared:
            refused.append(("measurement", f"number {position} has a key that is not declared"))
        else:
            accepted[checked.key].append(checked)
    unknown: list[tuple[str, str]] = []
    attention: list[tuple[str, str]] = []
    healthy: list[tuple[str, str]] = []
    standing: list[Measurement] = []
    for key, items in sorted(accepted.items()):
        if len(items) != 1:
            refused.append((key, f"measured {len(items)} times" if items else "expected but not measured"))
            continue
        item = items[0]
        if not -CLOCK_SKEW <= ended - item.observed_at <= item.max_age:
            refused.append((key, "read too long ago, or in the future"))
        elif item.state == "ok" and min(started, item.observed_at) < item.final_at:
            refused.append((key, "not final yet when it was read"))
        else:
            {"ok": healthy, "attention": attention, "unknown": unknown}[item.state].append((key, item.detail))
            if item.state != "unknown":
                standing.append(item)
    return refused, unknown, attention, healthy, standing


def derive(
    measured: Collection[object], expected: Collection[str], started: datetime, ended: datetime
) -> tuple[str, str, list[dict[str, str]]]:
    """``(status, summary, findings)`` from the measurements and the declared keys. Pure.

    An ``ok`` counts only if it was final when it was read, and the reading time is the earlier of
    its ``observed_at`` and ``started``, the start of the run. Age is judged at ``ended``, after
    everything was read.

    ``error`` when nothing is declared, a declared key was not measured, or a measurement is
    ``unknown`` or refused. Otherwise ``attention`` if any measurement says so, else ``ok``. Refused is
    an item that is not a valid :class:`Measurement`, one whose key is not declared or measured twice
    (the declaration and the check disagree, so neither can vouch for the other), one outside its age,
    and an ``ok`` that was not final. An ``attention`` stands before ``final_at``.

    A refused item is reported by the rule it broke. If it is a valid measurement of a declared key,
    that key is named, so an operator knows which one to look at: it is text from the check's own
    configuration. Any other refused item is given by its position. An undeclared key and a refused
    item's detail are never repeated. The detail of every other measurement is published as the check wrote it.
    An accepted ``attention`` with a ``condition`` publishes it on its finding.
    """
    refused, unknown, attention, healthy, standing = _judge(measured, expected, started, ended)
    conditions = {item.key: item.condition for item in standing if item.state == "attention" and item.condition}
    declared = frozenset(expected)
    problems = refused + unknown + attention
    status = STATUS_ERROR if refused or unknown else STATUS_ATTENTION if attention else STATUS_OK
    details = "; ".join(f"{key}: {detail}" for key, detail in problems + healthy)
    summary = f"{len(healthy)} of {len(declared)} ok. {details}"
    if len(summary) > SUMMARY_LIMIT:
        summary = summary[: SUMMARY_LIMIT - 1] + "\u2026"
    return status, summary, [
        {"key": key, "detail": detail, **({"condition": conditions[key]} if key in conditions else {})}
        for key, detail in problems
    ]


def day_row(
    measured: Collection[object], expected: Collection[str], started: datetime, ended: datetime
) -> dict[str, object] | None:
    """The run's day row, ``{"day": <UTC date of started>, key: value, ...}``, or ``None``. Pure.

    It holds the value of each measurement :func:`derive` accepts as ``ok`` or ``attention``. A refused
    or ``unknown`` measurement's value is never in it, and a run with no such value has no row.
    """
    values = {item.key: item.value for item in _judge(measured, expected, started, ended)[4] if item.value is not None}
    return {"day": started.astimezone(timezone.utc).date().isoformat(), **values} if values else None


#: Held while a check runs: what :func:`_text_withheld` changes belongs to the whole process.
_RUNNING = threading.Lock()


def _print_location(kind: type[BaseException], exc: BaseException | None) -> None:
    print(f"uncaught {failure_location(exc) if exc else kind.__name__}; its text is withheld", file=sys.stderr, flush=True)


def _print_category(_message: object, category: type[Warning], *_where: object) -> None:
    print(f"warning {category.__name__}; its text is withheld", file=sys.stderr, flush=True)


@contextmanager
def _text_withheld() -> Generator[None, None, None]:
    """Until it ends, text this package did not write stays out of the process's output.

    A log record from another package says only its logger and level, and a warning only its category:
    libraries log raw exception text themselves, as botocore does when it cannot refresh credentials.
    An exception that nothing catches, in a thread or a finalizer, says only its type and code
    location. This package's own loggers are left alone.
    """
    if not _RUNNING.acquire(blocking=False):
        raise RuntimeError("another run_check is running in this process")
    make_record, show_warning, raise_exceptions = logging.getLogRecordFactory(), warnings.showwarning, logging.raiseExceptions
    hooks = sys.excepthook, threading.excepthook, sys.unraisablehook

    def withheld(
        name: str, level: int, path: str, line: int, message: object, args: object, exc_info: object,
        func: str | None = None, stack: str | None = None, **more: object,
    ) -> logging.LogRecord:
        if (name or "").partition(".")[0] != __name__.partition(".")[0]:
            message = f"{name} logged at level {logging.getLevelName(level)}; its text is withheld"
            args, exc_info, stack = (), None, None
        return make_record(name, level, path, line, message, args, exc_info, func, stack, **more)

    try:
        logging.setLogRecordFactory(withheld)
        logging.raiseExceptions = False  # a failing log handler would print its own traceback
        warnings.showwarning = _print_category
        sys.excepthook = lambda kind, exc, _trace: _print_location(kind, exc)
        threading.excepthook = lambda args: _print_location(args.exc_type, args.exc_value)
        sys.unraisablehook = lambda args: _print_location(args.exc_type, args.exc_value)
        yield
    finally:
        sys.excepthook, threading.excepthook, sys.unraisablehook = hooks
        warnings.showwarning = show_warning
        logging.raiseExceptions = raise_exceptions
        logging.setLogRecordFactory(make_record)
        _RUNNING.release()


class _S3(Protocol):
    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...  # noqa: N803


class _Boto3(Protocol):
    def client(self, name: str) -> object: ...


DEFAULT_ROWS_NAME = "rows"


def rows_key(check_id: str, name: str) -> str:
    """The key for a list, reserving the verdict for run_check."""
    key = f"{CHECKS_PREFIX}{check_id}/{name}.json"
    if key == key_for(check_id):
        raise ValueError("invalid list name")
    return key


def store_rows(check_id: str, rows: Sequence[Mapping[str, object]], *, bucket: str, now: datetime, publish: bool,
               name: str = DEFAULT_ROWS_NAME) -> None:
    """Replace ``ops/checks/<check id>/<name>.json``, a table behind a check's verdict, for readers that look up one row.

    The document is ``{"generated_utc": "...", "rows": [...]}``. A failed write raises: the caller's run must fail, so
    that nobody takes the old rows for new ones. Without ``publish`` the document is printed.
    """
    key = rows_key(check_id, name)
    body = json.dumps({"generated_utc": now.isoformat(), "rows": rows}, indent=2)
    if not publish:
        print(body, flush=True)
        return
    s3 = cast("_S3", cast("_Boto3", importlib.import_module("boto3")).client("s3"))
    key = rehearsal.namespaced_key(key, rehearsal.rehearsal_token())
    _ = s3.put_object(Bucket=bucket, Key=key, Body=body.encode(), ContentType="application/json")
    print(json.dumps({"component": check_id, "step": name, "rows": len(rows)}), flush=True)


def _exit_status(exc: BaseException) -> int:
    return 130 if isinstance(exc, KeyboardInterrupt) else 1


def run_check(
    check_id: str,
    measure: Callable[[], Iterable[Measurement]],
    *,
    label: str,
    expected: tuple[str, ...] | frozenset[str],
    bucket: str,
    cadence_minutes: int,
    grace_minutes: int,
    publish: bool = False,
    on_published: Callable[[], None] | None = None,
    document: Callable[[], Mapping[str, object]] | None = None,
) -> int:
    """Measure, derive the verdict with :func:`derive`, publish the record, and return the exit status.

    The exit status is 0 only for an ``ok`` that was published, and :data:`ATTENTION_EXIT` only for an
    ``attention`` that was, or :data:`PAGING_EXIT` if one of its findings ``pages``. ``error``, a failed
    publish and a dry run exit 1. This function does not page: the alarm on a failed unit does.

    A unit lists :data:`UNIT_SUCCESS_EXITS` in ``SuccessExitStatus=`` only where a reader of the records, such as
    the alert sorter, tells people what the check found. Without that line every finding fails the unit.

    ``expected`` comes from the caller's declared configuration and is fixed before measuring. The
    record is stale after ``valid_until``: the start plus ``cadence_minutes`` plus ``grace_minutes``.

    Without ``publish`` this is a dry run: the record is printed and nothing is written. Only the
    scheduled unit should publish. Run each check id from one systemd unit, so that a second start
    joins the run in progress. The record is written with one plain put, so two processes that
    publish the same check id at once are not supported: the last one to finish wins.

    A measurement's ``value`` is published as the record's one day row (:func:`day_row`). The row is
    what the console loader reads; a component declares which keys it shows under ``metrics`` in its
    registry row.

    ``document`` gives what the record holds beside the verdict, such as a table, for a check whose readers want both from one
    file. It is called after an ``ok`` or ``attention``, so an ``error`` record never holds a part of it. Its ``rows`` take the
    place of the day row; a name that the record itself uses is refused.

    ``on_published`` runs once, after an ``ok`` or ``attention`` record is stored: a check that reports
    an event once marks it as reported there. An ``error`` record may lack a measurement, so the event
    stays unmarked and the next run repeats it. A failure or a kill never loses it. If
    ``on_published`` raises, the run failed: the exit status is not 0.

    The log line names the check, its status and the publish outcome. The findings are only in the
    record. An exception while measuring, publishing or in ``on_published`` does not leave this
    function: it is reported by type and code location. That includes an interrupt, which returns 130
    and does not stop a host program. What does raise is a refused argument, a second ``run_check`` in
    the same process while one is running, and a log line that cannot be printed. The second run is
    refused because, for the whole process, other packages' log records and warnings lose their text
    during the run.
    """
    if not re.fullmatch(r"[A-Za-z0-9._-]+", check_id):
        raise ValueError("check_id must be one path segment of letters, digits, '.', '_' and '-'")
    if not bucket:
        raise ValueError("bucket must be named")
    if type(expected) not in (tuple, frozenset):
        raise ValueError("expected must be a tuple or a frozenset, so that measuring cannot change it")
    if any(type(minutes) is not int or minutes <= 0 for minutes in (cadence_minutes, grace_minutes)):
        raise ValueError("a positive cadence and grace are required: without them an old record never reads as stale")
    with _text_withheld():
        code, status, count, row = 1, STATUS_ERROR, 0, None
        more: dict[str, object] = {}
        try:
            started = datetime.now(timezone.utc)
            try:
                measured, ended = list(measure()), datetime.now(timezone.utc)
                status, summary, findings = derive(measured, expected, started, ended)
                row = day_row(measured, expected, started, ended)
                code = {STATUS_OK: 0, STATUS_ATTENTION: ATTENTION_EXIT}.get(status, 1)
                if document is not None and status != STATUS_ERROR:
                    more = dict(document())
                standing = _judge(measured, expected, started, ended)[4]
                if code == ATTENTION_EXIT and any(item.pages and item.state == "attention" for item in standing):
                    code = PAGING_EXIT
            except BaseException as exc:  # noqa: BLE001 - a check that breaks must say so
                code = _exit_status(exc)
                status, summary = STATUS_ERROR, f"The check failed before it could measure: {failure_location(exc)}"
                findings = [{"key": "check-failed", "detail": summary}]
            count = len(findings)
            envelope: dict[str, object] = build(
                check_id=check_id, label=label, status=status, summary=summary, cadence_minutes=cadence_minutes,
                grace_minutes=grace_minutes, findings=findings, now=started,
            )
            if row is not None:
                envelope["rows"] = [row]
            if more.keys() & (envelope.keys() - {"rows"}):
                raise ValueError("the document uses a name of the record")
            envelope |= more
            if publish:
                outcome = "failed" if emit(envelope, bucket=bucket) is None else "published"
                if outcome == "published" and status != STATUS_ERROR and on_published is not None:
                    try:
                        on_published()
                    except BaseException as exc:  # noqa: BLE001 - the record stands, but the run failed
                        code, outcome = _exit_status(exc), f"published, then failed: {failure_location(exc)}"
            else:
                outcome = "dry-run"
                print(json.dumps(envelope, indent=2), flush=True)
            if outcome != "published" and code in (0, ATTENTION_EXIT, PAGING_EXIT):
                code = 1
        except BaseException as exc:  # noqa: BLE001 - its text must not reach the journal
            code, outcome = _exit_status(exc), f"failed: {failure_location(exc)}"
        print(json.dumps({"component": check_id, "step": "check", "status": status, "findings": count,
                          "publish": outcome}), flush=True)
    return code
