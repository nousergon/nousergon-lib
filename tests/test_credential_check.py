"""Each test is named for the wrong answer it prevents. All names are invented, and a local server is the provider."""

from __future__ import annotations

import http.server
import threading
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests
from botocore.exceptions import ClientError  # pyright: ignore[reportMissingTypeStubs]  # botocore ships none
from pydantic import ValidationError

from nousergon_lib import credential_check
from nousergon_lib.credential_check import Config, Credential, measure

SECRET = "tok_NeverPrintThisValue"
NOW = datetime.now(timezone.utc)


class Provider:
    """What each path answers: a status and headers. It keeps what it was sent."""

    def __init__(self) -> None:
        self.answers: dict[str, tuple[int, dict[str, str]]] = {}
        self.seen: list[tuple[str, str | None]] = []


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> Iterator[Provider]:
    state = Provider()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            _ = self.rfile.read(int(self.headers["Content-Length"]))
            self.do_GET()

        def do_GET(self) -> None:
            state.seen.append((self.path, self.headers.get("Authorization")))
            status, headers = state.answers.get(self.path, (200, {}))
            self.send_response(status)
            for name, value in {**headers, "Content-Length": "0"}.items():
                self.send_header(name, value)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - the base class's name
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    real = requests.Session.request

    def local(self: requests.Session, method: str, url: str, **kwargs: object) -> requests.Response:
        assert url.startswith("https://api.example.com/")
        return real(self, method, url.replace("https://api.example.com", f"http://127.0.0.1:{server.server_port}"), **kwargs)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(requests.Session, "request", local)
    yield state
    server.shutdown()
    server.server_close()


def credential(name: str = "widget-token", **changes: object) -> Credential:
    return Credential.model_validate({"name": name, "parameter": f"/example/{name}", "url": "https://api.example.com/me",
                                      "headers": {"Authorization": "Bearer {secret}"}, "expiry_header": "x-last-day",
                                      **changes})


def config(*items: Credential) -> Config:
    return Config(check_id="credentials", bucket="example-bucket", cadence_minutes=1440, grace_minutes=60,
                  credentials=list(items))


def state_of(item: Credential, value: str = SECRET) -> tuple[str, str]:
    (found,) = measure(config(item), NOW, lambda _: value)
    return found.state, found.detail


def test_a_refused_secret_is_not_taken_for_an_outage(provider: Provider) -> None:
    provider.answers["/me"] = (401, {})
    assert state_of(credential()) == ("attention", "the provider refuses it (HTTP 401)")
    assert provider.seen == [("/me", f"Bearer {SECRET}")]


def test_a_netrc_entry_is_not_tested_in_place_of_the_secret(
    provider: Provider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    netrc = tmp_path / "netrc"
    _ = netrc.write_text("machine 127.0.0.1 login someone password else\n")
    monkeypatch.setenv("NETRC", str(netrc))
    assert state_of(credential()) == ("ok", "accepted, and no last day is given")
    assert provider.seen == [("/me", f"Bearer {SECRET}")]


@pytest.mark.parametrize("status", [302, 403, 500])
def test_an_answer_that_says_nothing_is_neither_ok_nor_a_refusal(provider: Provider, status: int) -> None:
    provider.answers["/me"] = (status, {"Location": "https://elsewhere.example.com/"})
    assert state_of(credential())[0] == "unknown"
    assert {path for path, _ in provider.seen} == {"/me"}


@pytest.mark.parametrize(("status", "state"), [(200, "ok"), (404, "attention"), (403, "attention"), (500, "unknown")])
def test_an_accepted_secret_that_lacks_the_access_of_its_job_is_not_ok(provider: Provider, status: int, state: str) -> None:
    provider.answers["/billing"] = (status, {})
    found = state_of(credential(reads=["/billing"]))
    assert found[0] == state
    assert state == "ok" or "GET /billing" in found[1]


@pytest.mark.parametrize(("status", "state"), [(422, "ok"), (404, "attention"), (403, "attention"), (201, "unknown"), (500, "unknown")])
def test_a_secret_that_can_read_but_not_create_is_not_ok(provider: Provider, status: int, state: str) -> None:
    provider.answers["/issues"] = (status, {})
    found = state_of(credential(creates=["/issues"]))
    assert found[0] == state
    assert state == "ok" or "POST /issues" in found[1]


@pytest.mark.parametrize("form", ["%Y-%m-%d %H:%M:%S UTC", "%Y-%m-%d %H:%M:%S +0000", "%Y-%m-%dT%H:%M:%SZ",
                                  "%a, %d %b %Y %H:%M:%S GMT"])
def test_a_secret_that_ends_soon_is_reported_before_it_ends(provider: Provider, form: str) -> None:
    for days, state in ((13, "attention"), (16, "ok")):
        provider.answers["/me"] = (200, {"x-last-day": (NOW + timedelta(days=days)).strftime(form)})
        assert state_of(credential())[0] == state


def test_a_last_day_that_cannot_be_read_is_not_ok(provider: Provider) -> None:
    provider.answers["/me"] = (200, {"x-last-day": "soon"})
    assert state_of(credential())[0] == "unknown"


def test_a_missing_value_and_an_unreadable_one_differ() -> None:
    def failing(code: str) -> str:
        def read(_: str) -> str:
            raise ClientError({"Error": {"Code": code, "Message": SECRET}}, "GetParameter")
        (found,) = measure(config(credential()), NOW, read)
        assert SECRET not in found.detail
        return found.state

    assert (failing("ParameterNotFound"), failing("ThrottlingException")) == ("attention", "unknown")
    assert state_of(credential(), " \n") == ("attention", "no value is stored")


def test_a_failure_neither_shows_the_secret_nor_hides_the_next_credential(
    provider: Provider, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    local = requests.Session.request

    def down(self: requests.Session, method: str, url: str, **kwargs: object) -> requests.Response:
        if "/bot" in url:
            assert SECRET in url
            raise requests.ConnectionError(f"no route to {url}")
        return local(self, method, url, **kwargs)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(requests.Session, "request", down)
    first, second = measure(
        config(credential("chat-token", url="https://api.example.com/bot{secret}/me", headers={}), credential()),
        NOW, lambda _: SECRET)
    assert (first.state, second.state) == ("unknown", "ok")
    printed = capfd.readouterr()
    assert SECRET not in f"{first} {second} {printed.out} {printed.err}"


@pytest.mark.parametrize("change", [
    {"headers": {"Authorization": "Bearer"}},  # the provider would answer a caller without a secret
    {"url": "http://api.example.com/me"},
    {"url": "https://{secret}.example.com/me"},
    {"reads": ["https://api.example.org/billing"]},  # another host would receive the secret
    {"creates": [".example.org/issues"]},  # so would https://api.example.com.example.org
    {"expiry_haeder": "x-last-day"},
])
def test_a_config_that_would_test_nothing_or_send_the_secret_in_the_clear_is_refused(change: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _ = credential("widget-token", **change)


def test_two_credentials_under_one_name_are_refused() -> None:
    with pytest.raises(ValidationError):
        _ = config(credential(), credential())


def test_a_refused_config_file_ends_the_run_with_an_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    file = tmp_path / "credentials.yaml"
    _ = file.write_text(f"check_id: {SECRET}\n")
    assert credential_check.main(["--config", str(file)]) == 1
    assert SECRET not in capsys.readouterr().out
