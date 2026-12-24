"""Which units of a host still use a repository that is being retired?

    python -m nousergon_lib.retired_uses --config FILE [--publish]

:mod:`nousergon_lib.host_deploy` refuses a retired repository's name in the files that a deploy
installs. It cannot see what else reached the host: a drop-in from before the move, a unit file that
something wrote over, or a process that runs a script from the old checkout. This reads the host once
a day, for every unit that systemd has loaded: its unit file, its drop-ins and the command lines of its
processes. Comments and issue references do not count; :func:`nousergon_lib.host_deploy.retired_names_in`
has the rule for both checks.

The config file is YAML (:class:`Config`)::

    check_id: retired-uses
    bucket: example-bucket
    cadence_minutes: 1440
    grace_minutes: 120
    names: [old-home]
    releases: [/opt/*/releases/*]

A unit has moved when its file, with links followed, matches one of ``releases``, or when another unit
of that release is installed and the release ships this one too: then something replaced its file, which
is reported whatever the new file says. A product whose release installs no unit has not moved. There are
two measurements, and :func:`nousergon_lib.run_check.run_check` derives the verdict from them:

``moved``   attention names each moved unit with a use, and where. No moved unit at all is unknown.
``others``  the units that have not moved and still have a use. They are named, and are no fault.

A unit file or a process that cannot be read makes its measurement unknown, and a host that hides its
processes makes the run an error. It needs no privileges, so it does not open environment files, which
hold secrets, nor the files a process has open. What it says of a use is the unit, the place and the
retired name, never the line.
"""

from __future__ import annotations

import argparse
import errno
import fnmatch
import json
import sys
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, NamedTuple

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.host_deploy import retired_names_in
from nousergon_lib.host_release import run_command, template
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.yaml_strict import safe_load_unique

CGROUPS = Path("/sys/fs/cgroup")
PROCESSES = Path("/proc")
#: What reading a control group or a process that has ended says.
ENDED = {errno.ENOENT, errno.ENODEV, errno.ESRCH}

Text = Annotated[str, StringConstraints(min_length=1)]


class Config(BaseModel):
    """The operator's config file."""

    model_config = ConfigDict(extra="forbid", strict=True)

    check_id: str
    bucket: str
    #: How often the caller really runs this, and how late a run may be before its record is stale.
    cadence_minutes: Annotated[int, Field(gt=0)]
    grace_minutes: Annotated[int, Field(gt=0)]
    #: Names of the retired repositories, and of their old checkouts where those differ.
    names: list[Text] = Field(min_length=1)
    #: `fnmatch` patterns of the files that releases install; `*` crosses folders.
    releases: list[Text] = Field(min_length=1)


class Unit(NamedTuple):
    name: str
    file: Path
    drop_ins: tuple[Path, ...]
    #: Its control group, or "" when nothing of it runs.
    group: str


def loaded_units() -> list[Unit]:
    """Every loaded unit that has a file. A timer keeps its service loaded between runs."""
    listed = run_command(["systemctl", "list-units", "--all", "--plain", "--no-legend", "--full"])
    names = [line.split()[0] for line in listed.splitlines() if line.strip()]
    shown = run_command(["systemctl", "show", "--property=Id,FragmentPath,DropInPaths,ControlGroup", "--", *names])
    units: dict[str, Unit] = {}
    for block in shown.split("\n\n"):
        values = dict(line.split("=", 1) for line in block.splitlines())
        if values.get("FragmentPath"):  # a unit that was only referred to has none
            units[values["Id"]] = Unit(values["Id"], Path(values["FragmentPath"]),
                                       tuple(map(Path, values["DropInPaths"].split())),
                                       values.get("ControlGroup", ""))  # a timer has no such property
    return list(units.values())


def from_release(unit: Unit, releases: Sequence[str]) -> bool:
    """Whether the unit's file, with links followed, matches one of the patterns."""
    file = str(unit.file.resolve())
    return any(fnmatch.fnmatchcase(file, pattern) for pattern in releases)


def _read(path: Path) -> bytes:
    """The content, or nothing once the process or control group has ended. Any other failure is raised."""
    try:
        return path.read_bytes()
    except OSError as exc:
        if exc.errno not in ENDED:
            raise
        return b""


def _command_lines(group: str) -> Iterator[str]:
    """What the processes of a unit were started with. One that ends meanwhile is left out."""
    if not group:
        return
    for members in (CGROUPS / group.lstrip("/")).rglob("cgroup.procs"):
        for process in _read(members).decode("ascii").split():
            line = _read(PROCESSES / process / "cmdline")
            yield line.replace(b"\0", b" ").decode("utf-8", errors="replace")


def uses(unit: Unit, names: Sequence[str]) -> list[str]:
    """Where the unit names a retired repository, as `drop-in old.conf: old-home`."""
    places = [("unit file", unit.file.read_text(encoding="utf-8", errors="replace"))]
    places += [(f"drop-in {path.name}", path.read_text(encoding="utf-8", errors="replace")) for path in unit.drop_ins]
    if unit.name.endswith(".service"):  # a slice's control group holds other units
        places += [("process", line) for line in _command_lines(unit.group)]
    return sorted({f"{place}: {name}" for place, text in places for _, name in retired_names_in(text, names)})


def measure(config: Config, now: datetime) -> list[Measurement]:
    found: dict[bool, list[str]] = {True: [], False: []}
    unread: dict[bool, list[str]] = {True: [], False: []}
    total = {True: 0, False: 0}
    # Where these are missing, every process looks as if it had ended: control groups of the first version, or a
    # /proc that hides the processes of others (ProtectProc=, hidepid=).
    for sign in (CGROUPS / "cgroup.controllers", PROCESSES / "1" / "cmdline"):
        _ = sign.read_bytes()
    units = loaded_units()
    installed = {unit.name for unit in units if from_release(unit, config.releases)}
    folders = {unit.file.resolve().parent for unit in units if unit.name in installed}
    shipped = {file.name for folder in folders if folder.is_dir() for file in folder.iterdir()}
    for unit in units:
        replaced = unit.name not in installed and not shipped.isdisjoint({unit.name, template(unit.name)})
        moved = replaced or unit.name in installed
        total[moved] += 1
        try:
            places = ["its file is not the release's"] * replaced + uses(unit, config.names)
        except OSError as exc:
            unread[moved].append(f"{unit.name} could not be read: {failure_location(exc)}")
            continue
        if places:
            found[moved].append(f"{unit.name} ({', '.join(places)})" if moved else unit.name)
    if not total[True]:
        unread[True].append("no loaded unit comes from a release")
    print(json.dumps({"component": config.check_id, "step": "read", "moved": total[True], "others": total[False],
                      "moved_uses": sorted(found[True]), "other_uses": sorted(found[False])}), flush=True)

    def measurement(key: str, moved: bool) -> Measurement:
        counted = f"{len(found[moved])} of {total[moved]} units do not run on their release alone" if moved else (
            f"{len(found[moved])} of {total[moved]} units use a retired repository")
        return Measurement(
            key=key, state="unknown" if unread[moved] else "attention" if moved and found[moved] else "ok",
            detail="; ".join([*unread[moved], counted, *sorted(found[moved])]),
            observed_at=now, max_age=timedelta(minutes=config.cadence_minutes), final_at=now)

    return [measurement("moved", True), measurement("others", False)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.retired_uses", description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--publish", action="store_true", help="store the record; only the unit file passes this")
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        parser.error("unrecognized arguments")  # argparse's own text repeats them
    try:
        config = Config.model_validate(safe_load_unique(args.config.read_text(encoding="utf-8")))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(json.dumps({"component": "retired_uses", "step": "config", "status": "error",
                          "reason": failure_location(exc)}), flush=True)
        return 1
    now = datetime.now(timezone.utc)  # before run_check starts, which refuses an ok that became final later
    return run_check(
        config.check_id, lambda: measure(config, now), label="Uses of retired repositories",
        expected=("moved", "others"), bucket=config.bucket, cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes, publish=args.publish)


if __name__ == "__main__":
    sys.exit(main())
