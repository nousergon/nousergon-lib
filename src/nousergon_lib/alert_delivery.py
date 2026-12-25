"""Does an alert sent from this machine reach the alert log?

    python -m nousergon_lib.alert_delivery --bus BUS --log s3://BUCKET/PREFIX/ --identity NAME
        --bucket BUCKET --cadence-minutes N --grace-minutes N [--publish]

One run sends one alert marked as a synthetic probe to the EventBridge bus that every alert uses, then looks
for it in the log that the readers of alerts use (``PREFIX/dt=YYYY-MM-DD/``, one JSON event per line). The
event carries a fresh nonce, so another alert that arrives at the same time proves nothing.

The probe is also the log's coverage marker: a reader that finds no probe for longer than the interval knows
that the log is incomplete, and that a quiet log is no proof of health. So the origin is fixed. Run it well within
the longest gap that the readers allow.

It is ``attention`` when the bus answers that it did not take the event or the event does not arrive within
``--wait-seconds``, and ``unknown`` when the call itself fails or the log can't be read. Neither passes.
:func:`nousergon_lib.run_check.run_check` publishes the verdict. Without ``--publish`` nothing is sent, because a
sent probe is a write: the run only shows that the log can be listed.

The caller needs ``events:PutEvents`` on the bus, and read and list permission on the log.
"""

from __future__ import annotations

import argparse
import importlib
import json
import re
import time
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Literal, Protocol, cast

from pydantic import BaseModel

from nousergon_lib.alert_transport_probe import new_nonce, synthetic_detail
from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.run_check import ATTENTION_EXIT, Measurement, run_check

State = Literal["ok", "attention", "unknown"]
#: What the readers of the log look for.
ORIGIN = "alert-transport-liveness"
SOURCE, DETAIL_TYPE = "nousergon.krepis", "nousergon.alert.v1"
POLL_SECONDS = 15.0
#: A reading is of the run that took it.
MAX_AGE = timedelta(hours=1)
#: Clock difference allowed between this machine and S3.
SKEW = timedelta(minutes=5)


class _Object(BaseModel):
    Key: str
    LastModified: datetime


class _Page(BaseModel):
    Contents: list[_Object] = []


class _Paginator(Protocol):
    def paginate(self, *, Bucket: str, Prefix: str) -> Sequence[object]: ...  # noqa: N803


class _Body(Protocol):
    def read(self) -> bytes: ...


class _S3(Protocol):
    def get_paginator(self, name: str) -> _Paginator: ...
    def get_object(self, *, Bucket: str, Key: str) -> dict[str, _Body]: ...  # noqa: N803


class _Events(Protocol):
    def put_events(self, *, Entries: list[dict[str, str]]) -> dict[str, object]: ...  # noqa: N803


class _Boto3(Protocol):
    def client(self, name: str) -> object: ...


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Log:
    """The alert log since ``start``. Each object is read once: a delivered object never changes."""

    def __init__(self, s3: _S3, bucket: str, prefix: str, start: datetime) -> None:
        self.s3, self.bucket, self.prefix, self.start = s3, bucket, prefix, start
        self.read: set[str] = set()

    def holds(self, text: bytes) -> bool:
        """Whether an object that arrived since the last call holds ``text``."""
        # An object carries the date of its oldest event, so just after midnight that can be yesterday.
        for day in sorted({(self.start - SKEW).date(), _now().date()}):
            pages = self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=f"{self.prefix}dt={day}/")
            for item in [item for page in pages for item in _Page.model_validate(page).Contents]:
                if item.Key in self.read or item.LastModified < self.start - SKEW:
                    continue
                self.read.add(item.Key)
                if text in self.s3.get_object(Bucket=self.bucket, Key=item.Key)["Body"].read():
                    return True
        return False


def deliver(aws: _Boto3, *, bus: str, log: tuple[str, str], identity: str, wait_seconds: int, publish: bool) -> tuple[State, str]:
    """``(state, detail)`` of one probe."""
    start = _now()
    arrived = Log(cast("_S3", aws.client("s3")), *log, start)
    nonce = new_nonce()
    if not publish:
        _ = arrived.holds(nonce.encode())
        return "unknown", "nothing was sent without --publish; the log can be listed"
    detail = synthetic_detail(origin=ORIGIN, source_suffix=identity, nonce=nonce)
    answer = cast("_Events", aws.client("events")).put_events(Entries=[
        {"Source": SOURCE, "DetailType": DETAIL_TYPE, "Detail": json.dumps(detail), "EventBusName": bus}])
    if answer.get("FailedEntryCount"):
        return "attention", "the event bus refused the probe, so alerts from here are lost"
    while not arrived.holds(nonce.encode()):
        if (_now() - start).total_seconds() >= wait_seconds:
            return "attention", f"the bus took the probe, but it is not in the alert log after {wait_seconds} s"
        time.sleep(POLL_SECONDS)
    return "ok", f"a probe arrived in the alert log within {(_now() - start).total_seconds():.0f} s"


def _log(text: str) -> tuple[str, str]:
    match = re.fullmatch(r"s3://([a-z0-9.-]+)/((?:[^/\s]+/)+)", text)
    if match is None:
        raise argparse.ArgumentTypeError("not s3://BUCKET/PREFIX/")
    return match[1], match[2]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.alert_delivery", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--bus", required=True, help="the EventBridge bus that alerts are sent to")
    _ = parser.add_argument("--log", required=True, type=_log, help="where the bus's archive lands, s3://BUCKET/PREFIX/")
    _ = parser.add_argument("--identity", required=True, help="names this sender in the probe")
    _ = parser.add_argument("--wait-seconds", type=int, default=300, help="default %(default)s")
    _ = parser.add_argument("--bucket", required=True, help="S3 bucket the check is published to")
    _ = parser.add_argument("--check-id", default="alert-delivery", help="default %(default)s")
    _ = parser.add_argument("--cadence-minutes", type=int, required=True, help="minutes between scheduled runs")
    _ = parser.add_argument("--grace-minutes", type=int, required=True, help="minutes a run may be late")
    _ = parser.add_argument("--publish", action="store_true", help="send the probe and publish; only the scheduled unit does")
    args = parser.parse_args(argv)
    identity, check_id, publish = cast(str, args.identity), cast(str, args.check_id), cast(bool, args.publish)
    started = _now()

    def measure() -> list[Measurement]:
        state: State
        try:
            state, detail = deliver(
                cast("_Boto3", importlib.import_module("boto3")), bus=cast(str, args.bus), log=cast("tuple[str, str]", args.log),
                identity=identity, wait_seconds=cast(int, args.wait_seconds), publish=publish)
        except Exception as exc:  # noqa: BLE001 - reported as unknown
            state, detail = "unknown", f"the probe could not be sent or looked for: {failure_location(exc)}"
        print(json.dumps({"component": check_id, "step": "probe", "identity": identity, "state": state, "detail": detail}), flush=True)
        return [Measurement(key=identity, state=state, detail=detail, observed_at=_now(), max_age=MAX_AGE, final_at=started)]

    code = run_check(check_id, measure, label="Alert delivery", expected=(identity,), bucket=cast(str, args.bucket),
                     cadence_minutes=cast(int, args.cadence_minutes), grace_minutes=cast(int, args.grace_minutes), publish=publish)
    # The finding is that alerts from here are lost, so no reader of the records will tell anyone: the unit itself has to fail.
    return 1 if code == ATTENTION_EXIT else code


if __name__ == "__main__":
    raise SystemExit(main())
