"""Record how each run of a systemd unit ended: one `ExecStopPost=` line, two signals.

    ExecStopPost=-/path/to/python -I -m nousergon_lib.unit_outcome example_job \\
        --namespace Example/Ops --region eu-west-1 --bucket example-bucket --cadence-minutes 60

- Metric ``<component>_ok``: 1 for a run that succeeded, 0 for one that failed. A disabled timer, a
  unit that never starts and a dead host write nothing, so an alarm that treats missing data as
  breaching (``host_release.alarm_mismatches``) covers them too.
- Fleet-check envelope: written when the run failed, unless this same run (``INVOCATION_ID``)
  already published its own attention or error. An ``ok`` from a run that then failed is replaced.
  It carries the run's last journal lines, credentials masked. Once this module holds a component's
  envelope it keeps it current, so a recovery clears it.

systemd runs ``ExecStopPost=`` after every stop, also when the service failed to start, was killed
or timed out, and passes the result in ``SERVICE_RESULT``, ``EXIT_CODE`` and ``EXIT_STATUS``
(systemd.service(5), systemd.exec(5)). A run that an ``ExecCondition=`` declined did no work: it
writes nothing, so a unit that is always declined goes missing rather than healthy.

Keep the ``-``: a failure here must not fail the unit. A signal that cannot be written is logged and
the exit is still 0; the missing metric is what pages. The unit's identity needs
``cloudwatch:PutMetricData`` and read and write access to the envelope.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from typing import Final, Protocol, cast

from nousergon_lib import fleet_check_result
from nousergon_lib.host_release import failure_tail, masked

#: Worst case for every call here stays under systemd's default 90 s stop timeout: overrunning it
#: would turn a successful unit into a failed one.
JOURNAL_SECONDS: Final = 10
AWS_LIMITS: Final = {"connect_timeout": 3, "read_timeout": 5, "retries": {"total_max_attempts": 2}}
#: Enough to diagnose a failure without access to the host.
JOURNAL_LINES: Final = 200
JOURNAL_CHARS: Final = 20_000


class _Body(Protocol):
    def read(self) -> bytes: ...


class _Aws(Protocol):
    def put_metric_data(self, *, Namespace: str, MetricData: list[dict[str, str | int]]) -> object: ...

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, _Body]: ...

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...


class _Boto3(Protocol):
    def client(self, service_name: str, *, region_name: str, config: object) -> _Aws: ...


def aws_client(service: str, region: str) -> _Aws:
    config = cast(Callable[..., object], importlib.import_module("botocore.config").Config)
    boto3 = cast(_Boto3, cast(object, importlib.import_module("boto3")))
    return boto3.client(service, region_name=region, config=config(**AWS_LIMITS))


def component_id(value: str) -> str:
    """One S3 path segment and one metric name; `%i` in a template unit can carry anything else."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a component id")
    return value


def journal_tail(run_id: str) -> str:
    """The run's last journal lines and systemd's own about it. Not masked."""
    journalctl = shutil.which("journalctl")
    if journalctl is None:
        return "(journal unreadable: no journalctl)"
    match = [f"_SYSTEMD_INVOCATION_ID={run_id}", "+", f"INVOCATION_ID={run_id}"]
    try:
        done = subprocess.run(
            [journalctl, "--quiet", "--no-pager", "-o", "cat", "-n", str(JOURNAL_LINES), *match],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=JOURNAL_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"(journal unreadable: {type(error).__name__})"
    if done.returncode:
        return f"(journal unreadable: journalctl exited {done.returncode})"
    return done.stdout.strip() or "(this run logged nothing)"


class Recorder:
    """The outcome of one run of one component, taken from the `ExecStopPost=` environment."""

    def __init__(self, component: str, region: str) -> None:
        self.component, self.region = component, region
        self.result = os.environ["SERVICE_RESULT"]
        self.run_id = os.environ["INVOCATION_ID"]
        # systemd leaves both unset when the main process never started.
        code, status = os.environ.get("EXIT_CODE"), os.environ.get("EXIT_STATUS")
        self.exit = f"{code} {status}" if code else "main process never started"
        self.ok = self.result == "success"

    def log(self, step: str, outcome: str, **fields: object) -> None:
        line = {"component": self.component, "run_id": self.run_id, "step": step, "outcome": outcome, **fields}
        print(json.dumps(line, sort_keys=True), flush=True)

    def attempt(self, step: str, write: Callable[[], str]) -> None:
        try:
            self.log(step, write(), result=self.result)
        except Exception as error:  # noqa: BLE001 -- telemetry must never change the unit's result.
            self.log(step, "failed", reason=type(error).__name__)

    def metric(self, namespace: str) -> str:
        point: dict[str, str | int] = {
            "MetricName": f"{self.component}_ok",
            "Value": int(self.ok),
            "Unit": "Count",
        }
        _ = aws_client("cloudwatch", self.region).put_metric_data(Namespace=namespace, MetricData=[point])
        return "written"

    def envelope(self, bucket: str, label: str, cadence_minutes: int | None) -> str:
        s3 = aws_client("s3", self.region)
        ours = f"{self.component}/unit"
        try:
            body = s3.get_object(Bucket=bucket, Key=fleet_check_result.key_for(self.component))["Body"].read()
            latest = cast(dict[str, object], json.loads(body))
            written = cast(list[dict[str, object]], latest.get("findings") or [])
            held = any(finding.get("key") == ours for finding in written)
            reported = latest.get("invocation_id") == self.run_id and latest.get("status") != "ok"
        except Exception as error:  # noqa: BLE001 -- absent or unreadable: a failure is still published.
            self.log("envelope_read", "unknown", reason=type(error).__name__)
            held = reported = False
        if self.ok and not held:
            return "not_needed"
        if reported and not self.ok:
            return "kept_own"
        how = f"{self.result}, {self.exit}"
        summary = f"{self.component}: last run {'succeeded' if self.ok else 'failed'} ({how})"
        findings = [{"key": ours, "detail": f"{how}, invocation {self.run_id}"}]
        if not self.ok:
            journal = journal_tail(self.run_id)
            summary = f"{summary}: {failure_tail(journal)}"
            # Masked before it is cut, so a secret is never split into an unmasked fragment.
            findings.append({"key": f"{self.component}/journal", "detail": masked(journal)[-JOURNAL_CHARS:]})
        envelope = fleet_check_result.build(
            check_id=self.component,
            label=label,
            status=fleet_check_result.STATUS_OK if self.ok else fleet_check_result.STATUS_ERROR,
            summary=summary,
            cadence_minutes=cadence_minutes,
            findings=findings,
        )
        return "written" if fleet_check_result.emit(envelope, bucket=bucket, client=s3) else "failed"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Record a systemd unit's outcome from ExecStopPost=.")
    _ = parser.add_argument("component", type=component_id)
    _ = parser.add_argument("--namespace", required=True, help="CloudWatch namespace of <component>_ok")
    _ = parser.add_argument("--region", required=True)
    _ = parser.add_argument("--bucket", required=True, help="bucket that holds the fleet-check envelopes")
    _ = parser.add_argument("--label", help="display name; default the component id")
    _ = parser.add_argument("--cadence-minutes", type=int, help="omit for an event-driven unit")
    args = cast(dict[str, str | None], vars(parser.parse_args(argv)))
    if not (os.environ.get("SERVICE_RESULT") and os.environ.get("INVOCATION_ID")):
        parser.error("no SERVICE_RESULT and INVOCATION_ID: run this from ExecStopPost=")
    component = str(args["component"])
    run = Recorder(component, str(args["region"]))
    if run.result == "exec-condition":
        run.log("outcome", "declined", result=run.result)
        return 0
    cadence = cast(int | None, args["cadence_minutes"])
    run.attempt("metric", lambda: run.metric(str(args["namespace"])))
    run.attempt("envelope", lambda: run.envelope(str(args["bucket"]), args["label"] or component, cadence))
    return 0


if __name__ == "__main__":
    sys.exit(main())
