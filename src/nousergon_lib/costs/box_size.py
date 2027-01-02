"""Compare EC2's live size with its record, check the UTC size-review date, and note how full the root disk is.

Run with ``--config FILE [--publish]``. AWS IMDSv2 supplies the live type;
``run_check`` owns verdicts, freshness and publishing. The companion monitoring
timer owns scheduling and alarms. ``disk_used_percent`` records one
figure a day, so that a page can show when the disk fills; the host's own disk
alarm judges it. When configured, compare a smaller machine's usable memory
with peak use over the last 14 full UTC days. With ``folders``, record the size of each listed folder and its change
since the day before in ``ops/checks/<check id>/folders.json``, so the record says which of them fills the disk.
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
from typing import Annotated, Literal, Self
from uuid import uuid4

import boto3  # pyright: ignore[reportMissingTypeStubs] - untyped SDK
import requests
from krepis.http_retry import request_with_retry
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from nousergon_lib.check_settings import CheckSettings
from nousergon_lib.config_refusal import config_refusal
from nousergon_lib.run_check import Measurement, run_check, store_rows
from nousergon_lib.step_log import step_log
from nousergon_lib.yaml_strict import safe_load_unique

TYPE_PATTERN = r"^[a-z][a-z0-9-]*\.[a-z0-9]+$"
IMDS = "http://169.254.169.254/latest"
EXPECTED = ("type", "review", "disk_used_percent")
MEMORY_KEY = "memory_peak_gib"
FOLDERS_KEY = "folders"
MIB = 1024**2
#: A listed folder: an absolute path of plain names, so that every published name is one an operator wrote.
FOLDER_PATTERN = re.compile(r"(/[A-Za-z0-9._-]+)+")
DAYS = 14
MAX_AGE = timedelta(hours=1)


class Smaller(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, allow_inf_nan=False)

    instance_type: Annotated[str, Field(pattern=TYPE_PATTERN)]
    memory_gib: Annotated[float, Field(gt=0)]
    current_memory_gib: Annotated[float, Field(gt=0)]
    spare_percent: Annotated[float, Field(ge=1, le=50)]
    metric_namespace: Annotated[str, Field(pattern=r"\S")]
    metric_name: Annotated[str, Field(pattern=r"\S")]

    @model_validator(mode="after")
    def smaller_has_less_memory(self) -> Self:
        if self.current_memory_gib <= self.memory_gib:
            raise ValueError("current_memory_gib must exceed memory_gib")
        return self


class Folders(BaseModel):
    """The folders whose sizes are recorded, and the files that carry their sizes between the steps of a run."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    #: The folders, one absolute path per line. The unit's privileged step sizes exactly these, and only these are
    #: published, so no name found on the disk ever leaves it.
    paths_file: Annotated[Path, Field(strict=False)]
    #: One "bytes<TAB>path" line for each listed folder, written just before the run by a step that may read every
    #: folder. It must run `du -sx -B1 <folder>` once per folder: one du given several folders counts a file only once,
    #: so a nested folder would lose what its parent already counted. This process reads only the sizes.
    sizes_file: Annotated[Path, Field(strict=False)]
    #: The last day's sizes, kept between publishing runs, so that each size has its change since the day before.
    state_file: Annotated[Path, Field(strict=False)]


class BoxSizeConfig(CheckSettings):
    """One recorded size and the date by which it must be reviewed."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    checks_bucket: Annotated[str, Field(min_length=1)]
    instance_type: Annotated[str, Field(pattern=TYPE_PATTERN)]
    next_review: date
    reason: Annotated[str, Field(pattern=r"\S")]
    smaller: Smaller | None = None
    folders: Folders | None = None


def _metadata(field: str, pattern: str) -> str:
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
        response = request_with_retry(f"{IMDS}/meta-data/instance-{field}", session=session,
                                      timeout=3, honor_retry_after=False, label=f"imds-{field}")
        response.raise_for_status()
        result = response.text.strip()
        if re.fullmatch(pattern, result) is None:
            raise ValueError(f"invalid IMDS instance {field}")
        return result


def live_type() -> str:
    return _metadata("type", TYPE_PATTERN)


class _DailyMinimum(BaseModel):
    model_config = ConfigDict(strict=True)

    Timestamp: AwareDatetime
    Minimum: Annotated[float, Field(ge=0, le=100)]


class _Statistics(BaseModel):
    model_config = ConfigDict(strict=True)

    Datapoints: list[_DailyMinimum]


def _memory(smaller: Smaller, now: datetime) -> Measurement:
    end = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=DAYS)
    instance_id = _metadata("id", r"i-(?:[0-9a-f]{8}|[0-9a-f]{17})")
    result = _Statistics.model_validate(boto3.client("cloudwatch").get_metric_statistics(  # pyright: ignore[reportUnknownMemberType] - SDK boundary
        Namespace=smaller.metric_namespace, MetricName=smaller.metric_name,
        Dimensions=[{"Name": "InstanceId", "Value": instance_id}],
        StartTime=start, EndTime=end, Period=86400, Statistics=["Minimum"],
    ))
    days: set[date] = set()
    lowest = 100.0
    for point in result.Datapoints:
        if not start <= point.Timestamp < end:
            raise ValueError("outside memory window")
        days.add(point.Timestamp.astimezone(timezone.utc).date())
        lowest = min(lowest, point.Minimum)
    if (end - timedelta(days=1)).date() not in days:
        raise ValueError("missing yesterday")

    peak = smaller.current_memory_gib * (100 - lowest) / 100
    limit = smaller.memory_gib * (100 - smaller.spare_percent) / 100
    value = round(peak, 1)
    state: Literal["ok", "attention"] = "ok"
    detail = f"the peak of {DAYS} days, {value} GiB"
    if len(days) < DAYS:
        detail = f"{len(days)} of {DAYS} days measured"
    elif peak <= limit:
        state = "attention"
        detail += f", fits {smaller.instance_type}: decide the size"
    else:
        excess = peak - limit
        amount = f"{excess:.1f}" if excess >= 0.05 else "less than 0.1"
        detail += f", is {amount} GiB too much"
    return Measurement(key=MEMORY_KEY, state=state, detail=detail, value=value,
                       observed_at=now, max_age=MAX_AGE, final_at=now)


class _Day(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    day: date
    bytes: dict[str, Annotated[int, Field(ge=0)]]


class _State(_Day):
    before: _Day | None = None

    @model_validator(mode="after")
    def before_is_earlier(self) -> Self:
        if self.before is not None and self.before.day >= self.day:
            raise ValueError("state out of order")
        return self


def _listed(path: Path) -> list[str]:
    folders = path.read_text(encoding="utf-8").splitlines()
    if not folders or len(set(folders)) != len(folders) or not all(FOLDER_PATTERN.fullmatch(f) for f in folders):
        raise ValueError("invalid folder list")
    return folders


def _sizes(folders: Folders, listed: list[str], now: datetime) -> dict[str, int]:
    """One size for each listed folder and no other line, from a whole file written in the last hour, never later
    than now; anything else is refused."""
    age = now - datetime.fromtimestamp(folders.sizes_file.stat().st_mtime, timezone.utc)
    if not timedelta(0) <= age <= MAX_AGE:
        raise ValueError("sizes file out of date")
    text = folders.sizes_file.read_text(encoding="utf-8")
    if not text.endswith("\n"):
        raise ValueError("sizes file cut short")
    sizes: dict[str, int] = {}
    for line in text[:-1].split("\n"):
        found = re.fullmatch(r"(\d+)\t(/\S*)", line)
        if found is None or found[2] in sizes:
            raise ValueError("unreadable sizes line")
        sizes[found[2]] = int(found[1])
    if sorted(sizes) != sorted(listed):
        raise ValueError("sizes differ from the list")
    return sizes


def _write_state(path: Path, state: _State) -> None:
    """Replace the state in one step, readable by this user alone, so that a full disk or a stop leaves the old one."""
    temporary = path.with_name(f".{path.name}.{uuid4().hex}")
    try:
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as out:
            _ = out.write(state.model_dump_json())
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _amount(change: int) -> str:
    return f"{change / MIB:.1f} MiB" if change >= MIB // 10 else f"{change} bytes"


def _folders(config: BoxSizeConfig, folders: Folders, now: datetime, publish: bool) -> Measurement:
    """Publish each listed folder's size in bytes with its exact change since the last earlier day, the fastest growing
    first; only a publishing run keeps today's sizes."""
    today = now.astimezone(timezone.utc).date()
    listed = _listed(folders.paths_file)
    sizes = _sizes(folders, listed, now)
    state = (_State.model_validate_json(folders.state_file.read_text(encoding="utf-8"))
             if folders.state_file.exists() else None)
    before: _Day | None = None
    if state is not None and state.day > today:
        raise ValueError("state dated after today")
    if state is not None:
        before = _Day(day=state.day, bytes=state.bytes) if state.day < today else state.before
    changes = {f: sizes[f] - before.bytes[f] for f in listed if before is not None and f in before.bytes}
    order = sorted(listed, key=lambda f: (-changes.get(f, 0), -sizes[f], f))
    rows = [{"folder": f, "bytes": sizes[f], "change_bytes": changes.get(f),
             "since": before.day.isoformat() if before is not None and f in changes else None} for f in order]
    store_rows(config.check_id, rows, bucket=config.checks_bucket, now=now, publish=publish, name=FOLDERS_KEY)
    if publish:
        _write_state(folders.state_file, _State(day=today, bytes=sizes, before=before))
    if before is None or not changes:
        return Measurement(key=FOLDERS_KEY, state="ok", detail=f"{len(rows)} folders recorded; changes from the next day",
                           observed_at=now, max_age=MAX_AGE, final_at=now)
    grown = [f for f in order if changes.get(f, 0) > 0][:3]
    named = ", ".join(f"{f} +{_amount(changes[f])}" for f in grown) or "none"
    return Measurement(key=FOLDERS_KEY, state="ok", detail=f"grew most since {before.day}: {named}",
                       value=changes[grown[0]] / MIB if grown else 0.0,
                       observed_at=now, max_age=MAX_AGE, final_at=now)


def measure(config: BoxSizeConfig, now: datetime, run_id: str, publish: bool = False) -> list[Measurement]:
    """Retain the other results even if IMDS or CloudWatch fails."""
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
    results = [size, review, disk]
    if config.smaller is not None:
        try:
            memory = _memory(config.smaller, now)
        except Exception as exc:  # noqa: BLE001 - never publish metadata or service error text
            memory = Measurement(key=MEMORY_KEY, state="unknown", detail=type(exc).__name__,
                                 observed_at=now, max_age=MAX_AGE, final_at=now)
        step_log(config.check_id, memory.key, run_id, state=memory.state, detail=memory.detail)
        results.append(memory)
    if config.folders is not None:
        try:
            folders = _folders(config, config.folders, now, publish)
        except Exception as exc:  # noqa: BLE001 - never publish error text from a refused file
            folders = Measurement(key=FOLDERS_KEY, state="unknown", detail=type(exc).__name__,
                                  observed_at=now, max_age=MAX_AGE, final_at=now)
        step_log(config.check_id, folders.key, run_id, state=folders.state, detail=folders.detail)
        results.append(folders)
    return results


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
        config.check_id, lambda: measure(config, now, run_id, args.publish), label="Box size",
        expected=(*EXPECTED, *((MEMORY_KEY,) if config.smaller else ()), *((FOLDERS_KEY,) if config.folders else ())),
        bucket=config.checks_bucket, cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes, publish=args.publish,
    )
    step_log(config.check_id, "complete", run_id, exit_code=code)
    return code


if __name__ == "__main__":
    sys.exit(main())
