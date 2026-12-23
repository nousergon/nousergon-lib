"""Read plan usage (Codex app-server or Claude measured snapshot) and publish one record and check.

``python -m nousergon_lib.spend.plan --config FILE [--publish]`` makes no model call and reads no
login or token for ``claude_plan``. Without ``--publish`` nothing is written.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Literal, Protocol, TypedDict, cast
from uuid import uuid4

import boto3  # pyright: ignore[reportMissingTypeStubs] - boto3 has no inline types
from botocore.exceptions import ClientError  # pyright: ignore[reportMissingTypeStubs] - untyped SDK
from pydantic import ValidationError
from yaml import MarkedYAMLError

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.spend.models import ClaudePlanSource, CodexPlanSource, PlanConfig
from nousergon_lib.yaml_strict import safe_load_unique

_MAX_LINES = 64
_MAX_LINE_BYTES = 65536
_MAX_AGE = timedelta(hours=1)


class Weekly(TypedDict):
    used_percent: float
    resets_at: str
    week_start: str


class PlanRecord(TypedDict):
    schema: str
    utc: str
    weekly: Weekly
    reason: None
    meter: dict[str, object]


class S3(Protocol):
    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...


class _S3Body(Protocol):
    def read(self) -> bytes: ...


class _S3Object(TypedDict):
    Body: _S3Body


class S3Reader(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> _S3Object: ...


def _log(config: PlanConfig, step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": config.check_id, "step": step, "run_id": run_id, **fields}), flush=True)


def _code(exc: ClientError) -> str:
    return cast("dict[str, dict[str, str]]", exc.response).get("Error", {}).get("Code", "an unnamed error")


def _declared(loc: tuple[int | str, ...]) -> str:
    """Only declared field names and list positions, never an input value or unknown key."""
    names = PlanConfig.model_fields.keys() | CodexPlanSource.model_fields.keys() | ClaudePlanSource.model_fields.keys()
    kept: list[str] = []
    for part in loc:
        if part not in names and not (isinstance(part, int) and kept and kept[-1] in names):
            break
        kept.append(str(part))
    return ".".join(kept) or "top level"


def _refusal(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{_declared(error['loc'])}: {error['type']}"
            for error in exc.errors(include_url=False, include_context=False, include_input=False)
        )
    if isinstance(exc, MarkedYAMLError) and exc.problem_mark is not None:
        return f"{type(exc).__name__} at line {exc.problem_mark.line + 1}"
    return failure_location(exc)


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return cast(dict[str, object], value)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _first(mapping: dict[str, object], *names: str) -> object:
    for name in names:
        if name in mapping:
            return mapping[name]
    return None


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _aware_iso(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _resets_at(bucket: dict[str, object], now: datetime) -> str | None:
    raw = _first(bucket, "resetsAt", "resets_at")
    try:
        if isinstance(raw, str):
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return _utc(parsed)
        number = _number(raw)
        if number is not None and number > 0:
            return _utc(datetime.fromtimestamp(number / 1000 if number > 1e12 else number, timezone.utc))
    except (ValueError, OverflowError, OSError):
        pass  # Try the protocol's relative reset time when the absolute time cannot be used.
    seconds = _number(_first(bucket, "resetsInSeconds", "resets_in_seconds"))
    if seconds is not None:
        try:
            return _utc(now + timedelta(seconds=seconds))
        except OverflowError:
            return None
    return None


def _window(name: str, value: object, now: datetime) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    bucket = cast(dict[str, object], value)
    used = _number(_first(bucket, "usedPercent", "used_percent"))
    minutes = _number(_first(bucket, "windowDurationMins", "window_minutes"))
    resets = _resets_at(bucket, now)
    if used is None and minutes is None and resets is None:
        return None
    return {"name": name, "used_percent": used, "window_minutes": minutes, "resets_at": resets}


def _read_reply(stream: IO[bytes], wanted: int) -> dict[str, object]:
    for _ in range(_MAX_LINES):
        line = stream.readline(_MAX_LINE_BYTES + 1)
        if not line or len(line) > _MAX_LINE_BYTES:
            raise ValueError("empty or overlong app-server line")
        message = _object(json.loads(line))
        reply_id = message.get("id")
        if isinstance(reply_id, bool) or not isinstance(reply_id, int):
            continue
        if reply_id in (1, 2) and "error" in message:
            raise ValueError("app-server refused a request")
        if reply_id == wanted:
            return message
    raise ValueError("app-server reply limit reached")


def _bucket_of(result: object) -> dict[str, object]:
    result = _object(result)
    by_id = result.get("rateLimitsByLimitId")
    bucket = _object(
        cast(dict[str, object], by_id).get("codex") if isinstance(by_id, dict) else result.get("rateLimits")
    )
    if "limitId" in bucket and bucket["limitId"] != "codex":
        raise ValueError("not a Codex bucket")
    return bucket


def read_windows(source: CodexPlanSource, now: datetime) -> list[dict[str, object]]:
    """Read only account rate limits, with a deadline covering the whole exchange."""
    env = {name: os.environ[name] for name in ("HOME", "PATH", "LANG") if name in os.environ}
    env["CODEX_HOME"] = source.codex_home
    child = subprocess.Popen(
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
    try:
        stdin, stdout = child.stdin, child.stdout
        if stdin is None or stdout is None:
            raise ValueError("app-server pipes unavailable")
        initialize = {
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "nousergon_lib.spend.plan", "version": "1"}},
        }
        stdin.write((json.dumps(initialize) + "\n").encode())
        stdin.flush()
        _read_reply(stdout, 1)
        stdin.write((json.dumps({"method": "initialized"}) + "\n").encode())
        stdin.flush()
        stdin.write((json.dumps({"id": 2, "method": "account/rateLimits/read"}) + "\n").encode())
        stdin.flush()
        bucket = _bucket_of(_read_reply(stdout, 2).get("result"))
    finally:
        timer.cancel()
        kill()
        child.wait()
        if child.stdin is not None:
            child.stdin.close()
        if child.stdout is not None:
            child.stdout.close()
    windows = [window for name in ("primary", "secondary") if (window := _window(name, bucket.get(name), now))]
    if not windows:
        raise ValueError("no usage windows")
    return windows


def build_record(windows: list[dict[str, object]], source: CodexPlanSource, now: datetime) -> PlanRecord | None:
    """Build a record only for a measured, current weekly window the reader can accept."""
    for window in windows:
        minutes = _number(window.get("window_minutes"))
        used = _number(window.get("used_percent"))
        resets = _aware_iso(window.get("resets_at"))
        if minutes != source.window_minutes or used is None or resets is None:
            continue
        if not 0 <= used <= 100 or resets <= now:
            return None
        week_start = resets - timedelta(minutes=source.window_minutes)
        if week_start > now:
            return None
        return {
            "schema": "codex-usage/1",
            "utc": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "weekly": {"used_percent": used, "resets_at": _utc(resets), "week_start": _utc(week_start)},
            "reason": None,
            "meter": {
                "source": "codex account/rateLimits/read",
                "scope": "account",
                "model_calls": 0,
                "confidence": "measured",
                "observed_at": _utc(now),
                "age_hours": 0,
                "stale": False,
                "windows": [dict(window) for window in windows],
            },
        }
    return None


_CLAUDE_MEASURED_STATES = frozenset({"on_pace", "over_pace", "limit_reached"})


def read_claude_snapshot(
    source: ClaudePlanSource, now: datetime, *, s3: S3Reader | None = None
) -> tuple[PlanRecord, datetime] | None:
    """Read a measured Claude plan snapshot from S3 or a local file; never reads a login or token."""
    if source.measured.startswith("s3://"):
        bucket, _, key = source.measured[len("s3://") :].partition("/")
        client = s3 or cast(S3Reader, boto3.client("s3"))  # pyright: ignore[reportUnknownMemberType]
        payload = client.get_object(Bucket=bucket, Key=key)["Body"].read()
    else:
        payload = Path(source.measured).read_bytes()
    doc = _object(json.loads(payload))
    schema_version = doc.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != 1:
        return None
    generated_at = _aware_iso(doc.get("generated_at"))
    if generated_at is None:
        return None
    age = now - generated_at
    if not timedelta(0) <= age <= timedelta(minutes=source.max_age_minutes):
        return None
    raw_rows = doc.get("rows")
    if not isinstance(raw_rows, list) or not raw_rows:
        return None
    rows: list[dict[str, object]] = []
    for item in cast(list[object], raw_rows):
        if not isinstance(item, dict):
            return None
        rows.append(cast(dict[str, object], item))
    weekly_rows = [
        r for r in rows
        if isinstance(r.get("meter"), str) and cast(str, r["meter"]).endswith("-weekly")
    ]
    if len(weekly_rows) != 1:
        return None
    row = weekly_rows[0]
    if row.get("state") not in _CLAUDE_MEASURED_STATES or row.get("error") is not None:
        return None
    used = _number(row.get("weekly_pct"))
    resets = _aware_iso(row.get("weekly_resets_at"))
    if used is None or not 0 <= used <= 100 or resets is None or resets <= now:
        return None
    week_start = resets - timedelta(minutes=source.window_minutes)
    if not week_start <= generated_at < resets:
        return None
    window: dict[str, object] = {
        "name": "primary",
        "used_percent": used,
        "window_minutes": float(source.window_minutes),
        "resets_at": _utc(resets),
    }
    record: PlanRecord = {
        "schema": "claude-usage/1",
        "utc": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "weekly": {"used_percent": used, "resets_at": _utc(resets), "week_start": _utc(week_start)},
        "reason": None,
        "meter": {
            "source": "claude last_measured.json",
            "scope": "account",
            "model_calls": 0,
            "confidence": "measured",
            "observed_at": _utc(generated_at),
            "age_hours": round(age.total_seconds() / 3600, 6),
            "stale": False,
            "windows": [window],
        },
    }
    return record, generated_at


def _measurement(
    key: str, state: Literal["ok", "unknown"], detail: str, now: datetime, *, max_age: timedelta = _MAX_AGE
) -> Measurement:
    return Measurement(key=key, state=state, detail=detail, observed_at=now, final_at=now, max_age=max_age)


def _write(config: PlanConfig, record: PlanRecord, run_id: str, now: datetime, s3: S3 | None) -> Measurement:
    """Keep write failures in the check, including failures to construct the client."""
    try:
        client = s3 or cast(S3, boto3.client("s3"))  # pyright: ignore[reportUnknownMemberType] - SDK boundary
        bucket, _, key = config.record[len("s3://") :].partition("/")
        client.put_object(
            Bucket=bucket, Key=key, Body=json.dumps(record, sort_keys=True).encode(), ContentType="application/json"
        )
    except ClientError as exc:
        result = _measurement("record", "unknown", f"S3 answered {_code(exc)}", now)
    except Exception as exc:  # noqa: BLE001 - report only the type and code location
        result = _measurement("record", "unknown", failure_location(exc), now)
    else:
        result = _measurement("record", "ok", "written", now)
    _log(config, "write", run_id, state=result.state)
    return result


def _measure_claude(
    config: PlanConfig, source: ClaudePlanSource, now: datetime, run_id: str, *, publish: bool,
    s3: S3 | None, s3_read: S3Reader | None,
) -> list[Measurement]:
    try:
        loaded = read_claude_snapshot(source, now, s3=s3_read)
    except ClientError as exc:
        code = _code(exc)
        _log(config, "read", run_id, state="unknown", error=f"S3 answered {code}")
        return [
            _measurement("plan:claude", "unknown", f"not read (S3 answered {code})", now),
            _measurement("record", "ok", "nothing to write", now),
        ]
    except Exception as exc:  # noqa: BLE001 - never copy file or server text to the check or log
        _log(config, "read", run_id, state="unknown", error=type(exc).__name__)
        return [
            _measurement("plan:claude", "unknown", f"not read ({type(exc).__name__})", now),
            _measurement("record", "ok", "nothing to write", now),
        ]
    _log(config, "read", run_id, state="ok" if loaded is not None else "unknown")
    if loaded is None:
        return [
            _measurement("plan:claude", "unknown", "no current measured weekly window", now),
            _measurement("record", "ok", "nothing to write", now),
        ]
    record, generated_at = loaded
    weekly = record["weekly"]
    plan = _measurement(
        "plan:claude",
        "ok",
        f"{weekly['used_percent']:g}% of the weekly window used; resets {weekly['resets_at']}",
        generated_at,
        max_age=timedelta(minutes=source.max_age_minutes),
    )
    written = (
        _write(config, record, run_id, now, s3)
        if publish
        else _measurement("record", "ok", "dry run: not written", now)
    )
    return [plan, written]


def measure(
    config: PlanConfig,
    now: datetime,
    run_id: str,
    *,
    publish: bool,
    read: Callable[[CodexPlanSource, datetime], list[dict[str, object]]] = read_windows,
    s3: S3 | None = None,
    s3_read: S3Reader | None = None,
) -> list[Measurement]:
    """Read, validate, and optionally publish; missing data never replaces a good record."""
    if isinstance(config.source, ClaudePlanSource):
        return _measure_claude(config, config.source, now, run_id, publish=publish, s3=s3, s3_read=s3_read)
    try:
        windows = read(config.source, now)
        record = build_record(windows, config.source, now)
    except Exception as exc:  # noqa: BLE001 - never copy server text to the check or log
        _log(config, "read", run_id, state="unknown", error=type(exc).__name__)
        return [
            _measurement("plan:codex", "unknown", f"not read ({type(exc).__name__})", now),
            _measurement("record", "ok", "nothing to write", now),
        ]
    _log(config, "read", run_id, state="ok" if record is not None else "unknown", windows=len(windows))
    if record is None:
        return [
            _measurement("plan:codex", "unknown", "no current weekly window", now),
            _measurement("record", "ok", "nothing to write", now),
        ]
    weekly = record["weekly"]
    plan = _measurement(
        "plan:codex",
        "ok",
        f"{weekly['used_percent']:g}% of the weekly window used; resets {weekly['resets_at']}",
        now,
    )
    written = (
        _write(config, record, run_id, now, s3)
        if publish
        else _measurement("record", "ok", "dry run: not written", now)
    )
    return [plan, written]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.spend.plan", description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = PlanConfig.model_validate(safe_load_unique(args.config.read_text(encoding="utf-8")))
    except Exception as exc:  # noqa: BLE001 - validation messages may contain input values
        print(json.dumps({"step": "config", "error": _refusal(exc)}), flush=True)
        return 1
    now = datetime.now(timezone.utc)
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())
    is_codex = isinstance(config.source, CodexPlanSource)
    plan_key = "plan:codex" if is_codex else "plan:claude"
    label = "Codex plan" if is_codex else "Claude plan"
    return run_check(
        config.check_id,
        lambda: measure(config, now, run_id, publish=args.publish),
        label=label,
        expected=(plan_key, "record"),
        bucket=config.checks_bucket,
        cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes,
        publish=args.publish,
    )


if __name__ == "__main__":
    sys.exit(main())
