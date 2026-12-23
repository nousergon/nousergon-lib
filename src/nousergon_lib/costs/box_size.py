"""Daily check that compares a box's live EC2 instance type with the recorded one.

Run it on the box:

    python -m nousergon_lib.costs.box_size --config FILE [--publish]

The config names the check id, the checks bucket, cadence and grace, the
recorded instance type, the date of the next size review and the reason for the
current size. Two keys are measured:

``type``
    ``ok`` when the live type equals the recorded one; ``attention`` with
    ``live X, recorded Y: resize the box or correct the record``; ``unknown``
    when IMDS cannot be read, naming the exception type only.

``review``
    ``ok`` while the UTC date is on or before ``next_review``; ``attention``
    after it: ``the size review was due on D: decide the size and set
    next_review``.
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Callable
from datetime import date, datetime, timezone
from typing import Any

import requests
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from nousergon_lib import yaml_strict
from nousergon_lib.http_retry import request_with_retry
from nousergon_lib.run_check import Measurement, run_check

#: Keys this check measures. Fixed before measuring, never derived.
EXPECTED: tuple[str, ...] = ("type", "review")

#: AWS's documented IMDSv2 endpoints. boto3 has no public call for either.
IMDS_TOKEN_URL = "http://169.254.169.254/latest/api/token"
IMDS_TYPE_URL = "http://169.254.169.254/latest/meta-data/instance-type"
IMDS_TIMEOUT_SECONDS = 3.0

#: How many times ``request_with_retry`` may try before it gives up.
IMDS_ATTEMPTS = 3

_CHECK_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_INSTANCE_TYPE = re.compile(r"^[a-z][a-z0-9-]*\.[a-z0-9]+$")


class BoxSizeConfig(BaseModel):
    """The strict config a box-size check is run from."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    check_id: str = Field(min_length=1)
    checks_bucket: str = Field(min_length=1)
    cadence_minutes: int = Field(gt=0)
    grace_minutes: int = Field(ge=0)
    instance_type: str
    next_review: date
    reason: str = Field(min_length=1)

    @field_validator("check_id")
    @classmethod
    def _check_id_is_a_slug(cls, value: str) -> str:
        if not _CHECK_ID.match(value):
            raise ValueError("check_id must be a lowercase slug")
        return value

    @field_validator("instance_type")
    @classmethod
    def _instance_type_names_a_family_and_size(cls, value: str) -> str:
        if not _INSTANCE_TYPE.match(value):
            raise ValueError("instance_type must look like family.size")
        return value

    @field_validator("reason")
    @classmethod
    def _reason_is_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("reason must be non-empty text")
        return value


class BoxSizeRefusal(Exception):
    """The config could not be read, so there is nothing to measure."""


def _log(event: str, **fields: Any) -> None:
    """Write one JSON log line, with the run id on every line."""
    print(json.dumps({"event": event, **fields}, default=str, sort_keys=True), flush=True)


def _refusal(message: str) -> int:
    """Report a refused run and return the exit status for it."""
    _log("refused", reason=message)
    return 2


def load_config(path: str) -> BoxSizeConfig:
    """Read and validate the config, raising ``BoxSizeRefusal`` when it cannot be."""
    with open(path, encoding="utf-8") as handle:
        raw = yaml_strict.safe_load_unique(handle.read())
    try:
        return BoxSizeConfig.model_validate(raw)
    except ValidationError as exc:
        raise BoxSizeRefusal(str(exc)) from exc


def live_instance_type(
    *, session: requests.Session | None = None, timeout: float = IMDS_TIMEOUT_SECONDS
) -> str:
    """Read the box's live instance type from IMDSv2, the way AWS documents it."""
    http = session if session is not None else requests.Session()
    token_response = request_with_retry(
        IMDS_TOKEN_URL,
        session=http,
        method="PUT",
        headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"},
        timeout=timeout,
        attempts=IMDS_ATTEMPTS,
    )
    token_response.raise_for_status()
    token = token_response.text.strip()
    if not token:
        raise ValueError("IMDSv2 answered no token")

    response = request_with_retry(
        IMDS_TYPE_URL,
        session=http,
        headers={"X-aws-ec2-metadata-token": token},
        timeout=timeout,
        attempts=IMDS_ATTEMPTS,
    )
    response.raise_for_status()
    live = response.text.strip()
    if not live:
        raise ValueError("IMDSv2 answered no instance type")
    return live


def measure(
    config: BoxSizeConfig,
    *,
    now: datetime | None = None,
    read_live: Callable[[], str] | None = None,
) -> list[Measurement]:
    """Measure both keys. ``read_live`` is injected so a test needs no IMDS."""
    observed_at = now if now is not None else datetime.now(timezone.utc)
    reader = read_live if read_live is not None else live_instance_type

    readings: list[Measurement] = []
    try:
        live = reader()
    except Exception as exc:  # any failure to read is unknown, never a match
        readings.append(
            Measurement(
                key="type",
                state="unknown",
                detail=f"IMDS could not be read: {type(exc).__name__}",
                observed_at=observed_at,
            )
        )
    else:
        if live == config.instance_type:
            readings.append(
                Measurement(
                    key="type",
                    state="ok",
                    detail=f"live type is the recorded {config.instance_type}",
                    observed_at=observed_at,
                )
            )
        else:
            readings.append(
                Measurement(
                    key="type",
                    state="attention",
                    detail=f"live {live}, recorded {config.instance_type}: resize the box or correct the record",
                    observed_at=observed_at,
                )
            )

    today = observed_at.date()
    if today <= config.next_review:
        readings.append(
            Measurement(
                key="review",
                state="ok",
                detail=f"the size review is due on {config.next_review.isoformat()}",
                observed_at=observed_at,
            )
        )
    else:
        readings.append(
            Measurement(
                key="review",
                state="attention",
                detail=(
                    f"the size review was due on {config.next_review.isoformat()}: "
                    "decide the size and set next_review"
                ),
                observed_at=observed_at,
            )
        )

    return readings


def measure_all(
    config: BoxSizeConfig,
    *,
    now: datetime | None = None,
    read_live: Callable[[], str] | None = None,
) -> list[Measurement]:
    """The ``run_check`` measure callable: logs each step, then measures both keys."""
    _log("measuring", check_id=config.check_id)
    readings = measure(config, now=now, read_live=read_live)
    for reading in readings:
        _log("measured", check_id=config.check_id, key=reading.key, state=reading.state)
    return readings


def main(argv: list[str] | None = None) -> int:
    """Entry point: ``--config FILE [--publish]``."""
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.costs.box_size", description=__doc__)
    parser.add_argument("--config", required=True, help="path to the check's YAML config")
    parser.add_argument("--publish", action="store_true", help="store the record in the checks bucket")
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
    except (OSError, ValueError, BoxSizeRefusal) as exc:
        return _refusal(f"config could not be read: {type(exc).__name__}")

    _log("starting", check_id=config.check_id, publish=bool(args.publish))
    return run_check(
        config.check_id,
        lambda: measure_all(config),
        label="box-size",
        expected=EXPECTED,
        bucket=config.checks_bucket,
        cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes,
        publish=args.publish,
    )


if __name__ == "__main__":
    raise SystemExit(main())
