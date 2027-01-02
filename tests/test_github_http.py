"""GitHub-specific retry rules in ``nousergon_lib.github_http``.

The generic loop, backoff and jitter belong to ``krepis.http_retry`` and are tested
there. These tests hold only what this module adds. No network: ``urlopen`` and the
sleep are stubbed.
"""

from __future__ import annotations

import http.client
import io
import socket
import traceback
import urllib.error
import urllib.request
import urllib.response
from email.message import Message

import pytest

from nousergon_lib import github_http as gh

_URL = "https://api.github.com/repos/o/r/pulls/1/files"
_ROOT = "https://api.github.com/repos/o/r"


def _req(url: str = _URL, method: str = "GET") -> urllib.request.Request:
    return urllib.request.Request(url, headers={"Authorization": "Bearer x"}, method=method)  # noqa: S310


def _http_error(code: int, url: str = _URL, headers: dict[str, str] | None = None,
                body: bytes = b"") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, "boom", headers or {}, io.BytesIO(body))


class _Resp:
    status = 200

    def __init__(self, body: bytes | BaseException = b"{}", headers: dict[str, str] | None = None) -> None:
        self._body = body
        self.headers = headers or {}

    def read(self) -> bytes:
        if isinstance(self._body, BaseException):
            raise self._body
        return self._body

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *a: object) -> bool:
        return False


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    out: list[float] = []
    monkeypatch.setattr(gh.time, "sleep", out.append)
    return out


def _urlopen_raising(monkeypatch: pytest.MonkeyPatch, errors: list[BaseException],
                     root_ok: bool = False) -> list[str]:
    """``urlopen`` raising each of ``errors`` in turn, then succeeding."""
    calls: list[str] = []

    def fake(req: urllib.request.Request | str, **kwargs: object) -> _Resp:
        url = req.full_url if isinstance(req, urllib.request.Request) else req
        if url == _ROOT and root_ok:
            return _Resp()
        calls.append(url)
        if len(calls) <= len(errors):
            raise errors[len(calls) - 1]
        return _Resp()

    monkeypatch.setattr(gh.urllib.request, "urlopen", fake)
    return calls


def test_a_stalled_connection_cannot_hang_a_caller_that_passes_no_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def fake(req: object, **kwargs: object) -> str:
        seen.update(kwargs)
        return "response"

    monkeypatch.setattr(gh.urllib.request, "urlopen", fake)
    gh.safe_urlopen("https://api.github.com/rate_limit")
    assert seen["timeout"] == gh.DEFAULT_TIMEOUT_SECONDS


def test_a_non_https_url_is_refused() -> None:
    with pytest.raises(ValueError, match="refusing non-https"):
        gh.safe_urlopen("http://api.github.com/repos/a/b")


def test_a_transient_5xx_or_dropped_connection_does_not_fail_the_call(
        monkeypatch: pytest.MonkeyPatch, slept: list[float]) -> None:
    # RemoteDisconnected is a ConnectionError, not a URLError: urllib does not wrap it.
    calls = _urlopen_raising(monkeypatch, [_http_error(503), http.client.RemoteDisconnected("closed")])
    with gh.safe_urlopen(_req()) as resp:
        assert resp.status == 200
    assert len(calls) == 3


def test_a_persistent_dropped_connection_is_raised_after_the_last_attempt(
        monkeypatch: pytest.MonkeyPatch, slept: list[float]) -> None:
    calls = _urlopen_raising(monkeypatch, [http.client.RemoteDisconnected("closed")] * gh.MAX_ATTEMPTS)
    with pytest.raises(http.client.RemoteDisconnected):
        gh.safe_urlopen(_req())
    assert len(calls) == gh.MAX_ATTEMPTS


def test_a_subresource_404_during_a_github_incident_is_retried(
        monkeypatch: pytest.MonkeyPatch, slept: list[float]) -> None:
    calls = _urlopen_raising(monkeypatch, [_http_error(404)], root_ok=True)
    with gh.safe_urlopen(_req()) as resp:
        assert resp.status == 200
    assert len(calls) == 2


def test_a_persistent_subresource_404_is_not_reported_as_a_permissions_fault(
        monkeypatch: pytest.MonkeyPatch, slept: list[float]) -> None:
    _urlopen_raising(monkeypatch, [_http_error(404)] * gh.MAX_ATTEMPTS, root_ok=True)
    with pytest.raises(gh.GitHubApiFault) as excinfo:
        gh.safe_urlopen(_req())
    assert excinfo.value.code == 404
    assert "NOT a permissions fault" in str(excinfo.value)


def test_a_real_not_found_is_neither_retried_nor_relabelled(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _urlopen_raising(monkeypatch, [_http_error(404, url=_ROOT)] * gh.MAX_ATTEMPTS)
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        gh.safe_urlopen(_req(_ROOT))
    assert len(calls) == 1
    assert not isinstance(excinfo.value, gh.GitHubApiFault)


def test_an_existence_check_404_is_answered_at_once_without_probe_or_retry(
        monkeypatch: pytest.MonkeyPatch, slept: list[float]) -> None:
    calls = _urlopen_raising(monkeypatch, [_http_error(404)], root_ok=True)
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        gh.safe_urlopen(_req(), absent_ok=True)
    assert calls == [_URL]
    assert not isinstance(excinfo.value, gh.GitHubApiFault)
    calls = _urlopen_raising(monkeypatch, [_http_error(503)])
    with gh.safe_urlopen(_req(), absent_ok=True):
        pass
    assert len(calls) == 2


def test_a_permissions_403_is_raised_at_once_with_its_body_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    err = _http_error(403, body=b'{"message": "Resource not accessible by integration"}')
    calls = _urlopen_raising(monkeypatch, [err] * gh.MAX_ATTEMPTS)
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        gh.safe_urlopen(_req())
    assert len(calls) == 1
    assert excinfo.value is err
    assert b"Resource not accessible" in excinfo.value.read()


@pytest.mark.parametrize(("headers", "body"), [
    ({"x-ratelimit-remaining": "0"}, b""),
    ({"Retry-After": "7"}, b""),
    ({}, b'{"message": "You have exceeded a secondary rate limit."}'),
])
def test_a_rate_limit_403_is_retried_not_raised_as_a_permissions_fault(
        monkeypatch: pytest.MonkeyPatch, slept: list[float], headers: dict[str, str], body: bytes) -> None:
    calls = _urlopen_raising(monkeypatch, [_http_error(403, headers=headers, body=body)])
    with gh.safe_urlopen(_req()) as resp:
        assert resp.status == 200
    assert len(calls) == 2


def test_a_rate_limit_wait_honours_reset_and_retry_after_but_is_capped(
        monkeypatch: pytest.MonkeyPatch, slept: list[float]) -> None:
    monkeypatch.setattr(gh.time, "time", lambda: 1000.0)
    _urlopen_raising(monkeypatch, [
        _http_error(403, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1010"}),
        _http_error(403, headers={"Retry-After": "7"}),
        _http_error(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "999999"}),
    ])
    with gh.safe_urlopen(_req()):
        pass
    # krepis adds up to BACKOFF_BASE of jitter on top of the server's hint.
    assert 11.0 <= slept[0] <= 11.0 + gh.BACKOFF_BASE
    assert 7.0 <= slept[1] <= 7.0 + gh.BACKOFF_BASE
    assert slept[2] == gh.MAX_SLEEP


def test_an_exhausted_rate_limit_is_named_as_rate_limiting(
        monkeypatch: pytest.MonkeyPatch, slept: list[float]) -> None:
    calls = _urlopen_raising(monkeypatch, [_http_error(403, headers={"x-ratelimit-remaining": "0"})] * 9)
    with pytest.raises(gh.GitHubRateLimitFault) as excinfo:
        gh.safe_urlopen(_req())
    assert len(calls) == gh.MAX_ATTEMPTS
    assert excinfo.value.code == 403
    assert "RATE LIMITING, NOT a permissions fault" in str(excinfo.value)


def test_api_json_returns_the_body_and_the_pagination_link(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[urllib.request.Request] = []

    def fake(req: urllib.request.Request, **kwargs: object) -> _Resp:
        seen.append(req)
        return _Resp(b'{"a": 1}', {"Link": '<https://api.github.com/x?page=2>; rel="next"'})

    monkeypatch.setattr(gh.urllib.request, "urlopen", fake)
    data, link = gh.api_json("POST", "/graphql", "tok", {"query": "q"})
    assert data == {"a": 1}
    assert 'rel="next"' in link
    assert seen[0].full_url == "https://api.github.com/graphql"
    assert seen[0].get_method() == "POST"
    assert seen[0].data == b'{"query": "q"}'


_BREAKS = [http.client.IncompleteRead(b'{"a"', 4), TimeoutError("timed out"), ConnectionResetError("reset")]


def _bodies(monkeypatch: pytest.MonkeyPatch, bodies: list[bytes | BaseException]) -> list[str]:
    """``urlopen`` answering with each of ``bodies`` in turn; an error is raised when its body is read."""
    calls: list[str] = []

    def fake(req: urllib.request.Request, **kwargs: object) -> _Resp:
        calls.append(req.get_method())
        return _Resp(bodies[len(calls) - 1])

    monkeypatch.setattr(gh.urllib.request, "urlopen", fake)
    return calls


def test_an_answer_that_comes_too_late_once_does_not_fail_the_call(
        monkeypatch: pytest.MonkeyPatch, slept: list[float]) -> None:
    calls = _urlopen_raising(monkeypatch, [TimeoutError("timed out")])
    with gh.safe_urlopen(_req()) as resp:
        assert resp.status == 200
    assert len(calls) == 2


@pytest.mark.parametrize("broken", _BREAKS, ids=lambda exc: type(exc).__name__)
def test_a_body_that_breaks_off_once_does_not_fail_the_call(
        monkeypatch: pytest.MonkeyPatch, slept: list[float], broken: BaseException) -> None:
    calls = _bodies(monkeypatch, [broken, b'{"a": 1}'])
    assert gh.api_json("GET", "/repos/o/r", "tok")[0] == {"a": 1}
    assert len(calls) == 2


def test_late_answers_and_broken_bodies_share_one_limit_and_end_in_the_error(
        monkeypatch: pytest.MonkeyPatch, slept: list[float]) -> None:
    calls = _urlopen_raising(monkeypatch, [TimeoutError("timed out")] * gh.MAX_ATTEMPTS * 2)
    with pytest.raises(TimeoutError):
        gh.api_json("GET", "/repos/o/r", "tok")
    assert len(calls) == gh.MAX_ATTEMPTS
    calls = _bodies(monkeypatch, [_BREAKS[0]] * gh.MAX_ATTEMPTS * 2)
    with pytest.raises(http.client.IncompleteRead):
        gh.api_json("GET", "/repos/o/r", "tok")
    assert len(calls) == gh.MAX_ATTEMPTS


@pytest.mark.parametrize("broken", _BREAKS, ids=lambda exc: type(exc).__name__)
def test_a_write_that_github_may_have_done_is_not_sent_again(
        monkeypatch: pytest.MonkeyPatch, slept: list[float], broken: BaseException) -> None:
    calls = _bodies(monkeypatch, [broken, b"{}"])
    with pytest.raises(type(broken)):
        gh.api_json("POST", "/repos/o/r/issues", "tok", {})
    assert calls == ["POST"]
    late = _urlopen_raising(monkeypatch, [TimeoutError("timed out")])
    with pytest.raises(TimeoutError):
        gh.api_json("POST", "/repos/o/r/issues", "tok", {})
    assert len(late) == 1


def test_a_whole_body_that_is_not_json_is_not_asked_for_again(
        monkeypatch: pytest.MonkeyPatch, slept: list[float]) -> None:
    calls = _bodies(monkeypatch, [b"<html>", b"{}"])
    with pytest.raises(ValueError, match="Expecting value"):
        gh.api_json("GET", "/repos/o/r", "tok")
    assert len(calls) == 1


@pytest.mark.parametrize(("method", "requests"), [
    ("GET", 2), ("HEAD", 2), ("PUT", 2), ("DELETE", 2), ("POST", 1), ("PATCH", 1), ("MERGE", 1)])
def test_a_502_repeats_only_a_request_that_is_safe_to_send_twice(
        monkeypatch: pytest.MonkeyPatch, slept: list[float], method: str, requests: int) -> None:
    """GitHub may have opened the issue before its answer was lost; a repeat opens a second one."""
    calls = _urlopen_raising(monkeypatch, [_http_error(502)])
    if requests == 1:
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            gh.safe_urlopen(_req(method=method))
        assert excinfo.value.code == 502
    else:
        gh.safe_urlopen(_req(method=method))
    assert len(calls) == requests


@pytest.mark.parametrize("lost", [
    http.client.RemoteDisconnected("closed"), urllib.error.URLError(ConnectionResetError("reset")),
    urllib.error.URLError(TimeoutError("timed out"))], ids=["closed", "reset", "timed-out"])
@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_a_write_whose_connection_was_lost_is_not_sent_twice(
        monkeypatch: pytest.MonkeyPatch, slept: list[float], method: str, lost: Exception) -> None:
    calls = _urlopen_raising(monkeypatch, [lost])
    with pytest.raises(type(lost)):
        gh.safe_urlopen(_req(method=method))
    assert len(calls) == 1


@pytest.mark.parametrize("refused", [
    _http_error(429), _http_error(403, headers={"Retry-After": "1"}), _http_error(404),
    urllib.error.URLError(ConnectionRefusedError("refused")), urllib.error.URLError(socket.gaierror("no host")),
], ids=["429", "rate-limit-403", "404-of-a-repository-that-answers", "refused", "no-such-host"])
@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_a_write_that_github_certainly_did_not_do_is_sent_again(
        monkeypatch: pytest.MonkeyPatch, slept: list[float], method: str, refused: Exception) -> None:
    calls = _urlopen_raising(monkeypatch, [refused], root_ok=True)
    with gh.safe_urlopen(_req(method=method)) as resp:
        assert resp.status == 200
    assert len(calls) == 2


def _redirected(monkeypatch: pytest.MonkeyPatch, to: str, first: int = 1, code: int = 302) -> list[tuple[str, str | None]]:
    """The real opener over a network that redirects the first ``first`` requests for ``_URL`` to ``to``."""
    seen: list[tuple[str, str | None]] = []

    def https_open(_self: object, req: urllib.request.Request) -> urllib.response.addinfourl:
        seen.append((req.full_url, req.get_header("Authorization")))
        headers = Message()
        status = 200
        if req.full_url == _URL:
            headers["Location"], status = to, code
        elif len(seen) <= 2 * first - 2:
            status = 502
        answer = urllib.response.addinfourl(io.BytesIO(b"{}"), headers, req.full_url, status)
        answer.msg = "answer"  # type: ignore[attr-defined]
        return answer

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", https_open)
    return seen


@pytest.mark.parametrize(("to", "token"), [
    ("https://storage.example.com/a.zip", None),
    ("https://api.github.com.example.com/a.zip", None),
    ("https://api.github.com:8443/a.zip", None),
    ("https://api.github.com/repositories/1/pulls/1/files", "Bearer x"),
    ("https://API.github.com:443/repositories/1", "Bearer x"),
    ("/repositories/1", "Bearer x"),
])
def test_a_redirect_to_another_host_does_not_get_the_token(
        monkeypatch: pytest.MonkeyPatch, to: str, token: str | None) -> None:
    seen = _redirected(monkeypatch, to)
    with gh.safe_urlopen(_req()) as resp:
        assert resp.status == 200
    assert seen[0] == (_URL, "Bearer x")
    assert [auth for _, auth in seen[1:]] == [token]


def test_a_repeat_after_a_redirect_starts_again_with_the_token(
        monkeypatch: pytest.MonkeyPatch, slept: list[float]) -> None:
    storage = "https://storage.example.com/a.zip"
    seen = _redirected(monkeypatch, storage, first=2)
    with gh.safe_urlopen(_req()):
        pass
    assert seen == [(_URL, "Bearer x"), (storage, None)] * 2


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("to", [
    "http://api.github.com/a.zip?signature=invented",
    "ftp://api.github.com/a.zip?signature=invented",
    "file:///a.zip?signature=invented",
    "other:a.zip?signature=invented",
    "https://[invented",
    "https://api.github.com:invented/a.zip",
])
def test_a_redirect_away_from_https_is_refused_without_naming_the_address(
        monkeypatch: pytest.MonkeyPatch, to: str, code: int) -> None:
    seen = _redirected(monkeypatch, to, code=code)
    with pytest.raises(urllib.error.HTTPError, match="refusing a redirect") as excinfo:
        gh.safe_urlopen(_req())
    assert "invented" not in "".join(traceback.format_exception(excinfo.value))
    assert excinfo.value.url == _URL
    assert len(seen) == 1
