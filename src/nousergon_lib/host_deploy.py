"""Deploy a product from the `deploy:` section of its configuration file, with no product code.

`python -m nousergon_lib.host_deploy --config FILE deploy|check|contract` maps the section
to a `host_release.ReleaseSpec`. The product's folder holds that file and either static
systemd units in `units/` or a `render` command that writes them; its hash lock must include
this package, because each release is validated and later deployed by its own copy. A unit file
must be plain or a template, not an explicit instance (`x@i.timer`), and `Alias=` and `Also=` are
refused: the names a release brings to systemd are its file names and the instances it enables.

The first run on an empty host is the same `deploy`, from any Python with this package and any
copy of the file: it creates `<root>`, the checkout and the release, and the deploy timer the
release enables takes over. Rerun it if it stops.

Commands are argv lists, run without a shell. `{release}` in them is the release directory
(`{release}/config` is the product's folder, `{release}/venv` its virtualenv), `{config}` is the
release's own copy of this file and, in `render`, `{units}` is the directory to write. `prepare`
runs earlier, as root, to finish the virtualenv (for example to generate code into it): there only
`{venv}`, its path, is replaced, a command may be repeated, and one that outlasts
`host_release.PREPARE_SECONDS` exits 124.

A failure is reported by section, position in it (counted from 0) and exit status, never by a
value or a command's output. Qualification command 0 is the release's own `check`; the section's
`qualify` list follows it. Run `check` on a file to see why it was refused.

Sections of the file other than `deploy` belong to the product and are not read.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, cast

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    model_validator,
)
from typing_extensions import Self

from nousergon_lib import host_release
from nousergon_lib.github_app import CredentialConfig
from nousergon_lib.host_release import (
    GITHUB_RELEASE_URL_TEMPLATE,
    CommandFailed,
    HealthObservation,
    Refused,
    ReleasePin,
    ReleaseSpec,
    Run,
    Units,
    reason,
)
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
    version: str
    lock_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    staged: bool = False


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
    region: str


class Metric(_Section):
    namespace: str
    region: str


class Health(_Section):
    """What proves a release live, beyond what `host_release.Deployer.observe` proves of its units."""

    seconds: float = Field(default=120, gt=0, le=900)
    #: Each must exit 0.
    commands: tuple[Argv, ...] = ()
    #: Prints JSON with the `pid` that is ready and the configuration path (`release`) it started
    #: from. Required with `workers`: nothing else says which release a process runs.
    report: Argv | None = None


class Deploy(_Section):
    product: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")]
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
    package: str = ""
    lock_asset: Annotated[str, StringConstraints(pattern=r"^([A-Za-z0-9_][A-Za-z0-9_.-]*)?$")] = ""
    #: Optional: a release asset is fetched from `GITHUB_RELEASE_URL_TEMPLATE` unless this names another.
    release_url_template: str = GITHUB_RELEASE_URL_TEMPLATE
    lock_path: Path | None = None
    #: What `host_release.Units` declares; every other unit file is only linked.
    workers: tuple[str, ...] = ()
    enable: tuple[str, ...] = ()
    prepare: tuple[Argv, ...] = ()
    render: Argv | None = None
    qualify: tuple[Argv, ...] = ()

    @model_validator(mode="after")
    def _complete(self) -> Self:
        if bool(self.lock_asset) == (self.lock_path is not None):
            raise ValueError("takes exactly one lock source: lock_asset or lock_path")
        if self.lock_path and (self.lock_path.is_absolute() or ".." in self.lock_path.parts):
            raise ValueError("lock_path must be relative to the configuration repository")
        if self.workers and self.health.report is None:
            raise ValueError("workers require health.report")
        return self


def load(config: Path, *, other_release: bool = False) -> Deploy:
    """The file's `deploy` section; `other_release` tolerates keys this version does not know."""
    try:
        document = safe_load_unique(config.read_text(encoding="utf-8"))
    except yaml.YAMLError as failure:  # its message quotes the rejected line
        mark = failure.problem_mark if isinstance(failure, yaml.MarkedYAMLError) else None
        raise Refused("the configuration is not valid YAML" + (f" at line {mark.line + 1}" if mark else "")) from None
    if not isinstance(document, dict) or "deploy" not in document:
        raise Refused("the configuration has no deploy section")
    try:
        return Deploy.model_validate(cast(dict[str, object], document)["deploy"], context=other_release)
    except ValidationError as refused:
        problems = refused.errors(include_url=False, include_input=False, include_context=False)
        reasons = [f"{'.'.join(map(str, ('deploy', *problem['loc'])))}: {problem['msg']}" for problem in problems]
        raise Refused("; ".join(reasons)) from None


def spec(block: Deploy) -> ReleaseSpec:
    """The section as a `ReleaseSpec`. Facts a release owns (its pin, install facts, commands and
    units) are read from that release's copy of the file, never from the running one."""
    name = block.source.config.name

    def release_block(release: Path) -> Deploy:
        return load(release / "config" / name, other_release=True)

    def load_pin(config: Path) -> ReleasePin:
        stated = load(config, other_release=True)
        return ReleasePin(
            version=stated.release.version,
            lock_sha256=stated.release.lock_sha256,
            units=Units(stated.workers, stated.enable),
            python=stated.python,
            user=stated.user,
            group=stated.group,
            home=stated.home,
            health_seconds=stated.health.seconds,
            package=stated.package,
            lock_asset=stated.lock_asset,
            release_url_template=stated.release_url_template,
            lock_path=stated.lock_path,
            prepare=stated.prepare,
            staged=stated.release.staged,
        )

    def filled(argv: Sequence[str], release: Path) -> list[str]:
        config = str(release / "config" / name)
        return [part.replace("{release}", str(release)).replace("{config}", config) for part in argv]

    def render_units(release: Path, directory: Path, run: Run) -> None:
        render = release_block(release).render
        if static := static_units(release / "config", render):
            _ = shutil.copytree(static, directory)
        else:
            _ = run([part.replace("{units}", str(directory)) for part in filled(render or (), release)])

    def qualify_argv(release: Path) -> Sequence[Sequence[str]]:
        own = [
            "{release}/venv/bin/python",
            "-I",
            "-m",
            "nousergon_lib.host_deploy",
            "--config",
            "{config}",
            "check",
        ]
        return [filled(argv, release) for argv in (own, *release_block(release).qualify)]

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
            state = cast(dict[str, object], json.loads(passes("report", stated.health.report)))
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
    )


def static_units(folder: Path, render: Argv | None) -> Path | None:
    """The folder's `units/`, or None when `render` writes the units; having both or neither is refused."""
    units = folder / "units"
    if (render is None) != units.is_dir():
        raise Refused("a deploy section takes exactly one unit source: units/ or render")
    return units if render is None else None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="host_deploy", description="Deploy a product from its deploy section.")
    _ = parser.add_argument("--config", type=Path, required=True)
    steps = parser.add_subparsers(dest="step", required=True)
    _ = steps.add_parser("deploy", help="reconcile this host once with the configuration repository")
    _ = steps.add_parser("check", help="validate the section and the static units beside it")
    contract = steps.add_parser("contract", help="print the published signals, or check an alarm against them")
    _ = contract.add_argument("--alarm", type=Path)
    args = parser.parse_args(argv)
    try:
        return step(args.step, args.config, getattr(args, "alarm", None))
    except Exception as failure:
        print(json.dumps({"ok": False, "reason": reason(failure)}, sort_keys=True), file=sys.stderr)
        return 1


def step(name: str, config: Path, alarm: Path | None) -> int:
    block = load(config)
    if name == "deploy":
        return host_release.main(spec(block))
    if name == "contract":
        return host_release.describe(block.product, block.metric.namespace, alarm)
    units = static_units(config.parent, block.render)
    if units:
        Units(block.workers, block.enable).check(units, staged=block.release.staged)
    print(json.dumps({"ok": True}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
