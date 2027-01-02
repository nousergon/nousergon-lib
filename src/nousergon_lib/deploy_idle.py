"""The first step of a deploy run: is there anything to do at all?

A reconciler compares one cheap revision first and does the full comparison only for a new revision or at a
slower resync, as Flux (`interval`) and Argo CD (`timeout.reconciliation`) do. `host_deploy deploy` asks
:func:`unchanged` before it imports anything else, and ends there on a yes. A yes needs all of these:

* the last full run ended ok less than :data:`RESYNC_SECONDS` ago, in this boot;
* the current release is the proven one, no activation is open and no problem waits to be published;
* every file of the release, and what else :func:`files` names, is the very file that run left: one that was
  removed, replaced, written or added since, or whose owner or mode changed, has another inode or change time;
* every link that was proven is in the unit directory, every declared unit is active, and every worker is in the
  invocation that was proven;
* the product's folder on the source branch has the id that names the current release;
* every health command of the release passes, and its report names a worker's main process and this release.

Anything else, an unreadable file or answer included, means the full run at once, which finds and reports the
cause. What still waits for the resync: a newer release of a product that leaves its version to the host, a link
that someone added to the unit directory, a unit that systemd holds in another version than its file, and damage to
what only a new release needs, the source checkout and the packages in the virtualenv (which this run and the health
commands use).

What :func:`remember` keeps, ``<root>/idle.json``, holds the read token that asks GitHub: minting one costs more
than the question. The file is root's alone, and the token ends within the hour. :func:`forget` removes
it before each result is published. Both happen under the deploy lock, so no run that failed leaves one, nor does
another run that ended before it. To force a full run, delete the file.

This module imports only the standard library, and little of it: its imports are most of what a run costs.
"""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TypedDict
from urllib.parse import quote

#: Below the hour that GitHub gives a token, and with a timer of up to 30 minutes below the 90 minutes that
#: `host_release.INTERVAL_MINUTES` gives a run to publish its result.
RESYNC_SECONDS = 3300
API = "api.github.com"
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
UNITS = Path("/etc/systemd/system")


def _record(root: Path) -> Path:
    return root / "idle.json"


def forget(root: Path) -> None:
    _record(root).unlink(missing_ok=True)


class Idle(TypedDict):
    """What a full run that ended ok leaves for the next runs."""

    component: str
    #: When that run began, before `token` was made.
    started: float
    #: The product's, as ``OWNER/NAME/git/trees/BRANCH:FOLDER`` of GitHub's API.
    folder: str
    token: str
    files: dict[str, list[int]]
    #: Every unit that the release declares.
    units: list[str]
    #: The release's health commands and report, and the configuration file that the report must name.
    health: list[list[str]]
    report: list[str] | None
    config: str


def remember(root: Path, idle: Idle) -> None:
    staged = root / "idle.json.new"
    staged.unlink(missing_ok=True)
    with open(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
        json.dump(idle, file)
    _ = staged.replace(_record(root))


def files(root: Path) -> dict[str, list[int]]:
    """The inode and change time of all that a full run reads below `root`: the link to the current release,
    everything in that release but the packages its `venv` links to, and the credential helper's settings."""
    release = Path(os.readlink(root / "current"))
    paths = [str(root / "current"), str(root / "github-app.yaml"), str(release)]
    for at, folders, names in os.walk(release):
        paths += [os.path.join(at, name) for name in (*folders, *names)]
    return {path: [found.st_ino, found.st_ctime_ns] for path, found in ((path, os.lstat(path)) for path in paths)}


def untold(root: Path) -> list[Path]:
    """The notes that no publication has told yet (`Deployer.note`), the oldest first. An `OSError` when that can't
    be read, which `Path.glob` would pass over."""
    try:
        names = sorted(os.listdir(root / "problems"))
    except FileNotFoundError:
        names = []
    older = root / "problem.txt"  # the one note that an older version may have left
    return [*([older] if older.exists() else []), *(root / "problems" / name for name in names if name.endswith(".txt"))]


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


def _output(argv: Sequence[str]) -> str:
    return subprocess.run(argv, capture_output=True, text=True, check=True).stdout.strip()


def _work(root: Path, idle: Idle) -> str:
    """What the full run has to look at, or nothing. The cheapest questions come first."""
    release = Path(os.readlink(root / "current")).name
    proven = json.loads((root / "installed.json").read_bytes())
    if not 0 <= time.time() - idle["started"] < RESYNC_SECONDS:
        return "resync"
    if (proven["release"], proven["boot"]) != (release, BOOT_ID.read_text().strip()):
        return "unproven"
    if (root / "activation.json").exists() or untold(root):
        return "unfinished"
    if files(root) != idle["files"]:
        return "files"
    if any(os.readlink(UNITS / link) != target for link, target in proven["links"].items()):
        return "links"
    pids: set[str] = set()
    if idle["units"]:
        shown = _output(["systemctl", "show", "--property=Id,ActiveState,InvocationID,MainPID", *idle["units"]])
        found = [dict(line.split("=", 1) for line in unit.splitlines()) for unit in shown.split("\n\n")]
        active = {unit["Id"]: unit for unit in found if unit["ActiveState"] == "active"}
        workers: dict[str, str] = proven["invocations"]
        if set(active) != set(idle["units"]) or any(active[unit]["InvocationID"] != workers[unit] for unit in workers):
            return "units"
        pids = {active[unit]["MainPID"] for unit in workers}
        if "0" in pids:  # a process that systemd lost
            return "units"
    if _remote_id(idle["folder"], idle["token"]) != release.partition("-")[0]:  # a chosen version follows the id
        return "configuration"
    for argv in idle["health"]:
        _ = _output(argv)
    if idle["report"]:
        report = json.loads(_output(idle["report"]))
        if (pids and str(report["pid"]) not in pids) or report["release"] != idle["config"]:
            return "health"
    return ""


def unchanged(argv: Sequence[str]) -> bool:
    """Whether the run that `host_deploy` was started for with `argv` has nothing to do. It logs the answer."""
    if "deploy" not in argv or "--config" not in argv or "--set-aside" in argv:  # a person's step always runs
        return False
    config = Path(argv[argv.index("--config") + 1])
    if config.parts[-3:-1] != ("current", "config"):
        return False
    root = config.parents[2]
    try:
        idle: Idle = json.loads(_record(root).read_bytes())
        line: dict[str, object] = {"component": idle["component"], "step": "compare"}
    except (OSError, ValueError, LookupError, TypeError):  # none is kept after a run that was not ok
        return False
    try:
        work = _work(root, idle)
    except Exception as failure:  # noqa: BLE001 -- the full run finds out what is wrong, and says it
        work = type(failure).__name__
    print(json.dumps({**line, "outcome": "unchanged"} if not work else {**line, "outcome": "full_run", "reason": work}),
          flush=True)
    return not work


def exit_if_unchanged() -> None:
    if unchanged(sys.argv[1:]):
        raise SystemExit(0)
