"""Each test is one way a ping could hurt the job, leak the key or page for the wrong thing."""

import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SRC = str(Path(__file__).parents[1] / "src")
RUN = "0123456789abcdef0123456789abcdef"
QUERY = "?rid=01234567-89ab-cdef-0123-456789abcdef"


@pytest.fixture
def vendor():
    seen: list = []
    answers: list = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.path, self.rfile.read(int(self.headers["Content-Length"])).decode()))
            self.send_response(answers.pop(0) if answers else 200)
            self.send_header("Location", "/elsewhere")
            self.end_headers()

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield server.server_port, seen, answers
    server.shutdown()
    server.server_close()


def ping(tmp_path, port, result="success", status="0", *flags, unit="job@one", before="pass"):
    """The command in a process of its own, with a hostile environment; -I would hide PYTHONPATH."""
    (tmp_path / "url").write_text(f"http://127.0.0.1:{port}/SECRET\n")
    (tmp_path / ".netrc").write_text("default login a password b")
    trap = "http://127.0.0.1:9"
    env = {"SERVICE_RESULT": result, "EXIT_STATUS": status, "INVOCATION_ID": RUN, "HOME": str(tmp_path)}
    env |= {"http_proxy": trap, "HTTPS_PROXY": trap, "ALL_PROXY": trap, "PATH": os.environ["PATH"]}
    code = (
        f"import sys; sys.path.insert(0, {SRC!r}); from nousergon_lib import healthchecks_ping as p; {before}; p.main()"
    )
    argv = [sys.executable, "-I", "-c", code, unit, str(tmp_path / "url"), *flags]
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=20)
    assert done.returncode == 0 and "SECRET" not in done.stdout + done.stderr
    return done.stdout.removeprefix("healthchecks ping: ").strip()


@pytest.mark.parametrize(
    ("result", "status", "path"),
    [
        ("success", "0", "/SECRET/job-one"),
        ("exit-code", "1", "/SECRET/job-one/fail"),
        ("timeout", "TERM", "/SECRET/job-one/fail"),
    ],
)
def test_any_result_but_success_is_a_failure(vendor, tmp_path, result, status, path):
    port, seen, _ = vendor
    assert ping(tmp_path, port, result, status) == "sent"
    assert seen == [(path + QUERY, f"exit {status}, {result}")]


def test_a_frequent_job_stays_silent_about_a_failure_and_still_reports_success(vendor, tmp_path):
    port, seen, _ = vendor
    assert ping(tmp_path, port, "exit-code", "1", "--success-only") == "held, the run failed"
    assert seen == []
    assert ping(tmp_path, port, "success", "0", "--success-only") == "sent"


@pytest.mark.parametrize(("result", "status"), [("exit-code", "75"), ("success", "75"), ("exec-condition", "1")])
def test_a_run_that_did_no_work_is_neither_good_nor_bad(vendor, tmp_path, result, status):
    port, seen, _ = vendor
    assert ping(tmp_path, port, result, status) == "skipped, the run did no work"
    assert seen == []


@pytest.mark.parametrize(
    ("codes", "outcome", "attempts"),
    [
        ([503], "sent", 2),
        ([503, 503], "refused, HTTP 503", 2),
        ([404], "refused, HTTP 404", 1),
        ([302], "refused, HTTP 302", 1),
    ],
)
def test_one_transient_refusal_is_repeated_and_the_outcome_is_the_last_one(vendor, tmp_path, codes, outcome, attempts):
    port, seen, answers = vendor
    answers += codes
    assert ping(tmp_path, port) == outcome
    assert len(seen) == attempts


def test_a_missing_key_or_a_dead_host_does_not_fail_the_job(tmp_path):
    assert ping(tmp_path, 9) == "failed, ConnectionRefusedError"
    assert ping(tmp_path, 9, before="import os, sys; os.unlink(sys.argv[2])") == "failed, FileNotFoundError"


def test_a_blocked_name_lookup_ends_in_time(tmp_path):
    with socket.socket() as silent:
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        blocked = "import socket, time; p.LIMIT_SECONDS = 1; socket.getaddrinfo = lambda *_, **__: time.sleep(15)"
        assert ping(tmp_path, silent.getsockname()[1], before=blocked) == "failed, out of time"


def test_it_starts_without_the_packages_that_take_long_to_load():
    code = f"import sys; sys.path.insert(0, {SRC!r}); import nousergon_lib.healthchecks_ping; print(*sys.modules)"
    loaded = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True
    ).stdout.split()
    assert not {"boto3", "krepis", "pydantic", "requests", "yaml"} & set(loaded)
