"""The one-command Claude sign-in: link capture, the person's half against fake aws commands, the host half's
checks and clean-up. Nothing here reaches a network or a real host."""

from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from nousergon_lib.spend import claude_login as cl

URL = "https://claude.ai/oauth/authorize?code=true&client_id=example&state=abc123"


def test_a_link_split_across_pieces_and_colours_is_found_once() -> None:
    scanner = cl.Scanner()
    assert scanner.feed("Browser didn't open? Use \x1b[1mhttps://claude.ai/oauth/auth") == []
    assert scanner.feed("orize?code=true&client_id=example&state=abc123\x1b[0m\r\nPaste code: ") == [URL]
    assert scanner.feed(f"again {URL}\n") == []


def test_marks_are_read_and_other_links_are_never_opened() -> None:
    scanner = cl.Scanner()
    found = scanner.feed(
        f"{cl.OPEN_MARK}{URL}\r\nsee https://example.com/oauth/x\n{cl.DONE_MARK}2027-01-17T10:00:00Z\r\n"
    )
    # the bare link is found too (the host half names it); example.com never is
    assert found == [f"{cl.OPEN_MARK}{URL}", f"{cl.DONE_MARK}2027-01-17T10:00:00Z", URL]
    assert cl.link_in(found[0]) == URL
    assert cl.link_in(f"{cl.OPEN_MARK}https://evil.example/oauth/x") is None
    assert cl.signed_in_at(found[1]) == "2027-01-17T10:00:00Z"


def _fake_aws(bin_dir: Path, log: Path, *, signed_in: bool) -> None:
    script = bin_dir / "aws"
    script.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> {log}\n'
        'case "$1 $2" in\n'
        f'  "sts get-caller-identity") exit {0 if signed_in else 255} ;;\n'
        '  "sso login") exit 0 ;;\n'
        f'  "ssm start-session") printf \'%s\\r\\n\' "{cl.OPEN_MARK}{URL}"; read code;'
        f" printf '%s\\r\\n' \"{cl.DONE_MARK}2027-01-17T10:00:00Z\"; exit 0 ;;\n"
        "esac\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)


@pytest.mark.parametrize("signed_in", [True, False])
def test_the_person_runs_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], signed_in: bool
) -> None:
    log = tmp_path / "calls"
    _fake_aws(tmp_path, log, signed_in=signed_in)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    opened: list[str] = []

    def answer(argv: Sequence[str], on_text: Callable[[str], None], *, columns: int | None = None) -> int:
        # relay() with the keyboard replaced by one pasted code
        import subprocess

        assert columns is None
        done = subprocess.run(argv, input="the-code\n", capture_output=True, text=True, check=False)
        on_text(done.stdout)
        return done.returncode

    def open_page(url: str) -> bool:
        opened.append(url)
        return True

    assert cl.mac("ne-admin", "us-east-1", "i-0example", "/opt/example/python", run=answer, open_page=open_page) == 0
    assert opened == [URL]
    calls = log.read_text().splitlines()
    assert ("sso login --profile ne-admin" in calls) is not signed_in
    session = calls[-1]
    assert "--target i-0example" in session and "AWS-StartInteractiveCommand" in session
    assert "nousergon_lib.spend.claude_login box" in session
    out = capsys.readouterr().out
    assert "login_reset_at: 2027-01-17T10:00:00Z" in out
    assert "the-code" not in out + log.read_text()


def _ends(status: int) -> cl.Runner:
    def run(argv: Sequence[str], on_text: Callable[[str], None], *, columns: int | None = None) -> int:
        del argv, on_text, columns
        return status

    return run


def test_a_session_that_never_finishes_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_aws(tmp_path, tmp_path / "calls", signed_in=True)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(cl.LoginError, match="did not finish on the host"):
        cl.mac("p", "r", "i-0", "py", run=_ends(255), open_page=lambda _url: True)


def test_the_session_command_is_one_json_parameter() -> None:
    argv = cl.session_command("ne-admin", "us-east-1", "i-0example", "/opt/x/python")
    parameters = json.loads(argv[argv.index("--parameters") + 1])
    assert parameters == {"command": ["sudo /opt/x/python -I -m nousergon_lib.spend.claude_login box"]}
    spaced = cl.session_command("p", "r", "i-0", "/opt/my env/python")
    assert "sudo '/opt/my env/python' -I" in json.loads(spaced[-1])["command"][0]


def test_relay_runs_a_program_in_a_wide_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    read, write = os.pipe()
    os.close(write)  # an empty keyboard
    monkeypatch.setattr(sys, "stdin", os.fdopen(read))
    seen: list[str] = []
    program = "import shutil; print(shutil.get_terminal_size().columns)"
    assert cl.relay([sys.executable, "-c", program], seen.append, columns=cl.WIDE) == 0
    assert str(cl.WIDE) in "".join(seen)


def _credentials(home: Path, **oauth: object) -> Path:
    path = home / ".claude" / ".credentials.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"claudeAiOauth": oauth}))
    return path


def test_a_usable_sign_in_passes_and_is_made_private(tmp_path: Path) -> None:
    path = _credentials(
        tmp_path, accessToken="sk-secret", refreshToken="rt-secret", scopes=["user:profile"], expiresAt=1798300000000
    )
    cl.check_sign_in(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    ("oauth", "reason"),
    [
        ({"scopes": ["user:profile"]}, "no refresh token"),
        ({"refreshToken": "r", "scopes": ["user:inference"]}, "user:profile"),
    ],
)
def test_a_sign_in_the_meter_cannot_use_is_refused(tmp_path: Path, oauth: dict[str, object], reason: str) -> None:
    with pytest.raises(cl.LoginError, match=reason):
        cl.check_sign_in(_credentials(tmp_path, **oauth))


def test_every_claude_program_is_removed_and_the_sign_in_kept(tmp_path: Path) -> None:
    credentials = _credentials(tmp_path, refreshToken="r")
    (tmp_path / ".local" / "bin").mkdir(parents=True)
    (tmp_path / ".local" / "bin" / "claude").symlink_to(tmp_path / "missing")
    (tmp_path / ".local" / "share" / "claude" / "versions").mkdir(parents=True)
    (tmp_path / ".local" / "share" / "claude" / "versions" / "claude").write_text("x")
    cl.remove_program(tmp_path)
    assert cl.leftovers(tmp_path) == []
    assert credentials.exists()


def test_a_share_link_named_claude_is_removed_once(tmp_path: Path) -> None:
    (tmp_path / ".local" / "share").mkdir(parents=True)
    (tmp_path / "target").write_text("x")
    (tmp_path / ".local" / "share" / "claude").symlink_to(tmp_path / "target")
    assert len(cl.leftovers(tmp_path)) == 1
    cl.remove_program(tmp_path)
    assert cl.leftovers(tmp_path) == []


def test_the_host_half_refuses_without_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    with pytest.raises(cl.LoginError, match="sudo"):
        cl.box("claude-usage", tmp_path, "claude-plan.service")


def test_the_host_half_removes_the_program_even_when_the_sign_in_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    started: list[list[str]] = []

    def install(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        started.append(argv)
        (tmp_path / ".local" / "bin").mkdir(parents=True, exist_ok=True)
        (tmp_path / ".local" / "bin" / "claude").write_text("x")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(cl.subprocess, "run", install)
    with pytest.raises(cl.LoginError, match="did not finish"):
        cl.box("claude-usage", tmp_path, "claude-plan.service", run=_ends(1))
    assert cl.leftovers(tmp_path) == []
    assert not any(argv[:2] == ["systemctl", "start"] for argv in started)


def test_the_host_half_names_the_link_and_the_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import subprocess

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    started: list[list[str]] = []

    def record(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        started.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    def sign_in(argv: Sequence[str], on_text: Callable[[str], None], *, columns: int | None = None) -> int:
        assert columns == cl.WIDE
        assert list(argv[-3:]) == ["auth", "login", "--claudeai"]
        on_text(f"Open this link: {URL}\r\n")
        _credentials(tmp_path, refreshToken="r", scopes=["user:profile"])
        return 0

    monkeypatch.setattr(cl.subprocess, "run", record)
    assert cl.box("claude-usage", tmp_path, "claude-plan.service", run=sign_in) == 0
    out = capsys.readouterr().out
    assert f"{cl.OPEN_MARK}{URL}" in out
    assert cl.DONE_MARK in out
    assert started[-1] == ["systemctl", "start", "claude-plan.service"]
