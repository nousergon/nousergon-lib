"""Renew a host's Claude plan sign-in (the one :mod:`nousergon_lib.spend.claude_oauth` reads) with one command.

Two halves, one module, so the person runs one line and the host needs nothing but the library it already has:

* ``mac`` runs on the person's computer. It checks the AWS sign-in for ``--profile`` and runs
  ``aws sso login`` when it has lapsed, then opens an SSM session to the host that runs the ``box`` half
  as root. It relays the terminal both ways, and when the host names the approval page it opens that page
  in the default browser, so a link the terminal wraps never has to be copied. At the end it prints the
  ``login_reset_at`` line for the meter's config.
* ``box`` runs on the host as root. It removes any ``claude`` program a stopped run left in the meter
  account's home, installs Claude Code there for the sign-in only, runs ``claude auth login --claudeai``
  as that account in a wide terminal (so the program never wraps the link), and names the link on one
  marked line. It checks the stored sign-in (refresh token present, ``user:profile`` scope) and prints
  only that the checks passed, nothing read from the file, then removes the program again, also when anything fails, because the account
  must hold nothing that can run a model. Last, it starts the meter's unit once and names the sign-in time.

Neither half prints, logs or stores the pasted code or any token: the code goes from the person's keyboard
to the program's terminal and nowhere else.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import termios
import tty
import webbrowser
from collections.abc import Callable, Generator, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol, cast

OPEN_MARK = "NOUSERGON-OPEN-URL: "
DONE_MARK = "NOUSERGON-SIGNED-IN-AT: "
# The sign-in page Claude Code prints. Anything else is never opened.
_URL = re.compile(r"https://(?:claude\.ai|console\.anthropic\.com|claude\.com)/\S*oauth\S*")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
_MARKED = re.compile(rf"(?:{re.escape(OPEN_MARK)}|{re.escape(DONE_MARK)})\S+")

DEFAULT_USER = "claude-usage"
DEFAULT_HOME = "/var/lib/claude-usage-meter"
DEFAULT_UNIT = "claude-plan.service"
INSTALLER = "https://claude.ai/install.sh"
WIDE = 4000  # columns of the program's terminal: wider than any link, so it is printed on one line


class LoginError(Exception):
    """A step failed; the message says which and never holds a token."""


class Runner(Protocol):
    """Runs a program in a terminal and passes its output on: :func:`relay`, or a test's stand-in."""

    def __call__(self, argv: Sequence[str], on_text: Callable[[str], None], *, columns: int | None = None) -> int: ...


# -- Reading the stream. Pure. --


class Scanner:
    """Finds each sign-in link and each mark in a stream that arrives in pieces, once each."""

    def __init__(self) -> None:
        self._tail = ""
        self._seen: set[str] = set()

    def feed(self, chunk: str) -> list[str]:
        text = _ANSI.sub("", self._tail + chunk)
        found: list[str] = []
        complete = text.rsplit("\n", 1)[0] if "\n" in text else ""
        for match in [*_MARKED.finditer(complete), *_URL.finditer(complete)]:
            if match.group() not in self._seen:
                self._seen.add(match.group())
                found.append(match.group())
        self._tail = text[len(complete) :][-WIDE:]
        return found


def link_in(found: str) -> str | None:
    """The link a ``box`` mark or a raw program line names, or None."""
    url = found.removeprefix(OPEN_MARK)
    return url if _URL.fullmatch(url) else None


def signed_in_at(found: str) -> str | None:
    return found.removeprefix(DONE_MARK) if found.startswith(DONE_MARK) else None


# -- Relaying a terminal. --


@contextlib.contextmanager
def _raw(fd: int) -> Generator[None]:
    """Hand the keyboard to the far end: it echoes, so this end must not."""
    if not os.isatty(fd):
        yield
        return
    saved = termios.tcgetattr(fd)
    tty.setraw(fd)
    try:
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def relay(argv: Sequence[str], on_text: Callable[[str], None], *, columns: int | None = None) -> int:
    """Run ``argv`` in its own terminal, copy keystrokes in and output out, and pass each output piece to
    ``on_text``. Returns the program's exit status."""
    import fcntl
    import pty
    import struct

    # The size is set by the child on its own terminal before the program starts, so the program never reads
    # another one first; COLUMNS is cleared or set to match, because an inherited one would win.
    if columns is not None:
        size: bytes | None = struct.pack("HHHH", 50, columns, 0, 0)
    elif os.isatty(sys.stdout.fileno()):  # the far end lays out for this window, not a zero-width one
        size = fcntl.ioctl(sys.stdout.fileno(), termios.TIOCGWINSZ, b"\0" * 8)
    else:
        size = None
    pid, fd = pty.fork()
    if pid == 0:  # the child
        try:
            if size is not None:
                fcntl.ioctl(0, termios.TIOCSWINSZ, size)
            env = {k: v for k, v in os.environ.items() if k not in {"COLUMNS", "LINES"}}
            if columns is not None:
                env["COLUMNS"] = str(columns)
            os.execvpe(argv[0], list(argv), env)  # noqa: S606 - argv is this module's own fixed command
        finally:
            os._exit(127)
    stdin = sys.stdin.fileno()
    out = sys.stdout.buffer
    with _raw(stdin):
        watching = [fd, stdin]
        while True:
            try:
                ready, _, _ = select.select(watching, [], [])
            except InterruptedError:
                continue
            if stdin in ready:
                data = os.read(stdin, 1024)
                if data:
                    try:
                        os.write(fd, data)
                    except OSError:  # the program ended between select and write: drain what it said, then stop
                        watching.remove(stdin)
                else:
                    watching.remove(stdin)  # the keyboard closed: let the program finish on its own
            if fd in ready:
                try:
                    data = os.read(fd, 4096)
                except OSError:
                    data = b""
                if not data:
                    break
                out.write(data)
                out.flush()
                on_text(data.decode("utf-8", "replace"))
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status)


# -- The host half. --


def _say(text: str) -> None:
    print(text, flush=True)


def leftovers(home: Path) -> list[Path]:
    """Any claude program in ``home``: the same test as the meter unit's ExecStartPre."""
    found = [p for p in home.rglob("claude") if p.is_file() or p.is_symlink()] if home.is_dir() else []
    share = home / ".local" / "share" / "claude"
    return found + ([share] if (share.exists() or share.is_symlink()) and share not in found else [])


def remove_program(home: Path) -> None:
    for path in leftovers(home):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    left = leftovers(home)
    if left:
        raise LoginError(f"could not remove the claude program from {home}: {', '.join(map(str, left))}")


def check_sign_in(credentials: Path) -> None:
    """Raise when the meter could not use the stored sign-in. Nothing read from the file is returned or printed."""
    if not credentials.is_file():
        raise LoginError(f"no {credentials} after the sign-in: Claude Code stored it somewhere else")
    credentials.chmod(0o600)
    try:
        stored = cast("object", json.loads(credentials.read_text()))
    except (OSError, ValueError) as exc:
        raise LoginError(f"the stored sign-in could not be read: {type(exc).__name__}") from None
    found = cast("dict[str, object]", stored).get("claudeAiOauth") if isinstance(stored, dict) else None
    oauth = cast("dict[str, object]", found) if isinstance(found, dict) else {}
    listed = oauth.get("scopes")
    scopes = [str(s) for s in cast("list[object]", listed)] if isinstance(listed, list) else []
    if not oauth.get("refreshToken"):
        raise LoginError("the sign-in has no refresh token, so the meter could not keep it alive")
    if scopes and "user:profile" not in scopes:
        raise LoginError("the sign-in lacks the user:profile scope: use `claude auth login --claudeai`")


def box(user: str, home: Path, unit: str, *, run: Runner = relay) -> int:
    if os.geteuid() != 0:
        raise LoginError("run it with sudo: it acts as the meter account, which has no login shell")
    as_user = ["sudo", "-u", user, "-H", "env", f"HOME={home}", "DISABLE_AUTOUPDATER=1"]
    program = home / ".local" / "bin" / "claude"
    try:
        _say(f"1/4 Removing anything a stopped sign-in left in {home}, then installing Claude Code there")
        remove_program(home)
        if subprocess.run(
            [*as_user, "bash", "-c", f"set -o pipefail; curl -fsSL {INSTALLER} | bash"], check=False
        ).returncode:
            raise LoginError("Claude Code could not be installed: check the host can reach claude.ai")
        _say("2/4 Signing in: your browser opens the approval page. Approve, then paste the code here")
        scanner = Scanner()

        def name_link(text: str) -> None:
            for found in scanner.feed(text):
                if (url := link_in(found)) is not None:
                    _say(f"\r\n{OPEN_MARK}{url}\r")

        if run([*as_user, str(program), "auth", "login", "--claudeai"], name_link, columns=WIDE):
            raise LoginError("the sign-in did not finish")
        signed_in = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        _say("3/4 Checking the stored sign-in")
        check_sign_in(home / ".claude" / ".credentials.json")
        _say("  the sign-in has a refresh token and the scope the meter needs")
    finally:
        remove_program(home)
    _say(f"4/4 Claude Code removed again; one reading with {unit}")
    if subprocess.run(["systemctl", "start", unit], check=False).returncode:  # noqa: S607 - systemd's tool, on PATH
        _say(f"  {unit} did not start cleanly: see `journalctl -u {unit}`. The sign-in itself is stored")
    _say(f"{DONE_MARK}{signed_in}")
    return 0


# -- The person's half. --


def ensure_aws(profile: str) -> None:
    probe = ["aws", "sts", "get-caller-identity", "--profile", profile]
    if subprocess.run(probe, capture_output=True, check=False).returncode == 0:
        return
    _say(f"Your AWS sign-in ({profile}) has lapsed: renewing it")
    if subprocess.run(["aws", "sso", "login", "--profile", profile], check=False).returncode:  # noqa: S607 - the AWS CLI
        raise LoginError(f"`aws sso login --profile {profile}` did not finish")


def session_command(profile: str, region: str, target: str, python: str) -> list[str]:
    remote = f"sudo {shlex.quote(python)} -I -m nousergon_lib.spend.claude_login box"
    return [
        "aws", "ssm", "start-session", "--profile", profile, "--region", region, "--target", target,
        "--document-name", "AWS-StartInteractiveCommand",
        "--parameters", json.dumps({"command": [remote]}),
    ]  # fmt: skip


def mac(
    profile: str,
    region: str,
    target: str,
    python: str,
    *,
    run: Runner = relay,
    open_page: Callable[[str], bool] = webbrowser.open,
) -> int:
    ensure_aws(profile)
    scanner = Scanner()
    finished: list[str] = []

    def watch(text: str) -> None:
        for found in scanner.feed(text):
            if found.startswith(OPEN_MARK) and (url := link_in(found)) is not None:
                open_page(url)
            elif (when := signed_in_at(found)) is not None:
                finished.append(when)

    status = run(session_command(profile, region, target, python), watch)
    if not finished:
        raise LoginError(f"the sign-in did not finish on the host (session exit {status}); run the same line again")
    _say(f"\r\nSigned in at {finished[-1]}. In the meter's config set:\r\n  login_reset_at: {finished[-1]}\r")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m nousergon_lib.spend.claude_login", description=(__doc__ or "").split("\n\n")[0]
    )
    sub = parser.add_subparsers(dest="half", required=True)
    on_host = sub.add_parser("box", help="on the host, as root")
    on_host.add_argument("--user", default=DEFAULT_USER)
    on_host.add_argument("--home", type=Path, default=Path(DEFAULT_HOME))
    on_host.add_argument("--unit", default=DEFAULT_UNIT)
    person = sub.add_parser("mac", help="on the person's computer")
    person.add_argument("--target", required=True, help="the host's instance id")
    person.add_argument("--profile", required=True, help="the AWS profile that may start the session")
    person.add_argument("--region", default="us-east-1")
    person.add_argument("--python", required=True, help="the Python of the library install on the host")
    args = parser.parse_args(argv)
    try:
        if args.half == "box":
            return box(args.user, args.home, args.unit)
        return mac(args.profile, args.region, args.target, args.python)
    except LoginError as exc:
        print(f"\r\nStopped: {exc}\r", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
