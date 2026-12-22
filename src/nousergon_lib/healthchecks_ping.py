"""Tell Healthchecks how a systemd unit's run ended, from a drop-in shared by every monitored unit::

    ExecStopPost=-+/path/to/python -I -m nousergon_lib.healthchecks_ping %N /etc/example/ping-url

The file holds the ping URL with the ping key (``https://hc-ping.com/<key>``) and only root reads it.
The slug is the unit's name with @ as -. Sent: slug, success or failure, exit status, systemd's result
and the run id. A failure pages at once, whatever the grace time; ``--success-only`` sends nothing for
one, so a frequent job pages only when it stays silent longer than its grace time. A run that never
did its work, declined by ``ExecCondition=`` or exit 75 (EX_TEMPFAIL, such as a busy lock), sends
nothing either way: it proves nothing, and one that never gets its turn must go silent.

It always exits 0, within 10 seconds, retries once and prints only the outcome. Standard library
only, so it starts fast. ``-I`` and ``http.client`` keep root away from anything the job's own user
could plant: no module from the working directory, no file from HOME, no proxy setting, no redirect.
"""

from __future__ import annotations

import http.client
import os
import signal
import sys
import threading
from urllib.parse import urlsplit
from uuid import UUID

LIMIT_SECONDS = 10


def send(url: str, body: str) -> str:
    """The outcome of up to two attempts, never an error's text: it can hold the URL."""
    parts = urlsplit(url)
    connect = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    outcome = "failed"
    for _ in range(2):
        try:
            connection = connect(parts.netloc, timeout=4)
            connection.request("POST", f"{parts.path}?{parts.query}", body)
            status = connection.getresponse().status
            outcome = "sent" if status == 200 else f"refused, HTTP {status}"
            if status < 500 and status != 429:
                break
        except (OSError, http.client.HTTPException) as error:
            outcome = f"failed, {type(error).__name__}"
    return outcome


def ping(unit: str, url_file: str, success_only: bool) -> str:
    result, status = os.environ["SERVICE_RESULT"], os.environ.get("EXIT_STATUS", "none")
    if result == "exec-condition" or status == "75":
        return "skipped, the run did no work"
    if result != "success" and success_only:
        return "held, the run failed"
    with open(url_file, encoding="utf-8") as file:
        base = file.read().strip()
    slug = unit.replace("@", "-") + ("" if result == "success" else "/fail")
    return send(f"{base}/{slug}?rid={UUID(os.environ['INVOCATION_ID'])}", f"exit {status}, {result}")


def finish(outcome: str) -> None:
    print(f"healthchecks ping: {outcome}", flush=True)
    os._exit(0)  # at once, whatever the other thread is doing


def expired(_signal: int, _frame: object) -> None:
    finish("failed, out of time")


def work() -> None:
    try:
        finish(ping(sys.argv[1], sys.argv[2], "--success-only" in sys.argv[3:]))
    except Exception as error:  # noqa: BLE001 -- a ping never fails the job
        finish(f"failed, {type(error).__name__}")


def main() -> None:
    _ = signal.signal(signal.SIGALRM, expired)
    _ = signal.alarm(LIMIT_SECONDS)
    # In a thread: a name lookup blocks its own thread, and the handler has to run meanwhile.
    threading.Thread(target=work).start()
    _ = signal.pause()


if __name__ == "__main__":
    main()
