"""Read the current state of a host's product units and optionally publish it.

    python -m nousergon_lib.box_units --config FILE [--publish]

Every systemd unit whose file is in one of the configured folders is read in one
``systemctl show``, with its state, memory and CPU, and each timer's last start in one
``systemctl list-timers``, and printed as one document. A value
that systemd or the kernel does not give is ``null``, never 0. A unit in a failed state is
a row, not a finding: each component has its own alarm. Missing source data makes the
single ``systemd-read`` measurement ``unknown``, never healthy, and
:func:`nousergon_lib.run_check.run_check` derives the verdict and sets the exit status.

The config file is YAML (:class:`Config`)::

    check_id: box-units
    bucket: example-bucket
    cadence_minutes: 15
    grace_minutes: 5
    unit_paths: [/etc/systemd/, /run/systemd/generator/]
    pointer_keys: [EXAMPLE_CREDENTIAL_SECRET]

The folders are where an operator puts units; a distribution's own are in ``/usr/lib/systemd/``. So a new product's units
are read without a change here.

Names come from both ``list-units`` and ``list-unit-files`` because systemd unloads a
finished unit that nothing refers to. A template itself (``name@.service``, ``name@.timer``) is left out;
its instances are kept. ``show`` writes its timestamps as ``@<seconds>``, but not a timer's last start, which
stays a local date whatever ``--timestamp`` says. So that one comes from ``list-timers``, in microseconds.

A second measurement, ``unit-secrets``, is ``attention`` when a unit holds a literal credential where others can
read it: in ``Environment=`` or on a command line (``ExecStart=`` and its five siblings), which ``systemctl show``
prints to every local user, or in an ``EnvironmentFile`` that other users can read. On a command line that is
``KEY=value``, ``--key=value``, ``--key value`` or a URL with its password; a value that a shell or systemd fills in
(``$VAR``, ``$(command)``), ``-`` and ``none`` are not. A literal credential is a URL with its password, or a value under a key that names one
(ending in TOKEN, SECRET, SECRET_KEY, ACCESS_KEY, API_KEY, PRIVATE_KEY, PASSWORD, PASSWD, PASS or DSN) that is not a
pointer. A pointer is a path, an SSM or ARN name or a reference (``$VAR``, a ``%`` specifier). A key whose value is
the bare name of a credential that the job looks up (``EXAMPLE_CREDENTIAL_SECRET=ROUTER_CONSUMER_X``) is listed in
``pointer_keys``: no rule tells such a name from a password in capitals, so the config says which keys hold names.
A file that others can read but holds no literal credential is fine; one that cannot be read leaves the measurement
unknown, unless the check, run unprivileged, cannot reach it because a directory on its way belongs to root or to the
unit's own user, gives no search to its group or others and carries no ACL: no other user reaches that file. An absent
file exposes nothing. An unknown record names each unit, file and reason it could not measure. The values are compared in memory only; the
finding names the unit and the kind.

With ``log_agent_config``, the path of the Amazon CloudWatch agent's JSON file, a third measurement, ``unit-logs``, is
``attention`` when a service's name fits none of the file's journald selections, so what it writes never leaves the host.
A selection is a ``collect_list`` entry whose ``include`` filters match on the unit's name in the entry, such as
``"(_SYSTEMD_)?UNIT":"(example-|other)``. An entry with ``units`` is none: journalctl settles those patterns when the agent
starts, and a unit whose first line comes later is left out. Nor is one with ``matches``, which sends chosen lines only.

With --publish, failed.json lists up to 40 failed services and the last 30 lines of each failed
invocation. A line that may hold a credential is withheld. An unreadable journal gives null lines
without changing the measurements. Step logs give only counts and states.
"""

from __future__ import annotations

import argparse
import errno
import importlib
import json
import math
import os
import pwd
import re
import shlex
import stat
import sys
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal, Protocol, cast

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

from nousergon_lib import rehearsal
from nousergon_lib.check_settings import CheckSettings
from nousergon_lib.config_args import read_config
from nousergon_lib.fleet_check_result import CHECKS_PREFIX, failure_location
from nousergon_lib.host_release import CommandFailed, run_command, template
from nousergon_lib.run_check import Measurement, run_check

#: A unit's command lines, each written once per command: ``ExecStart={ path=… ; argv[]=… ; ignore_errors=no ; … }``.
COMMANDS = ("ExecStartPre", "ExecStart", "ExecStartPost", "ExecReload", "ExecStop", "ExecStopPost")
#: The properties read for every unit, in one call.
PROPERTIES = (
    "Id", "LoadState", "ActiveState", "SubState", "Result", "UnitFileState", "InvocationID", "TriggeredBy",
    "ActiveEnterTimestamp", "StateChangeTimestamp", "ExecMainStartTimestamp", "ExecMainExitTimestamp",
    "CPUUsageNSec", "MemoryCurrent", "TasksCurrent", "NRestarts", "ControlGroup",
    "Environment", "EnvironmentFiles", "User", *COMMANDS,
)
#: The properties systemd writes once per value, such as ``EnvironmentFiles=<path> (ignore_errors=yes|no)``.
REPEATED = frozenset({"EnvironmentFiles", *COMMANDS})
#: How systemd ends a command. An argument can hold a line break, so the line alone does not end it.
COMMAND_STARTS = tuple(f"{name}={{ path=" for name in COMMANDS)
COMMAND_END = re.compile(r" ; status=\S* \}$")
#: A key that names a credential, by its end only: ``GITHUB_TOKEN`` is one, ``GITHUB_TOKEN_FILE`` is a pointer.
CREDENTIAL_SUFFIX = r"(?:TOKEN|SECRET|SECRET_KEY|ACCESS_KEY|API_KEY|PRIVATE_KEY|PASSWORD|PASSWD|PASS|DSN)"
SECRET_KEY = re.compile(CREDENTIAL_SUFFIX + "$", re.IGNORECASE)
#: An option whose last word names a credential: ``--api-key`` is one, ``--bypass`` and ``--token-file`` are not.
SECRET_OPTION = re.compile(r"^-(?:[^=]*[-_.])?" + CREDENTIAL_SUFFIX.replace("_", "[-_]") + "$", re.IGNORECASE)
# Look ahead so a pointer containing another assignment cannot hide that assignment.
LOG_VALUE = re.compile(CREDENTIAL_SUFFIX + r"""(?:\\?['"])?\s*[:=]\s*(?=((?:"[^"]*"|'[^']*')(?=[\s,;}\]]|$)|\S+))""",
                       re.IGNORECASE)
#: A URL that carries its own password: ``scheme://user:password@host``, the user possibly empty.
URL_PASSWORD = re.compile(r"://[^/\s:@]*:[^\s@]+@")
#: A value that points at a secret rather than holding it: a path, an SSM or ARN name, or a variable or systemd
#: specifier reference. A bare name in capitals is not one: ``GITHUB_TOKEN=ABC123DEF`` is a literal token.
POINTER = re.compile(r"^(?:/|\./|~/|ssm:|arn:|\$\{?\w+\}?$|%[a-zA-Z]$)")
#: An option and the word behind it, also when both stand inside quotes or a list: ``"--token" x``, ``["--token","x"]``.
OPTION_VALUE = re.compile(r"""(?<![\w.-])(-[\w.-]+)[\\"']*(?:\s*,\s*|\s+)(?=(\S+))""")
#: An assignment, as in ``--env=API_TOKEN=x`` or ``https://host/?token=x``: each ``=`` may be the one behind the key.
ASSIGNMENT = re.compile(r"""([\w.-]+)[\\"':+]*=(?=(\S+))""")
#: What can stand around a value without being part of it.
WRAPPING = "\\\"';[]{}()"
#: Where a value ends inside its word: the next parameter of a URL or a list, or the next part of a shell line. A value
#: can begin with one of these.
VALUE = re.compile(r".[^&;,|<>#)]*")
#: A value on a command line that is no secret: what a shell or ``printf`` fills in (``$VAR``, ``sk-$VAR``,
#: ``$(command)``, ``%s``), or what a script writes for no credential or for standard input.
NO_LITERAL = re.compile(r"^(?:\$|`|%s|none$|-$)|\$[A-Za-z_({$]", re.IGNORECASE)
#: What reading a directory's access ACL raises when it has none: none is set, or its filesystem (ramfs) holds none.
NO_ACL = frozenset({errno.ENODATA, errno.EOPNOTSUPP, errno.ENOTSUP})
#: What systemd and the kernel write for a value they do not give.
MISSING = frozenset({"", "[not set]", "infinity", "18446744073709551615"})
CGROUP_ROOT = Path("/sys/fs/cgroup")
MEMINFO = Path("/proc/meminfo")
Kind = Literal["service", "timer", "slice"]
Nonempty = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]
USEC = 1_000_000
JOURNAL_LINES = 30


class _Timer(BaseModel):
    """What ``systemctl list-timers`` says of one timer; ``last`` is in microseconds, null or 0 before its first start."""

    model_config = ConfigDict(extra="ignore")

    unit: str
    last: int | None = None


_TIMERS = TypeAdapter(list[_Timer])


class Config(CheckSettings):
    """The operator's config file."""

    bucket: Nonempty
    #: Folders whose units are read, each with its last slash.
    unit_paths: Annotated[list[Annotated[str, StringConstraints(pattern=r"^/(?:.*/)?$")]], Field(min_length=1)]
    #: Keys whose value names a credential held elsewhere, never the credential itself.
    pointer_keys: list[Nonempty] = Field(default_factory=list)
    #: The log agent's own file on this host. Without it, whether a unit's lines are sent is not measured.
    log_agent_config: Annotated[Path, Field(strict=False)] | None = None


class Row(BaseModel):
    """One unit's facts, frozen: a snapshot is never edited after it is read."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    unit: str
    kind: Kind
    template: str | None
    active_state: str | None
    sub_state: str | None
    result: str | None
    enabled_state: str | None
    started_by: list[str] | None
    invocation_id: str | None
    since: str | None
    changed: str | None
    last_trigger: str | None
    cpu_seconds: float | None
    avg_cpu_share_pct: float | None
    last_run_seconds: float | None
    memory_current_bytes: int | None
    memory_peak_bytes: int | None
    tasks: int | None
    restarts: int | None


class Host(BaseModel):
    """What the host itself says; a value it does not give is null."""

    model_config = ConfigDict(extra="forbid", strict=True)

    vcpus: int | None
    load_1m: float | None
    mem_available_bytes: int | None


class Document(BaseModel):
    """One snapshot: when it was taken, the host's own figures and one row per unit, by name."""

    model_config = ConfigDict(extra="forbid", strict=True)

    generated_utc: str
    host: Host
    rows: list[Row]


class _S3(Protocol):
    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...  # noqa: N803


def _value(text: str | None) -> str | None:
    return None if text is None or text.strip() in MISSING else text.strip()


def _number(text: str | None) -> int | None:
    """A count systemd wrote; a negative or unreadable one is no answer."""
    value = _value(text)
    if value is None:
        return None
    try:
        number = int(value)
    except ValueError:
        return None
    return number if number >= 0 else None


def _timestamp(text: str | None) -> datetime | None:
    """A ``@<seconds>`` timestamp; ``@0`` is missing."""
    value = _value(text)
    if value is None or not value.startswith("@"):
        return None
    try:
        count = float(value[1:])
        if not math.isfinite(count) or count <= 0:
            return None
        return datetime.fromtimestamp(count, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


def _peak(group: str | None) -> int | None:
    """The control group's memory peak, or None with no group, an escaped one, or no file."""
    if group is None:
        return None
    relative = Path(group.lstrip("/"))
    if relative.is_absolute() or ".." in relative.parts:
        return None
    try:
        return _number((CGROUP_ROOT / relative / "memory.peak").read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return None


def _host() -> Host:
    available = None
    try:
        for line in MEMINFO.read_text(encoding="utf-8").splitlines():
            fields = line.split()
            if len(fields) == 3 and fields[0] == "MemAvailable:" and fields[2] == "kB":
                kilobytes = _number(fields[1])
                available = kilobytes * 1024 if kilobytes is not None else None
                break
    except (OSError, UnicodeError):
        pass
    try:
        load = os.getloadavg()[0]
    except OSError:
        load = None
    return Host(vcpus=os.cpu_count(), load_1m=load if load is not None and math.isfinite(load) else None,
                mem_available_bytes=available)


def _row(name: str, values: Mapping[str, str], now: datetime, cpus: int | None, last_trigger: datetime | None) -> Row:
    since = _timestamp(values.get("ActiveEnterTimestamp"))
    start = _timestamp(values.get("ExecMainStartTimestamp"))
    end = _timestamp(values.get("ExecMainExitTimestamp"))
    nanoseconds = _number(values.get("CPUUsageNSec"))
    cpu = nanoseconds / 1_000_000_000 if nanoseconds is not None else None
    kind = cast(Kind, name.rsplit(".", 1)[1])
    active = _value(values.get("ActiveState"))
    share = None
    if kind == "service" and active == "active" and since is not None and cpu is not None and cpus:
        elapsed = (now - since).total_seconds()
        if elapsed > 0:
            share = round(cpu / elapsed / cpus * 100, 1)
    triggered = _value(values.get("TriggeredBy"))
    source = template(name)
    ran = end - start if start is not None and end is not None and end > start else None
    return Row(
        unit=name, kind=kind, template=source if source != name else None,
        active_state=active, sub_state=_value(values.get("SubState")), result=_value(values.get("Result")),
        enabled_state=_value(values.get("UnitFileState")), started_by=triggered.split() if triggered else None,
        invocation_id=_value(values.get("InvocationID")), since=_iso(since),
        changed=_iso(_timestamp(values.get("StateChangeTimestamp"))),
        last_trigger=_iso(last_trigger),
        cpu_seconds=cpu, avg_cpu_share_pct=share,
        last_run_seconds=ran.total_seconds() if ran is not None else None,
        memory_current_bytes=_number(values.get("MemoryCurrent")),
        memory_peak_bytes=_peak(_value(values.get("ControlGroup"))), tasks=_number(values.get("TasksCurrent")),
        restarts=_number(values.get("NRestarts")),
    )


def _names(folders: Sequence[str]) -> list[str]:
    """Every loaded or installed unit whose file is in one of the folders, templates themselves left out."""
    found: set[str] = set()
    for command in ("list-units", "list-unit-files"):
        flags = ["--all"] if command == "list-units" else []
        answer = run_command(["systemctl", command, *flags, "--plain", "--no-legend", "--full",
                              "--type=service,timer,slice"])
        for line in answer.splitlines():
            if not line.strip():
                continue
            name = line.split()[0]
            # A template of any kind (``name@.timer`` too) is no unit, and ``systemctl show`` refuses it.
            if name.endswith((".service", ".timer", ".slice")) and "@." not in name:
                found.add(name)
    if not found:
        return []
    blocks = _blocks(run_command(["systemctl", "show", "--property=Id,FragmentPath", "--", *sorted(found)]))
    if len(blocks) != len(found) or any(not block.get("Id") for block in blocks):
        raise ValueError("systemd did not say where every unit's file is")
    # An alias answers with the name of the unit it stands for.
    return sorted({block["Id"] for block in blocks if block.get("FragmentPath", "").startswith(tuple(folders))})


def _last_triggers() -> dict[str, datetime]:
    """When each timer that has started its unit last did so, by name."""
    listed = _TIMERS.validate_json(run_command(["systemctl", "list-timers", "--all", "--output=json"]))
    return {timer.unit: datetime.fromtimestamp(timer.last / USEC, timezone.utc) for timer in listed if timer.last}


def _blocks(answer: str) -> list[dict[str, str]]:
    """``systemctl show`` split into one mapping per unit; a repeated key is no answer at all."""
    blocks: list[dict[str, str]] = []
    current: dict[str, str] = {}
    lines = iter([*answer.splitlines(), ""])
    for line in lines:
        if line.startswith(COMMAND_STARTS):
            while not COMMAND_END.search(line):
                more = next(lines, None)
                if more is None:
                    raise ValueError("a command line does not end")
                line += " " + more  # noqa: PLW2901 - the rest of the same value
        if not line.strip():
            if current:
                blocks.append(current)
                current = {}
            continue
        key, separator, value = line.partition("=")
        if key in REPEATED and key in current:
            current[key] += "\n" + value
            continue
        if not separator or key in current:
            raise ValueError("a property block is not readable")
        current[key] = value
    return blocks


def _literal(key: str, value: str, pointer_keys: frozenset[str]) -> bool:
    """Whether a key names a credential and its value is one, not a pointer to it."""
    return bool(SECRET_KEY.search(key) and value and key not in pointer_keys and not POINTER.match(value))


def _holds_credential(pairs: Iterable[str], pointer_keys: frozenset[str]) -> bool:
    """Whether any ``KEY=value`` holds a literal credential. The values are compared here and never kept."""
    for pair in pairs:
        key, _, value = pair.partition("=")
        if URL_PASSWORD.search(value) or _literal(key, value, pointer_keys):
            return True
    return False


def _command_holds_credential(line: str, pointer_keys: frozenset[str]) -> bool:
    """The same for one command, as systemd prints it: its words joined by spaces, with quotes only inside a word."""
    _, start, rest = line.partition("argv[]=")
    command, end, _ = rest.rpartition(" ; ignore_errors=")
    if not start or not end:
        raise ValueError("not a command")
    if any(not found[0].split(":", 2)[2].startswith("$") for found in URL_PASSWORD.finditer(command)):
        return True
    # A word behind an option that begins with a dash is the next option. In an assignment it is the value.
    pairs = [(found[1], found[2]) for found in OPTION_VALUE.finditer(command)
             if SECRET_OPTION.match(found[1]) and not found[2].lstrip("\\\"'").startswith("-")]
    pairs += [(found[1], found[2]) for found in ASSIGNMENT.finditer(command)]
    pointers = frozenset(key.upper() for key in pointer_keys)
    for name, word in pairs:
        key = name.lstrip("-").replace("-", "_").upper()
        found = VALUE.match(word.strip(WRAPPING))
        value = found[0].strip(WRAPPING) if found else ""
        if not NO_LITERAL.search(value) and _literal(key, value, pointers):
            return True
    return False


def _file_holds_credential(path: str, pointer_keys: frozenset[str]) -> bool:
    """Whether an environment file holds a literal credential, read as systemd reads one: ``KEY=value`` lines."""
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return _holds_credential((
        pair for line in lines if line.strip() and not line.lstrip().startswith(("#", ";"))
        for pair in shlex.split(line.strip().removeprefix("export "))[:1]), pointer_keys)


def _owners(user: str) -> frozenset[int]:
    """Root and the unit's own user, who may hold the unit's secrets. A user that can't be looked up adds nobody."""
    try:
        return frozenset({0, pwd.getpwnam(user).pw_uid}) if user else frozenset({0})
    except KeyError:
        return frozenset({0})


def _unreached(path: str, owners: frozenset[int]) -> str | None:
    """Why a file this process may not reach could be readable by another user, or ``None`` when it can't be.

    The directory that refused is the first ancestor of the file's real path whose child cannot be read. It must
    belong to root or to the unit's own user, give no search to its group or to others, and carry no ACL; then no
    other user reaches the file, whatever its own mode. The answer names the directory, its owner and its mode."""
    real = Path(os.path.realpath(path))
    for directory, child in zip(real.parents[::-1], [*real.parents[::-1][1:], real]):
        try:
            _ = os.stat(child)
        except PermissionError:
            try:
                status = os.stat(directory)
            except OSError as exc:
                return f"{directory} not readable ({errno.errorcode.get(exc.errno or 0, 'error')})"
            where = f"behind {directory} (uid {status.st_uid}, mode {stat.S_IMODE(status.st_mode):04o})"
            try:
                _ = os.getxattr(directory, "system.posix_acl_access")
            except OSError as exc:
                if exc.errno not in NO_ACL:
                    return f"{where}, ACL not readable"
            else:
                return f"{where} with an ACL"
            if status.st_uid in owners and not status.st_mode & (stat.S_IXGRP | stat.S_IXOTH):
                return None
            return where
        except OSError as exc:
            return f"{child} not readable ({errno.errorcode.get(exc.errno or 0, 'error')})"
    return "not readable"


def _secret_findings(values: Mapping[str, str], pointer_keys: frozenset[str]) -> tuple[list[str], list[str]]:
    """What in one unit exposes a credential, by kind only, and what could not be measured, by path and reason.

    A literal credential in ``Environment=`` or on a command line is a finding whatever any file's mode:
    ``systemctl show`` prints both to every local user. One in an environment file that others can read is one too. An absent file exposes nothing,
    whether or not the unit may start without it."""
    found: list[str] = []
    problems: list[str] = []
    try:
        if _holds_credential(shlex.split(values.get("Environment", "")), pointer_keys):
            found.append("credential in Environment=")
    except ValueError:
        problems.append("Environment= not parsed")
    exposed = False
    for name in COMMANDS:
        try:
            for line in filter(None, values.get(name, "").splitlines()):
                exposed = _command_holds_credential(line, pointer_keys) or exposed
        except ValueError:
            problems.append(f"{name}= not parsed")
    if exposed:
        found.append("credential on a command line")
    for line in values.get("EnvironmentFiles", "").splitlines():
        path, _, _ = line.strip().partition(" (")
        if not path:
            continue
        try:
            mode = os.stat(path).st_mode
        except FileNotFoundError:
            continue
        except PermissionError:
            why = _unreached(path, _owners(values.get("User", "")))
            problems += [] if why is None else [f"{path} {why}"]
            continue
        except OSError as exc:
            problems.append(f"{path} not readable ({errno.errorcode.get(exc.errno or 0, 'error')})")
            continue
        if not mode & stat.S_IROTH:
            continue
        try:
            if _file_holds_credential(path, pointer_keys):
                found.append("credential in an environment file readable by other users")
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            problems.append(f"{path} not read ({type(exc).__name__})")
    return found, problems


def _secrets_measurement(blocks: Mapping[str, Mapping[str, str]], complete: bool, now: datetime,
                         max_age: timedelta, pointer_keys: frozenset[str]) -> Measurement:
    named: list[str] = []
    unread: list[str] = []
    for name, values in sorted(blocks.items()):
        found, problems = _secret_findings(values, pointer_keys)
        unread += [f"{name}: {problem}" for problem in problems]
        named += [f"{name}: {kind}" for kind in found]
    if named:
        state, detail = "attention", "; ".join(named)
    elif complete and not unread:
        state, detail = "ok", "no unit holds a credential"
    elif unread:
        state, detail = "unknown", "not measured: " + "; ".join(unread)
    else:
        state, detail = "unknown", "systemd could not be read"
    return Measurement(key="unit-secrets", state=state, detail=detail, observed_at=now, max_age=max_age,
                       final_at=now, condition="unit_secrets" if named else None, pages=True)


def _logs_measurement(agent_config: Path, document: Document, complete: bool, now: datetime,
                      max_age: timedelta) -> Measurement:
    """Whether the log agent selects every service by name; a file that can't be read leaves it unknown."""
    state: Literal["ok", "attention", "unknown"] = "unknown"
    try:
        entries = json.loads(agent_config.read_text(encoding="utf-8"))["logs"]["logs_collected"].get("journald", {"collect_list": []})["collect_list"]
        selections = [
            [(re.compile(found["expression"]), found["type"] == "include") for found in entry.get("filters", [])]
            for entry in entries if not {"units", "matches"} & set(entry)]
        # The agent tries its filters on the whole entry, one JSON object a line.
        lines = {row.unit: json.dumps({"MESSAGE": "x", "_SYSTEMD_UNIT": row.unit}, separators=(",", ":"))
                 for row in document.rows if row.kind == "service"}
        unsent = [unit for unit, line in lines.items() if not any(
            any(include for _, include in chosen) and all(bool(found.search(line)) is include for found, include in chosen)
            for chosen in selections)]
    except (OSError, ValueError, KeyError, TypeError, AttributeError, re.error) as exc:
        detail = f"the log agent's file could not be read: {failure_location(exc)}"
    else:
        if unsent:
            state, detail = "attention", "the log agent leaves out: " + ", ".join(unsent)
        elif complete:
            state, detail = "ok", "the log agent selects every service"
        else:
            detail = "systemd did not answer every unit"
    return Measurement(key="unit-logs", state=state, detail=detail, observed_at=now, max_age=max_age, final_at=now,
                       condition="unit_logs" if state == "attention" else None)


def read_units(config: Config, now: datetime) -> tuple[Document, Measurement, Measurement]:
    """One snapshot, its completeness verdict and the credential verdict; a missing block never looks healthy."""
    host = _host()
    rows: list[Row] = []
    by_id: dict[str, dict[str, str]] = {}
    complete = False
    detail = "no units found"
    try:
        names = _names(config.unit_paths)
        if names:
            answer = run_command(["systemctl", "show", "--timestamp=unix",
                                  "--property=" + ",".join(PROPERTIES), "--", *names])
            blocks = _blocks(answer)
            by_id = {block["Id"]: block for block in blocks if _value(block.get("Id")) is not None}
            triggers = _last_triggers() if any(name.endswith(".timer") for name in names) else {}
            rows = [_row(name, by_id[name], now, host.vcpus, triggers.get(name)) for name in names if name in by_id]
            complete = (len(blocks) == len(by_id) == len(names) and set(by_id) == set(names)
                        and all(row.active_state is not None for row in rows if row.kind == "service"))
            detail = f"{len(rows)} units read" if complete else "systemd did not answer every unit"
    except (CommandFailed, OSError, ValueError) as exc:
        detail = f"systemd could not be read: {failure_location(exc)}"
    document = Document(generated_utc=now.astimezone(timezone.utc).isoformat(), host=host, rows=rows)
    max_age = timedelta(minutes=config.cadence_minutes)
    measured = Measurement(key="systemd-read", state="ok" if complete else "unknown", detail=detail,
                           observed_at=now, max_age=max_age, final_at=now)
    return document, measured, _secrets_measurement(by_id, complete, now, max_age, frozenset(config.pointer_keys))


def _safe_line(line: str, rules: Sequence[re.Pattern[str]]) -> str:
    """Check the whole line before cutting it. Even a rule whose filter would excuse it counts."""
    if (URL_PASSWORD.search(line)
            or any(not POINTER.match(match[1].strip("'\"")) for match in LOG_VALUE.finditer(line))
            or any(rule.search(line) for rule in rules)):
        return "(line withheld)"
    return line[:500]


def _journal(invocation: str | None, rules: Sequence[re.Pattern[str]]) -> list[str] | None:
    if not invocation:
        return None
    try:
        # journalctl's + joins the service's lines and the manager's in journal order.
        answer = run_command(["journalctl", "--output=cat", "--no-pager", "-n", str(JOURNAL_LINES),
                              f"_SYSTEMD_INVOCATION_ID={invocation}", "+", f"INVOCATION_ID={invocation}"])
    except (CommandFailed, OSError, ValueError):
        return None
    # A single journal entry can span several lines.
    return [_safe_line(line, rules) for line in answer.splitlines()[-JOURNAL_LINES:]]


def _failed(rows: Sequence[Row]) -> list[dict[str, object]]:
    failed = [row for row in rows if row.kind == "service" and row.active_state == "failed"][:40]
    if not failed:
        return []
    with Path(__file__).with_name("secret-rules.toml").open("rb") as source:
        rules = [re.compile(rule["regex"]) for rule in tomllib.load(source)["rules"]]
    if not rules:
        raise ValueError("no secret rules")
    return [{"unit": row.unit, "result": row.result, "since": row.since, "invocation_id": row.invocation_id,
             "lines": _journal(row.invocation_id, rules)} for row in failed]


def _log(step: str, **fields: object) -> None:
    print(json.dumps({"component": "box-units", "step": step,
                      "run_id": os.environ.get("INVOCATION_ID"), **fields}), flush=True)


def measure(config: Config, now: datetime, publish: bool) -> list[Measurement]:
    """Read once, log it, and publish the document with ``publish``; else print it."""
    document, measured, secrets = read_units(config, now)
    _log("read", state=measured.state, units=len(document.rows), unit_secrets=secrets.state)
    if publish:
        client = cast("_S3", importlib.import_module("boto3").client("s3"))
        token = rehearsal.rehearsal_token()

        def put(name: str, body: str) -> None:
            key = rehearsal.namespaced_key(f"{CHECKS_PREFIX}{config.check_id}/{name}", token)
            _ = client.put_object(Bucket=config.bucket, Key=key, Body=body.encode(), ContentType="application/json")

        put("units.json", document.model_dump_json())
        if measured.state == "ok":
            failed = _failed(document.rows)
            put("failed.json", json.dumps(failed))
            _log("published", units=len(document.rows), failed=len(failed))
        else:
            _log("published", units=len(document.rows))
    else:
        print(document.model_dump_json(), flush=True)
    if config.log_agent_config is None:
        return [measured, secrets]
    return [measured, secrets, _logs_measurement(config.log_agent_config, document, measured.state == "ok", now,
                                                 timedelta(minutes=config.cadence_minutes))]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.box_units", description=__doc__, allow_abbrev=False)
    loaded = read_config(parser, argv, Config, component="box-units")
    if loaded is None:
        return 1
    config, publish = loaded
    now = datetime.now(timezone.utc)  # before run_check starts, which refuses an ok that became final later
    return run_check(
        config.check_id, lambda: measure(config, now, publish), label="Host units",
        expected=("systemd-read", "unit-secrets", *(("unit-logs",) if config.log_agent_config else ())),
        bucket=config.bucket, cadence_minutes=config.cadence_minutes, grace_minutes=config.grace_minutes,
        publish=publish,
    )


if __name__ == "__main__":
    sys.exit(main())
