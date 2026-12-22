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
    kinds: list
    limit: int
    redirect: bool
    busy: int
    starts: str

    def do_GET(self):
        channels = [{"id": f"id-{kind}", "name": "", "kind": kind} for kind in self.kinds]
        self.answer(200, {"channels": channels} if self.path.endswith("/channels/") else {"checks": self.checks})

    def do_POST(self):
        spec = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert spec.pop("unique") == ["slug"]
        found = next((check for check in self.checks if check["slug"] == spec["slug"]), None)
        if found is None:
            if len(self.checks) >= self.limit:
                return self.answer(403, None)
            found = {"status": self.starts}
            self.checks.append(found)
        found.update(spec)
        self.answer(200, found)

    def answer(self, code, body):
        if self.headers["X-Api-Key"] != KEY:
            code, body = 401, {"error": "wrong api key"}
        if self.redirect:
            code = 302
        if self.busy:
            type(self).busy -= 1
            code = 503
        self.send_response(code)
        self.send_header("Location", "/elsewhere")
        self.end_headers()
        self.wfile.write(b"" if body is None else json.dumps(body).encode())

    def log_message(self, *_):
        pass


@pytest.fixture
def vendor():
    handler = type(
        "Fresh",
        (Vendor,),
        {"checks": [], "kinds": ["email", "telegram"], "limit": 20, "redirect": False, "busy": 0, "starts": "up"},
    )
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
        argv = [str(tmp_path / "checks.yaml"), "--max-checks", str(maximum), "--channel-kind", "telegram"]
        monkeypatch.setattr(healthchecks, "API_URL", vendor.url)
        code = healthchecks.main([*argv, "--api-key-file", str(tmp_path / "key")])
        out, err = capsys.readouterr()
        assert key not in out + err
        return code, err.splitlines()

    return call


def test_declared_checks_are_created_then_updated_in_place(run, vendor):
    assert run() == (0, [])
    assert run(CHECKS.replace("3600", "7200")) == (0, [])
    assert [(check["slug"], check.get("timeout"), check.get("schedule")) for check in vendor.checks] == [
        ("hourly", 7200, None),
        ("nightly", None, "0 3 * * *"),
    ]


def test_a_check_that_was_never_pinged_is_an_error_from_the_run_that_creates_it(run, vendor):
    vendor.starts = "new"
    said = [f"{slug}: new, so its silence does not alarm; start its job once" for slug in ("hourly", "nightly")]
    assert run() == (1, said)
    assert run() == (1, said)


def test_a_paused_check_is_an_error(run, vendor):
    run()
    vendor.checks[0]["status"] = "paused"
    assert run() == (1, ["hourly: paused, so its silence does not alarm; start its job once"])


def test_only_the_chosen_kind_of_channel_is_attached(run, vendor):
    run()
    assert [check["channels"] for check in vendor.checks] == ["id-telegram"] * 2


def test_a_project_without_the_chosen_kind_of_channel_is_refused(run, vendor):
    vendor.kinds = ["email"]
    assert run() == (1, ["the project has no channel of the kind asked for"])
    assert vendor.checks == []


def test_a_check_someone_made_by_hand_is_counted_and_kept_but_its_name_is_not_printed(run, vendor):
    by_hand = {"name": "SECRET", "status": "up", "channels": "id-email", "grace": 60, "timeout": 60}
    vendor.checks += [{"slug": "", **by_hand}, {"slug": "secret", **by_hand}, {"slug": "secret", **by_hand}]
    assert run() == (1, ["checks not declared: 3; declare or delete them, see the project page"])
    assert len(vendor.checks) == 5


def ignore_writes(vendor, monkeypatch, reply):
    def answer(self):
        spec = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.answer(200, reply(spec))

    monkeypatch.setattr(vendor, "do_POST", answer)


def test_a_write_the_vendor_did_not_keep_is_an_error(run, vendor, monkeypatch):
    run()
    vendor.checks[0]["channels"] = "id-email"
    ignore_writes(vendor, monkeypatch, lambda spec: {**vendor.checks[0], "slug": spec["slug"]})
    changed = CHECKS.replace("3600", "7200") + "- {slug: third, timeout: 60, grace: 60}\n"
    assert run(changed) == (1, ["third: 0 checks have this slug", "hourly: the vendor holds another channels, timeout"])


@pytest.mark.parametrize(
    ("reply", "said"),
    [
        (None, "top level: Invalid JSON"),
        ({}, "slug: Field required"),
        ({"slug": "other"}, "hourly: the vendor answered the write with another check"),
    ],
)
def test_a_write_with_no_usable_answer_is_an_error_even_if_the_checks_already_match(
    run, vendor, monkeypatch, reply, said
):
    run()
    ignore_writes(vendor, monkeypatch, lambda _: {**vendor.checks[0], **reply} if reply else reply)
    code, problems = run()
    assert code == 1 and problems[0].startswith(said)


@pytest.mark.parametrize("field", ["name", "status", "channels", "grace", "tz", "schedule"])
def test_a_check_the_vendor_sends_without_a_compared_field_is_an_error(run, vendor, field):
    run()
    del vendor.checks[1][field]
    code, problems = run()
    assert code == 1 and problems[0].startswith("checks.1")


@pytest.mark.parametrize(
    ("checks", "maximum", "said"),
    [
        (CHECKS, 1, "2 checks, declared or already there, are more than the maximum of 1"),
        (CHECKS + "- {slug: hourly, timeout: 60, grace: 60}", 20, "a slug is declared twice"),
        ("[]", 20, "no check is declared"),
        ("- {slug: a, grace: 60}", 20, "0: Value error, state exactly one of timeout or schedule"),
        ("- {slug: A b, timeout: 60, grace: 60}", 20, "0.slug: String should match pattern '^[a-z0-9_-]+$'"),
        ("- {slug: a, timeout: 60, grace: 60, pause: 1}", 20, "0: Extra inputs are not permitted"),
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
    assert result == 1 and problems[0].startswith(f"not synced: HTTP {code} ")


def test_an_unreachable_vendor_is_an_error(run, vendor):
    vendor.url = "http://127.0.0.1:9/"
    assert run() == (1, ["not synced: ConnectionError"])


@pytest.mark.parametrize(("busy", "code"), [(1, 0), (2, 1)])
def test_one_transient_refusal_is_repeated_and_a_second_is_an_error(run, vendor, monkeypatch, busy, code):
    monkeypatch.setattr("krepis.http_retry.backoff_delay", lambda *_, **__: 0)
    vendor.busy = busy
    assert run()[0] == code
