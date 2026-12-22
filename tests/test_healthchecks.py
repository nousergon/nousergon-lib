"""Each test is one way a job could look monitored while nothing would alarm for it."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from nousergon_lib import healthchecks

KEY = "k" * 32
DECLARED = [
    {"slug": "beat", "name": "beat", "timeout": 60, "grace": 300},
    {"slug": "daily", "name": "daily", "timeout": 86400, "grace": 3600},
]


class Vendor(BaseHTTPRequestHandler):
    """GET /checks/ and GET /channels/ as in the vendor's hc/api/views.py: one envelope each."""

    replies: dict
    read_only: bool
    failures: list
    asked: list

    def do_GET(self):
        what = self.path.strip("/")
        type(self).asked.append(what)
        code, body = 200, {what: self.replies[what]}
        if self.headers["X-Api-Key"] != KEY or (self.read_only and what == "channels"):
            code, body = 401, {"error": "wrong api key"}
        elif self.read_only:
            body = {what: [{k: v for k, v in check.items() if k != "channels"} for check in self.replies[what]]}
        if self.failures:
            code = self.failures.pop()
        self.send_response(code)
        self.send_header("Location", "/checks/")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def log_message(self, *_):
        pass


@pytest.fixture
def vendor():
    checks = [{**check, "status": "up", "channels": "id-1", "tags": ""} for check in DECLARED]
    channels = [{"id": "id-1", "name": "", "kind": "telegram"}, {"id": "id-2", "name": "", "kind": "email"}]
    replies = {"checks": checks, "channels": channels}
    handler = type("Fresh", (Vendor,), {"replies": replies, "read_only": False, "failures": [], "asked": []})
    server = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    handler.url = f"http://127.0.0.1:{server.server_port}/"
    yield handler
    server.shutdown()
    server.server_close()


@pytest.fixture
def run(vendor, tmp_path: Path, capsys, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr("krepis.http_retry.backoff_delay", lambda *_, **__: 0)

    def call(declared=None, key=KEY):
        (tmp_path / "checks.json").write_text(json.dumps(DECLARED) if declared is None else declared)
        (tmp_path / "key").write_text(f"{key}\n")
        monkeypatch.setattr(healthchecks, "API_URL", vendor.url)
        code = healthchecks.main([str(tmp_path / "checks.json"), str(tmp_path / "key"), "telegram"])
        out, err = capsys.readouterr()
        assert key not in out + err
        return code, err.splitlines()

    return call


@pytest.mark.parametrize("status", ["up", "grace", "down"])
def test_only_checks_that_match_the_list_and_are_armed_pass(run, vendor, status):
    vendor.replies["checks"][0]["status"] = status
    assert run() == (0, [])
    assert vendor.asked == ["checks", "channels"]


MISSING = object()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        (field, value)
        for field, wrong_type, unknown in [
            ("slug", 1, "SECRET"),
            ("name", 1, "SECRET"),
            ("timeout", "60", 61),
            ("grace", "300", 301),
            ("channels", ["id-1"], "id-1,id-2"),
            ("status", ["up"], "SECRET"),
        ]
        for value in (MISSING, None, "", wrong_type, unknown)
    ]
    + [("status", "new"), ("status", "paused")],
)
def test_a_check_field_that_is_missing_blank_mistyped_or_different_names_the_slug(run, vendor, field, value):
    check = vendor.replies["checks"][0]
    check[field] = value
    if value is MISSING:
        del check[field]
    code, problems = run()
    assert code == 1 and all("SECRET" not in problem for problem in problems)
    assert problems[0].startswith("beat: ") and not any(problem.startswith("daily") for problem in problems)


@pytest.mark.parametrize("field", ["id", "kind"])
@pytest.mark.parametrize("value", [MISSING, None, "", 1, "other"])
def test_a_channel_field_that_is_missing_blank_mistyped_or_different_is_an_error(run, vendor, field, value):
    channel = vendor.replies["channels"][0]
    channel[field] = value
    if value is MISSING:
        del channel[field]
    code, problems = run()
    assert code == 1 and "channel" in problems[0]
    assert vendor.asked == ["checks", "channels"]


def test_a_blank_channel_never_matches_a_check_without_one(run, vendor):
    vendor.replies["channels"][0]["id"] = ""
    for check in vendor.replies["checks"]:
        check["channels"] = ""
    assert run()[0] == 1


def test_a_second_channel_of_the_kind_is_an_error_because_the_right_one_is_not_known(run, vendor):
    vendor.replies["channels"].append({"id": "id-3", "kind": "telegram"})
    assert run() == (1, ["the project must have exactly one usable channel of the kind asked for, found 2"])


def test_a_missing_a_repeated_and_an_undeclared_check_are_errors(run, vendor):
    beat, daily = vendor.replies["checks"]
    vendor.replies["checks"] = [daily]
    assert run() == (1, ["beat: 0 checks have this slug"])
    vendor.replies["checks"] = [beat, daily, beat]
    assert run() == (1, ["beat: 2 checks have this slug"])
    vendor.replies["checks"] = [beat, daily, {**beat, "slug": "SECRET"}]
    assert run() == (1, ["checks not declared: 1; see the project page"])


@pytest.mark.parametrize("what", ["checks", "channels"])
@pytest.mark.parametrize("reply", [None, {}, [1], "SECRET"])
def test_a_reply_of_another_shape_is_an_error(run, vendor, what, reply):
    vendor.replies[what] = reply
    assert run() == (1, ["not compared: ValidationError"])


def test_a_read_only_key_is_refused_because_it_cannot_see_channels(run, vendor):
    vendor.read_only = True
    assert run() == (1, ["not compared: HTTP 401 (401: wrong or read-only key)"])


@pytest.mark.parametrize(
    "declared",
    [
        "",
        "[]",
        "[{",
        '[{"slug": "a", "name": "a", "timeout": 60}]',
        '[{"slug": "a", "name": "a", "timeout": "60", "grace": 60}]',
        '[{"slug": "a", "name": "a", "timeout": 60, "timeout": 61, "grace": 60}]',
        '[{"slug": "a", "name": "a", "timeout": 60, "grace": 60, "SECRET": 1}]',
        "[{slug: a, name: a, timeout: 60, grace: 60, 987654: 1}]",
    ],
)
def test_a_list_that_is_empty_partial_or_malformed_is_an_error_and_is_not_printed(run, vendor, declared):
    code, problems = run(declared)
    assert code == 1 and problems[0].startswith("not compared: ") and problems[0].endswith("Error")
    assert vendor.asked == []


@pytest.mark.parametrize("argv", [[], ["SECRET"], ["a", "b", "c", "SECRET"], ["--SECRET=1"]])
def test_wrong_arguments_print_the_usage_and_never_the_arguments(capsys, argv):
    assert healthchecks.main(argv) == 2
    out, err = capsys.readouterr()
    assert "Usage: " in err and "SECRET" not in out + err


@pytest.mark.parametrize(("failures", "code"), [([503, 503], 0), ([503] * 3, 1), ([403], 1)])
def test_a_short_outage_is_retried_and_a_long_one_or_a_refusal_is_an_error(run, vendor, failures, code):
    vendor.failures = failures
    assert run()[0] == code


def test_a_redirect_is_refused_so_the_key_never_goes_to_another_host(run, vendor):
    vendor.failures = [302]
    assert run() == (1, ["not compared: HttpRetryError"])
    assert vendor.asked == ["checks"]


def test_a_wrong_key_is_an_error(run):
    assert run(key="x" * 32) == (1, ["not compared: HTTP 401 (401: wrong or read-only key)"])


def test_an_unreachable_vendor_is_an_error(run, vendor):
    vendor.url = "http://127.0.0.1:9/"
    assert run() == (1, ["not compared: HttpRetryError"])
