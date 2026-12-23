"""A plan meter: the share of a plan's usage window that is spent, as one record and one check.

``python -m nousergon_lib.spend.plan --config FILE [--publish]`` reads the Codex plan's
``account/rateLimits/read`` answer from ``codex app-server`` -- no model call -- and publishes one
JSON record a budget reader already understands. Without ``--publish`` nothing is written.

No server text is copied anywhere: a failure is reported only as ``type(exc).__name__``.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import boto3
from botocore.exceptions import ClientError
from pydantic import ValidationError
from yaml import MarkedYAMLError

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.spend.models import CodexPlanSource, PlanConfig
from nousergon_lib.yaml_strict import safe_load_unique

#: The app-server answers at most this many lines, each of at most this many bytes.
_MAX_LINES = 64
_MAX_LINE_BYTES = 65536
#: How long a measurement of this meter stands.
_MAX_AGE = timedelta(hours=1)

Declared = PlanConfig.model_fields.keys() | CodexPlanSource.model_fields.keys()


def _log(config: PlanConfig, step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": config.check_id, "step": step, "run_id": run_id, **fields}), flush=True)


def _declared(loc: tuple[int | str, ...]) -> str:
    """The start of `loc` that cannot come from the input: declared field names, each with a list position."""
    kept: list[str] = []
    for part in loc:
        if part not in Declared and not (isinstance(part, int) and kept and kept[-1] in Declared):
            break
        kept.append(str(part))
    return ".".join(kept) or "top level"


def _refusal(exc: Exception) -> str:
    """Where a config is wrong: declared names and positions. Never a value or an unknown key."""
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{_declared(error['loc'])}: {error['type']}"
            for error in exc.errors(include_url=False, include_context=False, include_input=False)
        )
    if isinstance(exc, MarkedYAMLError) and exc.problem_mark is not None:
        return f"{type(exc).__name__} at line {exc.problem_mark.line + 1}"
    return failure_location(exc)


def _number(value: object) -> float | None:
    """A JSON number, never a boolean."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _first(mapping: dict[str, Any], *names: str) -> object:
    for name in names:
        if name in mapping:
            return mapping[name]
    return None


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _resets_at(bucket: dict[str, Any], now: datetime) -> str | None:
    """``resetsAt``/``resets_at`` (epoch ms, epoch s or ISO) or ``resetsInSeconds``/``resets_in_seconds``."""
    raw = _first(bucket, "resetsAt", "resets_at")
    if isinstance(raw, str):
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return _utc(parsed)
    else:
        number = _number(raw)
        if number is not None and number > 0:
            if number > 1e12:
                return datetime.fromtimestamp(number / 1000.0, tz=timezone.utc).isoformat()
            return datetime.fromtimestamp(number, tz=timezone.utc).isoformat()
    seconds = _number(_first(bucket, "resetsInSeconds", "resets_in_seconds"))
    if seconds is not None:
        return (now + timedelta(seconds=seconds)).isoformat()
    return None


def _window(name: str, bucket: object, now: datetime) -> dict[str, Any] | None:
    """One window in the record's shape, or ``None`` when it holds nothing at all."""
    if not isinstance(bucket, dict):
        return None
    used = _number(_first(bucket, "usedPercent", "used_percent"))
    minutes = _number(_first(bucket, "windowDurationMins", "window_minutes"))
    resets = _resets_at(bucket, now)
    if used is None and minutes is None and resets is None:
        return None
    return {"name": name, "used_percent": used, "window_minutes": minutes, "resets_at": resets}


def _read_reply(stream: Any, wanted: int, seen: dict[int, dict[str, Any]]) -> dict[str, Any]:
    """Read lines until the reply with `wanted` arrives; refuse anything that is not a clean reply."""
    if wanted in seen:
        return seen[wanted]
    for _ in range(_MAX_LINES):
        line = stream.readline(_MAX_LINE_BYTES + 1)
        if not line:
            raise ValueError("the app-server closed the stream")
        if len(line) > _MAX_LINE_BYTES:
            raise ValueError("the app-server sent an overlong line")
        try:
            message = json.loads(line)
        except ValueError:
            raise ValueError("the app-server sent a line that is not JSON") from None
        if not isinstance(message, dict):
            raise ValueError("the app-server sent a message that is not an object")
        if "id" not in message:
            continue
        reply_id = message["id"]
        if not isinstance(reply_id, int) or isinstance(reply_id, bool):
            continue
        if "error" in message:
            if reply_id in (1, 2):
                raise ValueError("the app-server refused a request")
            continue
        seen[reply_id] = message
        if reply_id == wanted:
            return message
    raise ValueError(f"the app-server sent no reply {wanted} in {_MAX_LINES} lines")


def _bucket_of(result: object) -> dict[str, Any]:
    """The Codex rate-limit bucket from a ``account/rateLimits/read`` result."""
    if not isinstance(result, dict):
        raise ValueError("the app-server sent a result that is not an object")
    by_id = result.get("rateLimitsByLimitId")
    if isinstance(by_id, dict):
        bucket = by_id.get("codex")
    else:
        bucket = result.get("rateLimits")
    if not isinstance(bucket, dict):
        raise ValueError("no Codex rate-limit bucket")
    limit_id = bucket.get("limitId")
    if limit_id is not None and limit_id != "codex":
        raise ValueError("the bucket belongs to another limit")
    return bucket


def read_windows(source: CodexPlanSource, now: datetime) -> list[dict[str, Any]]:
    """Ask ``codex app-server`` for the account's rate limits and return its windows."""
    env = {name: os.environ[name] for name in ("HOME", "PATH", "LANG") if name in os.environ}
    env["CODEX_HOME"] = source.codex_home
    child = subprocess.Popen(  # noqa: S603 - the absolute binary comes from the operator's config
        [source.codex_bin, "app-server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=env,
    )

    def kill() -> None:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    timer = threading.Timer(source.timeout_seconds, kill)
    timer.start()
    seen: dict[int, dict[str, Any]] = {}
    try:
        stdin = child.stdin
        stdout = child.stdout
        if stdin is None or stdout is None:
            raise ValueError("the app-server has no pipes")
        initialize = {
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "nousergon_lib.spend.plan", "version": "1"}},
        }
        stdin.write((json.dumps(initialize) + "\n").encode())
        stdin.flush()
        _read_reply(stdout, 1, seen)
        stdin.write((json.dumps({"method": "initialized"}) + "\n").encode())
        stdin.flush()
        stdin.write((json.dumps({"id": 2, "method": "account/rateLimits/read"}) + "\n").encode())
        stdin.flush()
        reply = _read_reply(stdout, 2, seen)
        bucket = _bucket_of(reply.get("result"))
    finally:
        timer.cancel()
        kill()
        child.wait()

    windows = [window for name in ("primary", "secondary") if (window := _window(name, bucket.get(name), now))]
    if not windows:
        raise ValueError("the app-server named no window")
    return windows


def _parse(value: object) -> datetime | None:
    """An aware datetime from an ISO string, or ``None``."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def build_record(windows: list[dict[str, Any]], source: CodexPlanSource, now: datetime) -> dict[str, Any] | None:
    """The record, or ``None`` when there is no current weekly window to write."""
    weekly = None
    for window in windows:
        minutes = _number(window.get("window_minutes"))
        used = _number(window.get("used_percent"))
        resets = _parse(window.get("resets_at"))
        if minutes is not None and minutes == source.window_minutes and used is not None and resets is not None:
            weekly = (used, resets)
            break
    if weekly is None:
        return None
    used, resets = weekly
    if resets <= now:
        return None
    week_start = resets - timedelta(minutes=source.window_minutes)
    return {
        "schema": "codex-usage/1",
        "utc": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "weekly": {
            "used_percent": used,
            "resets_at": _utc(resets),
            "week_start": _utc(week_start),
        },
        "reason": None,
        "meter": {
            "source": "codex account/rateLimits/read",
            "scope": "account",
            "model_calls": 0,
            "confidence": "measured",
            "observed_at": now.astimezone(timezone.utc).isoformat(),
            "age_hours": 0,
            "stale": False,
            "windows": [dict(window) for window in windows],
        },
    }


def _split(record: str) -> tuple[str, str]:
    """The bucket and key of an ``s3://bucket/key`` URI."""
    bucket, _, key = record[len("s3://") :].partition("/")
    return bucket, key


def _write(config: PlanConfig, record: dict[str, Any], run_id: str, s3: Any) -> Measurement:
    """Write the record and state the outcome, copying no server text."""
    client = s3 or boto3.client("s3")
    bucket, key = _split(config.record)
    try:
        client.put_object(
            Bucket=bucket,
            Key=key,
            Body=json.dumps(record, sort_keys=True).encode(),
            ContentType="application/json",
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "an unnamed error")
        _log(config, "write", run_id, state="unknown")
        return _unknown("record", f"S3 answered {code}", now)
    except Exception as exc:  # noqa: BLE001 - any other failure is named by type and location only
        _log(config, "write", run_id, state="unknown")
        return _unknown("record", failure_location(exc), now)
    _log(config, "write", run_id, state="ok")
    return _ok("record", "written", now)


def _ok(key: str, detail: str, now: datetime) -> Measurement:
    return Measurement(key=key, state="ok", detail=detail, observed_at=now, max_age=_MAX_AGE, final_at=now)


def _unknown(key: str, detail: str, now: datetime) -> Measurement:
    return Measurement(key=key, state="unknown", detail=detail, observed_at=now, max_age=_MAX_AGE, final_at=now)


def measure(
    config: PlanConfig,
    now: datetime,
    run_id: str,
    *,
    publish: bool,
    read: Callable[[CodexPlanSource, datetime], list[dict[str, Any]]] = read_windows,
    s3: Any = None,
) -> list[Measurement]:
    """Read the plan's windows, build the record and write it when publishing."""
    try:
        windows = read(config.source, now)
    except Exception as exc:  # noqa: BLE001 - a failure is named by type only, never by its text
        _log(config, "read", run_id, state="unknown", error=type(exc).__name__)
        return [
            _unknown("plan:codex", f"not read ({type(exc).__name__})", now),
            _ok("record", "nothing to write", now),
        ]
    _log(config, "read", run_id, state="ok", windows=len(windows))

    record = build_record(windows, config.source, now)
    if record is None:
        return [
            _unknown("plan:codex", "no current weekly window", now),
            _ok("record", "nothing to write", now),
        ]

    used = record["weekly"]["used_percent"]
    resets_at = record["weekly"]["resets_at"]
    plan = _ok("plan:codex", f"{used:g}% of the weekly window used; resets {resets_at}", now)
    if not publish:
        return [plan, _ok("record", "dry run: not written", now)]
    return [plan, _write(config, record, run_id, s3)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.spend.plan", description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = PlanConfig.model_validate(safe_load_unique(args.config.read_text(encoding="utf-8")))
    except Exception as exc:  # noqa: BLE001 - a library's own message can quote the rejected value
        print(json.dumps({"step": "config", "error": _refusal(exc)}), flush=True)
        return 1
    now = datetime.now(timezone.utc)
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())
    return run_check(
        config.check_id,
        lambda: measure(config, now, run_id, publish=args.publish),
        label="Codex plan",
        expected=("plan:codex", "record"),
        bucket=config.checks_bucket,
        cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes,
        publish=args.publish,
    )


if __name__ == "__main__":
    sys.exit(main())
