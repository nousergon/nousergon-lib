"""GitHub REST over ``urllib``: https enforcement, a bounded timeout, and transient retry.

The retry loop, backoff and jitter come from :func:`krepis.http_retry.call_with_retry`.
This module adds only the rules that are specific to GitHub's API:

* Every retry below is for ``GET``, ``HEAD``, ``PUT`` and ``DELETE``, which change nothing more when they
  are sent twice. ``POST``, ``PATCH`` and any other method are sent again only when GitHub certainly did
  not apply the first one (RFC 9110, section 9.2.2): after a ``429``, a rate-limit ``403``, a ``404`` of a
  repository that answers, as below, and when no connection was made (refused, or no such host).
* ``429`` and ``5xx`` are retried, honouring ``Retry-After``.
* A ``403`` is retried only on positive evidence of a rate limit: an
  ``x-ratelimit-remaining: 0`` header, a ``Retry-After`` header, or a body that
  says "rate limit". The wait honours ``Retry-After``, else ``x-ratelimit-reset``
  minus now. Any other 403 is a permissions fault and is raised at once, unchanged.
* A ``404`` on a sub-resource of ``/repos/{owner}/{name}`` is retried only while
  the repository itself still answers 200 with the same credentials. During a
  GitHub incident the API can 404 a sub-resource of a repository that exists; a
  404 on the repository itself is a real not-found and is not retried.
* A connection that cannot be made or is dropped before the answer (``URLError``,
  ``ConnectionError`` such as ``RemoteDisconnected``) is retried.
* For ``GET`` and ``HEAD`` also an answer that does not come in time (``TimeoutError``)
  and, in :func:`api_json`, a body that breaks off or stalls. A request that writes is
  not sent again for these: GitHub may have done it.

A redirect to another scheme, host or port is followed without the ``Authorization``
header, so the storage host of an archive or a log never sees the token. One to an
address that is not https is refused.

Every sleep is capped by :data:`MAX_SLEEP`. A failure is never turned into a
success: after the last attempt the error propagates. A persistent rate-limit 403
is raised as :class:`GitHubRateLimitFault`, and a persistent 404 on a sub-resource
of a repository that resolves as :class:`GitHubApiFault`, so the message says the
cause is not the token's scope. Both subclass ``urllib.error.HTTPError``.

Stdlib + ``krepis`` only.
"""

from __future__ import annotations

import functools
import http.client
import io
import json
import logging
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.response
from collections.abc import Callable, Mapping
from datetime import datetime
from email.message import Message
from typing import IO, TypeVar, cast

from krepis.http_retry import call_with_retry

logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"


def github_time(value: object) -> datetime | None:
    """``YYYY-MM-DDTHH:MM:SSZ``, as GitHub writes a time, or nothing."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("not a UTC time")
    return datetime.fromisoformat(f"{value[:-1]}+00:00")

#: Seconds any single attempt may take. ``urlopen`` has no timeout by default, so a
#: stalled connection would never raise and the retry policy would never run.
DEFAULT_TIMEOUT_SECONDS = float(os.environ.get("GH_HTTP_TIMEOUT_SECONDS", "30"))

#: Attempts including the first: 4 means one call plus three retries.
MAX_ATTEMPTS = int(os.environ.get("GH_HTTP_MAX_ATTEMPTS", "4"))

#: Base backoff in seconds; attempt N (from 0) waits ``BACKOFF_BASE * 2**N`` plus jitter.
BACKOFF_BASE = float(os.environ.get("GH_HTTP_BACKOFF_BASE", "1.0"))

#: Ceiling on any single sleep, including one asked for by ``Retry-After`` or a
#: rate-limit reset, so a mistaken header cannot park a job for an hour.
MAX_SLEEP = float(os.environ.get("GH_HTTP_MAX_SLEEP", "30"))

_SERVER_FAULTS = frozenset({500, 502, 503, 504})

#: The methods whose repeat changes nothing more, so GitHub may already have done the first one.
_IDEMPOTENT = frozenset({"GET", "HEAD", "PUT", "DELETE"})

_REPO_SUBRESOURCE = re.compile(r"^https://api\.github\.com/repos/([^/]+)/([^/]+)/.+")

#: Bytes of a 403 body read when looking for "rate limit".
_BODY_PEEK_BYTES = 65536

_Headers = Mapping[str, str] | Message

_T = TypeVar("_T")


class GitHubApiFault(urllib.error.HTTPError):
    """A persistent 404 on a sub-resource of a repository that itself resolves."""


class GitHubRateLimitFault(GitHubApiFault):
    """A persistent 403 that carried rate-limit evidence."""


def _header(headers: _Headers | None, name: str) -> str | None:
    """Case-insensitive header read over an ``HTTPMessage`` or a plain dict."""
    if not headers:
        return None
    value = headers.get(name)
    if value is not None:
        return value
    lowered = name.lower()
    for key in headers:
        if key.lower() == lowered:
            return headers[key]
    return None


def _read_body_and_restore(exc: urllib.error.HTTPError) -> str:
    """Read an error body, then leave ``exc`` readable for whoever catches it.

    A body that cannot be read counts as empty: no evidence, never a retry trigger.
    """
    try:
        raw = exc.read(_BODY_PEEK_BYTES) or b""
    except Exception:  # noqa: BLE001 - an unreadable or closed body is "no evidence"
        return ""
    buf = io.BytesIO(raw)
    # The tempfile wrapper caches read/readline on the instance, so rebind them too.
    exc.fp = buf
    for name in ("read", "readline", "readlines"):
        setattr(exc, name, getattr(buf, name))
    return raw.decode("utf-8", errors="replace")


def _is_rate_limit_403(exc: urllib.error.HTTPError) -> bool:
    """True only on positive evidence that a 403 is a rate limit."""
    if exc.code != 403:
        return False
    if _header(exc.headers, "x-ratelimit-remaining") == "0":
        return True
    if _header(exc.headers, "retry-after") is not None:
        return True
    return "rate limit" in _read_body_and_restore(exc).lower()


def _retry_after_seconds(exc: BaseException) -> float | None:
    """Server wait hint: ``Retry-After``, else (rate-limit 403) reset minus now plus 1s."""
    if not isinstance(exc, urllib.error.HTTPError):
        return None
    retry_after = _header(exc.headers, "retry-after")
    if retry_after:
        try:
            return float(retry_after)
        except ValueError:
            return None
    reset = _header(exc.headers, "x-ratelimit-reset") if exc.code == 403 else None
    if reset:
        try:
            return max(float(reset) - time.time(), 0.0) + 1.0
        except ValueError:
            return None
    return None


def _origin(url: str) -> tuple[str, str | None, int]:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or 443


class _Redirects(urllib.request.HTTPRedirectHandler):
    """The standard redirects, without the sign-in on another host and never away from https."""

    def http_error_302(self, req: urllib.request.Request, fp: IO[bytes], code: int, msg: str,
                       headers: http.client.HTTPMessage) -> urllib.response.addinfourl | None:
        to = _header(headers, "location") or _header(headers, "uri") or ""
        try:
            https = _origin(urllib.parse.urljoin(req.full_url, to))[0] == "https"
        except ValueError:  # no address at all, and the error's text would quote it
            https = False
        if not https:
            # Refused before the standard handler, whose own refusal names the new address: it can carry a signature.
            raise urllib.error.HTTPError(req.full_url, code, "refusing a redirect to a non-https URL", headers, fp)
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req: urllib.request.Request, fp: IO[bytes], code: int, msg: str,
                         headers: http.client.HTTPMessage, newurl: str) -> urllib.request.Request | None:
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and _origin(newurl) != _origin(req.full_url):
            new.remove_header("Authorization")
        return new


@functools.cache
def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_Redirects)


_URLOPEN = urllib.request.urlopen


def _open(req: str | urllib.request.Request, timeout: float) -> http.client.HTTPResponse:
    """One request with our redirects. Tests, here and in other repositories, replace
    ``urllib.request.urlopen``, so a replaced one is called instead."""
    send = _opener().open if urllib.request.urlopen is _URLOPEN else urllib.request.urlopen
    return cast(http.client.HTTPResponse, send(req, timeout=timeout))  # noqa: S310 - callers pass https only


def _repo_root_of(url: str) -> str | None:
    m = _REPO_SUBRESOURCE.match(url)
    return f"{GITHUB_API}/repos/{m.group(1)}/{m.group(2)}" if m else None


def _repo_root_resolves(url: str, req: urllib.request.Request) -> bool:
    """True when the parent ``/repos/{owner}/{name}`` answers 2xx with the same headers."""
    root = _repo_root_of(url)
    if root is None:
        return False
    # S310: root is rebuilt from the literal https GITHUB_API prefix.
    probe = urllib.request.Request(root, method="GET", headers=dict(req.headers))  # noqa: S310
    try:
        with _open(probe, 15) as resp:
            return 200 <= resp.status < 300
    except Exception:  # noqa: BLE001 - a failed probe means "cannot establish"
        return False


def _sharpen(exc: urllib.error.HTTPError, url: str, req: str | urllib.request.Request,
             attempts: int) -> urllib.error.HTTPError:
    """Name the cause of a persistent rate-limit 403 or sub-resource 404; else return ``exc``."""
    if _is_rate_limit_403(exc):
        return GitHubRateLimitFault(
            url, exc.code,
            f"GitHub returned 403 for {url} after {attempts} attempt(s) with rate-limit "
            "evidence (x-ratelimit-remaining: 0, Retry-After, or a 'rate limit' body). "
            "This is RATE LIMITING, NOT a permissions fault: do not widen the token's "
            "scope; reduce request volume or retry later.",
            exc.headers, exc.fp)
    if exc.code != 404 or not isinstance(req, urllib.request.Request):
        return exc
    root = _repo_root_of(url)
    if root is None or not _repo_root_resolves(url, req):
        return exc
    return GitHubApiFault(
        url, exc.code,
        f"GitHub returned 404 for {url} after {attempts} attempt(s), but {root} "
        "resolved with the same credentials. This is a GitHub API fault, NOT a "
        "permissions fault: do not start by widening the token's scope.",
        exc.headers, exc.fp)


def safe_urlopen(req: str | urllib.request.Request, *, timeout: float | None = None,
                 absent_ok: bool = False) -> http.client.HTTPResponse:
    """``urlopen`` with https enforcement, a default timeout, and GitHub transient retry.

    ``timeout`` defaults to :data:`DEFAULT_TIMEOUT_SECONDS`. ``absent_ok=True`` is
    for existence checks: a 404 is the answer, so it is raised at once, without the
    repository probe or retries. 5xx and rate limits are still retried, 5xx only for
    the methods the module's docstring names.
    The body is the caller's to read, and a failure there is not retried.
    """
    return _call(req, lambda resp: resp, timeout=timeout, absent_ok=absent_ok)


def _call(req: str | urllib.request.Request, read: Callable[[http.client.HTTPResponse], _T], *,
          timeout: float | None = None, absent_ok: bool = False) -> _T:
    """Open ``req`` and ``read`` its answer, as one step of the one retry loop."""
    url = req.full_url if isinstance(req, urllib.request.Request) else req
    if not url.startswith("https://"):
        raise ValueError(f"refusing non-https URL: {url!r}")
    bound = DEFAULT_TIMEOUT_SECONDS if timeout is None else timeout
    method = req.get_method() if isinstance(req, urllib.request.Request) else "GET"
    only_reads = method in ("GET", "HEAD")
    attempts = 0
    answered = False

    def _once() -> _T:
        nonlocal attempts, answered
        attempts += 1
        answered = False
        resp = _open(req, bound)
        answered = True
        return read(resp)

    def _retryable(exc: BaseException) -> bool:
        if isinstance(exc, urllib.error.HTTPError):
            if exc.code == 429:
                return True
            if exc.code in _SERVER_FAULTS:
                return method in _IDEMPOTENT
            if exc.code == 404:
                return (not absent_ok and isinstance(req, urllib.request.Request)
                        and _repo_root_resolves(url, req))
            return _is_rate_limit_403(exc)
        if method not in _IDEMPOTENT:
            return (isinstance(exc, urllib.error.URLError)
                    and isinstance(exc.reason, (ConnectionRefusedError, socket.gaierror)))
        if only_reads and isinstance(exc, (TimeoutError, http.client.IncompleteRead)):
            return True
        return (only_reads or not answered) and isinstance(exc, (urllib.error.URLError, ConnectionError))

    try:
        return call_with_retry(
            _once, is_retryable=_retryable, retry_after=_retry_after_seconds,
            max_attempts=MAX_ATTEMPTS, backoff_base=BACKOFF_BASE, backoff_cap=MAX_SLEEP,
            label=f"github {url}", logger=logger,
            # Looked up per call so tests can patch ``time.sleep``.
            sleep=lambda seconds: time.sleep(seconds),
        )
    except urllib.error.HTTPError as exc:
        if absent_ok and exc.code == 404:
            raise
        raise _sharpen(exc, url, req, attempts) from None


def api_request(method: str, path: str, token: str,
                body: Mapping[str, object] | None = None) -> urllib.request.Request:
    """A GitHub REST request with the fleet's headers, to open with :func:`safe_urlopen`.

    ``path`` is an API path (``/repos/o/r``) or an absolute https URL such as a
    pagination ``Link``. For a caller that needs the status code, which
    :func:`api_json` does not return.
    """
    url = path if path.startswith("https://") else GITHUB_API + path
    data = None if body is None else json.dumps(body).encode()
    return urllib.request.Request(  # noqa: S310 - opened by safe_urlopen, which checks the scheme
        url, data=data, method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "nousergon-lib-github-http",
        })


def api_json(method: str, path: str, token: str,
             body: Mapping[str, object] | None = None) -> tuple[object, str]:
    """One GitHub REST call, retried as by :func:`safe_urlopen` until the whole body is read.

    ``path`` is as for :func:`api_request`. Returns ``(decoded JSON or None, Link header or "")``.
    """
    def _whole(resp: http.client.HTTPResponse) -> tuple[bytes, str]:
        with resp:
            return resp.read(), resp.headers.get("Link") or ""

    raw, link = _call(api_request(method, path, token, body), _whole)
    return (json.loads(raw.decode()) if raw else None), link
