"""Invoke the responder in drill mode and check its decision.

Pass the deployed function, one alarm it watches, and the check settings at
runtime. Even without --publish this invokes the responder (which may notify
its operator); --publish controls only whether the check record is stored.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import BinaryIO, Protocol, cast

import boto3  # pyright: ignore[reportMissingTypeStubs]
from botocore.config import Config  # pyright: ignore[reportMissingTypeStubs]

from nousergon_lib.run_check import Measurement, run_check

CHECK_ID = "cost-drill"
KEY = "responder-decision"
MAX_PAYLOAD = 6 * 1024 * 1024  # Lambda synchronous response limit


class LambdaClient(Protocol):
    def invoke(self, *, FunctionName: str, InvocationType: str, Payload: bytes) -> dict[str, object]: ...  # noqa: N803


def lambda_client() -> LambdaClient:
    """A drill can notify an operator; do not retry an invocation that might have run."""
    return cast("LambdaClient", boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "lambda", config=Config(retries={"total_max_attempts": 1}),
    ))


def measure(client: LambdaClient, function: str, alarm: str, now: datetime) -> tuple[Measurement]:
    """Verify a completed dry-run; the check never copies a raw reply into its record."""
    reply = client.invoke(FunctionName=function, InvocationType="RequestResponse", Payload=json.dumps({
        "drill": True, "alarmName": alarm, "state": "ALARM",
    }).encode())
    body = reply.get("Payload")
    safe = False
    if body is not None:
        with closing(cast(BinaryIO, body)) as stream:
            if reply.get("StatusCode") == 200 and "FunctionError" not in reply:
                raw = stream.read(MAX_PAYLOAD + 1)
                if len(raw) <= MAX_PAYLOAD:
                    safe = confirms_drill(raw)
    return (Measurement(key=KEY, state="ok" if safe else "unknown",
                        detail="drill: true; mode: dry-run" if safe else "Responder did not confirm a dry-run decision",
                        observed_at=now, final_at=now, max_age=timedelta(minutes=5)),)


def confirms_drill(raw: bytes) -> bool:
    """A transport success is not an acknowledgement; require the responder's decision."""
    try:
        parsed: object = json.loads(raw)
    except (UnicodeError, ValueError, RecursionError):
        return False
    if not isinstance(parsed, dict):
        return False
    decision = cast("dict[str, object]", parsed)
    outcome = decision.get("outcome", {})
    return (decision.get("drill") is True and decision.get("mode") == "dry-run"
            and decision.get("state") == "ALARM" and "declined" not in decision
            and isinstance(outcome, dict) and cast("dict[str, object]", outcome).get("results") in (None, []))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.vcpu_responder.drill", description=__doc__)
    _ = parser.add_argument("--function", required=True, help="deployed responder function or alias")
    _ = parser.add_argument("--alarm", required=True, help="one alarm watched by the deployed responder")
    _ = parser.add_argument("--bucket", required=True, help="check record destination")
    _ = parser.add_argument("--cadence-minutes", required=True, type=int)
    _ = parser.add_argument("--grace-minutes", required=True, type=int)
    _ = parser.add_argument("--publish", action="store_true")
    args = parser.parse_args(argv)
    function, alarm, bucket = cast(str, args.function), cast(str, args.alarm), cast(str, args.bucket)
    cadence, grace = cast(int, args.cadence_minutes), cast(int, args.grace_minutes)
    if not all(value.strip() for value in (function, alarm, bucket)) or min(cadence, grace) <= 0:
        parser.error("require a function, alarm and destination and positive cadence and grace")
    now = datetime.now(timezone.utc)
    return run_check(CHECK_ID, lambda: measure(lambda_client(), function, alarm, now),
                     label="Responder drill", expected=(KEY,), bucket=bucket,
                     cadence_minutes=cadence, grace_minutes=grace, publish=cast(bool, args.publish))


if __name__ == "__main__":
    raise SystemExit(main())
