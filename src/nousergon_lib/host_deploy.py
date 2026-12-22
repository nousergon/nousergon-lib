"""Deploy a product from the `deploy:` section of its configuration file, with no product code.

`python -m nousergon_lib.host_deploy --config FILE deploy [--set-aside]|check|contract` maps the section
to a `host_release.ReleaseSpec`. The product's folder holds that file and either static
systemd units in `units/` or a `render` command that writes them; its hash lock must include
this package, because each release is validated and later deployed by its own copy.

The first run on an empty host is the same `deploy`, from any Python with this package and any
copy of the file: it creates `<root>`, the checkout and the release, and the deploy timer the
release enables takes over. Rerun it if it stops.

Commands are argv lists, run without a shell. `{release}` in them is the release directory
(`{release}/config` is the product's folder, `{release}/venv` its virtualenv) and, in
`render`, `{units}` is the directory to write.

Sections of the file other than `deploy` belong to the product and are not read.
"""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationInfo, model_validator
from typing_extensions import Self

from nousergon_lib import host_release
from nousergon_lib.github_app import CredentialConfig
from nousergon_lib.host_release import (
    CommandFailed,
    HealthObservation,
    Preflight,
    ProbeFailed,
    ReleasePin,
    ReleaseSpec,
    Run,
    Units,
)
from nousergon_lib.yaml_strict import safe_load_unique

Argv = tuple[str, ...]


class _Section(BaseModel):
    """Refuses unknown keys, except when a running deployer reads another release's section: that
    release may use keys only its own version knows, and its own version checks them when it is
    qualified. Refusing them here would leave a host unable to ever deploy that release."""

    model_config = ConfigDict(extra="allow", frozen=True, hide_input_in_errors=True)

    @model_validator(mode="after")
    def _known_keys(self, info: ValidationInfo) -> Self:
        if self.model_extra and not info.context:
            raise ValueError(f"unknown keys: {', '.join(sorted(self.model_extra))}")
        return self


class Release(_Section):
    version: str
    lock_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    staged: bool = False


class Source(_Section):
    #: `owner/name` on GitHub.
    repository: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")]
    config: Path
    branch: str = "main"


class Credentials(_Section):
    """The GitHub App that reads a private source repository (`github_app.CredentialConfig`)."""

    ssm_prefix: str
    region: str


class Metric(_Section):
    namespace: str
    region: str


class Health(_Section):
    """What proves a release live, beyond what `host_release.Deployer.observe` proves of its units."""

    seconds: float = Field(default=120, gt=0, le=host_release.HEALTH_SECONDS_MAX)
    #: Each must exit 0.
    commands: tuple[Argv, ...] = ()
    #: Prints JSON with the `pid` that is ready and the configuration path (`release`) it started
    #: from. Without it no process is compared: the worker runs the release its last restart activated.
    #: A report that exits non-zero but prints a JSON object says what is not ready, and which
    #: release runs, in the same fields.
    report: Argv | None = None


class Deploy(_Section):
    product: str
    user: str
    group: str
    home: Path
    root: Path
    python: str
    release: Release
    source: Source
    metric: Metric
    health: Health = Health()
    credentials: Credentials | None = None
    package: str = ""
    lock_asset: str = ""
    release_url_template: str = ""
    lock_path: Path | None = None
    #: What `host_release.Units` declares; every other unit file is only linked.
    workers: tuple[str, ...] = ()
    enable: tuple[str, ...] = ()
    render: Argv | None = None
    qualify: tuple[Argv, ...] = ()
    #: The operator's admission check, run as the deploy runs, after qualification and before
    #: activation (`host_release.Preflight`); its timeout is required with it.
    preflight: Argv | None = Field(default=None, min_length=1)
    preflight_timeout_seconds: int | None = Field(default=None, ge=1, le=host_release.PREFLIGHT_SECONDS_MAX)

    @model_validator(mode="after")
    def _preflight_timed(self) -> Self:
        if (self.preflight is None) != (self.preflight_timeout_seconds is None):
            raise ValueError("preflight and preflight_timeout_seconds are set together")
        return self


def load(config: Path, *, other_release: bool = False) -> Deploy:
    """The file's `deploy` section; `other_release` tolerates keys this version does not know."""
    try:
        document = safe_load_unique(config.read_text(encoding="utf-8"))
    except yaml.YAMLError:  # its message quotes the rejected line
        raise ValueError(f"{config.name} is not valid YAML") from None
    if not isinstance(document, dict) or "deploy" not in document:
        raise ValueError(f"{config.name} has no deploy section")
    return Deploy.model_validate(cast(dict[str, object], document)["deploy"], context=other_release)


def spec(block: Deploy) -> ReleaseSpec:
    """The section as a `ReleaseSpec`. Facts a release owns (its pin, worker, commands and units)
    are read from that release's copy of the file, never from the running one."""
    name = block.source.config.name

    def release_block(release: Path) -> Deploy:
        return load(release / "config" / name, other_release=True)

    def load_pin(config: Path) -> ReleasePin:
        stated = load(config, other_release=True)
        pin, timeout = stated.release, stated.preflight_timeout_seconds
        # Only a release's own copy is ever admitted, and `{release}` is the folder above its config.
        argv = stated.preflight
        preflight = Preflight(tuple(filled(argv, config.parent.parent)), timeout) if argv and timeout else None
        return ReleasePin(pin.version, pin.lock_sha256, Units(stated.workers, stated.enable), pin.staged, preflight)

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
            f"{{release}}/config/{name}",
            "check",
        ]
        return [filled(argv, release) for argv in (own, *release_block(release).qualify)]

    def health_probe(current: Path, run: Run) -> HealthObservation:
        release = current.resolve()
        stated, config = release_block(release), str(release / "config" / name)
        if stated.release.staged:  # its units are not installed; it was qualified before activation
            return HealthObservation(None, config)

        def passes(argv: Sequence[str]) -> str:
            try:
                return run(argv)
            except CommandFailed as failure:  # the program alone does not tell two `test` commands apart
                raise CommandFailed(shlex.join(argv), failure.returncode, "") from failure

        for argv in stated.health.commands:
            _ = passes(filled(argv, release))
        if stated.health.report:
            report = filled(stated.health.report, release)
            try:
                state = cast(dict[str, object], json.loads(run(report)))
            except CommandFailed as failure:
                raise not_ready(failure.stdout) or CommandFailed(
                    shlex.join(report), failure.returncode, ""
                ) from failure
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
        user=block.user,
        group=block.group,
        home=block.home,
        root=block.root,
        python=block.python,
        source_repo=f"https://github.com/{block.source.repository}.git",
        source_branch=block.source.branch,
        config_path=block.source.config,
        load_pin=load_pin,
        render_units=render_units,
        qualify_argv=qualify_argv,
        health_probe=health_probe,
        metric_namespace=block.metric.namespace,
        metric_region=block.metric.region,
        package=block.package,
        lock_asset=block.lock_asset,
        release_url_template=block.release_url_template,
        lock_path=block.lock_path,
        health_seconds=block.health.seconds,
        credential_helper=credential_helper if block.credentials else None,
    )


def not_ready(stdout: str) -> ProbeFailed | None:
    """The report a failed readiness command printed, as `ProbeFailed`; None when it printed none."""
    try:
        state = json.loads(stdout)
    except ValueError:
        return None
    if not isinstance(state, dict):
        return None
    report = cast(dict[str, object], state)
    config = report.pop("release", None)
    return ProbeFailed(report, config if isinstance(config, str) else None)


def static_units(folder: Path, render: Argv | None) -> Path | None:
    """The folder's `units/`, or None when `render` writes the units; having both or neither is refused."""
    units = folder / "units"
    if (render is None) != units.is_dir():
        raise ValueError("a deploy section takes exactly one unit source: units/ or render")
    return units if render is None else None


def filled(argv: Sequence[str], release: Path) -> list[str]:
    return [part.replace("{release}", str(release)) for part in argv]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="host_deploy", description="Deploy a product from its deploy section.")
    _ = parser.add_argument("--config", type=Path, required=True)
    steps = parser.add_subparsers(dest="step", required=True)
    deploy = steps.add_parser("deploy", help="reconcile this host once with the configuration repository")
    _ = deploy.add_argument(
        "--set-aside", action="store_true", help="move an open activation record aside, under the deploy lock"
    )
    _ = steps.add_parser("check", help="validate the section and the static units beside it")
    contract = steps.add_parser("contract", help="print the published signals, or check an alarm against them")
    _ = contract.add_argument("--alarm", type=Path)
    args = parser.parse_args(argv)
    config = cast(Path, args.config)
    block = load(config)
    release = spec(block)
    if args.step == "deploy":
        return host_release.set_aside(release) if cast(bool, args.set_aside) else host_release.main(release)
    if args.step == "contract":
        return host_release.describe(block.product, block.metric.namespace, cast("Path | None", args.alarm))
    units = static_units(config.parent, block.render)
    if units:
        Units(block.workers, block.enable).check(units, staged=block.release.staged)
    print(json.dumps({"ok": True, "product": block.product}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
