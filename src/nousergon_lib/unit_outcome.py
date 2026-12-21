"""Record how each run of a systemd unit ended, from one `ExecStopPost=` line.

    ExecStopPost=-/path/to/python -I -m nousergon_lib.unit_outcome example_job --unit %n \\
        --region eu-west-1 --bucket example-bucket --cadence-minutes 60

Every run, good or bad, leaves one fleet-check envelope: the unit, systemd's result, the exit status
and the command that shows the run's journal. It never holds journal text, which can carry secrets.
A disabled timer, a unit that never starts and a dead host leave nothing new, so the record goes
stale, and so does one that could not be written: ``python -m nousergon_lib.components status``
reads the records and pages. One gap: an event-driven unit has no cadence, so when the write after a
failed run fails too, its older record stands until the next run.

A verdict that this same run published through ``fleet_check_result.build`` (they share systemd's
``INVOCATION_ID``) is kept, except an ``ok`` from a run that then failed. Any other record is replaced.

systemd runs ``ExecStopPost=`` after every stop, also when the service failed to start, was killed
or timed out, and passes the result in ``SERVICE_RESULT``, ``EXIT_CODE`` and ``EXIT_STATUS``
(systemd.service(5), systemd.exec(5)). A run that an ``ExecCondition=`` declined did no work: it
writes nothing, so a unit that is always declined goes stale rather than healthy.

Keep the ``-``: a failure here must not fail the unit. The unit's identity needs read and write
access to the envelope and list access to the bucket: without it S3 answers 403 for a record that
does not exist yet, and a good run is then not recorded.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import signal
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Final, Protocol, cast

from nousergon_lib import fleet_check_result

#: The whole hook, credential lookup and name resolution included, dies at this age. systemd allows a
#: stop command 90 s by default, and overrunning that would turn a successful unit into a failed one.
DEADLINE_SECONDS: Final = 40
#: One S3 path segment; `%i` in a template unit can carry anything else.
COMPONENT_ID: Final = r"^[a-z0-9][a-z0-9_-]*$"
AWS_LIMITS: Final = {"connect_timeout": 3, "read_timeout": 5, "retries": {"total_max_attempts": 2}}


class Body(Protocol):
    def read(self) -> bytes: ...


class Aws(Protocol):
    def put_metric_data(self, *, Namespace: str, MetricData: list[dict[str, str | int]]) -> object: ...

    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, object]: ...

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...


class _Boto3(Protocol):
    def client(self, service_name: str, *, region_name: str, config: object) -> Aws: ...


def aws_client(service: str, region: str) -> Aws:
    config = cast(Callable[..., object], importlib.import_module("botocore.config").Config)
    boto3 = cast(_Boto3, cast(object, importlib.import_module("boto3")))
    return boto3.client(service, region_name=region, config=config(**AWS_LIMITS))


def die_after(seconds: int) -> None:
    """Have the kernel end this process at a fixed age. No Python handler: one would wait for a
    blocked C call, such as name resolution, to return."""
    _ = signal.signal(signal.SIGALRM, signal.SIG_DFL)
    _ = signal.alarm(seconds)


def fetch(s3: Aws, bucket: str, component: str) -> tuple[bytes, Mapping[str, object]] | None:
    """The component's latest record and S3's reply, or None when there is none. Any other failure raises."""
    try:
        reply = s3.get_object(Bucket=bucket, Key=fleet_check_result.record_key(component))
        return cast(Body, reply["Body"]).read(), reply
    except Exception as error:
        response = cast(dict[str, dict[str, str]], getattr(error, "response", {}))
        if response.get("Error", {}).get("Code") == "NoSuchKey":
            return None
        raise


def component_id(value: str) -> str:
    if not re.fullmatch(COMPONENT_ID, value):
        raise argparse.ArgumentTypeError(f"not a component id, {COMPONENT_ID}")
    return value


def _own_verdict(s3: Aws, bucket: str, component: str, run_id: str) -> str | None:
    """The status this same run already published, if it did."""
    found = fetch(s3, bucket, component)
    try:
        latest = cast(object, json.loads(found[0])) if found else None
    except ValueError:
        return None
    if not isinstance(latest, dict):
        return None
    record = cast(dict[str, object], latest)
    return str(record.get("status")) if record.get("invocation_id") == run_id else None


def record(component: str, unit: str, region: str, bucket: str, label: str, cadence_minutes: int | None) -> str:
    """Write this run's outcome unless the run published its own verdict; what was done, in a word."""
    result, run_id = os.environ["SERVICE_RESULT"], os.environ["INVOCATION_ID"]
    ok = result == "success"
    # systemd leaves both unset when the main process never started.
    code, status = os.environ.get("EXIT_CODE"), os.environ.get("EXIT_STATUS")
    how = f"{result}, {f'{code} {status}' if code else 'main process never started'}"
    s3 = aws_client("s3", region)
    try:
        own = _own_verdict(s3, bucket, component, run_id)
    except Exception:
        if ok:  # writing could hide this run's own finding; not writing goes stale
            raise
        own = None
    if own is not None and (ok or own != fleet_check_result.STATUS_OK):
        return "kept_own"
    envelope = fleet_check_result.build(
        check_id=component,
        label=label,
        status=fleet_check_result.STATUS_OK if ok else fleet_check_result.STATUS_ERROR,
        summary=f"{unit}: last run {'succeeded' if ok else 'failed'} ({how})",
        cadence_minutes=cadence_minutes,
        findings=[
            {"key": f"{component}/unit", "unit": unit, "detail": how},
            {
                "key": f"{component}/journal",
                "detail": f"journalctl _SYSTEMD_INVOCATION_ID={run_id} + INVOCATION_ID={run_id}",
            },
        ],
    )
    return "written" if fleet_check_result.emit(envelope, bucket=bucket, client=s3) else "failed"


def main(argv: Sequence[str] | None = None) -> int:
    die_after(DEADLINE_SECONDS)
    parser = argparse.ArgumentParser(description="Record a systemd unit's outcome from ExecStopPost=.")
    _ = parser.add_argument("component", type=component_id)
    _ = parser.add_argument("--unit", required=True, help="%%n: the unit's own name")
    _ = parser.add_argument("--region", required=True)
    _ = parser.add_argument("--bucket", required=True, help="bucket that holds the fleet-check envelopes")
    _ = parser.add_argument("--label", help="display name; default the component id")
    _ = parser.add_argument("--cadence-minutes", type=int, help="omit for an event-driven unit")
    args = cast(dict[str, str], vars(parser.parse_args(argv)))
    result, run_id = os.environ.get("SERVICE_RESULT"), os.environ.get("INVOCATION_ID")
    if not (result and run_id):
        parser.error("no SERVICE_RESULT and INVOCATION_ID: run this from ExecStopPost=")
    component, cadence = args["component"], cast(int | None, args["cadence_minutes"])
    line = {"component": component, "run_id": run_id, "step": "record", "result": result}
    if result == "exec-condition":
        outcome = "declined"
    else:
        try:
            label = args["label"] or component
            outcome = record(component, args["unit"], args["region"], args["bucket"], label, cadence)
        except Exception as error:  # noqa: BLE001 -- telemetry must never change the unit's result.
            outcome, line["reason"] = "failed", type(error).__name__
    print(json.dumps({**line, "outcome": outcome}, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
