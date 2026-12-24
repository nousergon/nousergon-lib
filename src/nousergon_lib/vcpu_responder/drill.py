"""Invoke the live vCPU-runaway responder as a drill and record what it answered.

Run with ``--config FILE [--publish]``. One synchronous invocation of the function named in the
config, with ``{"drill": true}`` and a bare alarm payload for the configured watched alarm, so the
responder takes its real decision path. The responder forces that invocation to ``dry-run`` and echoes
``"drill": true`` (see :mod:`nousergon_lib.vcpu_responder.responder`, MODES). ``run_check`` owns the
verdict, freshness and publishing; the companion system-ops lib-monitors timer owns scheduling and
alarms.

Fails closed. Each of these is ``attention``, so the unit exits non-zero:

- the invocation raised, or returned a status other than 200;
- the function errored (``FunctionError``), or its payload is not a JSON object;
- the response does not echo the exact literal ``"drill": true``;
- the responder declined instead of deciding, or decided anything but ``dry-run``;
- the response reports a stop attempt.

The invocation is never retried: a retry would run the drill, and send its message, twice.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Protocol, cast
from uuid import uuid4

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.yaml_strict import safe_load_unique

KEY = "drill"
EXPECTED = (KEY,)
MAX_AGE = timedelta(hours=1)
#: Longer than the responder's own run, so a slow but healthy drill is not cut off.
READ_TIMEOUT_SECONDS = 300
NAME_PATTERN = r"^[A-Za-z0-9._:-]+$"


class DrillConfig(BaseModel):
    """The function to drill, where it runs, and the watched alarm the drill names."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    check_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]+$")]
    checks_bucket: Annotated[str, Field(min_length=1)]
    cadence_minutes: Annotated[int, Field(gt=0)]
    grace_minutes: Annotated[int, Field(gt=0)]
    function_name: Annotated[str, Field(pattern=NAME_PATTERN)]
    region: Annotated[str, Field(pattern=r"^[a-z]{2}(-[a-z]+)+-\d$")]
    alarm_name: Annotated[str, Field(pattern=r"\S")]


class _Payload(Protocol):
    def read(self) -> bytes: ...


class LambdaClient(Protocol):
    """The one call this check makes, as boto3's Lambda client spells it."""

    def invoke(self, *, FunctionName: str, InvocationType: str, Payload: bytes) -> Mapping[str, object]: ...


def event(config: DrillConfig) -> dict[str, object]:
    """The drill's event: the literal ``True`` and a bare alarm the responder accepts."""
    return {
        "drill": True,
        "alarmName": config.alarm_name,
        "state": "ALARM",
        "reason": "scheduled cost drill (forced dry-run)",
    }


def lambda_client(region: str) -> LambdaClient:
    """A boto3 Lambda client that never retries and waits for a full responder run."""
    import boto3  # pyright: ignore[reportMissingTypeStubs] - boto3 has no inline types
    from botocore.config import Config  # pyright: ignore[reportMissingTypeStubs]

    settings = Config(read_timeout=READ_TIMEOUT_SECONDS, retries={"total_max_attempts": 1, "mode": "standard"})
    return cast(LambdaClient, boto3.client("lambda", region_name=region, config=settings))  # pyright: ignore[reportUnknownMemberType] - SDK boundary


def judge(response: Mapping[str, object]) -> tuple[bool, str]:
    """``(ok, detail)`` for one invocation's response. Pure apart from reading the payload stream.

    The detail never repeats the function's own text: a decline reason or an error message is the
    function's output, not this check's.
    """
    if response.get("StatusCode") != 200:
        return False, "the invocation did not return status 200"
    if response.get("FunctionError"):
        return False, "the responder raised an error during the drill"
    stream = response.get("Payload")
    if stream is None or not callable(getattr(stream, "read", None)):
        return False, "the invocation returned no payload"
    try:
        body: object = json.loads(cast(_Payload, stream).read())
    except ValueError:
        return False, "the responder's payload is not JSON"
    if not isinstance(body, dict):
        return False, "the responder's payload is not a JSON object"
    answer = cast(dict[str, object], body)
    if answer.get("drill") is not True:
        return False, "the responder did not echo drill: true, so the forced dry-run is not proven"
    if "declined" in answer:
        return False, "the responder declined instead of deciding: check its alarm, kill switch and declarations"
    mode = answer.get("mode")
    if mode != "dry-run":
        return False, "the responder's decision was not dry-run"
    outcome = answer.get("outcome")
    if isinstance(outcome, dict) and cast(dict[str, object], outcome).get("results"):
        return False, "the responder reports a stop attempt during a drill: a person must look now"
    counts = answer.get("counts")
    candidates = cast(dict[str, object], counts).get("stop_candidates") if isinstance(counts, dict) else None
    tail = f", {candidates} would-be stop candidate(s)" if isinstance(candidates, int) else ""
    return True, f"drill echoed, decision dry-run, nothing stopped{tail}"


def measure(config: DrillConfig, client: LambdaClient, started: datetime, run_id: str) -> list[Measurement]:
    """Invoke once and judge the answer. Any failure to invoke is ``attention``, never ``ok``.

    ``started`` is a time noted before ``run_check`` was called: the answer is final once the
    invocation returns, so the run's own start is its ``final_at``.
    """
    try:
        response = client.invoke(
            FunctionName=config.function_name,
            InvocationType="RequestResponse",
            Payload=json.dumps(event(config)).encode(),
        )
        ok, detail = judge(response)
    except Exception as exc:  # noqa: BLE001 - an unreachable responder is news, reported without its text
        ok, detail = False, f"the invocation failed ({type(exc).__name__})"
    now = datetime.now(timezone.utc)
    result = Measurement(
        key=KEY, state="ok" if ok else "attention", detail=detail, observed_at=now, max_age=MAX_AGE, final_at=started
    )
    _log(config, KEY, run_id, state=result.state, detail=result.detail)
    return [result]


def _log(config: DrillConfig, step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": config.check_id, "step": step, "run_id": run_id, **fields}), flush=True)


def _refusal(exc: Exception) -> str:
    """Report declared field names and error categories, never config values."""
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{error['loc'][0] if error['loc'] and error['loc'][0] in DrillConfig.model_fields else 'top level'}: {error['type']}"
            for error in exc.errors(include_url=False, include_context=False, include_input=False)
        )
    if isinstance(exc, yaml.MarkedYAMLError) and exc.problem_mark is not None:
        return f"{type(exc).__name__} at line {exc.problem_mark.line + 1}"
    return type(exc).__name__


def main(argv: Sequence[str] | None = None, *, client: LambdaClient | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.vcpu_responder.drill", description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--publish", action="store_true", help="publish the check record")
    args = parser.parse_args(argv)
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())
    try:
        config = DrillConfig.model_validate(safe_load_unique(args.config.read_text(encoding="utf-8")))
    except Exception as exc:  # noqa: BLE001 - parser messages can expose config values
        print(json.dumps({"step": "config", "run_id": run_id, "error": _refusal(exc)}), flush=True)
        return 1
    _log(config, "config", run_id, status="ok")
    started = datetime.now(timezone.utc)
    code = run_check(
        config.check_id,
        lambda: measure(config, client or lambda_client(config.region), started, run_id),
        label="Cost drill",
        expected=EXPECTED,
        bucket=config.checks_bucket,
        cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes,
        publish=args.publish,
    )
    _log(config, "complete", run_id, exit_code=code)
    return code


if __name__ == "__main__":
    sys.exit(main())
