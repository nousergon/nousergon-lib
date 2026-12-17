"""Regression tests for unbounded requests and GitHub-specific retry decisions."""

import io
import urllib.error
import urllib.request
from contextlib import nullcontext
from email.message import Message
from http.client import BadStatusLine, IncompleteRead
from types import SimpleNamespace

import pytest

from nousergon_lib import github_http

_URL = "https://api.github.com/repos/example/repo/pulls"


def _error(status, headers=None, body=b""):
    message = Message()
    for name, value in (headers or {}).items():
        message[name] = value
    return urllib.error.HTTPError(_URL, status, "GitHub error", message, io.BytesIO(body))


@pytest.fixture
def transport(monkeypatch):
    calls = []
    outcomes = []
    sleeps = []

    def urlopen(req, *, timeout, **kwargs):
        url = req.full_url if isinstance(req, urllib.request.Request) else req
        calls.append((url, timeout))
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(github_http, "MAX_ATTEMPTS", 2)
    monkeypatch.setattr(github_http.time, "sleep", sleeps.append)
    return SimpleNamespace(calls=calls, outcomes=outcomes, sleeps=sleeps)


def test_omitting_timeout_does_not_leave_the_connection_unbounded(transport):
    transport.outcomes.extend([object(), object()])
    github_http.safe_urlopen(_URL)
    github_http.safe_urlopen(_URL, timeout=7)
    timeout = transport.calls[0][1]
    assert 0 < timeout < float("inf")
    assert timeout == github_http.DEFAULT_TIMEOUT_SECONDS
    assert transport.calls[1][1] == 7


def test_non_https_request_is_rejected_before_opening_connection(transport):
    with pytest.raises(ValueError, match="non-https"):
        github_http.safe_urlopen("http://example.invalid")
    assert transport.calls == []


def test_permission_403_never_retries_and_remains_readable(transport):
    error = _error(403, body=b"Resource not accessible")
    transport.outcomes.append(error)
    with pytest.raises(urllib.error.HTTPError) as caught:
        github_http.safe_urlopen(_URL)
    assert caught.value is error
    assert caught.value.read() == b"Resource not accessible"
    assert transport.sleeps == []


def test_unreadable_permission_response_keeps_the_original_403(transport):
    def failed_read(size):
        raise IncompleteRead(b"")

    error = _error(403)
    error.read = failed_read
    transport.outcomes.append(error)
    with pytest.raises(urllib.error.HTTPError) as caught:
        github_http.safe_urlopen(_URL)
    assert caught.value is error
    assert transport.sleeps == []


@pytest.mark.parametrize(
    ("headers", "body"),
    [
        ({"Retry-After": "600"}, b""),
        ({"X-RateLimit-Remaining": "0", "x-ratelimit-reset": "1600"}, b""),
        ({"Retry-After": "Thu, 01 Jan 1970 00:26:40 GMT"}, b""),
        ({"x-ratelimit-reset": "1600"}, b"Secondary rate limit"),
    ],
)
def test_rate_limited_403_uses_capped_server_wait(transport, monkeypatch, headers, body):
    monkeypatch.setattr(github_http.time, "time", lambda: 1000)
    monkeypatch.setattr(github_http, "MAX_SLEEP", 30)
    transport.outcomes.extend([_error(403, headers, body), _error(403, body=b"Rate limit exceeded")])
    with pytest.raises(github_http.GitHubRateLimitFault, match="rate-limited") as caught:
        github_http.safe_urlopen(_URL)
    assert caught.value.read() == b"Rate limit exceeded"
    assert transport.sleeps == [30]


@pytest.mark.parametrize(
    ("headers", "wait"),
    [
        ({"Retry-After": "7", "x-ratelimit-reset": "1010"}, 7),
        ({"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1010"}, 11),
    ],
)
def test_rate_limit_retry_uses_exact_server_wait(transport, monkeypatch, headers, wait):
    monkeypatch.setattr(github_http.time, "time", lambda: 1000)
    transport.outcomes.extend([_error(403, headers), object()])
    github_http.safe_urlopen(_URL)
    assert transport.sleeps == [wait]


@pytest.mark.parametrize(
    ("absent_ok", "probe_error"),
    [(True, None), (False, _error(404)), (False, BadStatusLine("malformed response"))],
)
def test_absent_resource_stops_without_retry(transport, absent_ok, probe_error):
    error = _error(404)
    transport.outcomes.extend([error, probe_error])
    with pytest.raises(urllib.error.HTTPError) as caught:
        github_http.safe_urlopen(urllib.request.Request(_URL), absent_ok=absent_ok)  # noqa: S310 - fixed HTTPS fixture
    assert caught.value is error
    assert len(transport.calls) == (1 if absent_ok else 2)
    assert transport.sleeps == []


def test_subresource_404_with_accessible_parent_surfaces_as_api_fault(transport):
    parent = nullcontext(SimpleNamespace(status=200))
    transport.outcomes.extend([_error(404), parent, _error(404), parent])
    with pytest.raises(github_http.GitHubApiFault, match="same credentials"):
        github_http.safe_urlopen(urllib.request.Request(_URL))  # noqa: S310 - fixed HTTPS fixture
    assert [url for url, _ in transport.calls] == [
        _URL,
        "https://api.github.com/repos/example/repo",
        _URL,
        "https://api.github.com/repos/example/repo",
    ]
    assert len(transport.sleeps) == 1


@pytest.mark.parametrize(("body", "expected"), [(b'{"number": 1}', {"number": 1}), (b"", None)])
def test_api_json_preserves_pagination_links_and_empty_responses(monkeypatch, body, expected):
    link = '<https://api.github.com/repos/example/repo/pulls?page=2>; rel="next"'

    def open_request(req, *, timeout, **kwargs):
        assert req.full_url == _URL
        assert req.get_method() == "POST"
        assert req.get_header("Authorization") == "Bearer fixture-token"
        assert req.data == b'{"title": "Example"}'
        return nullcontext(SimpleNamespace(read=lambda: body, headers={"Link": link}))

    monkeypatch.setattr(urllib.request, "urlopen", open_request)
    assert github_http.api_json("POST", _URL, "fixture-token", {"title": "Example"}) == (expected, link)
