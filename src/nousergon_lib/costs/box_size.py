"""Compare EC2's live size with its record, check the UTC size-review date, and note how full the root disk is.

Run with ``--config FILE [--publish]``. AWS IMDSv2 supplies the live type;
``run_check`` owns verdicts, freshness and publishing. The companion system-ops
lib-monitors timer owns scheduling and alarms. ``disk_used_percent`` records one
figure a day, so that a page can show when the disk fills; the host's own disk
alarm judges it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

import requests
from krepis.http_retry import request_with_retry
from pydantic import BaseModel, ConfigDict, Field

from nousergon_lib.config_refusal import config_refusal
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.step_log import step_log
from nousergon_lib.yaml_strict import safe_load_unique

TYPE_PATTERN = r"^[a-z][a-z0-9-]*\.[a-z0-9]+$"
IMDS = "http://169.254.169.254/latest"
EXPECTED = ("type", "review", "disk_used_percent")
MAX_AGE = timedelta(hours=1)


class BoxSizeConfig(BaseModel):
    """One recorded size and the date by which it must be reviewed."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    check_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]+$")]
    checks_bucket: Annotated[str, Field(min_length=1)]
    cadence_minutes: Annotated[int, Field(gt=0)]
    grace_minutes: Annotated[int, Field(gt=0)]
    instance_type: Annotated[str, Field(pattern=TYPE_PATTERN)]
    next_review: date
    reason: Annotated[str, Field(pattern=r"\S")]


def live_type() -> str:
    """AWS's IMDSv2 token handshake, using the shared HTTP retry implementation."""
    with requests.Session() as session:
        session.trust_env = False  # Metadata is link-local; never send it through an operator's proxy.
        session.headers["X-aws-ec2-metadata-token-ttl-seconds"] = "60"
        token = request_with_retry(f"{IMDS}/api/token", method="PUT", session=session,
                                   timeout=3, honor_retry_after=False, label="imds-token")
        token.raise_for_status()
        if not token.text.strip():
            raise ValueError("empty IMDS token")
        del session.headers["X-aws-ec2-metadata-token-ttl-seconds"]
        session.headers["X-aws-ec2-metadata-token"] = token.text.strip()
        response = request_with_retry(f"{IMDS}/meta-data/instance-type", session=session,
                                      timeout=3, honor_retry_after=False, label="imds-type")
        response.raise_for_status()
        result = response.text.strip()
        if re.fullmatch(TYPE_PATTERN, result) is None:
            raise ValueError("invalid IMDS instance type")
        return result


def measure(config: BoxSizeConfig, now: datetime, run_id: str) -> list[Measurement]:
    """Read the three fixed keys, retaining the others' results even if IMDS fails."""
    state: Literal["ok", "attention", "unknown"]
    try:
        live = live_type()
        state = "ok" if live == config.instance_type else "attention"
        detail = f"live {live}, recorded {config.instance_type}"
        if state == "attention":
            detail += ": resize the box or correct the record"
    except Exception as exc:  # noqa: BLE001 - unreadable metadata is unknown, without exception text
        state, detail = "unknown", type(exc).__name__
    size = Measurement(key="type", state=state, detail=detail, observed_at=now, max_age=MAX_AGE, final_at=now)
    step_log(config.check_id, "type", run_id, state=size.state, detail=size.detail)
    overdue = now.astimezone(timezone.utc).date() > config.next_review
    review = Measurement(
        key="review", state="attention" if overdue else "ok",
        detail=(f"the size review was due on {config.next_review}: decide the size and set next_review"
                if overdue else f"the size review is due on {config.next_review}"),
        observed_at=now, max_age=MAX_AGE, final_at=now,
    )
    step_log(config.check_id, "review", run_id, state=review.state, detail=review.detail)
    usage = shutil.disk_usage("/")
    percent = round(100 * usage.used / (usage.used + usage.free), 1)  # as `df`: root's reserve counts as full
    disk = Measurement(key="disk_used_percent", state="ok", detail=f"{percent}% of the root disk is used", value=percent,
                       observed_at=now, max_age=MAX_AGE, final_at=now)
    step_log(config.check_id, "disk_used_percent", run_id, state=disk.state, detail=disk.detail)
    return [size, review, disk]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.costs.box_size", description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--publish", action="store_true", help="publish the check record")
    args = parser.parse_args(argv)
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())
    try:
        config = BoxSizeConfig.model_validate(safe_load_unique(args.config.read_text(encoding="utf-8")))
    except Exception as exc:  # noqa: BLE001 - parser messages can expose config values
        print(json.dumps({"step": "config", "run_id": run_id, "error": config_refusal(exc, BoxSizeConfig)}), flush=True)
        return 1
    step_log(config.check_id, "config", run_id, status="ok")
    now = datetime.now(timezone.utc)
    code = run_check(
        config.check_id, lambda: measure(config, now, run_id), label="Box size", expected=EXPECTED,
        bucket=config.checks_bucket, cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes, publish=args.publish,
    )
    step_log(config.check_id, "complete", run_id, exit_code=code)
    return code


if __name__ == "__main__":
    sys.exit(main())
