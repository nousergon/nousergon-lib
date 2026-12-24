"""The first step of a deploy run: is there anything to do at all?

A reconciler compares one cheap revision first and does the full comparison only for a new revision or at a
slower resync, as Flux (`interval`) and Argo CD (`timeout.reconciliation`) do. `host_deploy deploy` asks
:func:`unchanged` before it imports anything else, and ends there on a yes. A yes needs all of these:

* the last full run ended ok less than :data:`RESYNC_SECONDS` ago, in this boot;
* the product's folder on the source branch has the id that names the current release, and no activation is
  open and no problem waits to be published;
* every worker is active in the invocation that was last proven.

Anything else, an unreadable file or answer included, means the full run, which finds and reports the cause. So
a changed unit link, a failing health probe or a stopped timer is found within the resync, and a new
configuration, a restarted worker or a failed deploy at the next run.

What :func:`remember` keeps, ``<root>/idle.json``, holds the read token that asks GitHub: minting one costs more
than the rest of the check. The file is root's alone, and the token ends within the hour. :func:`forget` removes
it before each full run, so a run that fails or is stopped leaves none.

This module imports only the standard library, and little of it: its imports are most of what a run costs.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import quote

#: Below the hour that GitHub gives a token, and with a timer of up to 30 minutes below the 90 minutes that
#: `host_release.INTERVAL_MINUTES` gives a run to publish its result.
RESYNC_SECONDS = 3300
API = "api.github.com"
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")


def _record(root: Path) -> Path:
    return root / "idle.json"


def forget(root: Path) -> None:
    _record(root).unlink(missing_ok=True)


def remember(root: Path, *, component: str, folder: str, token: str, started: float) -> None:
    """Let the next runs be short: the full one that began at `started`, before `token` was made, ended ok.
    `folder` is the product's, as ``OWNER/NAME/git/trees/BRANCH:FOLDER`` of GitHub's API."""
    staged = root / "idle.json.new"
    staged.unlink(missing_ok=True)
    with open(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
        json.dump({"component": component, "folder": folder, "token": token, "started": started}, file)
    _ = staged.replace(_record(root))


def folder_of(repository: str, branch: str, folder: Path) -> str:
    return f"{repository}/git/trees/{quote(f'{branch}:{folder.as_posix()}', safe='')}"


def _remote_id(folder: str, token: str) -> str:
    """The Git tree id of the folder. No redirect is followed, so the token goes nowhere else."""
    connection = http.client.HTTPSConnection(API, timeout=10)
    try:
        connection.request("GET", f"/repos/{folder}", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "host-deploy"})
        answer = connection.getresponse()
        return str(json.load(answer)["sha"]) if answer.status == 200 else ""
    finally:
        connection.close()


def _workers_as_proven(invocations: dict[str, str]) -> bool:
    if not invocations:
        return True
    shown = subprocess.run(["systemctl", "show", "--property=Id,ActiveState,InvocationID", *invocations],  # noqa: S607 -- root's PATH
                           capture_output=True, text=True, check=True, timeout=30).stdout
    found = [dict(line.split("=", 1) for line in unit.splitlines()) for unit in shown.strip().split("\n\n")]
    return {unit["Id"]: unit["InvocationID"] for unit in found if unit["ActiveState"] == "active"} == invocations


def unchanged(argv: Sequence[str]) -> bool:
    """Whether the run that `host_deploy` was started for with `argv` has nothing to do. It logs the yes."""
    with contextlib.suppress(Exception):  # the full run finds out what is wrong, and says it
        if "deploy" not in argv or "--config" not in argv:
            return False
        config = Path(argv[argv.index("--config") + 1])
        if config.parts[-3:-1] != ("current", "config"):
            return False
        root = config.parents[2]
        record = json.loads(_record(root).read_bytes())
        release = Path(os.readlink(root / "current")).name
        proven = json.loads((root / "installed.json").read_bytes())
        age = time.time() - record["started"]
        if (0 <= age < RESYNC_SECONDS
                and proven["release"] == release and proven["boot"] == BOOT_ID.read_text().strip()
                and not any((root / name).exists() for name in ("activation.json", "problem.txt"))
                and _workers_as_proven(proven["invocations"])
                and _remote_id(record["folder"], record["token"]) == release):
            print(json.dumps({"component": record["component"], "step": "compare", "outcome": "unchanged",
                              "release": release, "full_run_in_seconds": round(RESYNC_SECONDS - age)}), flush=True)
            return True
    return False


def exit_if_unchanged() -> None:
    if unchanged(sys.argv[1:]):
        raise SystemExit(0)
