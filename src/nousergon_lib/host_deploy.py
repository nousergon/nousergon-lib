"""Deploy a product from the `deploy:` section of its configuration file, with no product code.

`python -m nousergon_lib.host_deploy --config FILE deploy [--set-aside]|check|contract` maps the section
to a `host_release.ReleaseSpec`. The product's folder holds that file and either static
systemd units in `units/` or a `render` command that writes them; its hash lock must include
this package, because each release is validated and later deployed by its own copy. A unit file
must be plain or a template, not an explicit instance (`x@i.timer`), and `Alias=` and `Also=` are
refused: the names a release brings to systemd are its file names and the instances it enables.

A release is proven live in two steps: its workers become ready within `health.seconds`, then they
stay ready for `health.soak_seconds` (defaulting to `health.seconds`).

The first run on an empty host is the same `deploy`, from any Python with this package and any
copy of the file: it creates `<root>`, the checkout and the release, and the deploy timer the
release enables takes over. Rerun it if it stops.

Commands are argv lists, run without a shell. `{release}` in them is the release directory
(`{release}/config` is the product's folder, `{release}/venv` its virtualenv), `{config}` is the
release's own copy of this file and, in `render`, `{units}` is the directory to write. `prepare`
runs earlier, as root, to finish the virtualenv (for example to generate code into it): there only
`{venv}`, its path, is replaced, a command may be repeated, and one that outlasts
`host_release.PREPARE_SECONDS` exits 124.

`deploy_unit: {}` adds the product's own `<product>-deploy.service` and `.timer`, which run this module every
30 minutes (`DeployUnit`), so no product describes them; `enable` still lists the timer. A running deployer from
before this key refuses such a release, so the release that brings this version goes live first.

`release` names one version and its lock's checksum, or the `versions` the host may take by itself, as a shell
pattern (`Release`). The host then takes the newest release that matches (`newest_release`), never an older one than
the one that runs. It writes that version and checksum into the release's own copy of this file, never into the
fetched one, and proves it as any other. To hold a version or go back to one, name it in place of the pattern. As
with the keys above, every deployer that runs must know `versions` before a file uses it.

`check_unit` writes the template unit `<name>@.service` for a product that runs many `run_check` monitors (`CheckUnit`),
and `timers` writes one timer for each entry of its `at` and enables it, so `enable` does not list those (`Timers`).
systemd judges a calendar expression when the host loads the timer, as with one written by hand. Here too the
release that brings this version goes live first: an older deployer would install the next one without those timers.

`qualify_changes` says how many commands at the end of `qualify` change something outside this host,
such as a database migration.

`--config LIST deploy-missing --repository CHECKOUT` installs each product of a host that nothing
keeps up to date yet: `ProductList` is the file. A product is left alone once it is live, because its
own timer deploys it. The others are still tried when one fails, and the run then exits 1.

A candidate is a machine built to prove that a host can be rebuilt, which must not act as that host.
Both commands take `--candidate FILE`, which holds the id of such a machine (`is_candidate`). There,
`deploy` installs but prints its result instead of publishing it, and `deploy-missing` only
rehearses every product: it builds and qualifies it, without the `qualify_changes` commands, and
installs no unit. Once the disk belongs to another machine, both do their work.

A `deploy` with nothing to do ends at once, before this module's imports: `deploy_idle` says when. The first
run that starts 55 minutes after the last full one is a full one again.

A failure is reported by section, position in it (counted from 0) and exit status, never by a
value or a command's output. Qualification command 0 is the release's own `check`; the section's
`qualify` list follows it. Run `check` on a file to see why it was refused.

Sections of the file other than `deploy` belong to the product and are not read.

`--config SETTINGS check-repository` checks a configuration repository whole, before a merge:
`RepositorySettings` is its settings file, at the root. It builds each product as its host will, in a
temporary directory and from the tracked files: lock, digest, install, render, `check`, deploy alarm.
Where the release names `versions`, that is the newest one of the period, asked with `GITHUB_TOKEN`. With `--since`
the version that the file named there counts as the running one, as it does on the host: a newer one stays.
A product that is not staged has an alarm: its own `deploy-alarm.json`, or else the settings' `deploy_alarm`,
one file with `{product}` in it. What creates the alarms must choose the same way.
A product is a folder with a `config.yaml`, so that name is kept for products. What its deploy
section doesn't say is in `check.yaml` beside it (`ProductCheck`). `prepare` and `qualify` need the
host and are not run. The host's sites and first-boot file are given to the programs that read them
(`host_files`). All products are checked, and one failure fails the run. A failed command's
output is shown, because the reader has the repository. `retired_repositories` names repositories
no tracked file or a unit it renders may name, outside comments and issue or pull request references, and
`retired_uses` lists the files or folders still allowed to name them, each with a reason.
`artifact_registry`, when configured, validates the repository's artifact registry and its lineage.
`same_values` checks that copies of a setting in tracked files agree in value and type, even with `--since`.
It reads `.yaml` as YAML, `.json` as JSON and other files as TOML; dotted keys can index lists from 0.
Every enabled unit and worker of a product that is not staged must have a component row in an `observability.d`
folder, with `origin` `systemd:<unit>` or the same name with only its final `.timer` or `.service` suffix swapped.
A product whose own check failed is not compared, and a missing or invalid registry adds no coverage diagnostics.
`product_lists` maps each product list to the folder of the product whose release installs it: every product
the list names is read with that installer's own nousergon-lib, strictly as `deploy-missing` reads it, so a key the
installer does not know fails the check. With `--since COMMIT` this runs when the settings file, the list,
the installer's folder or a listed product's `config.yaml` changes, even when the installer is otherwise skipped.
`--since COMMIT` builds only the products that the change since that commit can reach (`reached`); everything
that is not about one product is still checked whole. A run without it, on a schedule, covers the rest.
With `log_agent`, products that render units or use `deploy_unit` are always built so every service can be checked.
Two products that bring the same unit fail the check, because the host has one folder for all. Of a product that
`--since` leaves out, only the units in its `units/` folder and those that this module writes are known.
"""

from __future__ import annotations

from nousergon_lib import deploy_idle

if __name__ == "__main__":  # before the imports below, which cost more than the whole question
    deploy_idle.exit_if_unchanged()

import argparse
import fnmatch
import io
import json
import os
import posixpath
import re
import shlex
import shutil
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, suppress
from dataclasses import replace
from datetime import datetime, timezone
from functools import cache, partial
from pathlib import Path
from threading import Lock
from typing import Annotated, TypeVar, cast

import yaml
from pydantic import (
    AfterValidator,
    AliasPath,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    model_validator,
)
from typing_extensions import Self

from nousergon_lib import component_registry, host_files, host_release, newest_release
from nousergon_lib.artifact_freshness import registry_problems
from nousergon_lib.github_app import CredentialConfig, GitHubAppTokenError, build_app_jwt
from nousergon_lib.github_http import api_json
from nousergon_lib.host_release import (
    GITHUB_RELEASE_URL_TEMPLATE,
    Choice,
    CommandFailed,
    Deployer,
    HealthObservation,
    Preflight,
    ProbeFailed,
    Refused,
    ReleasePin,
    ReleaseSpec,
    Reload,
    Run,
    Units,
    reason,
    run_command,
)
from nousergon_lib.required_env import required_env
from nousergon_lib.run_check import UNIT_SUCCESS_EXITS
from nousergon_lib.yaml_strict import safe_load_unique

Argv = tuple[str, ...]


def _plain(path: Path) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_./+-]+", str(path)):
        raise ValueError("may hold only letters, digits and _ . / + -: a unit file reads the rest as syntax")
    return path


#: A path that products write into unit files and command lines as it stands.
PlainPath = Annotated[Path, AfterValidator(_plain)]


class _Section(BaseModel):
    """Refuses unknown keys, except when a running deployer reads another release's section: that
    release may use keys only its own version knows, and its own version checks them when it is
    qualified. Refusing them here would leave a host unable to ever deploy that release."""

    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    @model_validator(mode="before")
    @classmethod
    def _known_keys(cls, section: object, info: ValidationInfo) -> object:
        if isinstance(section, dict):
            keys = list(cast(dict[object, object], section))
            unknown = [str(number) for number, key in enumerate(keys) if key not in cls.model_fields]
            if unknown and not info.context:
                raise ValueError(f"unknown key at position {', '.join(unknown)}")
        return cast(object, section)


class Release(_Section):
    """One version, or `versions`: then `choose` adds the version, so a release's own copy of the file holds both. The
    line in the file is one JSON object, because the host writes the version into it."""

    version: str = ""
    lock_sha256: Annotated[str, StringConstraints(pattern=r"^([0-9a-f]{64})?$")] = ""
    #: The versions that the host may take by itself, as a shell pattern such as `0.0.1.post*`.
    versions: Annotated[str, StringConstraints(pattern=r"^[0-9.a-z*?]+$")] | None = None
    #: With `versions`: the host looks at what was published before the last full period of so many hours (UTC), so it
    #: installs one release in each period and not every one. It sees that release within the hour.
    every_hours: int = Field(default=6, ge=1, le=24)
    staged: bool = False

    @model_validator(mode="after")
    def _one_way(self) -> Self:
        if bool(self.version) != bool(self.lock_sha256):
            raise ValueError("version and lock_sha256 are set together")
        if not self.version and self.versions is None:
            raise ValueError("names a version with its lock_sha256, or versions")
        return self


class Source(_Section):
    #: `owner/name` on GitHub.
    repository: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")]
    #: In the product's own folder.
    config: PlainPath
    branch: str = "main"

    @model_validator(mode="after")
    def _own_folder(self) -> Self:
        if self.config.is_absolute() or ".." in self.config.parts or self.config.parent == Path():
            raise ValueError("config must be a relative path inside the product's own folder")
        return self


class Credentials(_Section):
    """The GitHub App that reads a private source repository (`github_app.CredentialConfig`)."""

    ssm_prefix: str
    #: Written into unit files as it stands.
    region: Annotated[str, StringConstraints(pattern=r"^[a-z0-9-]+$")]


class Metric(_Section):
    namespace: str
    region: str


class Health(_Section):
    """What proves a release live, beyond what `host_release.Deployer.observe` proves of its units."""

    #: How long a release may take to become ready, and later, on each run, a busy one to answer.
    seconds: float = Field(default=120, gt=0, le=900)
    #: How long the release must stay ready after it becomes ready; without it, `seconds`.
    soak_seconds: float | None = Field(default=None, gt=0, le=900)
    #: How long after a release goes live two unhealthy runs in a row bring the release before it back
    #: (`host_release.Watch`). Not for a product whose release changes its database: the older release may not
    #: read what the newer one left. Without it an unhealthy release stays and is only reported. It takes at least
    #: two intervals of the deploy timer to have an effect.
    watch_seconds: float = Field(default=0, ge=0, le=86400)
    #: Each must exit 0. A run with nothing else to do starts them without the deploy lock (`deploy_idle`).
    commands: tuple[Argv, ...] = ()
    #: Prints JSON with the `pid` that is ready and the configuration path (`release`) it started
    #: from. Required with `workers`: nothing else says which release a process runs. A report that
    #: exits non-zero but prints a JSON object says which release runs in the same `release` field.
    report: Argv | None = None


class ReloadSection(_Section):
    """A release the running workers can take in place (`host_release.Reload`)."""

    #: Exits 0 when the running release may be reloaded to this one; `{origin}` is the running
    #: release's configuration file.
    check: Annotated[Argv, Field(min_length=1)]
    #: How long the health report may take to name this release after `systemctl reload`.
    #: At least two commands (the reload and one probe a poll later), each with a second inside the
    #: kill grace: 2 x (10 + 1) + 5 = 27, rounded up to 30.
    seconds: int = Field(default=300, ge=30, le=3600)
    #: Prints the release directories the running workers still read, one per line; prune keeps them.
    in_use: Argv | None = Field(default=None, min_length=1)


class LockSource(_Section):
    """Where a release's hash lock is: an asset it publishes, or a file of the configuration repository."""

    package: str = ""
    lock_asset: Annotated[str, StringConstraints(pattern=r"^([A-Za-z0-9_][A-Za-z0-9_.-]*)?$")] = ""
    #: Optional: a release asset is fetched from `GITHUB_RELEASE_URL_TEMPLATE` unless this names another.
    release_url_template: str = GITHUB_RELEASE_URL_TEMPLATE
    lock_path: Path | None = None

    @model_validator(mode="after")
    def _one_lock(self) -> Self:
        if bool(self.lock_asset) == (self.lock_path is not None):
            raise ValueError("takes exactly one lock source: lock_asset or lock_path")
        if self.lock_path and (self.lock_path.is_absolute() or ".." in self.lock_path.parts):
            raise ValueError("lock_path must be relative to the configuration repository")
        return self


def _in_home_folder(path: Path) -> bool:
    """Whether systemd's `ProtectHome=yes` hides `path`."""
    plain = Path(posixpath.normpath(str(path)))
    return any(plain.is_relative_to(folder) for folder in ("/home", "/root", "/run/user"))


#: A product or a unit, as it stands in unit names and paths.
Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")]
Bytes = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]*[KMG]$")]


class DeployUnit(_Section):
    """What differs between products in the units that deploy them. Building a product's whole virtualenv has
    peaked at 197 to 263 MiB of memory that can't be reclaimed; one that also unpacks npm packages needs more."""

    every_minutes: int = Field(default=30, ge=1, le=60)
    memory_high: Bytes = "384M"
    memory_max: Bytes = "512M"

    def texts(self, block: Deploy) -> list[tuple[str, str]]:
        """The name and the text of each unit to write."""
        name, current = f"{block.product}-deploy", block.root / "current"
        return [
            (f"{name}.service", DEPLOY_SERVICE.format(
                product=block.product, python=current / "venv/bin/python", root=block.root,
                config=current / "config" / block.source.config.name,
                memory_high=self.memory_high, memory_max=self.memory_max, memory_peak=MEMORY_PEAK,
                protect_home="no" if _in_home_folder(block.home) or _in_home_folder(block.root) else "yes",
            )),
            (f"{name}.timer", DEPLOY_TIMER.format(product=block.product, minutes=self.every_minutes)),
        ]


class CheckUnit(_Section):
    """The template unit that runs a product's monitors. An instance is a check id: `<id>.conf` in the product's
    folder sets MODULE and ARGS. A start during a run joins it."""

    name: Name
    #: For each instance. A monitor that needs much more, or keeps state between runs, has a unit of its own.
    memory_high: Bytes = "256M"
    memory_max: Bytes = "320M"
    timeout_minutes: int = Field(default=45, ge=1)
    #: Supplementary groups, such as `systemd-journal` for a monitor that reads the runs of other units.
    groups: tuple[Name, ...] = ()
    #: Starts `<notify>-ok@<id>.service` after a run that worked and `<notify>-fail@<id>.service` after one that did not.
    notify: Name | None = None

    def texts(self, block: Deploy) -> list[tuple[str, str]]:
        notify = f"OnSuccess={self.notify}-ok@%i.service\nOnFailure={self.notify}-fail@%i.service\n" if self.notify else ""
        groups = f"SupplementaryGroups={' '.join(self.groups)}\n" if self.groups else ""
        region = f"Environment=AWS_DEFAULT_REGION={block.credentials.region}\n" if block.credentials else ""
        return [
            (f"{self.name}@.service", CHECK_SERVICE.format(
                notify=notify, groups=groups, region=region, product=block.product, current=block.root / "current",
                success=" ".join(map(str, UNIT_SUCCESS_EXITS)), memory_high=self.memory_high, memory_max=self.memory_max,
                memory_peak=MEMORY_PEAK, minutes=self.timeout_minutes,
            ))
        ]


class Timer(_Section):
    name: Name
    #: An `OnCalendar=` expression.
    when: Annotated[str, StringConstraints(pattern=r"^[^\s]([^\r\n]*[^\s])?$")]


class Timers(_Section):
    """One timer for each scheduled check. Each is enabled with the release."""

    #: What a timer starts, with its name in place of `{name}`, such as `check@{name}.service`.
    unit: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.@-]*\{name\}[A-Za-z0-9_.@-]*\.service$")]
    #: A list, so that a refusal says which entry is wrong by its position.
    at: Annotated[tuple[Timer, ...], Field(min_length=1)]

    def texts(self, block: Deploy) -> list[tuple[str, str]]:  # noqa: ARG002 - as the other sections that write units
        return [
            (f"{timer.name}.timer", CHECK_TIMER.format(
                name=timer.name, when=timer.when, unit=self.unit.replace("{name}", timer.name)))
            for timer in self.at
        ]


#: Logs the most memory the run used, page cache included.
MEMORY_PEAK = """\
ExecStopPost=-/bin/sh -c 'echo "memory_peak_bytes=$$(cat "/sys/fs/cgroup$$(cut -d: -f3 /proc/self/cgroup)/memory.peak")"'"""
#: Exit 75: another deploy holds the lock. TMPDIR: /tmp is memory on many hosts and would count as the unit's.
DEPLOY_SERVICE = """\
[Unit]
Description=Bring {product} to the state of its configuration repository
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart={python} -I -m nousergon_lib.host_deploy --config {config} deploy
{memory_peak}
SuccessExitStatus=75
TimeoutStartSec=2h
CacheDirectory=%N
Environment=HOME=%C/%N TMPDIR=/var/tmp
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome={protect_home}
ProtectSystem=strict
ReadWritePaths={root} /etc/systemd/system
MemoryHigh={memory_high}
MemoryMax={memory_max}
"""
DEPLOY_TIMER = """\
[Unit]
Description=Bring {product} to the state of its configuration repository

[Timer]
OnBootSec=5min
OnUnitInactiveSec={minutes}min

[Install]
WantedBy=timers.target
"""
#: `$DAYS` adds nothing until a person writes it to the file in /run, to catch up after an outage.
CHECK_SERVICE = """\
[Unit]
Description=Run the %i check
Wants=network-online.target
After=network-online.target
{notify}
[Service]
Type=oneshot
SuccessExitStatus={success}
DynamicUser=yes
{groups}{region}EnvironmentFile=/etc/{product}/env
EnvironmentFile={current}/config/%i.conf
EnvironmentFile=-/run/{product}/%i.env
WorkingDirectory={current}/config
ExecStart={current}/venv/bin/python -I -m nousergon_lib.${{MODULE}} --publish $ARGS $DAYS
Nice=19
IOSchedulingClass=idle
MemoryHigh={memory_high}
MemoryMax={memory_max}
Environment=TMPDIR=/var/tmp
{memory_peak}
TimeoutStartSec={minutes}min
"""
CHECK_TIMER = """\
[Unit]
Description=Schedule the {name} check

[Timer]
OnCalendar={when}
Persistent=yes
Unit={unit}

[Install]
WantedBy=timers.target
"""


class Deploy(LockSource):
    product: Name
    user: str
    group: str
    home: PlainPath
    root: PlainPath
    python: str
    release: Release
    source: Source
    metric: Metric
    health: Health = Health()
    credentials: Credentials | None = None
    #: What `host_release.Units` declares; every other unit file is only linked.
    workers: tuple[str, ...] = ()
    enable: tuple[str, ...] = ()
    prepare: tuple[Argv, ...] = ()
    render: Argv | None = None
    qualify: tuple[Argv, ...] = ()
    #: This module writes the units that deploy the product; without it the product brings them.
    deploy_unit: DeployUnit | None = None
    check_unit: CheckUnit | None = None
    timers: Timers | None = None
    #: How many commands at the end of `qualify` change something outside this host. A rehearsal
    #: leaves them out. A count, not a second list: a running deployer too old to know this key
    #: still runs them all.
    qualify_changes: int = Field(default=0, ge=0)
    #: The operator's admission check, run as the deploy runs, after qualification and before
    #: activation (`host_release.Preflight`); its timeout is required with it.
    preflight: Argv | None = Field(default=None, min_length=1)
    preflight_timeout_seconds: int | None = Field(default=None, ge=1, le=host_release.PREFLIGHT_SECONDS_MAX)
    #: Activate a release the running workers can take in place by `systemctl reload` (`ReloadSection`).
    reload: ReloadSection | None = None

    @model_validator(mode="after")
    def _complete(self) -> Self:
        if self.workers and self.health.report is None:
            raise ValueError("workers require health.report")
        if self.reload and self.health.report is None:
            raise ValueError("reload requires health.report: it names the release a worker took")
        if self.qualify_changes > len(self.qualify):
            raise ValueError("qualify_changes counts more commands than qualify has")
        if self.release.versions is not None and not (self.package and self.lock_asset and self.credentials):
            raise ValueError("release.versions needs package, lock_asset and credentials")
        if (self.preflight is None) != (self.preflight_timeout_seconds is None):
            raise ValueError("preflight and preflight_timeout_seconds are set together")
        for number, unit in enumerate(self.enable):
            if self.timers and unit in {f"{timer.name}.timer" for timer in self.timers.at}:
                raise ValueError(f"enable[{number}] is a timer that timers writes and enables: remove it from enable")
        seen: set[str] = set()
        for key, texts in self.written().items():
            for number, (name, _) in enumerate(texts):
                if name in seen:
                    raise ValueError(f"{key} writes unit {number} a second time: each name can stand once")
                seen.add(name)
        return self

    def written(self) -> dict[str, list[tuple[str, str]]]:
        """The units this module writes: under each key of the section that asks for some, their names and texts."""
        sections = {"deploy_unit": self.deploy_unit, "check_unit": self.check_unit, "timers": self.timers}
        return {key: section.texts(self) for key, section in sections.items() if section}

    def units(self) -> Units:
        """What the release declares to systemd."""
        return Units(self.workers, (*self.enable, *(f"{timer.name}.timer" for timer in (self.timers.at if self.timers else ()))))


class ProductCheck(_Section):
    """A product's `check.yaml`."""

    #: Run in the built release. Each must exit 0. `{repository}` is the root of the configuration repository.
    commands: tuple[Argv, ...] = ()
    #: Its pin is 0.0.0 until its first release exists. Refused with any other pin, so it is removed then.
    first_release: bool = False
    #: The rendered units must equal the files in `expected-units/`, comments aside.
    expected_units: bool = False


class ProductList(_Section):
    """What `deploy-missing` is given."""

    #: Each product's configuration file, relative to the checkout, in the order to install them.
    products: Annotated[tuple[PlainPath, ...], Field(min_length=1)]


class LogAgent(_Section):
    #: The tracked CloudWatch agent configuration, relative to the repository root.
    config: Path
    #: Service names the agent need not collect, by `fnmatch` pattern, each with a reason.
    left_out: dict[str, Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]] = {}


class _JournalEntry(BaseModel):
    units: tuple[str, ...] = ()


class _AgentConfig(BaseModel):
    collect_list: tuple[_JournalEntry, ...] = Field(
        default=(), validation_alias=AliasPath("logs", "logs_collected", "journald", "collect_list")
    )


class ValueLocation(_Section):
    file: Path
    key: Annotated[str, StringConstraints(pattern=r"^[^.]+(\.[^.]+)*$")]

    def __str__(self) -> str:
        return f"{self.file}:{self.key}"


class SameValues(_Section):
    why: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    first: ValueLocation
    others: Annotated[tuple[ValueLocation, ...], Field(min_length=1)]


class RepositorySettings(_Section):
    """What `check-repository` is given, in a file at the repository's root."""

    #: `fnmatch` patterns of every file the repository may track, and what to say of another; `*` crosses folders.
    allowed_files: Annotated[tuple[str, ...], Field(min_length=1)]
    refusal: str
    #: The most words a file may hold, by `fnmatch` pattern; the first that matches it counts. It keeps a README one page.
    max_words: dict[str, Annotated[int, Field(gt=0)]] = {}
    #: Tracked YAML path relative to the repository root.
    artifact_registry: Path | None = None
    #: Operator-owned keys such as recovery or remediation.
    artifact_registry_extra_keys: tuple[str, ...] = ()
    #: Require the agent to collect every service a product brings, except those explicitly left out.
    log_agent: LogAgent | None = None
    #: The alarm of every product without one of its own.
    deploy_alarm: Path | None = None
    #: The host's nginx sites, loaded together in this order, and its cloud-config files (`host_files`). A pattern may
    #: match nothing yet.
    nginx_sites: tuple[str, ...] = ()
    first_boot: tuple[str, ...] = ()
    #: Short names of repositories the operator has retired, for example `old-home`.
    retired_repositories: tuple[str, ...] = ()
    #: Tracked files or folders, relative to the root, allowed to name retired repositories, with reasons.
    retired_uses: dict[str, Annotated[str, StringConstraints(min_length=1)]] = {}
    #: `fnmatch` patterns of the files below the root whose change reaches every product, such as the one that pins
    #: the checker itself. A file at the root always does. Of a product's configuration only its `deploy.release` does.
    reaches_every_product: tuple[str, ...] = ()
    product_lists: dict[str, Path] = {}
    same_values: tuple[SameValues, ...] = ()


def _release_moved(name: str, repository: Path, since: str) -> bool:
    """Whether the change since then moves the release that this product configuration pins, or it is no such file."""
    try:
        before = run_command(["git", "-C", str(repository), "show", f"{since}:{name}"])
        pins = [
            cast(Mapping[str, Mapping[str, object]], safe_load_unique(text))["deploy"]["release"]
            for text in (before, (repository / name).read_text(encoding="utf-8"))
        ]
    except (CommandFailed, OSError, KeyError, TypeError, yaml.YAMLError):
        return True
    return pins[0] != pins[1]


def reached(
    changed: Sequence[str], folders: Sequence[Path], repository: Path, since: str, every: Sequence[str]
) -> set[Path]:
    """The product folders whose check can read a changed file: their own, one that their `check.yaml` names
    after `{repository}/`, and all of them for a file at the root or one that `every` matches. A configuration
    that `every` matches is there for the release it pins; the rest of it is its own product's."""
    for name in changed:
        shared = any(fnmatch.fnmatchcase(name, kind) for kind in every)
        if "/" not in name or (shared and _release_moved(name, repository, since)):
            return set(folders)
    found: set[Path] = set()
    for folder in folders:
        beside = repository / folder / "check.yaml"
        named = re.findall(r"\{repository\}/?([^\s\"',\]}]*)", beside.read_text() if beside.exists() else "")
        reads = [folder.as_posix(), *(name.rstrip("/") for name in named)]
        if any(not path or name == path or name.startswith(path + "/") for path in reads for name in changed):
            found.add(folder)
    return found


def retired_names_in(text: str, names: Sequence[str]) -> list[tuple[int, str]]:
    """The 1-based line number and the name of each use of a retired repository in `text`."""
    if not names:
        return []
    pattern = re.compile(
        r"(?<!\w)(?<!-)(" + "|".join(map(re.escape, names)) + r")(?!\w|-|#[0-9]|/issues/|/pull/)", re.ASCII
    )
    found: list[tuple[int, str]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if line.lstrip().startswith(";"):
            continue
        for index, character in enumerate(line):
            if character == "#" and (index == 0 or line[index - 1] in " \t"):
                line = line[:index]
                break
        found += [(number, match.group(1)) for match in pattern.finditer(line)]
    return found


def _covering_key(path: str, retired_uses: Mapping[str, str]) -> str | None:
    """The key equal to `path` or naming a folder above it, if any."""
    for key in retired_uses:
        if path == key or path.startswith(key.rstrip("/") + "/"):
            return key
    return None


def _is_lock(name: str) -> bool:
    return any(fnmatch.fnmatchcase(Path(name).name, kind) for kind in ("*.lock", "*.lock.*", "*-lock.*"))


S = TypeVar("S", bound=BaseModel)


def _document(config: Path) -> object:
    try:
        return safe_load_unique(config.read_text(encoding="utf-8"))
    except yaml.YAMLError as failure:  # its message quotes the rejected line
        mark = failure.problem_mark if isinstance(failure, yaml.MarkedYAMLError) else None
        raise Refused("the configuration is not valid YAML" + (f" at line {mark.line + 1}" if mark else "")) from None


def _deploy_section(config: Path) -> object:
    document = _document(config)
    if not isinstance(document, dict) or "deploy" not in document:
        raise Refused("the configuration has no deploy section")
    return cast(dict[str, object], document)["deploy"]


def _validated(model: type[S], section: object, *place: str, other_release: bool = False) -> S:
    try:
        return model.model_validate(section, context=other_release)
    except ValidationError as refused:
        problems = refused.errors(include_url=False, include_input=False, include_context=False)
        reasons = [f"{'.'.join(map(str, (*place, *problem['loc'])))}: {problem['msg']}" for problem in problems]
        raise Refused("; ".join(reasons)) from None


def load(config: Path, *, other_release: bool = False) -> Deploy:
    """The file's `deploy` section; `other_release` tolerates keys this version does not know."""
    return _validated(Deploy, _deploy_section(config), "deploy", other_release=other_release)


def _filled(argv: Sequence[str], values: Mapping[str, Path]) -> list[str]:
    for name, value in values.items():
        argv = [part.replace(f"{{{name}}}", str(value)) for part in argv]
    return list(argv)


def choose(config: Path, current: Path | None, token: Callable[[], str]) -> Choice | None:
    """Where the file leaves the version to the host: the one to install. `current` is the same file of the release that
    runs, or of the commit before. It writes nothing."""
    block = load(config, other_release=True)
    release = block.release
    if release.versions is None:
        return None
    if release.version:
        raise Refused("deploy.release names a version and versions: remove one")
    running = load(current, other_release=True).release.version or None if current else None
    credential = token()

    def get(path: str) -> object:
        return api_json("GET", path, credential)[0]

    period = release.every_hours * 3600
    before = datetime.fromtimestamp(time.time() // period * period, timezone.utc)
    try:
        found = newest_release.find(get, block.release_url_template, block.package, block.lock_asset,
                                    pattern=release.versions, before=before, running=running)
        return Choice(found.version, newest_release.moved_release_line(config.read_text(encoding="utf-8"), *found))
    except newest_release.Failed as failure:
        raise Refused(f"deploy.release: {failure.reason}") from None


def _read_token(root: Path, repository: str, run: Run) -> str:
    """The token with which the credential helper reads the configuration repository. GitHub lets it read public ones."""
    helper = str(Path(sys.executable).with_name("git-credential-github-app"))
    return run([helper, "--config", str(root / "github-app.yaml"), "--mode", "deploy", "token", repository.split("/")[1]])


def spec(block: Deploy, *, candidate: bool = False) -> ReleaseSpec:
    """The section as a `ReleaseSpec`. Facts a release owns (its pin, install facts, commands and
    units) are read from that release's copy of the file, never from the running one. A `candidate`
    refuses to deploy a release with commands that change something outside this host."""
    name = block.source.config.name

    def release_block(release: Path) -> Deploy:
        return load(release / "config" / name, other_release=True)

    def load_pin(config: Path) -> ReleasePin:
        stated = load(config, other_release=True)
        argv, timeout = stated.preflight, stated.preflight_timeout_seconds
        # Only a release's own copy is ever admitted, and `{release}` is the folder above its config.
        values = {"release": config.parent.parent, "config": config}
        return ReleasePin(
            version=stated.release.version,
            lock_sha256=stated.release.lock_sha256,
            units=stated.units(),
            python=stated.python,
            user=stated.user,
            group=stated.group,
            home=stated.home,
            health_seconds=stated.health.seconds,
            soak_seconds=stated.health.soak_seconds,
            watch_seconds=stated.health.watch_seconds,
            package=stated.package,
            lock_asset=stated.lock_asset,
            release_url_template=stated.release_url_template,
            lock_path=stated.lock_path,
            prepare=stated.prepare,
            staged=stated.release.staged,
            preflight=Preflight(tuple(_filled(argv, values)), timeout) if argv and timeout else None,
            reload=Reload(
                tuple(_filled(stated.reload.check, values)),
                stated.reload.seconds,
                tuple(_filled(stated.reload.in_use, values)) if stated.reload.in_use else None,
            )
            if stated.reload
            else None,
        )

    def filled(argv: Sequence[str], release: Path) -> list[str]:
        return _filled(argv, {"release": release, "config": release / "config" / name})

    def render_units(release: Path, directory: Path, run: Run) -> None:
        stated = release_block(release)
        if stated.render is not None:
            refuse_two_sources(release / "config", stated)
            _ = run(_filled(filled(stated.render, release), {"units": directory}))
            write_units(stated, directory)
        else:
            static_units(release / "config", stated, directory)

    def qualify_argv(release: Path, rehearsal: bool) -> Sequence[Sequence[str]]:
        own = [
            "{release}/venv/bin/python",
            "-I",
            "-m",
            "nousergon_lib.host_deploy",
            "--config",
            "{config}",
            "check",
        ]
        stated = release_block(release)
        if candidate and not rehearsal and stated.qualify_changes:
            raise Refused("deploy.qualify_changes: a candidate only rehearses this release, with deploy-missing")
        kept = len(stated.qualify) - (stated.qualify_changes if rehearsal else 0)
        return [filled(argv, release) for argv in (own, *stated.qualify[:kept])]

    def health_probe(current: Path, run: Run) -> HealthObservation:
        release = current.resolve()
        stated, config = release_block(release), str(release / "config" / name)
        if stated.release.staged:  # its units are not installed; it was qualified before activation
            return HealthObservation(None, config)

        def passes(place: str, argv: Sequence[str]) -> str:
            try:
                return run(filled(argv, release))
            except CommandFailed as failure:
                raise Refused(f"{place} exited {failure.returncode}") from None

        for number, argv in enumerate(stated.health.commands):
            _ = passes(f"commands[{number}]", argv)
        if stated.health.report:
            try:
                state = cast(dict[str, object], json.loads(run(filled(stated.health.report, release))))
            except CommandFailed as failure:  # which release runs is read from what it printed, never shown
                raise ProbeFailed(f"report exited {failure.returncode}", reported_release(failure.stdout)) from None
            return HealthObservation(str(state["pid"]), str(state["release"]))
        return HealthObservation(None, config)

    def credential_helper(bin_dir: Path) -> str:
        owner, repository = block.source.repository.split("/")
        app = CredentialConfig.model_validate(
            {
                "owner": owner,
                **(block.credentials.model_dump() if block.credentials else {}),
                "modes": {"deploy": {"permissions": {"contents": "read"}, "repositories": [repository]}},
            }
        )
        grants = block.root / "github-app.yaml"
        _ = grants.write_text(yaml.safe_dump({"github_app": app.model_dump()}), encoding="utf-8")
        return "!" + shlex.join(
            [str(bin_dir / "git-credential-github-app"), "--config", str(grants), "--mode", "deploy"]
        )

    return ReleaseSpec(
        product=block.product,
        root=block.root,
        source_repo=f"https://github.com/{block.source.repository}.git",
        source_branch=block.source.branch,
        config_path=block.source.config,
        load_pin=load_pin,
        render_units=render_units,
        qualify_argv=qualify_argv,
        health_probe=health_probe,
        metric_namespace=block.metric.namespace,
        metric_region=block.metric.region,
        credential_helper=credential_helper if block.credentials else None,
        choose=lambda config, current, run: choose(
            config, current and current / "config" / name, lambda: _read_token(block.root, block.source.repository, run)),
    )


def reported_release(stdout: str) -> str | None:
    """The configuration path (`release`) a failed readiness report printed, None when it printed none."""
    try:
        state = cast(object, json.loads(stdout))
    except ValueError:
        return None
    release = cast(dict[str, object], state).get("release") if isinstance(state, dict) else None
    return release if isinstance(release, str) else None


def refuse_two_sources(folder: Path, block: Deploy) -> None:
    static = (folder / "units").is_dir()
    rendered = block.render is not None
    if static and rendered:
        raise Refused(
            "units/ and render cannot be combined. Please remove one. "
            "deploy_unit, check_unit and timers are optional and can accompany either."
        )
    if not (static or rendered or block.written()):
        raise Refused("a deploy section must provide units/, render, deploy_unit, check_unit, or timers")


def write_units(block: Deploy, directory: Path) -> None:
    """Add the units that the section asks this module for to those the product brings."""
    for key, texts in block.written().items():
        for number, (name, text) in enumerate(texts):
            file = directory / name
            if file.exists():
                raise Refused(f"deploy.{key} writes unit {number}, which the product also brings")
            _ = file.write_text(text, encoding="utf-8")


def static_units(folder: Path, block: Deploy, directory: Path) -> None:
    """Write the units of a product without a `render` command to `directory`: its `units/` and `written`."""
    refuse_two_sources(folder, block)
    if (folder / "units").is_dir():
        _ = shutil.copytree(folder / "units", directory)
    directory.mkdir(exist_ok=True)
    write_units(block, directory)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="host_deploy", description="Deploy a product from its deploy section.")
    _ = parser.add_argument("--config", type=Path, required=True)
    steps = parser.add_subparsers(dest="step", required=True)
    deploy = steps.add_parser("deploy", help="reconcile this host once with the configuration repository")
    _ = deploy.add_argument(
        "--set-aside", action="store_true", help="move an open activation record aside, under the deploy lock"
    )
    missing = steps.add_parser("deploy-missing", help="install the listed products that are not live yet")
    _ = missing.add_argument("--repository", type=Path, required=True)
    for command in (deploy, missing):
        _ = command.add_argument("--candidate", type=Path)
    _ = steps.add_parser("check", help="validate the section and the static units beside it")
    whole = steps.add_parser("check-repository", help="check every product of a configuration repository")
    _ = whole.add_argument("--since", metavar="COMMIT", help="build only the products that the change since COMMIT reaches")
    contract = steps.add_parser("contract", help="print the published signals, or check an alarm against them")
    _ = contract.add_argument("--alarm", type=Path)
    args = parser.parse_args(argv)
    try:
        candidate = getattr(args, "candidate", None)
        rehearsal = candidate is not None and is_candidate(candidate)
        if args.step == "deploy-missing":
            return deploy_missing(args.config, args.repository, rehearsal=rehearsal)
        if args.step == "check-repository":
            return check_repository(args.config, since=args.since)
        set_aside = cast(bool, getattr(args, "set_aside", False))
        return step(args.step, args.config, getattr(args, "alarm", None), candidate=rehearsal, set_aside=set_aside)
    except Exception as failure:
        print(json.dumps({"ok": False, "reason": reason(failure)}, sort_keys=True), file=sys.stderr)
        return 1


def step(name: str, config: Path, alarm: Path | None, *, candidate: bool = False, set_aside: bool = False) -> int:
    block = load(config)
    if name == "deploy" and set_aside:
        deploy_idle.forget(block.root)
        return host_release.set_aside(spec(block, candidate=candidate))
    if name == "deploy":
        release, started = spec(block, candidate=candidate), time.time()
        deployer = host_release.Deployer(release)
        store = _print_result if candidate else host_release.publisher(release, deployer=deployer)

        def publish(status: str, summary: str) -> None:  # called under the deploy lock, whatever the result
            deploy_idle.forget(block.root)
            store(status, summary)
            if status == "ok" and block.credentials:
                _let_the_next_runs_be_short(block, started)

        return host_release.main(release, publish=publish, deployer=deployer)
    if name == "contract":
        return host_release.describe(block.product, block.metric.namespace, alarm)
    check(config, block)
    if block.credentials:  # run in the release's environment, so it tests what the host installs
        app_signing_works()
    print(json.dumps({"ok": True}))
    return 0


def _let_the_next_runs_be_short(block: Deploy, started: float) -> None:
    """Without it the next run is a full one again, so a failure here is logged and fails nothing. What to
    look at comes from the release that is live now, not from the running section."""
    component, outcome = f"{block.product}_deploy", {"outcome": "remembered"}
    try:
        files = deploy_idle.files(block.root)  # before they are read below, so a later change shows
        release = (block.root / "current").resolve()
        config = release / "config" / block.source.config.name
        live, values = load(config, other_release=True), {"release": release, "config": config}
        runs = not live.release.staged
        repository = live.source.repository
        token = _read_token(block.root, repository, run_command)
        deploy_idle.remember(block.root, {
            "component": component,
            "started": started,
            "folder": deploy_idle.folder_of(repository, live.source.branch, live.source.config.parent),
            "token": token,
            "files": files,
            "units": list(live.units().enabled) if runs else [],
            "health": [_filled(argv, values) for argv in live.health.commands] if runs else [],
            "report": _filled(live.health.report, values) if runs and live.health.report else None,
            "config": str(config),
        })
    except Exception as failure:  # noqa: BLE001
        outcome = {"outcome": "failed", "reason": reason(failure)}
    print(json.dumps({"component": component, "step": "compare", **outcome}), flush=True)


#: Where cloud-init keeps the id of the machine it last ran on. Until it has run on another machine, a
#: moved disk still reads as the candidate's, and the next run finds the new id.
MACHINE_ID: Path = Path("/var/lib/cloud/data/instance-id")


def is_candidate(file: Path) -> bool:
    """Whether this machine is the candidate that `file` names. Without the file it is not; with one, it is
    unless both ids can be read and differ, because a candidate that acts as the real host does harm."""
    try:
        named = file.read_text().strip()
    except FileNotFoundError:
        return False
    try:
        machine = MACHINE_ID.read_text().strip()
    except OSError:
        return True
    return not named or not machine or named == machine


def _print_result(status: str, summary: str) -> None:
    print(json.dumps({"candidate": True, "status": status, "summary": summary}, sort_keys=True), flush=True)


def _deploys_itself(wanted: ReleaseSpec) -> bool:
    """Whether the product is live with its own units, so that its own timer deploys it from here. A
    staged one has no timer, and an open activation record is a first run that was stopped."""
    current = wanted.root / "current"
    if not current.is_symlink() or host_release.Activation.path(wanted.root).exists():
        return False
    return Deployer(wanted).units(current.resolve()) is not None


def deploy_missing(listed: Path, repository: Path, *, rehearsal: bool) -> int:
    failed: list[str] = []
    for file in _validated(ProductList, _document(listed)).products:
        try:
            wanted = spec(load(repository / file, other_release=True))
            if not rehearsal and _deploys_itself(wanted):
                outcome = "deploys itself"
            else:
                _ = load(repository / file)  # this run acts on the section, so it must know every key
                if not (wanted.root / "current").is_symlink():
                    # A first install that failed is tried again: nothing runs that holding it protects, and on
                    # a new host the cause is often what another product or the network did not bring yet.
                    for held in (*wanted.root.glob("held/*"), *wanted.root.glob("releases/*/.held")):
                        held.unlink()
                run = host_release.rehearse if rehearsal else host_release.main
                outcome = ("rehearsed" if rehearsal else "installed") if run(wanted) == 0 else "failed"
        except Exception as failure:  # the other products are still installed
            outcome = f"failed: {reason(failure)}"
        if outcome.startswith("failed"):
            failed.append(str(file))
        print(json.dumps({"step": "deploy-missing", "product": str(file), "outcome": outcome}), flush=True)
    print(json.dumps({"ok": not failed, "failed": failed}), flush=True)
    return 1 if failed else 0


class _UvDeployer(Deployer):
    """Here, where the checker was installed with uv, environments are built with it too: a product's
    installs are nearly all of `check-repository`'s run time. A host keeps `Deployer`: uv is not
    installed there. The flags that make the lock the whole truth stay, and a missing uv fails the
    product as any failed command does: there is no fallback."""

    def install(self, python: str, target: Path, lock: bytes) -> None:
        _ = self.run(["uv", "--no-config", "venv", "-q", "--allow-existing", "--python", python, str(target)])
        file = target / "host.lock"
        _ = file.write_bytes(lock)
        _ = self.run(
            [
                "uv",
                "--no-config",
                "pip",
                "install",
                "-q",
                "--python",
                str(target / "bin/python"),
                "--no-deps",
                "--require-hashes",
                "-r",
                str(file),
            ]
        )


def check(config: Path, block: Deploy) -> None:
    if block.render is not None:
        return refuse_two_sources(config.parent, block)
    with tempfile.TemporaryDirectory() as directory:
        static_units(config.parent, block, units := Path(directory) / "units")
        block.units().check(units, staged=block.release.staged)


def app_signing_works() -> None:
    """Sign a throwaway App JWT the way the credential helper does, with a key made here.

    `deploy.credentials` fetches the source through the helper, which needs PyJWT and an RS256
    backend (`nousergon-lib[github-app]`). A release installed without them fails every fetch,
    so `check`, run in the release's own environment, refuses it before it reaches a host."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode()
        _ = build_app_jwt("0", pem)
    except (ImportError, GitHubAppTokenError):
        raise Refused(
            "deploy.credentials needs nousergon-lib[github-app] in this release: the credential helper cannot sign"
        ) from None


def _component_coverage(deploys: Mapping[Path, Deploy], origins: set[str]) -> list[str]:
    """The enabled units and workers of each live product that no component row covers."""
    problems: list[str] = []
    for folder in sorted(deploys):
        block = deploys[folder]
        if block.release.staged:
            continue
        for unit in sorted(set(block.units().enabled)):
            wanted = {f"systemd:{unit}"}
            if unit.endswith(".timer"):
                wanted.add(f"systemd:{unit[: -len('.timer')]}.service")
            elif unit.endswith(".service"):
                wanted.add(f"systemd:{unit[: -len('.service')]}.timer")
            if wanted.isdisjoint(origins):
                problems.append(f"{folder}: {unit} has no component row: add one with origin systemd:{unit}")
    return problems


def _unbuilt_units(folder: Path) -> list[str]:
    """The unit names that a product brings as far as its files say: its `units/` and `written`."""
    names = {path.name for path in (folder / "units").glob("*")}
    with suppress(OSError, UnicodeError, Refused):
        names |= {name for texts in load(folder / "config.yaml", other_release=True).written().values() for name, _ in texts}
    return sorted(names)


def _log_coverage(
    agent: LogAgent, config: _AgentConfig, brings: Mapping[Path, list[str]], *, complete: bool
) -> list[str]:
    """Without `complete`, `brings` lacks a product, so no exception is known to be unused."""
    patterns = [pattern for entry in config.collect_list for pattern in entry.units]
    problems: list[str] = []
    used: set[str] = set()
    for folder, units in sorted(brings.items()):
        for unit in units:
            if not unit.endswith(".service"):
                continue
            allowed = {key for key in agent.left_out if fnmatch.fnmatchcase(unit, key)}
            used.update(allowed)
            if not allowed and not any(fnmatch.fnmatchcase(unit, pattern) for pattern in patterns):
                problems.append(
                    f"{folder}: {unit} has no log coverage: add it to journald.collect_list[].units in {agent.config}"
                    " or to log_agent.left_out with a reason"
                )
    for key in sorted(agent.left_out.keys() - used if complete else ()):
        problems.append(f"log_agent.left_out: {key} allowed nothing; remove it")
    return problems


def _typed_value(value: object) -> tuple[type, object]:
    """Keep types at every depth: Python otherwise equates True and 1 even inside lists and mappings."""
    kind = type(value)
    if isinstance(value, dict):
        return kind, {_typed_value(k): _typed_value(v) for k, v in cast(dict[object, object], value).items()}
    if isinstance(value, (list, tuple)):
        return kind, tuple(map(_typed_value, cast(Sequence[object], value)))
    if isinstance(value, set):
        return kind, frozenset(map(_typed_value, cast(set[object], value)))
    return kind, value


def _invalid_json_constant(_: str) -> object:
    raise ValueError("not a JSON constant")


def _json_mapping(pairs: list[tuple[str, object]]) -> dict[str, object]:
    document = dict(pairs)
    if len(document) != len(pairs):
        raise ValueError("repeated JSON key")
    return document


def _value_at(repository: Path, tracked: set[str], where: ValueLocation) -> tuple[type, object]:
    path = repository / where.file
    if where.file.as_posix() not in tracked or path.resolve() != path or not path.is_file():
        raise Refused("not a tracked regular file")
    text = path.read_text(encoding="utf-8")
    read = {
        ".yaml": safe_load_unique,
        ".json": partial(json.loads, parse_constant=_invalid_json_constant, object_pairs_hook=_json_mapping),
    }
    value = cast(object, read.get(path.suffix, tomllib.loads)(text))
    for part in where.key.split("."):
        if isinstance(value, dict) and part in value:
            value = cast(dict[object, object], value)[part]
        elif isinstance(value, list) and re.fullmatch(r"[0-9]+", part):
            value = cast(list[object], value)[int(part)]
        else:
            raise Refused("key or list index not found")
    return _typed_value(value)


def _same_value_problems(repository: Path, tracked: set[str], rules: Sequence[SameValues]) -> list[str]:
    problems: list[str] = []
    for rule in rules:
        first = None
        for index, where in enumerate((rule.first, *rule.others)):
            try:
                value = _value_at(repository, tracked, where)
            except (Refused, OSError, ValueError, IndexError, OverflowError, RuntimeError, yaml.YAMLError) as failure:
                problems.append(f"same_values: {where}: {reason(failure)} ({rule.why})")
                continue
            if index == 0:
                first = value
            elif first is not None and value != first:
                problems.append(f"same_values: {rule.first} differs from {where} ({rule.why})")
    return problems


def check_repository(settings_file: Path, *, since: str | None = None) -> int:
    token = _take_workflow_token()
    settings = _validated(RepositorySettings, _document(settings_file))
    repository = settings_file.resolve().parent
    tracked = [name for name in run_command(["git", "-C", str(repository), "ls-files", "-z"]).split("\0") if name]
    problems = [
        f"{name}: {settings.refusal}"
        for name in tracked
        if not any(fnmatch.fnmatchcase(name, pattern) for pattern in settings.allowed_files)
    ]
    if settings.same_values:
        problems += _same_value_problems(repository, set(tracked), settings.same_values)
    for name in tracked:
        most = next((most for pattern, most in settings.max_words.items() if fnmatch.fnmatchcase(name, pattern)), None)
        if most is not None and (words := len((repository / name).read_text(encoding="utf-8").split())) > most:
            problems.append(f"{name}: {words} words, at most {most} here")
    agent_config = None
    if settings.log_agent is not None:
        path = settings.log_agent.config
        if str(path) not in tracked or not (repository / path).is_file():
            raise Refused(f"log_agent.config: {path} is missing or not tracked")
        try:
            document = json.loads((repository / path).read_text(encoding="utf-8"))
        except json.JSONDecodeError as failure:
            raise Refused(f"log_agent.config: {path} is not valid JSON at line {failure.lineno}") from None
        agent_config = _validated(_AgentConfig, document, str(path))
    if settings.artifact_registry is not None:
        try:
            document = safe_load_unique((repository / settings.artifact_registry).read_text(encoding="utf-8"))
        except FileNotFoundError:
            problems.append(f"{settings.artifact_registry}: the artifact registry is missing")
        except yaml.YAMLError as failure:
            mark = failure.problem_mark if isinstance(failure, yaml.MarkedYAMLError) else None
            problems.append(
                f"{settings.artifact_registry}: the configuration is not valid YAML"
                + (f" at line {mark.line + 1}" if mark else "")
            )
        else:
            problems.extend(
                f"{settings.artifact_registry}: {problem}"
                for problem in registry_problems(document, settings.artifact_registry_extra_keys)
            )
    used: set[str] = set()
    product_uses: set[str] = set()
    if settings.retired_repositories:
        itself = settings_file.resolve().relative_to(repository).as_posix()
        for name in tracked:
            if name.endswith(".md") or _is_lock(name) or "observability.d" in Path(name).parts or name == itself:
                continue
            text = (repository / name).read_text(encoding="utf-8", errors="replace")
            for line, repo in retired_names_in(text, settings.retired_repositories):
                key = _covering_key(name, settings.retired_uses)
                if key is None:
                    problems.append(f"{name}:{line}: uses {repo}, which is retired")
                else:
                    used.add(key)
    interpreters: dict[Path, Path] = {}
    with tempfile.TemporaryDirectory(prefix="check-repository-") as temporary:
        # `Deployer` keeps its checkout in `source`. A file that was not added to Git is missing here too.
        root = Path(temporary).resolve()
        tree = root / "source"
        for name in tracked:
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            _ = shutil.copy2(repository / name, tree / name, follow_symlinks=False)
        fetch = cache(host_release.download)
        paths = [Path(name) for name in tracked]
        folders = sorted({p.parent for p in paths if p.name in ("config.yaml", "check.yaml", "deploy-alarm.json")})
        installing: dict[str, Lock] = {}
        skipped: list[Path] = []
        run = partial(run_command, show_failure=True)
        lists: dict[str, tuple[Path, list[Path]]] = {}
        for listed, installer in settings.product_lists.items():
            try:
                document = _document(tree / listed)
            except FileNotFoundError:
                problems.append(f"product_lists: {listed}: the product list is missing")
                continue
            except Exception as failure:
                problems.append(f"product_lists: {listed}: {reason(failure)}")
                continue
            try:
                listed_products = _validated(ProductList, document)
            except Exception as failure:
                problems.append(f"product_lists: {listed}: {reason(failure)}")
                continue
            lists[listed] = (installer, [Path(product) for product in listed_products.products])
        selected: dict[str, tuple[Path, list[Path]]] = {}
        if since is not None:
            diff = run_command(["git", "-C", str(repository), "diff", "--name-only", "--no-renames", "-z", since, "--"])
            changed = [name for name in diff.split("\0") if name]
            changed_set = set(changed)
            settings_changed = settings_file.resolve().name in changed_set
            every = (*settings.reaches_every_product, *([str(settings.deploy_alarm)] if settings.deploy_alarm else []))
            due = reached(changed, folders, repository, since, every)
            for listed, (installer, products) in lists.items():
                folder = installer.as_posix()
                list_changed = Path(listed).as_posix() in changed_set
                installer_changed = any(name == folder or name.startswith(folder + "/") for name in changed)
                if settings_changed or list_changed or installer_changed:
                    chosen = products
                else:
                    chosen = [product for product in products if product.as_posix() in changed_set]
                if chosen:
                    selected[listed] = (installer, chosen)
                    due.add(installer)
            for installer in {installer for installer, _ in selected.values()}:
                if installer not in folders:
                    folders.append(installer)
            folders.sort()
            if settings.log_agent is not None:
                for folder in set(folders) - due:
                    block = None
                    with suppress(OSError, UnicodeError, Refused):
                        block = load(tree / folder / "config.yaml", other_release=True)
                    if block is None or block.render:  # only a build names its units, or says what is wrong
                        due.add(folder)
            skipped = [folder for folder in folders if folder not in due]
            folders = [folder for folder in folders if folder in due]
        else:
            selected = lists
            for installer in {installer for installer, _ in selected.values()}:
                if installer not in folders:
                    folders.append(installer)
            folders.sort()

        def product(folder: Path) -> tuple[list[str], Path] | None | Exception:
            try:
                before = None
                if since is not None:
                    with suppress(CommandFailed):  # a new product
                        text = run_command(["git", "-C", str(repository), "show", f"{since}:{folder.as_posix()}/config.yaml"])
                        before = root / "before" / folder / "config.yaml"
                        before.parent.mkdir(parents=True)
                        _ = before.write_text(text, encoding="utf-8")
                return _check_product(
                    root,
                    folder / "config.yaml",
                    fetch,
                    installing,
                    token,
                    retired=settings.retired_repositories,
                    allowed=_covering_key(str(folder), settings.retired_uses) is not None,
                    found=product_uses,
                    shared_alarm=settings.deploy_alarm,
                    before=before,
                )
            except Exception as failure:  # the other products are still checked
                return failure

        brings = {folder: _unbuilt_units(tree / folder) for folder in skipped}
        failed: set[Path] = set()
        with ThreadPoolExecutor() as pool:  # nearly all the time is each product's own pip and commands
            for folder, result in zip(folders, pool.map(product, folders)):
                if isinstance(result, Exception):
                    failed.add(folder)
                    problems.append(f"{folder}: {reason(result)}")
                    continue
                units: list[str] | None = None
                if result is not None:
                    units, interpreters[folder] = result
                brings[folder] = _unbuilt_units(tree / folder) if units is None else units
                print(json.dumps({"product": str(folder), "ok": True, "units": units or "waiting for a release"}))
        for listed, (installer, products) in selected.items():
            if installer in failed:
                continue
            python = interpreters.get(installer)
            if python is None:
                problems.append(f"{listed}: installer {installer}: no release was built for it")
                continue
            for product_file in products:
                config = tree / product_file
                if not config.is_file():
                    problems.append(f"{listed}: {product_file}: installer {installer}: the file is missing")
                    continue
                try:
                    detail = _installer_check(python, config, run)
                except Exception as failure:
                    detail = reason(failure)
                if detail is not None:
                    problems.append(f"{listed}: {product_file}: installer {installer}: {detail}")
        deploys: dict[Path, Deploy] = {}
        for folder in brings:  # includes skipped products and excludes failed ones
            with suppress(OSError, UnicodeError, Refused):
                deploys[folder] = load(tree / folder / "config.yaml", other_release=True)
        if settings.log_agent is not None and agent_config is not None:
            complete = len(brings) == len(skipped) + len(folders)
            problems += _log_coverage(settings.log_agent, agent_config, brings, complete=complete)
        owners: dict[str, Path] = {}
        for folder, brought in sorted(brings.items()):
            for unit in brought:
                if (other := owners.setdefault(unit, folder)) != folder:
                    problems.append(f"{folder}: {unit} is also a unit of {other}")
        if settings.retired_repositories:
            for product_folder in product_uses | {str(folder) for folder in skipped}:  # a skipped one keeps its entry
                key = _covering_key(product_folder, settings.retired_uses)
                if key is not None:
                    used.add(key)
            for key in sorted(settings.retired_uses):
                if key not in used:
                    problems.append(f"retired_uses: {key} allowed nothing; remove it")
        for name, patterns, check_files in (
            ("nginx_sites", settings.nginx_sites, host_files.check_sites),
            ("first_boot", settings.first_boot, host_files.check_first_boot),
        ):
            named = dict.fromkeys(file for kind in patterns for file in tracked if fnmatch.fnmatchcase(file, kind))
            (scratch := root / name).mkdir()
            try:
                check_files([tree / file for file in named], scratch, run)
            except Exception as failure:
                problems.append(f"{name}: {reason(failure)}")
        registries = sorted({tree / p.parent for p in paths if p.parent.name == "observability.d"})
        component_problems = [problem.replace(f"{tree}/", "") for problem in component_registry.check(registries)]
        problems += component_problems
        if registries and not component_problems:
            try:
                rows = component_registry.load(*registries)
            except component_registry.RegistryError as error:
                problems += [problem.replace(f"{tree}/", "") for problem in error.problems]
            else:
                origins = {cast(str, row["origin"]) for row, _ in rows.values()}
                problems += _component_coverage(deploys, origins)
    if not interpreters and not skipped and not problems:
        problems.append("no product was checked")
    for problem in problems:
        print(problem, file=sys.stderr)
    unreached = {"unreached": [str(folder) for folder in skipped]} if since is not None else {}
    print(json.dumps({"ok": not problems, "products": len(interpreters), "registries": len(registries), **unreached}))
    return 1 if problems else 0


def _installer_check(python: Path, config: Path, run: Run) -> str | None:
    """Why the installer's own `host_deploy check` refuses `config`, or None when it passes."""
    argv = [str(python), "-I", "-m", "nousergon_lib.host_deploy", "--config", str(config), "check"]
    printed = io.StringIO()
    try:
        with redirect_stderr(printed):
            _ = run(argv)
    except CommandFailed as failure:
        for line in reversed((printed.getvalue() + failure.stdout).splitlines()):
            try:
                record = cast(object, json.loads(line))
            except ValueError:
                continue
            if isinstance(record, dict) and isinstance(cast(dict[str, object], record).get("reason"), str):
                return cast(str, cast(dict[str, object], record)["reason"])
        return f"check exited {failure.returncode}"
    return None


def _take_workflow_token() -> Callable[[], str]:
    """`GITHUB_TOKEN`, out of the environment from here on: each command of a product would otherwise inherit it."""
    try:
        token, missing = required_env("GITHUB_TOKEN"), ""
    except RuntimeError as failure:
        token, missing = "", str(failure)
    else:
        del os.environ["GITHUB_TOKEN"]

    def read() -> str:
        if not token:  # only a product with `versions` needs it
            raise Refused(f"deploy.release.versions asks GitHub for the newest release: {missing}")
        return token

    return read


def _check_product(
    root: Path,
    file: Path,
    fetch: Callable[[str], bytes],
    installing: dict[str, Lock],
    token: Callable[[], str],
    *,
    retired: Sequence[str] = (),
    allowed: bool = False,
    found: set[str] | None = None,
    shared_alarm: Path | None = None,
    before: Path | None = None,
) -> tuple[list[str], Path] | None:
    """The rendered unit names and release Python for `<root>/source/<file>`. None when the product is staged
    and waits for its first release. Raises when anything is wrong."""
    source = root / "source"
    config, beside = source / file, source / file.with_name("check.yaml")
    extra = _validated(ProductCheck, _document(beside), "check.yaml") if beside.exists() else ProductCheck()
    block = load(config, other_release=True)
    if block.source.config != file:
        raise Refused("deploy.source.config names another file than this one")
    named = config
    if choice := choose(config, before, token):
        named = root / "named" / file
        named.parent.mkdir(parents=True)
        _ = named.write_text(choice.text, encoding="utf-8")
        block = load(named, other_release=True)
    release, wanted = block.release, spec(block)
    if (release.version == "0.0.0") != extra.first_release:
        raise Refused("deploy.release is 0.0.0 exactly while check.yaml says `first_release: true`")
    if (source / file.with_name("expected-units")).is_dir() != extra.expected_units:
        raise Refused("expected-units/ exists exactly when check.yaml says `expected_units: true`")
    if release.staged and (source / file.with_name("deploy-alarm.json")).exists():
        raise Refused("a staged product has no deploy-alarm.json: delete it, or set staged to false")
    if extra.first_release:
        if not release.staged:
            raise Refused("only a staged product may wait for its first release")
        check(config, load(config))
        return None

    def load_pin(path: Path) -> ReleasePin:
        pin = wanted.load_pin(path)
        python = Path(pin.python).name  # the host's path; here, this interpreter or one on PATH
        same = python == f"python{sys.version_info.major}.{sys.version_info.minor}"
        return replace(pin, python=sys.executable if same else python, prepare=())

    run = partial(run_command, show_failure=True)
    deployer = _UvDeployer(replace(wanted, root=root, load_pin=load_pin), run=run, fetch_url=fetch)
    pin = load_pin(named)
    _ = deployer.lock(pin)  # `build` skips it when another product installed the same lock
    with installing.setdefault(pin.lock_sha256, Lock()):  # products that share a lock share its environment
        _ = deployer.venv(pin)
    built = root / "releases" / "+".join(file.parent.parts)
    built.parent.mkdir(exist_ok=True)
    deployer.build(built, choice)

    python = str(built / "venv/bin/python")
    package = block.package
    if not package:
        raise Refused("deploy.package is missing: it names what deploy.release.version is the version of")
    values = {"release": built, "config": built / "config" / file.name, "repository": source}
    checks = {f"check.yaml: commands[{number}]": _filled(argv, values) for number, argv in enumerate(extra.commands)}
    host_deploy = [python, "-I", "-m", "nousergon_lib.host_deploy", "--config", str(values["config"])]
    checks["host_deploy check"] = [*host_deploy, "check"]
    if not release.staged:
        alarm = built / "config/deploy-alarm.json"
        if shared_alarm and not alarm.exists():
            _ = alarm.write_text((source / shared_alarm).read_text().replace("{product}", block.product))
        checks["deploy-alarm.json"] = [*host_deploy, "contract", "--alarm", str(alarm)]
    for place, argv in checks.items():
        try:
            _ = run(argv)
        except CommandFailed as failure:
            raise Refused(f"{place} exited {failure.returncode}") from None
    rendered = _unit_lines(built / "systemd")
    _check_aws_home(rendered, built / "config")
    if not release.staged:
        _check_deploy_home(block, rendered)
    for unit in sorted(rendered):
        for _, name in retired_names_in("\n".join(rendered[unit]), retired):
            if not allowed:
                raise Refused(f"{unit}: uses {name}, which is retired")
            if found is not None:
                found.add(str(file.parent))
    if extra.expected_units and _unit_lines(built / "config/expected-units") != rendered:
        raise Refused("the rendered units differ from expected-units/")
    return sorted(rendered), Path(python)


_SYSTEMD_TRUE = {"yes", "true", "on", "1"}


def _check_aws_home(units: Mapping[str, list[str]], config: Path) -> None:
    """Check shell command starts, not every mention of aws in a configuration value."""
    aws_command = re.compile(r"(?:^|\$\(|[|;!(]|&&)[ \t]*(?:(?:if|exec)[ \t]+)*aws[ \t]+[a-z]")
    # systemd.service(5) and systemd.socket(5) put commands in Exec directives. A shell's
    # -c argument can start a new command without any separator from the unit's point of view.
    exec_line = re.compile(r"^[ \t]*Exec(?:Condition|Start(?:Pre|Post)?|Reload|Stop(?:Pre|Post)?)[ \t]*=[ \t]*[-@:+!|]*")
    shell = re.compile(r"^(?:\S*/)?(?:sh|bash|dash|ksh|zsh)[ \t]+-[a-z]*c[a-z]*[ \t]+['\"]")
    logical = {unit: "\n".join(lines).replace("\\\n", " ") for unit, lines in units.items()}
    runs_aws = any(
        aws_command.search(shell.sub("", line[start.end() :]))
        for text in logical.values()
        for line in text.splitlines()
        if (start := exec_line.match(line))
    )
    for path in sorted(config.rglob("*.conf")):
        if not path.is_dir():
            runs_aws = any(aws_command.search(line) for line in _uncommented_lines(path)) or runs_aws
    if not runs_aws:
        return

    for unit, text in sorted(logical.items()):
        if not unit.endswith(".service"):
            continue
        parts = host_release.SECTION.split(text)
        dynamic, home = "", False
        for section, body in zip(parts[1::2], parts[2::2]):
            if section != "Service":
                continue
            for line in body.splitlines():
                name, separator, value = line.partition("=")
                if not separator:
                    continue
                name, value = name.strip(), value.strip()
                if name == "DynamicUser":
                    dynamic = value.lower()
                elif name == "Environment":
                    home = bool(value) and (any(word.startswith("HOME=") for word in shlex.split(value)) or home)
        if dynamic in _SYSTEMD_TRUE and not home:
            raise Refused(f"{unit}: runs as a dynamic user and sets no HOME; the aws command does not start without one")


def _check_deploy_home(block: Deploy, units: Mapping[str, list[str]]) -> None:
    if not _in_home_folder(block.home):
        return
    config = str(block.root / "current/config" / block.source.config.name)
    for unit, lines in units.items():
        if not unit.endswith(".service"):
            continue
        service, protect = False, ""
        starts: list[str] = []
        for line in lines:
            line = line.strip()
            if line.startswith("["):
                service = line == "[Service]"
            if not service:
                continue
            name, separator, value = line.partition("=")
            if separator and name.strip() == "ProtectHome":
                protect = value.strip().lower()
            if separator and name.strip() == "ExecStart":
                if value.strip():
                    starts.append(value)
                else:
                    starts.clear()
        if protect not in _SYSTEMD_TRUE and protect != "tmpfs":
            continue
        for command in starts:
            # Any program that deploys this configuration: `python -m nousergon_lib.host_deploy` or a
            # product's own entry that runs it (Praxis: `praxis --config <file> deploy`).
            argv = shlex.split(command)
            if any(
                argv[at : at + 3] == ["--config", config, "deploy"] or argv[at : at + 2] == [f"--config={config}", "deploy"]
                for at in range(len(argv))
            ):
                raise Refused(f"{block.product}: {block.home}: the deploy unit hides this home from its own commands")


def _unit_lines(folder: Path) -> dict[str, list[str]]:
    """Each unit file's lines, without comments."""
    return {path.name: _uncommented_lines(path) for path in folder.iterdir()}


def _uncommented_lines(path: Path) -> list[str]:
    return [line for line in path.read_text().splitlines() if not line.lstrip().startswith(("#", ";"))]


if __name__ == "__main__":
    raise SystemExit(main())
