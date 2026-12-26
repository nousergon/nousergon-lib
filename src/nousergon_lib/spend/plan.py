"""Read plan usage and publish one record and check.

Sources: ``codex_plan`` (the Codex app-server), ``claude_plan`` (republishes a measured snapshot file and
reads no login or token) and ``claude_oauth`` (reads the Claude plan's usage endpoint with a file-backed
sign-in it refreshes; see :mod:`nousergon_lib.spend.claude_oauth`).

``python -m nousergon_lib.spend.plan --config FILE [--publish]`` makes no model call. Without
``--publish`` no record is written, and ``claude_oauth`` sends no refresh and writes nothing beside its
sign-in file: it reads with the stored access token while that is still valid.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Literal, Protocol, TypedDict, cast
from uuid import uuid4

import boto3  # pyright: ignore[reportMissingTypeStubs] - boto3 has no inline types
from botocore.exceptions import ClientError  # pyright: ignore[reportMissingTypeStubs] - untyped SDK

from nousergon_lib.config_refusal import config_refusal
from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.spend import claude_oauth
from nousergon_lib.spend.models import ClaudeOAuthSource, ClaudePlanSource, CodexPlanSource, PlanConfig, SpendError
from nousergon_lib.step_log import step_log
from nousergon_lib.yaml_strict import safe_load_unique

_MAX_LINES = 64
_MAX_LINE_BYTES = 65536
_MAX_AGE = timedelta(hours=1)
#: Time the server gets to end after its input closes, and again after each signal.
STOP_SECONDS = 5.0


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


def _code(exc: ClientError) -> str:
    return cast("dict[str, dict[str, str]]", exc.response).get("Error", {}).get("Code", "an unnamed error")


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

    def alive() -> bool:
        _ = child.poll()  # an ended child counts as alive until it is reaped
        try:
            os.killpg(child.pid, 0)
        except ProcessLookupError:
            return False
        return True

    def stop() -> None:
        # The server ends by itself when its input closes. A signal can land while it saves a renewed sign-in,
        # and then every program that shares the sign-in is logged out, so signals are only for one that hangs.
        for number in (None, signal.SIGTERM, signal.SIGKILL):
            with contextlib.suppress(OSError):
                if number is not None:
                    os.killpg(child.pid, number)
                elif child.stdin is not None:
                    child.stdin.close()
            end = time.monotonic() + STOP_SECONDS
            while alive():
                if time.monotonic() >= end:
                    break
                time.sleep(0.05)
            else:
                return

    timer = threading.Timer(source.timeout_seconds, stop)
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
        stop()
        if child.stdout is not None:
            child.stdout.close()
    windows = [window for name in ("primary", "secondary") if (window := _window(name, bucket.get(name), now))]
    if not windows:
        raise ValueError("no usage windows")
    return windows


#: How far after the read an unused week may say it starts: the read's own duration plus clock skew.
UNSTARTED_WEEK_SKEW = timedelta(minutes=15)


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
            # A week nothing has used yet has not started: Codex reports it as starting at the moment of the read,
            # by its own clock, which is a little after ``now``. Read it as starting now, 0% used.
            if used != 0 or week_start - now > UNSTARTED_WEEK_SKEW:
                return None
            week_start = now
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
    weekly_rows = [r for r in rows if isinstance(r.get("meter"), str) and cast(str, r["meter"]).endswith("-weekly")]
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


def build_claude_record(
    payload: dict[str, object], source: ClaudeOAuthSource, now: datetime, login: claude_oauth.LoginAge | None
) -> PlanRecord | None:
    """Build a record only for a measured, current seven-day window; the five-hour window rides in ``meter``."""
    windows: list[dict[str, object]] = []
    for name, minutes in (("seven_day", source.window_minutes), ("five_hour", 300)):
        bucket = payload.get(name)
        if not isinstance(bucket, dict):
            continue
        bucket = cast(dict[str, object], bucket)
        used = _number(bucket.get("utilization"))
        resets = _aware_iso(bucket.get("resets_at"))
        windows.append(
            {
                "name": name,
                "used_percent": used,
                "window_minutes": float(minutes),
                "resets_at": _utc(resets) if resets is not None else None,
            }
        )
    weekly = next((window for window in windows if window["name"] == "seven_day"), None)
    if weekly is None:
        return None
    used = _number(weekly["used_percent"])
    resets = _aware_iso(weekly["resets_at"])
    if used is None or resets is None or not 0 <= used <= 100 or resets <= now:
        return None
    week_start = resets - timedelta(minutes=source.window_minutes)
    if week_start > now:
        return None
    meter: dict[str, object] = {
        "source": "claude oauth/usage",
        "scope": "account",
        "model_calls": 0,
        "confidence": "measured",
        "observed_at": _utc(now),
        "age_hours": 0,
        "stale": False,
        "windows": windows,
        "login": None
        if login is None
        else {
            "issued_at": _utc(login.issued_at),
            "estimated": login.estimated,
            "age_days": round((now - login.issued_at).total_seconds() / 86400, 3),
        },
    }
    return {
        "schema": "claude-usage/1",
        "utc": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "weekly": {"used_percent": used, "resets_at": _utc(resets), "week_start": _utc(week_start)},
        "reason": None,
        "meter": meter,
    }


def _measurement(
    key: str, state: Literal["ok", "attention", "unknown"], detail: str, now: datetime, *, max_age: timedelta = _MAX_AGE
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
    step_log(config.check_id, "write", run_id, state=result.state)
    return result


def _measure_claude(
    config: PlanConfig,
    source: ClaudePlanSource,
    now: datetime,
    run_id: str,
    *,
    publish: bool,
    s3: S3 | None,
    s3_read: S3Reader | None,
) -> list[Measurement]:
    try:
        loaded = read_claude_snapshot(source, now, s3=s3_read)
    except ClientError as exc:
        code = _code(exc)
        step_log(config.check_id, "read", run_id, state="unknown", error=f"S3 answered {code}")
        return [
            _measurement("plan:claude", "unknown", f"not read (S3 answered {code})", now),
            _measurement("record", "ok", "nothing to write", now),
        ]
    except Exception as exc:  # noqa: BLE001 - never copy file or server text to the check or log
        step_log(config.check_id, "read", run_id, state="unknown", error=type(exc).__name__)
        return [
            _measurement("plan:claude", "unknown", f"not read ({type(exc).__name__})", now),
            _measurement("record", "ok", "nothing to write", now),
        ]
    step_log(config.check_id, "read", run_id, state="ok" if loaded is not None else "unknown")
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


def _login_measurement(
    source: ClaudeOAuthSource,
    now: datetime,
    login: claude_oauth.LoginAge | None,
    failure: claude_oauth.SignInError | None,
    warning: str | None,
) -> Measurement:
    """``attention`` when a person must sign in again soon or now; ``unknown`` when the sign-in cannot be judged."""
    if failure is not None:
        if failure.needs_person:
            detail = str(failure)
            if not detail.endswith("sign in again"):
                detail = f"{detail}; sign in again"
            return _measurement("login", "attention", detail, now)
        return _measurement("login", "unknown", str(failure), now)
    if warning is not None:
        return _measurement("login", "attention", warning, now)
    if login is None:
        return _measurement("login", "unknown", "sign-in age not readable", now)
    days = (now - login.issued_at).total_seconds() / 86400
    age = f"{'at least ' if login.estimated else ''}{days:.1f} days old"
    if days >= source.login_warn_days:
        return _measurement(
            "login",
            "attention",
            f"sign-in {age}, at or past {source.login_warn_days:g} days; sign in again, then set login_reset_at",
            now,
        )
    return _measurement("login", "ok", f"sign-in {age}", now)


def _measure_oauth(
    config: PlanConfig,
    source: ClaudeOAuthSource,
    now: datetime,
    run_id: str,
    *,
    publish: bool,
    s3: S3 | None,
    transport: claude_oauth.Transport,
) -> list[Measurement]:
    # A dry run reads the sign-in age without writing the sidecar, and sends no refresh.
    login = claude_oauth.track_login(source, now, write=publish)
    try:
        usage = claude_oauth.read_usage(source, now, transport=transport, publish=publish)
    except claude_oauth.SignInError as exc:
        step_log(config.check_id, "read", run_id, state="unknown", error=f"sign-in {exc.kind}")
        not_read = str(exc) if exc.kind == "dry_run" else f"not read (sign-in {exc.kind})"
        return [
            _measurement("plan:claude", "unknown", not_read, now),
            _login_measurement(source, now, login, exc, None),
            _measurement("record", "ok", "nothing to write", now),
        ]
    except SpendError as exc:
        step_log(config.check_id, "read", run_id, state="unknown", error=str(exc))
        return [
            _measurement("plan:claude", "unknown", f"not read ({exc})", now),
            _login_measurement(source, now, login, None, None),
            _measurement("record", "ok", "nothing to write", now),
        ]
    except Exception as exc:  # noqa: BLE001 - never copy token, file or server text to the check or log
        step_log(config.check_id, "read", run_id, state="unknown", error=type(exc).__name__)
        return [
            _measurement("plan:claude", "unknown", f"not read ({type(exc).__name__})", now),
            _login_measurement(source, now, login, None, None),
            _measurement("record", "ok", "nothing to write", now),
        ]
    signed_in = _login_measurement(source, now, login, None, usage.warning)
    record = build_claude_record(usage.payload, source, now, login)
    step_log(
        config.check_id, "read", run_id, state="ok" if record is not None else "unknown", refreshed=usage.refreshed
    )
    if record is None:
        return [
            _measurement("plan:claude", "unknown", "no current weekly window", now),
            signed_in,
            _measurement("record", "ok", "nothing to write", now),
        ]
    weekly = record["weekly"]
    plan = _measurement(
        "plan:claude",
        "ok",
        f"{weekly['used_percent']:g}% of the weekly window used; resets {weekly['resets_at']}",
        now,
    )
    written = (
        _write(config, record, run_id, now, s3)
        if publish
        else _measurement("record", "ok", "dry run: not written", now)
    )
    return [plan, signed_in, written]


def expected_keys(config: PlanConfig) -> tuple[str, ...]:
    """The measurement keys a run of this config declares, fixed before it measures."""
    if isinstance(config.source, CodexPlanSource):
        return ("plan:codex", "record")
    if isinstance(config.source, ClaudeOAuthSource):
        return ("plan:claude", "login", "record")
    return ("plan:claude", "record")


def measure(
    config: PlanConfig,
    now: datetime,
    run_id: str,
    *,
    publish: bool,
    read: Callable[[CodexPlanSource, datetime], list[dict[str, object]]] = read_windows,
    s3: S3 | None = None,
    s3_read: S3Reader | None = None,
    transport: claude_oauth.Transport | None = None,
) -> list[Measurement]:
    """Read, validate, and optionally publish; missing data never replaces a good record."""
    if isinstance(config.source, ClaudeOAuthSource):
        return _measure_oauth(
            config,
            config.source,
            now,
            run_id,
            publish=publish,
            s3=s3,
            transport=transport or claude_oauth.urllib_transport,
        )
    if isinstance(config.source, ClaudePlanSource):
        return _measure_claude(config, config.source, now, run_id, publish=publish, s3=s3, s3_read=s3_read)
    try:
        windows = read(config.source, now)
        record = build_record(windows, config.source, now)
    except Exception as exc:  # noqa: BLE001 - never copy server text to the check or log
        step_log(config.check_id, "read", run_id, state="unknown", error=type(exc).__name__)
        return [
            _measurement("plan:codex", "unknown", f"not read ({type(exc).__name__})", now),
            _measurement("record", "ok", "nothing to write", now),
        ]
    step_log(config.check_id, "read", run_id, state="ok" if record is not None else "unknown", windows=len(windows))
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
        print(
            json.dumps(
                {
                    "step": "config",
                    "error": config_refusal(exc, PlanConfig, CodexPlanSource, ClaudePlanSource, ClaudeOAuthSource),
                }
            ),
            flush=True,
        )
        return 1
    now = datetime.now(timezone.utc)
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())
    label = "Codex plan" if isinstance(config.source, CodexPlanSource) else "Claude plan"
    return run_check(
        config.check_id,
        lambda: measure(config, now, run_id, publish=args.publish),
        label=label,
        expected=expected_keys(config),
        bucket=config.checks_bucket,
        cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes,
        publish=args.publish,
    )


if __name__ == "__main__":
    sys.exit(main())
