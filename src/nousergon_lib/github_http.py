"""Bounded HTTPS requests and GitHub REST error handling."""

from __future__ import annotations

import io
import json
import math
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from datetime import timezone
from email.message import Message
from email.utils import parsedate_to_datetime
from http.client import HTTPResponse
from typing import cast

from krepis.http_retry import DEFAULT_TRANSIENT_STATUS, call_with_retry

DEFAULT_TIMEOUT_SECONDS = float(os.environ.get("GH_HTTP_TIMEOUT_SECONDS", "30"))
MAX_ATTEMPTS = int(os.environ.get("GH_HTTP_MAX_ATTEMPTS", "4"))
BACKOFF_BASE = float(os.environ.get("GH_HTTP_BACKOFF_BASE", "1.0"))
MAX_SLEEP = float(os.environ.get("GH_HTTP_MAX_SLEEP", "30"))

_REPO_SUBRESOURCE = re.compile(r"^(https://api\.github\.com/repos/[^/?#]+/[^/?#]+)/.+")
_BODY_PEEK_BYTES = 65536


class GitHubApiFault(urllib.error.HTTPError):
    """A GitHub subresource returned 404 while its parent repository resolved."""


class GitHubRateLimitFault(GitHubApiFault):
    """GitHub returned a rate-limited 403 on the final attempt."""


def _header(headers: Message | None, name: str) -> str | None:
    if headers:
        for key, value in headers.items():
            if key.lower() == name:
                return value
    return None


def _is_rate_limit_403(exc: urllib.error.HTTPError) -> bool:
    if _header(exc.headers, "x-ratelimit-remaining") == "0":
        return True
    if _header(exc.headers, "retry-after") is not None:
        return True
    try:
        raw = exc.read(_BODY_PEEK_BYTES) or b""
    except Exception:  # An unreadable body supplies no rate-limit evidence.
        return False
    # Keep the inspected body readable for callers that catch the HTTPError.
    exc.close()
    buf = io.BytesIO(raw)
    exc.fp = buf
    for name in ("read", "readline", "readlines"):
        setattr(exc, name, getattr(buf, name))
    return "rate limit" in raw.decode("utf-8", errors="replace").lower()


def _wait_hint(exc: urllib.error.HTTPError) -> float | None:
    retry_after = _header(exc.headers, "retry-after")
    if retry_after:
        try:
            seconds = float(retry_after)
        except ValueError:
            try:
                date = parsedate_to_datetime(retry_after)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                seconds = date.timestamp() - time.time()
            except (ValueError, OverflowError, OSError):
                seconds = math.nan
        if math.isfinite(seconds):
            return max(0.0, seconds)
    if exc.code in (403, 429):
        reset = _header(exc.headers, "x-ratelimit-reset")
        if reset:
            try:
                seconds = float(reset) - time.time()
            except ValueError:
                return None
            if math.isfinite(seconds):
                return max(0.0, seconds) + 1.0
    return None


def _resolving_repo_root(url: str, req: urllib.request.Request) -> str | None:
    """Probe the parent repository with the same credentials."""
    match = _REPO_SUBRESOURCE.match(url)
    if not match:
        return None
    root = match[1]
    probe = urllib.request.Request(root, headers=dict(req.headers), method="GET")  # noqa: S310 - HTTPS by construction
    try:
        with urllib.request.urlopen(probe, timeout=15) as resp:  # noqa: S310 - HTTPS by construction
            return root if 200 <= resp.status < 300 else None
    except urllib.error.HTTPError as exc:
        exc.close()
        return None
    except Exception:  # A failed probe cannot establish that the parent is accessible.
        return None


def safe_urlopen(
    req: str | urllib.request.Request,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    absent_ok: bool = False,
    data: bytes | None = None,
    context: ssl.SSLContext | None = None,
) -> HTTPResponse:
    """Open an HTTPS URL with a bounded timeout per attempt.

    Retry transient statuses, connection failures, 403s with positive rate-limit
    evidence, and subresource 404s whose parent repository resolves. With
    `absent_ok=True`, a 404 is immediately returned as the original HTTPError.
    """
    url = req.full_url if isinstance(req, urllib.request.Request) else req
    if not url.startswith("https://"):
        raise ValueError(f"refusing non-https URL: {url!r}")

    attempts = 0
    rate_limited = False
    repo_root = None
    server_wait = None

    def open_request() -> HTTPResponse:
        nonlocal attempts
        attempts += 1
        return cast(
            HTTPResponse,
            urllib.request.urlopen(  # noqa: S310 - scheme validated
                req,
                data=data,
                timeout=timeout,
                context=context,
            ),
        )

    def is_retryable(exc: BaseException) -> bool:
        nonlocal rate_limited, repo_root
        rate_limited = False
        repo_root = None
        if not isinstance(exc, urllib.error.HTTPError):
            return isinstance(exc, (urllib.error.URLError, ConnectionError))
        if exc.code == 403:
            rate_limited = _is_rate_limit_403(exc)
            return rate_limited
        if exc.code == 404 and not absent_ok and isinstance(req, urllib.request.Request):
            repo_root = _resolving_repo_root(url, req)
            return repo_root is not None
        return exc.code in DEFAULT_TRANSIENT_STATUS

    def retry_after(exc: BaseException) -> float | None:
        nonlocal server_wait
        server_wait = None
        if isinstance(exc, urllib.error.HTTPError):
            server_wait = _wait_hint(exc)
            exc.close()
        return server_wait

    def sleep(delay: float) -> None:
        # Apply jitter only to client-selected backoff. Keep server waits exact.
        time.sleep(delay if server_wait is None else min(server_wait, MAX_SLEEP))

    try:
        return call_with_retry(
            open_request,
            is_retryable=is_retryable,
            max_attempts=MAX_ATTEMPTS,
            backoff_base=BACKOFF_BASE,
            backoff_cap=MAX_SLEEP,
            retry_after=retry_after,
            label="GitHub HTTPS request",
            sleep=sleep,
        )
    except urllib.error.HTTPError as exc:
        if rate_limited:
            raise GitHubRateLimitFault(
                url,
                exc.code,
                f"GitHub rate-limited this request after {attempts} attempts. "
                "Reduce request volume or retry after the rate limit resets.",
                exc.headers,
                exc.fp,
            ) from None
        if repo_root is not None:
            raise GitHubApiFault(
                url,
                exc.code,
                f"GitHub returned 404 after {attempts} attempts, but {repo_root} resolved with the same credentials.",
                exc.headers,
                exc.fp,
            ) from None
        raise


def api_json(
    method: str,
    path: str,
    token: str,
    body: dict[str, object] | None = None,
) -> tuple[object, str]:
    """Return decoded JSON (or None) and the Link header for a GitHub REST call."""
    url = path if path.startswith("https://") else "https://api.github.com" + path
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(  # noqa: S310 - HTTPS checked by safe_urlopen
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "github-http",
        },
    )
    with safe_urlopen(req) as resp:
        raw = resp.read()
        link = resp.headers.get("Link", "")
    return (json.loads(raw) if raw else None), str(link)
