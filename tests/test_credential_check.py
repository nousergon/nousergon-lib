"""Each test is named for the wrong answer it prevents. All names are invented, and a local server is the provider."""

from __future__ import annotations

import http.server
import threading
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol, cast

import boto3  # pyright: ignore[reportMissingTypeStubs]
import pytest
import requests
from botocore.exceptions import ClientError  # pyright: ignore[reportMissingTypeStubs]  # botocore ships none
from botocore.stub import Stubber  # pyright: ignore[reportMissingTypeStubs]
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives.serialization import Encoding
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


def lifetime_credential(**changes: object) -> Credential:
    return Credential.model_validate({"name": "yearly-token", "parameter": "/example/yearly-token",
                                      "lifetime_days": 365, **changes})


def test_lifetime_credential_never_called(monkeypatch: pytest.MonkeyPatch) -> None:
    item = lifetime_credential()
    stored = NOW - timedelta(days=100)

    def read(_: str) -> str:
        raise AssertionError("the secret must not be read")

    def request(*args: object, **kwargs: object) -> None:
        raise AssertionError("the provider must not be called")

    monkeypatch.setattr(requests.Session, "request", request)
    (found,) = measure(config(item), NOW, read, lambda _: stored)
    assert found.state == "ok"
    assert found.detail == f"stored {stored:%Y-%m-%d}, good until {stored + timedelta(days=365):%Y-%m-%d}"


def test_lifetime_credential_ends_soon() -> None:
    item = lifetime_credential()
    stored = NOW - timedelta(days=340)
    cfg = Config(check_id="credentials", bucket="example-bucket", cadence_minutes=1440, grace_minutes=60,
                 warn_days=30, credentials=[item])
    (found,) = measure(cfg, NOW, lambda _: SECRET, lambda _: stored)
    assert found.state == "attention"
    assert "make a new one" in found.detail


@pytest.mark.parametrize("change", [
    {"url": "https://api.example.com/me"},
    {"headers": {"Authorization": "Bearer {secret}"}},
    {"reads": ["/billing"]},
    {"creates": ["/issues"]},
    {"expiry_header": "x-last-day"},
])
def test_lifetime_mixed_with_url_refused(change: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _ = lifetime_credential(**change)


def test_lifetime_missing_parameter_is_no_value_stored() -> None:
    (found,) = measure(config(lifetime_credential()), NOW, lambda _: SECRET, lambda _: None)
    assert (found.state, found.detail) == ("attention", "no value is stored")


CERTIFICATE = Credential(name="sign-in", certificate="widget", warn_days=30)
SUBJECT = {"subjectId": "12345678-1234-1234-1234-123456789abc", "x509Subject": "O=Example, CN=widget"}


class RolesStub(Protocol):
    def add_response(self, method: str, response: dict[str, object], expected: dict[str, str] | None = None) -> None: ...
    def add_client_error(self, method: str, code: str, message: str, status: int) -> None: ...


@pytest.fixture
def roles(monkeypatch: pytest.MonkeyPatch) -> Iterator[RolesStub]:
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    client = cast(object, boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "rolesanywhere", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test"))

    def local(service: str, *, region_name: str) -> object:
        assert service == "rolesanywhere" and region_name == "us-east-1"
        return client

    monkeypatch.setattr(boto3, "client", local)
    with Stubber(client) as stub:
        yield cast(RolesStub, stub)
        stub.assert_no_pending_responses()


def seen(days_left: int, days_ago: int = 1) -> dict[str, object]:
    key = ed25519.Ed25519PrivateKey.generate()
    name = x509.Name.from_rfc4514_string(SUBJECT["x509Subject"].replace(", ", ","))
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(123456789).not_valid_before(NOW - timedelta(days=365))
            .not_valid_after(NOW + timedelta(days=days_left)).sign(key, None))
    return {"seenAt": NOW - timedelta(days=days_ago), "serialNumber": str(cert.serial_number),
            "x509CertificateData": cert.public_bytes(Encoding.PEM).decode()}


@pytest.mark.parametrize(("days", "state"), [(31, "ok"), (30, "attention")])
def test_certificate_on_second_page_uses_its_own_warning_days(
    roles: RolesStub, days: int, state: str, capsys: pytest.CaptureFixture[str]
) -> None:
    roles.add_response("list_subjects", {"subjects": [{"x509Subject": "CN=widget-old"}], "nextToken": "next"}, {})
    roles.add_response("list_subjects", {"subjects": [SUBJECT]}, {"nextToken": "next"})
    roles.add_response("get_subject", {"subject": {"credentials": [seen(days)]}}, {"subjectId": SUBJECT["subjectId"]})
    assert state_of(CERTIFICATE) == (
        state, f"last used {NOW - timedelta(days=1):%Y-%m-%d}, good until {NOW + timedelta(days=days):%Y-%m-%d}")
    printed = capsys.readouterr().out
    assert "CERTIFICATE" not in printed and "123456789" not in printed


@pytest.mark.parametrize("reverse", [False, True])
def test_expired_certificate_does_not_hide_renewal(roles: RolesStub, reverse: bool) -> None:
    credentials = [seen(-1, 10), seen(90)]
    if reverse:
        credentials.reverse()
    roles.add_response("list_subjects", {"subjects": [SUBJECT]})
    roles.add_response("get_subject", {"subject": {"credentials": credentials}})
    assert state_of(CERTIFICATE)[0] == "ok"


@pytest.mark.parametrize(("days_ago", "state"), [(2, "attention"), (1, "unknown")])
def test_longer_lived_certificate_cannot_mask_a_shorter_lived_one(
    roles: RolesStub, days_ago: int, state: str
) -> None:
    roles.add_response("list_subjects", {"subjects": [SUBJECT]})
    roles.add_response("get_subject", {"subject": {"credentials": [seen(90, days_ago), seen(10)]}})
    assert state_of(CERTIFICATE)[0] == state


def test_similar_common_name_is_not_the_missing_subject(roles: RolesStub) -> None:
    roles.add_response("list_subjects", {"subjects": [{"x509Subject": r"O=Example\,CN=widget,CN=widget-old"}]})
    assert state_of(CERTIFICATE)[0] == "attention"


def test_ambiguous_common_name_is_not_healthy(roles: RolesStub) -> None:
    other = {"subjectId": "12345678-1234-1234-1234-123456789abd", "x509Subject": "CN=widget"}
    roles.add_response("list_subjects", {"subjects": [SUBJECT, other]})
    assert state_of(CERTIFICATE)[0] == "unknown"


def test_access_denied_is_not_a_missing_subject(roles: RolesStub) -> None:
    roles.add_client_error("list_subjects", "AccessDeniedException", SECRET, 403)
    state, detail = state_of(CERTIFICATE)
    assert state == "unknown" and SECRET not in detail


def test_unreadable_latest_certificate_does_not_fall_back_to_a_good_one(roles: RolesStub) -> None:
    roles.add_response("list_subjects", {"subjects": [SUBJECT]})
    roles.add_response("get_subject", {"subject": {"credentials": [
        seen(90), {"seenAt": NOW, "x509CertificateData": SECRET}]}})
    state, detail = state_of(CERTIFICATE)
    assert state == "unknown" and SECRET not in detail


@pytest.mark.parametrize("change", [
    {"url": "https://api.example.com/me"}, {"parameter": "/example/token"}, {"lifetime_days": 365},
    {"headers": {}}, {"reads": []}, {"creates": []}, {"expiry_header": "x-last-day"},
])
def test_certificate_mixed_with_another_check_is_refused(change: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _ = Credential.model_validate({"name": "sign-in", "certificate": "widget", **change})
