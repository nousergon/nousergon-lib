"""Each test is one way a job could look monitored while nothing would alarm for it."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from nousergon_lib import healthchecks

KEY = "k" * 32
CHECKS = '- {slug: hourly, timeout: 3600, grace: 60}\n- {slug: nightly, schedule: "0 3 * * *", grace: 60}\n'


class Vendor(BaseHTTPRequestHandler):
    """The parts of the vendor's hc/api/views.py that `sync` relies on."""

    checks: list
    channels: str
    limit: int
    redirect: bool

    def do_GET(self):
        self.answer(200, {"checks": self.checks})

    def do_POST(self):
        spec = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert spec.pop("unique") == ["slug"] and spec.pop("channels") == "*"
        found = next((check for check in self.checks if check["slug"] == spec["slug"]), None)
        if found is None:
            if len(self.checks) >= self.limit:
                return self.answer(403, None)
            found = {"status": "new"}
            self.checks.append(found)
        found.update(spec, channels=self.channels)
        self.answer(200, found)

    def answer(self, code, body):
        if self.headers["X-Api-Key"] != KEY:
            code, body = 401, {"error": "wrong api key"}
        if self.redirect:
            code = 302
        self.send_response(code)
        self.send_header("Location", "/elsewhere")
        self.end_headers()
        self.wfile.write(b"" if body is None else json.dumps(body).encode())

    def log_message(self, *_):
        pass


@pytest.fixture
def vendor():
    handler = type("Fresh", (Vendor,), {"checks": [], "channels": "c1", "limit": 20, "redirect": False})
    server = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    handler.url = f"http://127.0.0.1:{server.server_port}/"
    yield handler
    server.shutdown()
    server.server_close()


@pytest.fixture
def run(vendor, tmp_path: Path, capsys, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    def call(checks=CHECKS, maximum=20, key=KEY):
        (tmp_path / "checks.yaml").write_text(checks)
        (tmp_path / "key").write_text(f"{key}\n")
        argv = [str(tmp_path / "checks.yaml"), "--max-checks", str(maximum)]
        code = healthchecks.main([*argv, "--api-key-file", str(tmp_path / "key"), "--api-url", vendor.url])
        out, err = capsys.readouterr()
        assert key not in out + err
        return code, err.splitlines()

    return call


def test_declared_checks_are_created_then_updated_in_place(run, vendor):
    assert run() == (0, [])
    for check in vendor.checks:
        check["status"] = "up"
    assert run(CHECKS.replace("3600", "7200")) == (0, [])
    assert [(check["slug"], check.get("timeout"), check.get("schedule")) for check in vendor.checks] == [
        ("hourly", 7200, None),
        ("nightly", None, "0 3 * * *"),
    ]


@pytest.mark.parametrize("status", ["new", "paused"])
def test_a_check_that_cannot_alarm_is_an_error_on_the_next_run(run, vendor, status):
    run()
    vendor.checks[0]["status"], vendor.checks[1]["status"] = status, "up"
    assert run() == (1, [f"hourly: {status}, so it cannot alarm; run its job once"])


def test_a_check_without_a_channel_is_an_error(run, vendor):
    vendor.channels = ""
    code, problems = run()
    assert code == 1 and problems[0] == "hourly: no notification channel; add one to the project"


def test_an_undeclared_check_is_named_and_kept(run, vendor):
    vendor.checks += [{"slug": "", "name": "By hand", "status": "up", "channels": "c1", "grace": 60, "timeout": 60}]
    assert run() == (1, ["By hand: not declared; declare it, or delete it at the vendor"])
    assert len(vendor.checks) == 3


def test_a_change_the_vendor_did_not_keep_is_an_error(run, vendor, monkeypatch):
    def dropped(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.answer(200, {})

    run()
    vendor.checks[0]["status"] = vendor.checks[1]["status"] = "up"
    monkeypatch.setattr(vendor, "do_POST", dropped)
    changed = CHECKS.replace("3600", "7200") + "- {slug: third, timeout: 60, grace: 60}\n"
    assert run(changed) == (1, ["third: missing at the vendor", "hourly: the vendor did not store what is declared"])


@pytest.mark.parametrize(
    ("checks", "maximum", "said"),
    [
        (CHECKS, 1, "2 checks, declared or already there, are more than the maximum of 1"),
        (CHECKS + "- {slug: hourly, timeout: 60, grace: 60}", 20, "hourly: several checks have this slug"),
        ("[]", 20, "no check is declared"),
        ("- {slug: a, grace: 60}", 20, "0: Value error, state exactly one of timeout or schedule"),
        ("- {slug: A b, timeout: 60, grace: 60}", 20, "0.slug: String should match pattern '^[a-z0-9_-]+$'"),
        ("- {slug: a, timeout: 60, grace: 60, pause: 1}", 20, "0.pause: Extra inputs are not permitted"),
    ],
)
def test_a_list_that_cannot_be_kept_is_refused_before_anything_is_written(run, vendor, checks, maximum, said):
    assert run(checks, maximum) == (1, [said])
    assert vendor.checks == []


def test_two_checks_with_one_slug_are_an_error_because_the_vendor_refuses_their_pings(run, vendor):
    run()
    vendor.checks.append(dict(vendor.checks[0]))
    assert run() == (1, ["hourly: several checks have this slug"])


@pytest.mark.parametrize(
    ("change", "key", "code"), [({"limit": 1}, KEY, 403), ({}, "x" * 32, 401), ({"redirect": True}, KEY, 302)]
)
def test_an_api_refusal_is_an_error_and_a_redirect_never_gets_the_key(run, vendor, change, key, code):
    for name, value in change.items():
        setattr(vendor, name, value)
    result, problems = run(key=key)
    assert result == 1 and problems[0].startswith(f"the API refused, HTTP {code} ")


def test_a_reply_without_channels_is_an_error_as_from_a_read_only_key(run, vendor):
    vendor.checks.append({"slug": "hourly", "name": "hourly", "status": "up", "grace": 60, "timeout": 3600})
    assert run() == (1, ["checks.0.channels: Field required"])


def test_an_unreachable_vendor_is_an_error(run, vendor):
    vendor.url = "http://127.0.0.1:9/"
    assert run() == (1, ["not synced: ConnectionError"])
