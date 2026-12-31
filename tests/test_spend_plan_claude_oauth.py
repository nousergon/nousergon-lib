"""Claude plan meter reading the usage endpoint with a file-backed sign-in. Each test names the failure it prevents.

Every token, client id and answer here is a fake. No test reaches the network except the redirect test,
which talks to a server on the loopback interface.
"""

from __future__ import annotations

import ast
import fcntl
import http.client
import http.server
import json
import os
import signal
import stat
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import boto3
import pytest
import yaml
from moto import mock_aws
from pydantic import ValidationError

from nousergon_lib.config_refusal import config_refusal
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV
from nousergon_lib.spend import claude_oauth, plan
from nousergon_lib.spend.claude_oauth import Reply
from nousergon_lib.spend.models import ClaudeOAuthSource, PlanConfig
from nousergon_lib.spend.plan import measure
from nousergon_lib.yaml_strict import safe_load_unique

NOW = datetime(2031, 1, 1, 12, tzinfo=timezone.utc)
WEEK = 10080
CLIENT_ID = "00000000-0000-4000-8000-000000000000"
ACCESS = "fake-access-SENTINEL-A"
REFRESH = "fake-refresh-SENTINEL-R"
NEW_ACCESS = "fake-access-SENTINEL-B"
NEW_REFRESH = "fake-refresh-SENTINEL-S"
SERVER_TEXT = "server-detail-SENTINEL-X"
SENTINELS = (ACCESS, REFRESH, NEW_ACCESS, NEW_REFRESH, SERVER_TEXT)


class FakeS3:
    def __init__(self) -> None:
        self.puts: list[dict[str, Any]] = []

    def put_object(self, **kwargs: Any) -> dict[str, Any]:
        self.puts.append(kwargs)
        return {}


class FakeTransport:
    """Answers the token endpoint and the usage endpoint from queues, and records every request."""

    def __init__(
        self,
        *,
        usage: list[Reply] | None = None,
        token: list[Reply] | None = None,
        on_usage: Callable[[int], None] | None = None,
        token_delay: float = 0.0,
    ) -> None:
        self.usage = list(usage or [])
        self.token = list(token or [])
        self.on_usage = on_usage
        self.token_delay = token_delay
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def __call__(self, request: urllib.request.Request, timeout: float) -> Reply:
        body = request.data if isinstance(request.data, bytes) else None
        with self._lock:
            self.requests.append(
                {
                    "url": request.full_url,
                    "method": request.get_method(),
                    "headers": {key.lower(): value for key, value in request.header_items()},
                    "body": json.loads(body) if body else None,
                    "timeout": timeout,
                }
            )
        if request.full_url == claude_oauth.TOKEN_URL:
            time.sleep(self.token_delay)
            with self._lock:
                return self.token.pop(0)
        assert request.full_url == claude_oauth.USAGE_URL
        if self.on_usage is not None:
            self.on_usage(len(self.usage))
        return self.usage.pop(0)

    def posts(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["url"] == claude_oauth.TOKEN_URL]

    def gets(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["url"] == claude_oauth.USAGE_URL]


def usage_reply(used: float = 42.5, *, resets: datetime | None = None, five_hour: float | None = 7.0) -> Reply:
    payload: dict[str, object] = {
        "seven_day": {"utilization": used, "resets_at": (resets or NOW + timedelta(days=3)).isoformat()},
    }
    if five_hour is not None:
        payload["five_hour"] = {"utilization": five_hour, "resets_at": (NOW + timedelta(hours=2)).isoformat()}
    return Reply(status=200, body=json.dumps(payload).encode())


def token_reply(*, rotate: bool = True, expires_in: int = 28800, scope: str | None = None) -> Reply:
    answer: dict[str, object] = {"access_token": NEW_ACCESS, "expires_in": expires_in, "token_type": "Bearer"}
    if rotate:
        answer["refresh_token"] = NEW_REFRESH
    if scope is not None:
        answer["scope"] = scope
    return Reply(status=200, body=json.dumps(answer).encode())


def source(
    home: Path,
    *,
    timeout_seconds: float = 0.5,
    login_warn_days: float = 25,
    login_reset_at: datetime | None = None,
) -> ClaudeOAuthSource:
    return ClaudeOAuthSource(
        meter="claude_oauth",
        home=str(home),
        client_id=CLIENT_ID,
        window_minutes=WEEK,
        login_warn_days=login_warn_days,
        timeout_seconds=timeout_seconds,
        login_reset_at=login_reset_at,
    )


def config(home: Path, **kwargs: Any) -> PlanConfig:
    return PlanConfig(
        check_id="example-claude-plan",
        checks_bucket="example-bucket",
        cadence_minutes=5,
        grace_minutes=20,
        record="s3://example-bucket/ops/checks/example-claude-plan/current.json",
        source=source(home, **kwargs),
    )


def write_sign_in(
    home: Path, *, expires_in: timedelta = timedelta(hours=6), refresh: str | None = REFRESH, access: str = ACCESS
) -> Path:
    path = claude_oauth.credentials_path(str(home))
    path.parent.mkdir(parents=True, exist_ok=True)
    oauth: dict[str, object] = {
        "accessToken": access,
        "expiresAt": int((NOW + expires_in).timestamp() * 1000),
        "scopes": ["user:profile", "user:inference"],
        "subscriptionType": "example",
    }
    if refresh is not None:
        oauth["refreshToken"] = refresh
    # Through the module's own 0600 writer, as the meter itself stores the sign-in.
    claude_oauth.write_atomically(path, {"claudeAiOauth": oauth, "otherClient": {"kept": True}})
    return path


def run(
    home: Path, transport: FakeTransport, *, s3: FakeS3 | None = None, publish: bool = True, **kwargs: Any
) -> dict[str, Any]:
    measured = measure(config(home, **kwargs), NOW, "run-1", publish=publish, s3=s3 or FakeS3(), transport=transport)
    return {m.key: m for m in measured}


def assert_no_secret(*texts: str) -> None:
    for text in texts:
        for sentinel in SENTINELS:
            assert sentinel not in text


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path / "meter-home"


def test_measured_window_writes_the_same_record_shape_as_codex_without_a_refresh(home: Path) -> None:
    write_sign_in(home)
    transport = FakeTransport(usage=[usage_reply()])
    s3 = FakeS3()
    measured = run(home, transport, s3=s3)
    assert {key: m.state for key, m in measured.items()} == {"plan:claude": "ok", "login": "ok", "record": "ok"}
    assert measured["plan:claude"].detail == "42.5% of the weekly window used; resets 2031-01-04T12:00:00+00:00"
    assert measured["login"].detail == "sign-in at least 0.0 days old"
    assert transport.posts() == []
    (get,) = transport.gets()
    assert get["method"] == "GET"
    assert get["headers"]["authorization"] == f"Bearer {ACCESS}"
    assert get["headers"]["anthropic-beta"] == claude_oauth.USAGE_BETA
    (put,) = s3.puts
    assert (put["Bucket"], put["Key"]) == ("example-bucket", "ops/checks/example-claude-plan/current.json")
    record = json.loads(put["Body"])
    assert set(record) == {"schema", "utc", "weekly", "reason", "meter"}
    assert record["schema"] == "claude-usage/1"
    assert record["utc"] == "2031-01-01T12:00:00Z"
    assert record["reason"] is None
    assert record["weekly"] == {
        "used_percent": 42.5,
        "resets_at": "2031-01-04T12:00:00+00:00",
        "week_start": "2030-12-28T12:00:00+00:00",
    }
    meter = record["meter"]
    assert meter["source"] == "claude oauth/usage"
    assert meter["model_calls"] == 0 and meter["confidence"] == "measured" and meter["stale"] is False
    assert [w["name"] for w in meter["windows"]] == ["seven_day", "five_hour"]
    assert meter["windows"][1]["used_percent"] == 7.0 and meter["windows"][1]["window_minutes"] == 300.0
    assert meter["login"] == {"issued_at": "2031-01-01T12:00:00+00:00", "estimated": True, "age_days": 0.0}
    assert_no_secret(put["Body"].decode())


@pytest.mark.parametrize(
    "five_hour",
    [
        {"resets_at": NOW.isoformat()},
        {"utilization": -1, "resets_at": NOW.isoformat()},
        {"utilization": 101, "resets_at": NOW.isoformat()},
        {"utilization": 7, "resets_at": "invalid"},
        {"utilization": 7, "resets_at": "2031-01-01T14:00:00"},
    ],
)
def test_invalid_five_hour_window_is_omitted_without_losing_weekly_usage(
    home: Path, five_hour: dict[str, object]
) -> None:
    reset = NOW + timedelta(days=2)
    payload: dict[str, object] = {
        "seven_day": {"utilization": 30, "resets_at": reset.isoformat()},
        "five_hour": five_hour,
    }
    record = plan.build_claude_record(payload, source(home), NOW, None)
    assert record is not None
    assert record["weekly"] == {
        "used_percent": 30,
        "resets_at": reset.isoformat(),
        "week_start": (reset - timedelta(minutes=WEEK)).isoformat(),
    }
    assert record["meter"]["windows"] == [
        {"name": "seven_day", "used_percent": 30, "window_minutes": WEEK, "resets_at": reset.isoformat()}
    ]


def test_token_near_expiry_is_refreshed_once_rotated_and_written_atomically_0600(home: Path) -> None:
    path = write_sign_in(home, expires_in=timedelta(minutes=10))
    claude_oauth.track_login(source(home), NOW - timedelta(days=3))
    transport = FakeTransport(usage=[usage_reply()], token=[token_reply(scope="user:profile user:inference")])
    measured = run(home, transport)
    assert measured["plan:claude"].state == "ok" and measured["login"].state == "ok"
    assert measured["login"].detail == "sign-in at least 3.0 days old"
    (post,) = transport.posts()
    assert post["method"] == "POST"
    assert post["body"] == {
        "grant_type": "refresh_token",
        "refresh_token": REFRESH,
        "client_id": CLIENT_ID,
        "scope": "user:profile user:inference",
    }
    assert not post["headers"]["user-agent"].startswith("claude-code/")
    assert not post["headers"]["user-agent"].startswith("Python-urllib")
    assert transport.gets()[0]["headers"]["authorization"] == f"Bearer {NEW_ACCESS}"
    stored = json.loads(path.read_text(encoding="utf-8"))
    oauth = stored["claudeAiOauth"]
    assert oauth["accessToken"] == NEW_ACCESS
    assert oauth["refreshToken"] == NEW_REFRESH
    assert oauth["expiresAt"] == int((NOW + timedelta(hours=8)).timestamp() * 1000)
    assert oauth["subscriptionType"] == "example" and stored["otherClient"] == {"kept": True}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not claude_oauth.backoff_path(path).exists()
    assert list(path.parent.glob(".credentials.*.tmp")) == []
    meta = json.loads(claude_oauth.login_meta_path(path).read_text(encoding="utf-8"))
    assert meta["cred_mtime_ns"] == path.stat().st_mtime_ns  # the refresh is not mistaken for a new sign-in
    assert meta["issued_at"] == (NOW - timedelta(days=3)).isoformat()


def test_refresh_without_a_rotated_token_keeps_the_stored_refresh_token(home: Path) -> None:
    path = write_sign_in(home, expires_in=timedelta(minutes=1))
    run(home, FakeTransport(usage=[usage_reply()], token=[token_reply(rotate=False)]))
    assert json.loads(path.read_text(encoding="utf-8"))["claudeAiOauth"]["refreshToken"] == REFRESH


def test_refused_refresh_backs_off_and_the_next_run_sends_no_refresh_token(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_sign_in(home, expires_in=-timedelta(minutes=1))
    before = path.read_bytes()
    refused = Reply(status=400, body=SERVER_TEXT.encode())
    transport = FakeTransport(token=[refused])
    s3 = FakeS3()
    measured = run(home, transport, s3=s3)
    assert measured["plan:claude"].state == "unknown"
    assert measured["plan:claude"].detail == "not read (sign-in refused)"
    assert measured["login"].state == "attention"
    assert measured["login"].detail.startswith("refresh failed (HTTP 400); failure 1, next attempt after")
    assert measured["login"].detail.endswith("sign in again")
    assert measured["record"].detail == "nothing to write" and s3.puts == []
    assert transport.gets() == []
    assert path.read_bytes() == before  # a failure never rewrites the stored sign-in
    backoff = json.loads(claude_oauth.backoff_path(path).read_text(encoding="utf-8"))
    assert backoff["failures"] == 1
    assert backoff["next_attempt_at"] == (NOW + timedelta(minutes=5)).isoformat()
    assert backoff["last_error"] == "refresh failed (HTTP 400)"
    assert stat.S_IMODE(claude_oauth.backoff_path(path).stat().st_mode) == 0o600

    again = FakeTransport()
    measured = run(home, again)
    assert again.requests == []
    assert measured["login"].state == "unknown"
    assert measured["login"].detail == "refresh deferred until 2031-01-01T12:05:00Z after 1 failed attempt(s)"
    out = capsys.readouterr().out
    assert_no_secret(out, json.dumps(backoff), *(m.detail for m in measured.values()))


def test_backoff_doubles_to_an_hour_and_a_longer_retry_after_wins_up_to_six_hours(home: Path) -> None:
    assert [claude_oauth.backoff_seconds(n) for n in (1, 2, 3, 4, 5, 99)] == [300, 600, 1200, 2400, 3600, 3600]
    assert claude_oauth.backoff_seconds(1, 7200) == 7200
    assert claude_oauth.backoff_seconds(1, 10**9) == 6 * 3600
    assert claude_oauth.parse_retry_after("120", NOW) == 120
    assert claude_oauth.parse_retry_after("Wed, 01 Jan 2031 13:00:00 GMT", NOW) == 3600
    assert claude_oauth.parse_retry_after("soon", NOW) is None
    assert claude_oauth.parse_retry_after("nan", NOW) is None

    path = write_sign_in(home, expires_in=-timedelta(minutes=1))
    claude_oauth.write_atomically(
        claude_oauth.backoff_path(path),
        {"failures": 2, "next_attempt_at": (NOW - timedelta(seconds=1)).isoformat()},
    )
    measured = run(home, FakeTransport(token=[Reply(status=429, body=b"", retry_after="7200")]))
    assert measured["login"].state == "unknown"  # a throttled refresh is not a refused sign-in
    backoff = json.loads(claude_oauth.backoff_path(path).read_text(encoding="utf-8"))
    assert backoff["failures"] == 3 and backoff["retry_after"] == 7200
    assert backoff["next_attempt_at"] == (NOW + timedelta(hours=2)).isoformat()


def test_a_successful_refresh_clears_the_backoff(home: Path) -> None:
    path = write_sign_in(home, expires_in=-timedelta(minutes=1))
    claude_oauth.write_atomically(
        claude_oauth.backoff_path(path), {"failures": 4, "next_attempt_at": (NOW - timedelta(minutes=1)).isoformat()}
    )
    measured = run(home, FakeTransport(usage=[usage_reply()], token=[token_reply()]))
    assert measured["plan:claude"].state == "ok"
    assert not claude_oauth.backoff_path(path).exists()


def test_failed_refresh_while_the_token_still_works_reads_and_asks_for_attention(home: Path) -> None:
    write_sign_in(home, expires_in=timedelta(minutes=10))
    s3 = FakeS3()
    measured = run(home, FakeTransport(usage=[usage_reply()], token=[Reply(status=400, body=b"")]), s3=s3)
    assert measured["plan:claude"].state == "ok"
    assert measured["login"].state == "attention"
    assert measured["login"].detail.startswith("refresh failed (HTTP 400); failure 1")
    assert len(s3.puts) == 1


def test_401_forces_one_refresh_and_one_retry_never_a_loop(home: Path) -> None:
    write_sign_in(home)
    transport = FakeTransport(usage=[Reply(status=401, body=b""), usage_reply()], token=[token_reply()])
    measured = run(home, transport)
    assert measured["plan:claude"].state == "ok"
    assert len(transport.posts()) == 1
    assert [g["headers"]["authorization"] for g in transport.gets()] == [f"Bearer {ACCESS}", f"Bearer {NEW_ACCESS}"]

    write_sign_in(home)
    twice = FakeTransport(usage=[Reply(status=401, body=b""), Reply(status=401, body=b"")], token=[token_reply()])
    measured = run(home, twice)
    assert len(twice.gets()) == 2 and len(twice.posts()) == 1
    assert measured["plan:claude"].detail == "not read (sign-in rejected)"
    assert measured["login"].state == "attention"


def test_401_after_another_process_refreshed_uses_its_token_and_sends_no_refresh(home: Path) -> None:
    path = write_sign_in(home)

    def other_meter_refreshes(remaining: int) -> None:
        if remaining == 2:  # the first read: another meter rotates the sign-in meanwhile
            write_sign_in(home, access=NEW_ACCESS, refresh=NEW_REFRESH)

    transport = FakeTransport(usage=[Reply(status=401, body=b""), usage_reply()], on_usage=other_meter_refreshes)
    measured = run(home, transport)
    assert measured["plan:claude"].state == "ok"
    assert transport.posts() == []
    assert transport.gets()[1]["headers"]["authorization"] == f"Bearer {NEW_ACCESS}"
    assert json.loads(path.read_text(encoding="utf-8"))["claudeAiOauth"]["refreshToken"] == NEW_REFRESH


def test_lock_held_by_another_process_with_an_expired_token_is_unknown_and_sends_nothing(home: Path) -> None:
    path = write_sign_in(home, expires_in=-timedelta(minutes=1))
    before = path.read_bytes()
    transport = FakeTransport(usage=[usage_reply()], token=[token_reply()])
    with open(claude_oauth.lock_path(path), "ab") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        measured = run(home, transport, timeout_seconds=0.3)
    assert transport.requests == []
    assert measured["plan:claude"].detail == "not read (sign-in lock_busy)"
    assert measured["login"].state == "unknown"
    assert measured["login"].detail == "the sign-in lock is held by another process"
    assert path.read_bytes() == before


def test_lock_held_while_the_token_still_works_reads_with_it_and_sends_no_refresh(home: Path) -> None:
    path = write_sign_in(home, expires_in=timedelta(minutes=10))  # inside the refresh margin, not yet expired
    before = path.read_bytes()
    transport = FakeTransport(usage=[usage_reply()], token=[token_reply()])
    with open(claude_oauth.lock_path(path), "ab") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        measured = run(home, transport, timeout_seconds=0.1)
    assert transport.posts() == []
    assert measured["plan:claude"].state == "ok"
    assert transport.gets()[0]["headers"]["authorization"] == f"Bearer {ACCESS}"
    assert path.read_bytes() == before


def test_a_current_token_is_read_without_taking_the_lock(home: Path) -> None:
    path = write_sign_in(home)
    claude_oauth.track_login(source(home), NOW)
    claude_oauth.lock_path(path).unlink()
    assert claude_oauth.refresh_if_needed(source(home), NOW, transport=FakeTransport()) == (False, None)
    assert not claude_oauth.lock_path(path).exists()


def test_lock_wait_outlasts_a_holder_s_refresh_round_trip() -> None:
    timeout = 7.0
    assert claude_oauth._lock_wait_seconds(timeout) > 2 * timeout  # pyright: ignore[reportPrivateUsage]


def test_two_meters_racing_the_refresh_send_the_refresh_token_once(home: Path) -> None:
    path = write_sign_in(home, expires_in=timedelta(minutes=1))
    transport = FakeTransport(token=[token_reply(), token_reply()], token_delay=0.2)
    results: list[tuple[bool, str | None]] = []

    def refresher() -> None:
        results.append(claude_oauth.refresh_if_needed(source(home, timeout_seconds=5), NOW, transport=transport))

    threads = [threading.Thread(target=refresher) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(transport.posts()) == 1
    assert sorted(results, key=lambda r: r[0]) == [(False, None), (True, None)]
    assert json.loads(path.read_text(encoding="utf-8"))["claudeAiOauth"]["refreshToken"] == NEW_REFRESH


def test_sign_in_without_a_refresh_token_asks_for_a_new_sign_in(home: Path) -> None:
    write_sign_in(home, expires_in=timedelta(minutes=1), refresh=None)
    transport = FakeTransport()
    measured = run(home, transport)
    assert transport.requests == []
    assert measured["plan:claude"].detail == "not read (sign-in no_refresh_token)"
    assert measured["login"].state == "attention"


def test_missing_sign_in_file_is_unknown_and_creates_nothing(home: Path) -> None:
    transport = FakeTransport()
    measured = run(home, transport)
    assert transport.requests == []
    assert measured["plan:claude"].detail == "not read (sign-in missing)"
    assert measured["login"].state == "unknown"
    assert not home.exists()


def test_unreadable_sign_in_names_only_the_exception_type(home: Path) -> None:
    path = claude_oauth.credentials_path(str(home))
    path.parent.mkdir(parents=True)
    path.write_text(f"not json {ACCESS}", encoding="utf-8")
    measured = run(home, FakeTransport())
    assert measured["plan:claude"].detail == "not read (sign-in unreadable)"
    assert measured["login"].detail == "sign-in file not readable (JSONDecodeError)"


@pytest.mark.parametrize(
    "reply",
    [
        usage_reply(101),
        usage_reply(-1),
        usage_reply(resets=NOW - timedelta(minutes=1)),
        usage_reply(resets=NOW + timedelta(minutes=WEEK + 1)),
        Reply(status=200, body=json.dumps({"five_hour": {"utilization": 3}}).encode()),
        Reply(status=200, body=json.dumps({"seven_day": {"utilization": True, "resets_at": "x"}}).encode()),
        Reply(status=200, body=json.dumps({"seven_day": {"utilization": 5, "resets_at": None}}).encode()),
    ],
)
def test_invalid_or_absent_weekly_window_is_unknown_and_never_overwrites_the_record(home: Path, reply: Reply) -> None:
    write_sign_in(home)
    s3 = FakeS3()
    measured = run(home, FakeTransport(usage=[reply]), s3=s3)
    assert measured["plan:claude"].state == "unknown"
    assert measured["login"].state == "ok"
    assert measured["record"].detail == "nothing to write" and s3.puts == []


@pytest.mark.parametrize(
    ("reply", "detail"),
    [
        (Reply(status=429, body=SERVER_TEXT.encode()), "not read (usage read answered HTTP 429)"),
        (Reply(status=200, body=SERVER_TEXT.encode()), "not read (usage read answered something other than JSON)"),
        (Reply(status=200, body=b"[]"), "not read (usage read answered something other than an object)"),
    ],
)
def test_usage_read_failure_publishes_only_the_status(home: Path, reply: Reply, detail: str) -> None:
    write_sign_in(home)
    measured = run(home, FakeTransport(usage=[reply]))
    assert measured["plan:claude"].detail == detail
    assert measured["login"].state == "ok"


def test_network_failure_publishes_only_the_exception_type(home: Path) -> None:
    write_sign_in(home)

    def down(request: urllib.request.Request, timeout: float) -> Reply:
        raise ConnectionRefusedError(SERVER_TEXT)

    measured = measure(config(home), NOW, "run-1", publish=True, s3=FakeS3(), transport=down)
    by_key = {m.key: m for m in measured}
    assert by_key["plan:claude"].detail == "not read (ConnectionRefusedError)"
    assert_no_secret(*(m.detail for m in measured))


def test_login_age_survives_a_changed_credential_file_and_restarts_only_from_login_reset_at(home: Path) -> None:
    path = write_sign_in(home)
    meta_path = claude_oauth.login_meta_path(path)
    claude_oauth.write_atomically(
        meta_path,
        {
            "issued_at": (NOW - timedelta(days=26)).isoformat(),
            "estimated": False,
            "cred_mtime_ns": path.stat().st_mtime_ns,
            "alerted_at": "2031-01-01T00:00:00+00:00",
        },
    )
    old_age = "sign-in 26.0 days old, at or past 25 days; sign in again, then set login_reset_at"
    measured = run(home, FakeTransport(usage=[usage_reply()]))
    assert measured["login"].state == "attention"
    assert measured["login"].detail == old_age
    # Another meter's once-per-sign-in notice flag is left alone.
    assert json.loads(meta_path.read_text(encoding="utf-8"))["alerted_at"] == "2031-01-01T00:00:00+00:00"

    # Claude Code refreshes the shared file (new tokens, new mtime) without touching the sidecar. That is
    # indistinguishable from a new sign-in, so the age stands and the warning is not postponed.
    write_sign_in(home, access=NEW_ACCESS, refresh=NEW_REFRESH)
    os.utime(path, ns=(path.stat().st_atime_ns, int((NOW - timedelta(hours=1)).timestamp() * 1e9)))
    measured = run(home, FakeTransport(usage=[usage_reply()]))
    assert measured["login"].detail == old_age
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["issued_at"] == (NOW - timedelta(days=26)).isoformat()
    assert meta["cred_mtime_ns"] == path.stat().st_mtime_ns  # kept current for a meter that reads it

    # A login_reset_at still in the future is not applied yet.
    measured = run(home, FakeTransport(usage=[usage_reply()]), login_reset_at=NOW + timedelta(hours=1))
    assert measured["login"].detail == old_age

    # The person who signed in sets login_reset_at: the age restarts from it.
    measured = run(home, FakeTransport(usage=[usage_reply()]), login_reset_at=NOW - timedelta(hours=1))
    assert measured["login"].state == "ok"
    assert measured["login"].detail == "sign-in 0.0 days old"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["estimated"] is False and meta["alerted_at"] is None
    assert meta["issued_at"] == (NOW - timedelta(hours=1)).isoformat()


def test_login_reset_at_replaces_a_first_sighting_estimate_even_when_earlier(home: Path) -> None:
    write_sign_in(home)
    claude_oauth.track_login(source(home), NOW)  # first sighting: estimated, NOW
    age = claude_oauth.track_login(source(home, login_reset_at=NOW - timedelta(days=20)), NOW)
    assert age == claude_oauth.LoginAge(issued_at=NOW - timedelta(days=20), estimated=False)


def test_login_reset_at_loads_from_the_yaml_config(home: Path) -> None:
    raw = config(home).model_dump()
    raw["source"]["login_reset_at"] = "RESET-AT"
    text = yaml.safe_dump(raw).replace("RESET-AT", "2031-01-01T11:00:00Z")  # an unquoted YAML timestamp
    loaded = PlanConfig.model_validate(safe_load_unique(text))
    assert isinstance(loaded.source, ClaudeOAuthSource)
    assert loaded.source.login_reset_at == NOW - timedelta(hours=1)


def test_track_login_does_not_wait_for_a_busy_lock_and_returns_the_worked_out_age(home: Path) -> None:
    path = write_sign_in(home)
    with open(claude_oauth.lock_path(path), "ab") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        started = time.monotonic()
        age = claude_oauth.track_login(source(home, timeout_seconds=5), NOW)
        assert time.monotonic() - started < 1
    assert age == claude_oauth.LoginAge(issued_at=NOW, estimated=True)
    assert not claude_oauth.login_meta_path(path).exists()


def test_a_sidecar_that_needs_no_change_takes_no_lock(home: Path) -> None:
    path = write_sign_in(home)
    claude_oauth.track_login(source(home), NOW)
    claude_oauth.lock_path(path).unlink()
    assert claude_oauth.track_login(source(home), NOW) is not None
    assert not claude_oauth.lock_path(path).exists()


def test_only_the_usage_read_and_token_refresh_are_reachable() -> None:
    claude_oauth.check_endpoint_allowed(claude_oauth.USAGE_URL)
    claude_oauth.check_endpoint_allowed(claude_oauth.TOKEN_URL)
    claude_oauth.check_endpoint_allowed("https://example.com/v1/messages")
    for url in (
        "https://api.anthropic.com/v1/messages",
        "https://api.anthropic.com/api/oauth/usage?x=1",
        "https://api.anthropic.com/api/oauth/usage#x",
        "https://claude.ai/api/oauth/usage",
        "https://API.Anthropic.com/v1/complete",
        "http://api.anthropic.com/api/oauth/usage",
        "https://platform.claude.com/v1/oauth/authorize",
        "https://api.anthropic.com./v1/messages",
        "https://api.anthropic.com./api/oauth/usage",
        "https://API.ANTHROPIC.COM../v1/messages",
        "https://platform.claude.com./v1/oauth/token",
    ):
        with pytest.raises(claude_oauth.ForbiddenEndpointError):
            claude_oauth.check_endpoint_allowed(url)

    def must_not_send(request: urllib.request.Request, timeout: float) -> Reply:
        raise AssertionError("sent")

    request = urllib.request.Request("https://api.anthropic.com/v1/messages")
    with pytest.raises(claude_oauth.ForbiddenEndpointError):
        claude_oauth._send(must_not_send, request, 1)  # pyright: ignore[reportPrivateUsage]


def test_the_module_names_no_other_anthropic_endpoint_and_runs_no_program() -> None:
    source_text = Path(claude_oauth.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source_text)
    allowed = {claude_oauth.USAGE_URL, claude_oauth.TOKEN_URL, *claude_oauth._ANTHROPIC_HOST_SUFFIXES}  # pyright: ignore[reportPrivateUsage]
    strays = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and any(marker in node.value for marker in ("anthropic.com", "claude.com", "claude.ai"))
        and node.value not in allowed
    ]
    assert strays == []
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    imported |= {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert not imported & {"subprocess", "shutil", "asyncio"}
    assert "os.system" not in source_text and "os.exec" not in source_text
    assert "urlopen(" not in source_text  # the transport opens through the redirect-refusing opener only


@pytest.fixture
def loopback(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, list[str]]]:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.path)
            if self.path == "/moved":
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
            elif self.path == "/broken":
                self.send_response(500)
            else:
                self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", hits
    finally:
        server.shutdown()
        server.server_close()


def test_default_transport_follows_no_redirect_and_drops_error_bodies(loopback: tuple[str, list[str]]) -> None:
    base, hits = loopback

    def get(path: str) -> urllib.request.Request:
        return urllib.request.Request(f"{base}{path}")  # noqa: S310 - the loopback test server's http URL

    moved = claude_oauth.urllib_transport(get("/moved"), 5)
    assert moved.status == 302 and moved.body == b""
    broken = claude_oauth.urllib_transport(get("/broken"), 5)
    assert broken.status == 500 and broken.body == b""
    fine = claude_oauth.urllib_transport(get("/fine"), 5)
    assert (fine.status, fine.body) == (200, b"{}")
    assert hits == ["/moved", "/broken", "/fine"]  # the bearer token would never reach /elsewhere


def test_config_refuses_a_bad_client_id_or_timeout_without_echoing_it(home: Path) -> None:
    good = config(home).model_dump()
    cases = (
        ("client_id", "not-a-uuid-SENTINEL", "string_pattern_mismatch"),
        ("timeout_seconds", 61, "less_than_equal"),
        ("home", "relative-SENTINEL", "string_pattern_mismatch"),
    )
    for field, value, error in cases:
        raw = {**good, "source": {**good["source"], field: value}}
        with pytest.raises(ValidationError) as caught:
            PlanConfig.model_validate(raw)
        refusal = config_refusal(caught.value, PlanConfig, ClaudeOAuthSource)
        assert refusal == f"source: {error}"
        assert "SENTINEL" not in refusal


def test_cli_publishes_record_and_check_with_the_login_measurement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, home: Path
) -> None:
    for name, value in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_REGION": "us-east-1"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    now = datetime.now(timezone.utc)
    path = write_sign_in(home)
    oauth = json.loads(path.read_text(encoding="utf-8"))
    oauth["claudeAiOauth"]["expiresAt"] = int((now + timedelta(hours=6)).timestamp() * 1000)
    claude_oauth.write_atomically(path, oauth)
    payload = {"seven_day": {"utilization": 30.0, "resets_at": (now + timedelta(days=2)).isoformat()}}
    transport = FakeTransport(usage=[Reply(status=200, body=json.dumps(payload).encode())] * 2)
    monkeypatch.setattr(claude_oauth, "urllib_transport", transport)
    cfg_path = tmp_path / "claude-plan.yaml"
    cfg = config(home).model_dump()
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="example-bucket")
        assert plan.main(["--config", str(cfg_path)]) == 1  # a dry run writes nothing
        assert "Contents" not in s3.list_objects_v2(Bucket="example-bucket")
        assert plan.main(["--config", str(cfg_path), "--publish"]) == 0
        record = json.loads(
            s3.get_object(Bucket="example-bucket", Key="ops/checks/example-claude-plan/current.json")["Body"].read()
        )
        assert record["schema"] == "claude-usage/1" and record["weekly"]["used_percent"] == 30.0
        check = json.loads(
            s3.get_object(Bucket="example-bucket", Key="ops/checks/example-claude-plan/latest.json")["Body"].read()
        )
        assert check["status"] == "ok"
        assert_no_secret(json.dumps(check), json.dumps(record))


def files_under(home: Path) -> dict[str, bytes]:
    return {str(p.relative_to(home)): p.read_bytes() for p in sorted(home.rglob("*")) if p.is_file()}


def test_dry_run_near_expiry_sends_no_refresh_and_leaves_every_file_byte_identical(home: Path) -> None:
    write_sign_in(home, expires_in=timedelta(minutes=10))
    before = files_under(home)
    transport = FakeTransport(usage=[usage_reply()], token=[token_reply()])
    s3 = FakeS3()
    measured = run(home, transport, s3=s3, publish=False)
    assert transport.posts() == []
    assert transport.gets()[0]["headers"]["authorization"] == f"Bearer {ACCESS}"
    assert measured["plan:claude"].state == "ok"
    assert measured["login"].detail == "sign-in at least 0.0 days old"  # worked out, not written
    assert measured["record"].detail == "dry run: not written" and s3.puts == []
    assert files_under(home) == before  # no refresh, no lock file, no sidecar


def test_dry_run_with_an_expired_token_reports_the_refresh_it_did_not_send(home: Path) -> None:
    write_sign_in(home, expires_in=-timedelta(minutes=1))
    before = files_under(home)
    transport = FakeTransport(token=[token_reply()])
    measured = run(home, transport, publish=False)
    assert transport.requests == []
    assert measured["plan:claude"].state == "unknown"
    assert measured["plan:claude"].detail == "dry run: refresh needed, not sent"
    assert measured["login"].state == "unknown"
    assert files_under(home) == before


def test_dry_run_401_is_reported_without_forcing_a_refresh(home: Path) -> None:
    write_sign_in(home)
    before = files_under(home)
    transport = FakeTransport(usage=[Reply(status=401, body=b"")], token=[token_reply()])
    measured = run(home, transport, publish=False)
    assert transport.posts() == [] and len(transport.gets()) == 1
    assert measured["plan:claude"].detail == "dry run: the usage read refused the access token; refresh not sent"
    assert measured["login"].state == "unknown"
    assert files_under(home) == before


def test_save_failure_after_a_successful_refresh_never_resends_the_spent_token(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_sign_in(home, expires_in=timedelta(minutes=1))
    before = path.read_bytes()
    real_replace = os.replace

    def refuse_credentials(src: Any, dst: Any) -> None:
        if Path(dst) == path:
            raise OSError("disk full")
        real_replace(src, dst)

    monkeypatch.setattr(claude_oauth.os, "replace", refuse_credentials)
    transport = FakeTransport(usage=[usage_reply()], token=[token_reply()])
    measured = run(home, transport)
    assert len(transport.posts()) == 1
    assert measured["plan:claude"].detail == "not read (sign-in refused)"
    assert measured["login"].state == "attention"
    assert measured["login"].detail == "refresh succeeded but the sign-in could not be saved (OSError); sign in again"
    assert path.read_bytes() == before
    assert list(path.parent.glob(".credentials.*.tmp")) == []
    marker = json.loads(claude_oauth.backoff_path(path).read_text(encoding="utf-8"))
    assert marker["needs_sign_in"] is True and marker["cred_mtime_ns"] == path.stat().st_mtime_ns
    assert_no_secret(json.dumps(marker), *(m.detail for m in measured.values()))

    monkeypatch.setattr(claude_oauth.os, "replace", real_replace)
    again = FakeTransport(usage=[usage_reply()], token=[token_reply()])
    measured = run(home, again)
    assert again.posts() == []  # the spent refresh token is never sent a second time
    assert measured["login"].state == "attention"
    assert measured["login"].detail.endswith("sign in again")

    write_sign_in(home, access=NEW_ACCESS, refresh=NEW_REFRESH)  # a person signs in again
    os.utime(path, ns=(path.stat().st_atime_ns, int((NOW - timedelta(hours=1)).timestamp() * 1e9)))
    fresh = FakeTransport(usage=[usage_reply()])
    measured = run(home, fresh)
    assert measured["plan:claude"].state == "ok" and measured["login"].state == "ok"


def test_unwritable_sign_in_directory_stops_the_refresh_before_it_is_sent(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_sign_in(home, expires_in=-timedelta(minutes=1))
    before = path.read_bytes()

    def refuse(*_args: Any, **_kwargs: Any) -> tuple[int, str]:
        raise PermissionError("read-only")

    monkeypatch.setattr(claude_oauth.tempfile, "mkstemp", refuse)
    transport = FakeTransport(token=[token_reply()])
    measured = run(home, transport)
    assert transport.posts() == []
    assert measured["plan:claude"].detail == "not read (sign-in failed)"
    assert measured["login"].detail == "refresh not sent: the sign-in directory is not writable (PermissionError)"
    assert path.read_bytes() == before


def test_sidecar_write_failure_after_a_refresh_does_not_fail_the_read(
    home: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = write_sign_in(home, expires_in=timedelta(minutes=1))
    claude_oauth.track_login(source(home), NOW)
    meta_path = claude_oauth.login_meta_path(path)
    real_replace = os.replace

    def refuse_sidecar(src: Any, dst: Any) -> None:
        if Path(dst) == meta_path:
            raise OSError("read-only sidecar")
        real_replace(src, dst)

    monkeypatch.setattr(claude_oauth.os, "replace", refuse_sidecar)
    transport = FakeTransport(usage=[usage_reply()], token=[token_reply()])
    measured = run(home, transport)
    assert measured["plan:claude"].state == "ok"
    assert json.loads(path.read_text(encoding="utf-8"))["claudeAiOauth"]["refreshToken"] == NEW_REFRESH
    assert "login-age sidecar not updated after a refresh (OSError)" in caplog.text
    assert_no_secret(caplog.text)


def test_a_cut_off_refresh_answer_is_a_failed_refresh_with_a_backoff(home: Path) -> None:
    path = write_sign_in(home, expires_in=-timedelta(minutes=1))

    def cut_off(request: urllib.request.Request, timeout: float) -> Reply:
        raise http.client.IncompleteRead(SERVER_TEXT.encode())

    measured = measure(config(home), NOW, "run-1", publish=True, s3=FakeS3(), transport=cut_off)
    by_key = {m.key: m for m in measured}
    assert by_key["plan:claude"].detail == "not read (sign-in failed)"
    backoff = json.loads(claude_oauth.backoff_path(path).read_text(encoding="utf-8"))
    assert backoff["failures"] == 1 and backoff["last_error"] == "refresh failed (IncompleteRead)"
    assert_no_secret(json.dumps(backoff), *(m.detail for m in measured))


@pytest.mark.parametrize("expires_in", [0, -1, 366 * 86400 + 1])
def test_expiry_out_of_range_without_a_rotated_token_is_a_failed_refresh(home: Path, expires_in: int) -> None:
    path = write_sign_in(home, expires_in=-timedelta(minutes=1))
    before = path.read_bytes()
    measured = run(home, FakeTransport(token=[token_reply(rotate=False, expires_in=expires_in)]))
    assert measured["plan:claude"].detail == "not read (sign-in failed)"
    assert path.read_bytes() == before
    backoff = json.loads(claude_oauth.backoff_path(path).read_text(encoding="utf-8"))
    assert backoff["failures"] == 1 and backoff["last_error"] == "refresh failed (expires_in out of range)"


@pytest.mark.parametrize("expires_in", [0, -1, 366 * 86400 + 1])
def test_expiry_out_of_range_still_saves_the_rotated_token_and_the_next_refresh_sends_it(
    home: Path, expires_in: int
) -> None:
    path = write_sign_in(home, expires_in=-timedelta(minutes=1))
    transport = FakeTransport(usage=[usage_reply()], token=[token_reply(expires_in=expires_in)])
    measured = run(home, transport)
    assert len(transport.posts()) == 1
    oauth = json.loads(path.read_text(encoding="utf-8"))["claudeAiOauth"]
    assert oauth["refreshToken"] == NEW_REFRESH  # a rotated token is never thrown away
    assert oauth["accessToken"] == NEW_ACCESS
    assert oauth["expiresAt"] == int(NOW.timestamp() * 1000)  # saved already expired, so the next run refreshes
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    backoff = json.loads(claude_oauth.backoff_path(path).read_text(encoding="utf-8"))
    assert backoff["failures"] == 1 and backoff["last_error"] == "refresh failed (expires_in out of range)"
    assert measured["plan:claude"].state == "ok"
    assert transport.gets()[0]["headers"]["authorization"] == f"Bearer {NEW_ACCESS}"
    assert measured["login"].state == "attention"
    assert measured["login"].detail.startswith("refresh failed (expires_in out of range); failure 1")
    assert_no_secret(json.dumps(backoff), *(m.detail for m in measured.values()))

    during = FakeTransport(usage=[usage_reply()], token=[token_reply()])
    measure(config(home), NOW + timedelta(minutes=1), "run-2", publish=True, s3=FakeS3(), transport=during)
    assert during.posts() == []  # the backoff holds

    later = NOW + timedelta(minutes=6)
    after = FakeTransport(usage=[usage_reply()], token=[token_reply()])
    measured_after = {
        m.key: m for m in measure(config(home), later, "run-3", publish=True, s3=FakeS3(), transport=after)
    }
    (post,) = after.posts()
    assert post["body"]["refresh_token"] == NEW_REFRESH
    assert measured_after["plan:claude"].state == "ok"
    assert not claude_oauth.backoff_path(path).exists()


def test_a_message_that_already_asks_for_a_sign_in_is_not_repeated(home: Path) -> None:
    write_sign_in(home, expires_in=timedelta(minutes=1), refresh=None)
    measured = run(home, FakeTransport())
    assert measured["login"].detail == "the sign-in holds no refresh token; sign in again"


def refuse_replace_into(monkeypatch: pytest.MonkeyPatch, target: Path, error: BaseException, times: int) -> None:
    """Make the next ``times`` renames onto ``target`` raise ``error``; other renames go through."""
    real_replace = os.replace
    left = [times]

    def replace(src: Any, dst: Any) -> None:
        if Path(dst) == target and left[0] > 0:
            left[0] -= 1
            raise error
        real_replace(src, dst)

    monkeypatch.setattr(claude_oauth.os, "replace", replace)


def test_interrupt_in_the_save_after_a_200_retries_the_save_then_re_raises(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_sign_in(home, expires_in=-timedelta(minutes=1))
    refuse_replace_into(monkeypatch, path, KeyboardInterrupt(), times=1)
    transport = FakeTransport(token=[token_reply()])
    with pytest.raises(KeyboardInterrupt):
        claude_oauth.refresh_if_needed(source(home), NOW, transport=transport)
    assert len(transport.posts()) == 1
    assert json.loads(path.read_text(encoding="utf-8"))["claudeAiOauth"]["refreshToken"] == NEW_REFRESH
    assert not claude_oauth.backoff_path(path).exists()
    assert list(path.parent.glob(".credentials.*.tmp")) == []


def test_interrupt_on_every_save_after_a_200_marks_the_spent_token_then_re_raises(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_sign_in(home, expires_in=-timedelta(minutes=1))
    before = path.read_bytes()
    refuse_replace_into(monkeypatch, path, KeyboardInterrupt(), times=2)
    transport = FakeTransport(token=[token_reply()])
    with pytest.raises(KeyboardInterrupt):
        claude_oauth.refresh_if_needed(source(home), NOW, transport=transport)
    assert path.read_bytes() == before
    marker = json.loads(claude_oauth.backoff_path(path).read_text(encoding="utf-8"))
    assert marker["needs_sign_in"] is True
    assert (
        marker["last_error"]
        == "refresh succeeded but the sign-in could not be saved (KeyboardInterrupt); sign in again"
    )

    again = FakeTransport(token=[token_reply()])
    measured = run(home, again)
    assert again.posts() == []  # the spent refresh token is never sent a second time
    assert measured["login"].state == "attention"


def test_sigterm_during_the_refresh_is_held_until_the_rotated_token_is_saved(home: Path) -> None:
    path = write_sign_in(home, expires_in=-timedelta(minutes=1))
    seen: list[str] = []

    def on_term(_signum: int, _frame: object) -> None:
        seen.append(json.loads(path.read_text(encoding="utf-8"))["claudeAiOauth"]["refreshToken"])

    class StoppedMidRefresh(FakeTransport):
        def __call__(self, request: urllib.request.Request, timeout: float) -> Reply:
            if request.full_url == claude_oauth.TOKEN_URL:
                signal.raise_signal(signal.SIGTERM)  # systemd stops the meter while the refresh is in flight
                assert seen == []
            return super().__call__(request, timeout)

    previous = signal.signal(signal.SIGTERM, on_term)
    try:
        refreshed = claude_oauth.refresh_if_needed(
            source(home), NOW, transport=StoppedMidRefresh(token=[token_reply()])
        )
        assert signal.getsignal(signal.SIGTERM) is on_term  # the meter's own handler is back
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert refreshed == (True, None)
    assert seen == [NEW_REFRESH]  # delivered once, after the save


def test_200_with_a_rotated_token_but_no_access_token_still_saves_the_rotated_token(home: Path) -> None:
    path = write_sign_in(home, expires_in=-timedelta(minutes=1))
    answer = Reply(status=200, body=json.dumps({"refresh_token": NEW_REFRESH, "expires_in": 28800}).encode())
    transport = FakeTransport(usage=[Reply(status=401, body=b"")], token=[answer])
    measured = run(home, transport)
    assert len(transport.posts()) == 1
    oauth = json.loads(path.read_text(encoding="utf-8"))["claudeAiOauth"]
    assert oauth["refreshToken"] == NEW_REFRESH and oauth["accessToken"] == ACCESS
    assert oauth["expiresAt"] == int(NOW.timestamp() * 1000)
    backoff = json.loads(claude_oauth.backoff_path(path).read_text(encoding="utf-8"))
    assert backoff["failures"] == 1
    assert measured["plan:claude"].state == "unknown"

    later = NOW + timedelta(minutes=6)
    after = FakeTransport(usage=[usage_reply()], token=[token_reply()])
    measure(config(home), later, "run-2", publish=True, s3=FakeS3(), transport=after)
    (post,) = after.posts()
    assert post["body"]["refresh_token"] == NEW_REFRESH


def test_a_backoff_that_cannot_be_written_keeps_the_refused_sign_in_at_attention(
    home: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = write_sign_in(home, expires_in=-timedelta(minutes=1))
    refuse_replace_into(monkeypatch, claude_oauth.backoff_path(path), OSError("read-only"), times=1)
    measured = run(home, FakeTransport(token=[Reply(status=400, body=b"")]))
    assert measured["plan:claude"].detail == "not read (sign-in refused)"
    assert measured["login"].state == "attention"
    assert "refresh backoff not written (OSError)" in caplog.text


def write_meta(path: Path, *, issued_at: datetime, estimated: bool = False, alerted_at: str | None = None) -> Path:
    meta_path = claude_oauth.login_meta_path(path)
    claude_oauth.write_atomically(
        meta_path,
        {
            "issued_at": issued_at.isoformat(),
            "estimated": estimated,
            "cred_mtime_ns": path.stat().st_mtime_ns,
            "alerted_at": alerted_at,
        },
    )
    return meta_path


def test_login_reset_at_moved_earlier_takes_effect(home: Path) -> None:
    path = write_sign_in(home)
    meta_path = write_meta(path, issued_at=NOW - timedelta(hours=1), alerted_at="2031-01-01T00:00:00+00:00")
    measured = run(home, FakeTransport(usage=[usage_reply()]), login_reset_at=NOW - timedelta(days=26))
    assert measured["login"].state == "attention"
    assert measured["login"].detail.startswith("sign-in 26.0 days old")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["issued_at"] == (NOW - timedelta(days=26)).isoformat() and meta["alerted_at"] is None


def test_a_sidecar_advanced_by_another_meter_is_overridden_by_login_reset_at(home: Path) -> None:
    path = write_sign_in(home)
    reset_at = NOW - timedelta(days=26)
    meta_path = write_meta(path, issued_at=reset_at, alerted_at="2031-01-01T00:00:00+00:00")
    # The other meter takes a refresh for a new sign-in and moves the shared sidecar forward.
    write_sign_in(home, access=NEW_ACCESS, refresh=NEW_REFRESH)
    write_meta(path, issued_at=NOW - timedelta(minutes=5), alerted_at=None)
    measured = run(home, FakeTransport(usage=[usage_reply()]), login_reset_at=reset_at)
    assert measured["login"].state == "attention"
    assert json.loads(meta_path.read_text(encoding="utf-8"))["issued_at"] == reset_at.isoformat()


def test_alerted_at_is_kept_when_login_reset_at_leaves_the_date_unchanged(home: Path) -> None:
    path = write_sign_in(home)
    reset_at = NOW - timedelta(days=2)
    meta_path = write_meta(path, issued_at=reset_at, alerted_at="2031-01-01T00:00:00+00:00")
    write_sign_in(home, access=NEW_ACCESS, refresh=NEW_REFRESH)  # a refresh moves the mtime only
    os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 10**9))
    run(home, FakeTransport(usage=[usage_reply()]), login_reset_at=reset_at)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["issued_at"] == reset_at.isoformat()
    assert meta["alerted_at"] == "2031-01-01T00:00:00+00:00"
    assert meta["cred_mtime_ns"] == path.stat().st_mtime_ns


def test_login_reset_at_applies_on_the_first_run_with_no_sidecar_and_in_a_dry_run(home: Path) -> None:
    path = write_sign_in(home)
    reset_at = NOW - timedelta(days=26)
    before = files_under(home)
    measured = run(home, FakeTransport(usage=[usage_reply()]), publish=False, login_reset_at=reset_at)
    assert measured["login"].state == "attention"
    assert measured["login"].detail.startswith("sign-in 26.0 days old")  # not "at least": a person's date
    assert files_under(home) == before  # the dry run worked it out and wrote nothing

    measured = run(home, FakeTransport(usage=[usage_reply()]), login_reset_at=reset_at)
    assert measured["login"].detail.startswith("sign-in 26.0 days old")
    meta = json.loads(claude_oauth.login_meta_path(path).read_text(encoding="utf-8"))
    assert meta["issued_at"] == reset_at.isoformat() and meta["estimated"] is False


def test_a_number_too_large_for_a_float_is_no_number() -> None:
    assert claude_oauth._number(10**400) is None  # pyright: ignore[reportPrivateUsage]
    assert claude_oauth._expires_at({"expiresAt": 10**400}) is None  # pyright: ignore[reportPrivateUsage]


def test_expires_in_overflow_after_a_200_still_saves_the_rotated_token(home: Path) -> None:
    path = write_sign_in(home, expires_in=-timedelta(minutes=1))
    huge = "1" + "0" * 400  # a JSON integer that json.loads keeps and float() cannot hold
    body = f'{{"access_token": "{NEW_ACCESS}", "refresh_token": "{NEW_REFRESH}", "expires_in": {huge}}}'.encode()
    transport = FakeTransport(usage=[usage_reply()], token=[Reply(status=200, body=body)])
    measured = run(home, transport)
    assert len(transport.posts()) == 1
    oauth = json.loads(path.read_text(encoding="utf-8"))["claudeAiOauth"]
    assert oauth["refreshToken"] == NEW_REFRESH and oauth["expiresAt"] == int(NOW.timestamp() * 1000)
    backoff = json.loads(claude_oauth.backoff_path(path).read_text(encoding="utf-8"))
    assert backoff["failures"] == 1
    assert backoff["last_error"] == "refresh failed (no access_token or expires_in in the answer)"
    assert measured["plan:claude"].state == "ok" and measured["login"].state == "attention"
