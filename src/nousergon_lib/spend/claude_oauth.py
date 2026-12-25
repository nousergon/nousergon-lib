"""Read a Claude plan's usage windows with a file-backed sign-in, and refresh that sign-in when it nears expiry.

The sign-in is Claude Code's own credential file, ``<home>/.claude/.credentials.json`` (its
``claudeAiOauth`` object), made once by a person with ``claude auth login``. This module shares that
file with any other meter on the host that follows the same protocol:

* **One refresher at a time.** The refresh token rotates on every refresh, and a refresh token sent
  twice signs the host out. Every refresh happens under an exclusive ``flock`` on ``.credentials.lock``
  beside the file, and re-reads the file and the backoff under it, so a process that waited sees the
  winner's token and does not send the old refresh token again. The lock is taken only when a refresh
  is due, so a busy lock never stops a read whose access token still works.
* **A shared backoff.** A failed refresh writes ``.credentials.refresh-backoff.json``; until its
  ``next_attempt_at`` no process on the host sends the refresh token again. The wait doubles from five
  minutes to an hour, or follows the server's ``Retry-After`` up to six hours.
* **Atomic, private writes.** The credential file is replaced in one rename, mode 0600 from creation,
  because it holds the only copy of a rotated refresh token. Its temporary file is made before the refresh
  is sent, so a directory it cannot write to stops the refresh before the old token is spent. If the save
  still fails after the refresh succeeded, the backoff file is marked so no process sends the spent token
  again, and the sign-in is reported as needing a person.
* **A dry run sends no refresh and writes nothing.** Without ``publish`` the read uses the stored access
  token if it still works and otherwise reports that a refresh is needed; it takes no lock and writes no file.
* **A login-age sidecar.** ``.credentials.login-meta.json`` records when the sign-in behind the token
  was made. The credential file carries no issue time, so a credential file changed by anything but a
  refresh is taken as a new sign-in, dated by its modification time.

It reaches exactly two endpoints, both account calls that spend no plan quota: the usage read and the
token refresh. :func:`check_endpoint_allowed` refuses every other Anthropic or Claude URL before a byte
is sent. Nothing this module raises or writes carries token text, a response body or file contents:
messages hold HTTP statuses, exception type names and times only.
"""

from __future__ import annotations

import fcntl
import json
import logging
import math
import os
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit

from nousergon_lib.spend.models import ClaudeOAuthSource, SpendError

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
TOKEN_URL = "https://platform.claude.com/v1/oauth/token"  # noqa: S105 - an endpoint URL, not a credential
ALLOWED_URLS = frozenset({USAGE_URL, TOKEN_URL})
_ANTHROPIC_HOST_SUFFIXES = ("anthropic.com", "claude.com", "claude.ai")

#: Used only when the stored sign-in records no scopes of its own; ``user:profile`` is the one the usage read needs.
DEFAULT_SCOPES = ("user:profile", "user:inference", "user:sessions:claude_code", "user:mcp_servers", "user:file_upload")
#: Refresh this long before the access token expires: three five-minute ticks before it lapses.
REFRESH_MARGIN = timedelta(minutes=15)
BACKOFF_BASE_SECONDS = 5 * 60
BACKOFF_CAP_SECONDS = 60 * 60
RETRY_AFTER_CAP_SECONDS = 6 * 60 * 60
#: The token endpoint refuses a refresh whose User-Agent starts with ``claude-code/`` (it answers 429 before
#: reading the token) and one with Python's default User-Agent, so the refresh always sends this one.
REFRESH_USER_AGENT = "nousergon-usage-meter/1.0"
#: The usage read's User-Agent and beta header, as the earlier meter sends them.
USAGE_USER_AGENT = "claude-code/2.1.0"
USAGE_BETA = "oauth-2025-04-20"

_MAX_BODY_BYTES = 1 << 20
_LOCK_POLL_SECONDS = 0.2
#: Added to twice the HTTP timeout to bound a lock wait, so a waiter outlasts a holder's whole refresh.
_LOCK_MARGIN_SECONDS = 1.0
#: The longest ``expires_in`` a refresh answer may carry; anything else is a failed refresh (a rotated
#: refresh token in that answer is still saved, already expired, so it is never thrown away).
_MAX_EXPIRES_IN_SECONDS = 366 * 86400
_SAVE_FAILED_MESSAGE = "an earlier refresh's rotated sign-in could not be saved; sign in again"
_DRY_RUN_REFRESH = "dry run: refresh needed, not sent"
_DRY_RUN_REJECTED = "dry run: the usage read refused the access token; refresh not sent"
_log = logging.getLogger(__name__)
#: HTTP statuses from the token endpoint that mean the refresh token itself was refused.
_REFUSED = frozenset({400, 401, 403})

SignInKind = Literal[
    "missing", "unreadable", "no_refresh_token", "lock_busy", "deferred", "refused", "failed", "rejected", "dry_run"
]


class ForbiddenEndpointError(RuntimeError):
    """A request to an Anthropic or Claude URL that is not one of the two allowed endpoints."""


class SignInError(SpendError):
    """The sign-in cannot be used now. ``kind`` says why; the message is safe to publish."""

    def __init__(self, kind: SignInKind, message: str) -> None:
        super().__init__(message)
        self.kind: SignInKind = kind

    @property
    def needs_person(self) -> bool:
        """Only a new sign-in fixes it: the refresh token was refused, is absent, or the token was rejected."""
        return self.kind in ("no_refresh_token", "refused", "rejected")


class UsageReadError(SpendError):
    """The usage read answered something other than a usage document. The message is safe to publish."""


@dataclass(frozen=True)
class Reply:
    """An HTTP answer reduced to what this module reads. ``body`` is empty for an error status."""

    status: int
    body: bytes
    retry_after: str | None = None


#: Sends one request with a timeout. Raises ``OSError`` (``URLError`` included) when nothing was answered.
Transport = Callable[[urllib.request.Request, float], Reply]


@dataclass(frozen=True)
class LoginAge:
    """When the sign-in behind the token was made. ``estimated`` when only its first sighting is known."""

    issued_at: datetime
    estimated: bool


@dataclass(frozen=True)
class Usage:
    """A usage read: the parsed document and, when the refresh failed but the access token still works, why."""

    payload: dict[str, object]
    refreshed: bool
    warning: str | None


def credentials_path(home: str) -> Path:
    return Path(home) / ".claude" / ".credentials.json"


def lock_path(credentials: Path) -> Path:
    return credentials.with_name(".credentials.lock")


def backoff_path(credentials: Path) -> Path:
    return credentials.with_name(".credentials.refresh-backoff.json")


def login_meta_path(credentials: Path) -> Path:
    """Beside the credential file, never inside it: that file is Claude Code's format."""
    return credentials.with_name(".credentials.login-meta.json")


def check_endpoint_allowed(url: str) -> None:
    """Raise unless ``url`` is outside Anthropic and Claude hosts or exactly one of the two allowed endpoints.

    A query string or fragment does not widen the allowlist.
    """
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not any(host == suffix or host.endswith("." + suffix) for suffix in _ANTHROPIC_HOST_SUFFIXES):
        return
    if parts.query or parts.fragment or f"{parts.scheme}://{host}{parts.path}" not in ALLOWED_URLS:
        raise ForbiddenEndpointError("refusing an Anthropic URL that is not the usage read or the token refresh")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is answered as its own status: it would carry the bearer token to a URL the guard never saw."""

    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None


def urllib_transport(request: urllib.request.Request, timeout: float) -> Reply:
    """The default transport. It follows no redirect, and returns an error status without its body."""
    check_endpoint_allowed(request.full_url)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            status = cast(int, response.status)
            body = cast(bytes, response.read(_MAX_BODY_BYTES + 1))
    except urllib.error.HTTPError as exc:
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        exc.close()
        return Reply(status=exc.code, body=b"", retry_after=retry_after)
    if len(body) > _MAX_BODY_BYTES:
        raise UsageReadError("answer larger than the read limit")
    return Reply(status=status, body=body)


def _send(transport: Transport, request: urllib.request.Request, timeout: float) -> Reply:
    """Every request goes through here, so the allowlist holds whatever transport is passed in."""
    check_endpoint_allowed(request.full_url)
    return transport(request, timeout)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _object(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _read_json(path: Path) -> dict[str, object]:
    """A JSON object from ``path``, or ``{}`` when it is absent, unreadable or not an object."""
    try:
        return _object(json.loads(path.read_bytes()))
    except (OSError, ValueError):
        return {}


def _unlink_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _open_temp(directory: Path) -> tuple[int, str]:
    """A new private temporary file in ``directory``: mode 0600 before a byte is written."""
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".credentials.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        _unlink_quietly(tmp)
        raise
    return fd, tmp


def _discard_temp(fd: int, tmp: str) -> None:
    os.close(fd)
    _unlink_quietly(tmp)


def _finish_write(fd: int, tmp: str, path: Path, data: Mapping[str, object]) -> None:
    """Write ``data`` to the open temporary file and rename it over ``path``; on failure ``path`` is untouched."""
    try:
        handle = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        _discard_temp(fd, tmp)
        raise
    try:
        with handle:
            json.dump(data, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        _unlink_quietly(tmp)
        raise


def _fsync_dir(directory: Path) -> None:
    handle = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def write_atomically(path: Path, data: Mapping[str, object]) -> None:
    """Replace ``path`` in one rename, mode 0600 from creation; a crash leaves the previous file whole."""
    fd, tmp = _open_temp(path.parent)
    _finish_write(fd, tmp, path, data)
    _fsync_dir(path.parent)


def _lock_wait_seconds(timeout: float) -> float:
    """Longer than a holder's refresh round trip plus its writes, so a waiter does not give up on a live winner."""
    return 2 * timeout + _LOCK_MARGIN_SECONDS


@contextmanager
def sign_in_lock(credentials: Path, wait_seconds: float) -> Generator[None]:
    """Hold the host's one sign-in lock, waiting at most ``wait_seconds`` for another holder to let go."""
    with open(lock_path(credentials), "ab") as lock:
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SignInError("lock_busy", "the sign-in lock is held by another process") from None
                time.sleep(_LOCK_POLL_SECONDS)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _load_credentials(credentials: Path) -> tuple[dict[str, object], dict[str, object]]:
    """The whole file and its ``claudeAiOauth`` object."""
    try:
        data = json.loads(credentials.read_bytes())
    except FileNotFoundError:
        raise SignInError("missing", "no sign-in file") from None
    except (OSError, ValueError) as exc:
        raise SignInError("unreadable", f"sign-in file not readable ({type(exc).__name__})") from None
    if not isinstance(data, dict):
        raise SignInError("unreadable", "sign-in file is not an object")
    data = cast(dict[str, object], data)
    return data, _object(data.get("claudeAiOauth"))


def access_token(credentials: Path) -> str:
    token = _load_credentials(credentials)[1].get("accessToken")
    if not isinstance(token, str) or not token:
        raise SignInError("unreadable", "sign-in file holds no access token")
    return token


def _expires_at(oauth: dict[str, object]) -> datetime | None:
    millis = _number(oauth.get("expiresAt"))
    if millis is None:
        return None
    try:
        return datetime.fromtimestamp(millis / 1000, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def needs_refresh(oauth: dict[str, object], now: datetime) -> bool:
    """True when the access token is missing, has no usable expiry, or expires inside the margin."""
    expires = _expires_at(oauth)
    return not oauth.get("accessToken") or expires is None or expires - now < REFRESH_MARGIN


def _still_valid(oauth: dict[str, object], now: datetime) -> bool:
    expires = _expires_at(oauth)
    return bool(oauth.get("accessToken")) and expires is not None and expires > now


def parse_retry_after(value: str | None, now: datetime) -> float | None:
    """Seconds from a ``Retry-After`` header (delta-seconds or an HTTP date), or ``None``."""
    if not value:
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - now).total_seconds())
    return max(0.0, seconds) if math.isfinite(seconds) else None


def backoff_seconds(failures: int, retry_after: float | None = None) -> float:
    """The wait after ``failures`` consecutive failed refreshes (``failures`` >= 1)."""
    delay = min(BACKOFF_BASE_SECONDS * 2 ** max(0, min(failures, 32) - 1), BACKOFF_CAP_SECONDS)
    if retry_after is not None:
        delay = max(delay, min(retry_after, RETRY_AFTER_CAP_SECONDS))
    return float(delay)


def _aware(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


class _RefreshFailed(Exception):
    """A refresh that did not give a usable sign-in. ``rotated`` holds a new refresh token the answer carried anyway."""

    def __init__(
        self,
        kind: Literal["refused", "failed"],
        summary: str,
        retry_after: float | None,
        *,
        rotated: str | None = None,
        access: str | None = None,
    ) -> None:
        super().__init__(summary)
        self.kind: Literal["refused", "failed"] = kind
        self.summary = summary
        self.retry_after = retry_after
        self.rotated = rotated
        self.access = access


def _post_refresh(
    refresh_token: str, scopes: list[str], client_id: str, now: datetime, timeout: float, transport: Transport
) -> dict[str, object]:
    """One refresh round trip. A failure names only the HTTP status or the exception type."""
    body = json.dumps(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
            "scope": " ".join(scopes),
        }
    ).encode()
    request = urllib.request.Request(  # noqa: S310 - TOKEN_URL is an https constant
        TOKEN_URL,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "User-Agent": REFRESH_USER_AGENT},
    )
    try:
        reply = _send(transport, request, timeout)
    except ForbiddenEndpointError:
        raise
    except Exception as exc:  # noqa: BLE001 - any transport failure is a failed refresh, so the backoff is written
        raise _RefreshFailed("failed", f"refresh failed ({type(exc).__name__})", None) from None
    if reply.status != 200:
        kind: Literal["refused", "failed"] = "refused" if reply.status in _REFUSED else "failed"
        raise _RefreshFailed(kind, f"refresh failed (HTTP {reply.status})", parse_retry_after(reply.retry_after, now))
    try:
        answer = _object(json.loads(reply.body))
    except ValueError:
        answer = {}
    if not isinstance(answer.get("access_token"), str) or not answer["access_token"]:
        raise _RefreshFailed("failed", "refresh failed (no access_token or expires_in in the answer)", None)
    expires_in = _number(answer.get("expires_in"))
    if expires_in is None or not 0 < expires_in <= _MAX_EXPIRES_IN_SECONDS:
        # The server may already have rotated the refresh token: hand it back so it is saved, not lost.
        rotated = answer.get("refresh_token")
        summary = (
            "refresh failed (no access_token or expires_in in the answer)"
            if expires_in is None
            else "refresh failed (expires_in out of range)"
        )
        raise _RefreshFailed(
            "failed",
            summary,
            None,
            rotated=rotated if isinstance(rotated, str) and rotated else None,
            access=cast(str, answer["access_token"]),
        )
    return answer


def _record_refresh_mtime(credentials: Path, prior_mtime_ns: int) -> None:
    """After a refresh rewrote the file, remember the mtime it left, so a later different mtime means a new sign-in.

    If the sidecar does not hold ``prior_mtime_ns``, a sign-in replaced the file before this refresh: record it
    as a new sign-in first, or overwriting the mtime would erase the only evidence of it.
    """
    meta = _read_json(login_meta_path(credentials))
    if not meta:
        return  # No sidecar yet: track_login records the first sighting.
    if meta.get("cred_mtime_ns") != prior_mtime_ns:
        issued = datetime.fromtimestamp(prior_mtime_ns / 1e9, timezone.utc)
        meta: dict[str, object] = {"issued_at": issued.isoformat(), "estimated": False, "alerted_at": None}
    meta["cred_mtime_ns"] = credentials.stat().st_mtime_ns
    write_atomically(login_meta_path(credentials), meta)


def _save_failed(backoff: dict[str, object], mtime_ns: int) -> bool:
    """True when ``backoff`` marks a refresh whose rotated sign-in could not be saved over this very file.

    The marker names the credential file's mtime when the save failed; a file changed since (a new sign-in,
    or another client's refresh) holds a token that was not spent, so the marker no longer applies.
    """
    return backoff.get("needs_sign_in") is True and backoff.get("cred_mtime_ns") == mtime_ns


def _after_save(credentials: Path, prior_mtime_ns: int, *, clear_backoff: bool = True) -> None:
    """Upkeep once the rotated sign-in is saved. None of it may fail the read: the sign-in is already safe."""
    try:
        _fsync_dir(credentials.parent)
    except OSError as exc:
        _log.warning("sign-in directory not synced after a refresh (%s)", type(exc).__name__)
    if clear_backoff:
        try:
            backoff_path(credentials).unlink(missing_ok=True)
        except OSError as exc:
            _log.warning("refresh backoff not cleared after a refresh (%s)", type(exc).__name__)
    try:
        _record_refresh_mtime(credentials, prior_mtime_ns)
    except Exception as exc:  # noqa: BLE001 - log only the type; the next run's track_login re-dates the sign-in
        _log.warning("login-age sidecar not updated after a refresh (%s)", type(exc).__name__)


def refresh_if_needed(
    source: ClaudeOAuthSource,
    now: datetime,
    *,
    transport: Transport = urllib_transport,
    rejected_token: str | None = None,
) -> tuple[bool, str | None]:
    """Refresh the sign-in when its access token nears expiry, under the host's sign-in lock.

    The file is first read without the lock; the lock is taken only when a refresh is due, and if it stays
    busy while the access token still works, the read goes on with that token. With ``rejected_token`` (the
    token the usage read just refused), refresh even if the expiry says it is current, unless the file
    already holds another token: then someone else refreshed, and that one is used. Returns
    ``(refreshed, warning)``: a warning when the refresh failed or is deferred but the access token still
    works. Raises :class:`SignInError` when the access token is not usable and it could not refresh. A
    failure never clears or rewrites the stored sign-in.
    """
    credentials = credentials_path(source.home)
    if not credentials.exists():
        raise SignInError("missing", "no sign-in file")
    _, oauth = _load_credentials(credentials)
    if rejected_token is not None:
        if oauth.get("accessToken") != rejected_token:
            return False, None
    elif not needs_refresh(oauth, now):
        try:
            mtime_ns = credentials.stat().st_mtime_ns
        except OSError:
            return False, None
        return False, _SAVE_FAILED_MESSAGE if _save_failed(_read_json(backoff_path(credentials)), mtime_ns) else None
    try:
        with sign_in_lock(credentials, _lock_wait_seconds(source.timeout_seconds)):
            return _refresh_locked(source, now, credentials, transport, rejected_token)
    except SignInError as exc:
        if exc.kind != "lock_busy" or rejected_token is not None:
            raise
        # Another process holds the lock, most likely refreshing. Its token, or the current one, may still work.
        if _still_valid(_load_credentials(credentials)[1], now):
            return False, None
        raise


def _refresh_locked(
    source: ClaudeOAuthSource,
    now: datetime,
    credentials: Path,
    transport: Transport,
    rejected_token: str | None,
) -> tuple[bool, str | None]:
    """The refresh itself; the caller holds the sign-in lock, so the file and backoff read here are current."""
    prior_mtime_ns = credentials.stat().st_mtime_ns
    data, oauth = _load_credentials(credentials)
    force = rejected_token is not None and oauth.get("accessToken") == rejected_token
    if rejected_token is not None and not force:
        return False, None
    usable = not force and _still_valid(oauth, now)

    backoff = _read_json(backoff_path(credentials))
    if backoff.get("needs_sign_in") is True:
        if _save_failed(backoff, prior_mtime_ns):
            # The stored refresh token was spent by a refresh whose answer could not be saved. Never resend it.
            if usable:
                return False, _SAVE_FAILED_MESSAGE
            raise SignInError("refused", _SAVE_FAILED_MESSAGE)
        backoff = {}
    if not force and not needs_refresh(oauth, now):
        return False, None
    refresh_token = oauth.get("refreshToken")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise SignInError("no_refresh_token", "the sign-in holds no refresh token; sign in again")

    next_at = _aware(backoff.get("next_attempt_at"))
    raw_failures = backoff.get("failures")
    prior_failures = raw_failures if isinstance(raw_failures, int) and not isinstance(raw_failures, bool) else 0
    if next_at is not None and now < next_at:
        deferred = f"refresh deferred until {_stamp(next_at)} after {max(prior_failures, 1)} failed attempt(s)"
        if usable:
            return False, deferred
        raise SignInError("deferred", deferred)

    raw_scopes = oauth.get("scopes")
    scopes = (
        [scope for scope in cast(list[object], raw_scopes) if isinstance(scope, str)]
        if isinstance(raw_scopes, list)
        else []
    ) or list(DEFAULT_SCOPES)
    # Make the replacement file before the refresh token is spent: a directory that cannot take it stops here.
    try:
        fd, tmp = _open_temp(credentials.parent)
    except OSError as exc:
        message = f"refresh not sent: the sign-in directory is not writable ({type(exc).__name__})"
        if usable:
            return False, message
        raise SignInError("failed", message) from None
    try:
        answer = _post_refresh(refresh_token, scopes, source.client_id, now, source.timeout_seconds, transport)
    except _RefreshFailed as exc:
        saved = False
        if exc.rotated is not None:
            # Never throw a rotated refresh token away: save it already expired, so the next refresh sends it.
            kept = {
                **oauth,
                "accessToken": exc.access,
                "refreshToken": exc.rotated,
                "expiresAt": int(now.timestamp() * 1000),
            }
            _save_refreshed(fd, tmp, credentials, {**data, "claudeAiOauth": kept}, prior_mtime_ns, now)
            _after_save(credentials, prior_mtime_ns, clear_backoff=False)
            saved = True
        else:
            _discard_temp(fd, tmp)
        failures = max(prior_failures, 0) + 1
        next_at = now + timedelta(seconds=backoff_seconds(failures, exc.retry_after))
        backoff_record: dict[str, object] = {
            "failures": failures,
            "next_attempt_at": next_at.isoformat(),
            "last_attempt_at": now.isoformat(),
            "retry_after": exc.retry_after,
            "last_error": exc.summary,
        }
        message = f"{exc.summary}; failure {failures}, next attempt after {_stamp(next_at)}"
        if saved:
            try:
                write_atomically(backoff_path(credentials), backoff_record)
            except Exception as backoff_exc:  # noqa: BLE001 - the new token is saved; log only the type
                _log.warning("refresh backoff not written (%s)", type(backoff_exc).__name__)
            return True, message
        write_atomically(backoff_path(credentials), backoff_record)
        if usable:
            return False, message
        raise SignInError(exc.kind, message) from None
    except BaseException:
        _discard_temp(fd, tmp)
        raise
    expires_in = cast(float, _number(answer["expires_in"]))
    rotated = answer.get("refresh_token")
    oauth = {
        **oauth,
        "accessToken": answer["access_token"],
        "refreshToken": rotated if isinstance(rotated, str) and rotated else refresh_token,
        "expiresAt": int(now.timestamp() * 1000 + expires_in * 1000),
    }
    granted = answer.get("scope")
    if isinstance(granted, str) and granted.strip():
        oauth["scopes"] = granted.split()
    _save_refreshed(fd, tmp, credentials, {**data, "claudeAiOauth": oauth}, prior_mtime_ns, now)
    _after_save(credentials, prior_mtime_ns)
    return True, None


def _save_refreshed(
    fd: int, tmp: str, credentials: Path, data: Mapping[str, object], prior_mtime_ns: int, now: datetime
) -> None:
    """Save a sign-in the server already rotated. If that fails, mark the spent token so no process resends it."""
    try:
        _finish_write(fd, tmp, credentials, data)
    except Exception as exc:  # noqa: BLE001 - the refresh token is spent; any failure here needs a new sign-in
        message = f"refresh succeeded but the sign-in could not be saved ({type(exc).__name__}); sign in again"
        try:
            write_atomically(
                backoff_path(credentials),
                {
                    "needs_sign_in": True,
                    "cred_mtime_ns": prior_mtime_ns,
                    "last_attempt_at": now.isoformat(),
                    "last_error": message,
                },
            )
        except Exception as marker_exc:  # noqa: BLE001 - log only the type
            _log.warning("could not mark the spent refresh token (%s)", type(marker_exc).__name__)
        raise SignInError("refused", message) from None


def _current_login_meta(credentials: Path, now: datetime, *, write: bool) -> dict[str, object]:
    mtime_ns = credentials.stat().st_mtime_ns
    meta: dict[str, object] = _read_json(login_meta_path(credentials))
    if not meta.get("issued_at"):
        meta = {"issued_at": now.isoformat(), "estimated": True, "cred_mtime_ns": mtime_ns, "alerted_at": None}
    elif meta.get("cred_mtime_ns") != mtime_ns:
        issued = datetime.fromtimestamp(mtime_ns / 1e9, timezone.utc)
        meta = {"issued_at": issued.isoformat(), "estimated": False, "cred_mtime_ns": mtime_ns, "alerted_at": None}
    else:
        return meta
    if write:
        write_atomically(login_meta_path(credentials), meta)
    return meta


def track_login(source: ClaudeOAuthSource, now: datetime, *, write: bool = True) -> LoginAge | None:
    """Read and keep current the login-age sidecar, under the sign-in lock.

    With no sidecar, the first sighting is recorded and marked estimated. A credential file whose mtime
    is not the one a refresh left was replaced by a sign-in, dated by that mtime. Returns ``None`` when
    there is no sign-in file or the sidecar cannot be read or written. It never changes ``alerted_at``
    except to clear it for a new sign-in, so another meter's once-per-sign-in notice keeps working.
    With ``write`` false it works out the same answer but takes no lock and writes nothing.
    """
    credentials = credentials_path(source.home)
    if not credentials.exists():
        return None
    try:
        if write:
            with sign_in_lock(credentials, _lock_wait_seconds(source.timeout_seconds)):
                meta = _current_login_meta(credentials, now, write=True)
        else:
            meta = _current_login_meta(credentials, now, write=False)
    except (OSError, SignInError):
        return None
    issued_at = _aware(meta.get("issued_at"))
    if issued_at is None:
        return None
    return LoginAge(issued_at=issued_at, estimated=meta.get("estimated") is True)


def _get_usage(token: str, timeout: float, transport: Transport) -> Reply:
    request = urllib.request.Request(  # noqa: S310 - USAGE_URL is an https constant
        USAGE_URL,
        headers={"Authorization": f"Bearer {token}", "anthropic-beta": USAGE_BETA, "User-Agent": USAGE_USER_AGENT},
    )
    return _send(transport, request, timeout)


def _parse_usage(reply: Reply, *, refreshed: bool, warning: str | None) -> Usage:
    if reply.status != 200:
        raise UsageReadError(f"usage read answered HTTP {reply.status}")
    try:
        payload = json.loads(reply.body)
    except ValueError:
        raise UsageReadError("usage read answered something other than JSON") from None
    if not isinstance(payload, dict):
        raise UsageReadError("usage read answered something other than an object")
    return Usage(payload=cast(dict[str, object], payload), refreshed=refreshed, warning=warning)


def _read_usage_dry(source: ClaudeOAuthSource, now: datetime, transport: Transport) -> Usage:
    """Read with the stored access token only: no refresh is sent, no lock is taken, and no file is written."""
    credentials = credentials_path(source.home)
    if not credentials.exists():
        raise SignInError("missing", "no sign-in file")
    _, oauth = _load_credentials(credentials)
    try:
        spent = _save_failed(_read_json(backoff_path(credentials)), credentials.stat().st_mtime_ns)
    except OSError:
        spent = False
    warning = _SAVE_FAILED_MESSAGE if spent else None
    if not _still_valid(oauth, now):
        if spent:
            raise SignInError("refused", _SAVE_FAILED_MESSAGE)
        raise SignInError("dry_run", _DRY_RUN_REFRESH)
    token = cast(str, oauth["accessToken"])
    reply = _get_usage(token, source.timeout_seconds, transport)
    if reply.status == 401:
        retry = access_token(credentials)  # another process may have refreshed meanwhile; its token costs nothing
        if retry == token:
            raise SignInError("dry_run", _DRY_RUN_REJECTED)
        reply = _get_usage(retry, source.timeout_seconds, transport)
        if reply.status == 401:
            raise SignInError("dry_run", _DRY_RUN_REJECTED)
    return _parse_usage(reply, refreshed=False, warning=warning)


def read_usage(
    source: ClaudeOAuthSource, now: datetime, *, transport: Transport = urllib_transport, publish: bool = True
) -> Usage:
    """Refresh if needed, read the usage document, and on a 401 refresh once and read once more, never a loop.

    With ``publish`` false (a dry run) it sends no refresh and writes nothing: it reads with the stored
    access token while that is still valid, and otherwise raises :class:`SignInError` of kind ``dry_run``.
    Raises :class:`SignInError` for a sign-in that cannot be used, :class:`UsageReadError` for any other
    answer than a JSON object with status 200, and ``OSError`` when nothing answered.
    """
    if not publish:
        return _read_usage_dry(source, now, transport)
    refreshed, warning = refresh_if_needed(source, now, transport=transport)
    credentials = credentials_path(source.home)
    token = access_token(credentials)
    reply = _get_usage(token, source.timeout_seconds, transport)
    if reply.status == 401:
        again, warning = refresh_if_needed(source, now, transport=transport, rejected_token=token)
        refreshed = refreshed or again
        retry = access_token(credentials)
        if retry == token:
            raise SignInError("rejected", "the usage read refused the access token and no other token is available")
        reply = _get_usage(retry, source.timeout_seconds, transport)
        if reply.status == 401:
            raise SignInError("rejected", "the usage read refused the refreshed access token; sign in again")
    return _parse_usage(reply, refreshed=refreshed, warning=warning)
