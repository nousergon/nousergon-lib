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

`--config SETTINGS check-repository` checks a configuration repository whole, before a merge:
`RepositorySettings` is its settings file, at the root. It builds each product as its host will, in a
temporary directory and from the tracked files: lock, digest, install, render, `check`, deploy alarm.
A product that is not staged must have its alarm, in `deploy-alarm.json`.
A product is a folder with a `config.yaml`, so that name is kept for products. What its deploy
section doesn't say is in `check.yaml` beside it (`ProductCheck`). `prepare` and `qualify` need the
host and are not run. All products are checked, and one failure fails the run. A failed command's
output is shown, because the reader has the repository.

The settings file may name `retired_repositories`, repositories the operator has moved off: no
tracked file that a host reads (markdown, lock files and `observability.d/` aside) and no rendered
unit may still name one. `retired_uses` maps a tracked file, or a folder above it, to why it may
for now, and a key that allows nothing is refused, so the list can only shrink.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import shlex
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from functools import cache, partial
from pathlib import Path
from typing import Annotated, TypeVar, cast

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

from nousergon_lib import component_registry, host_release
from nousergon_lib.github_app import CredentialConfig, GitHubAppTokenError, build_app_jwt
from nousergon_lib.host_release import (
    GITHUB_RELEASE_URL_TEMPLATE,
    CommandFailed,
    Deployer,
    HealthObservation,
    Refused,
    ReleasePin,
    ReleaseSpec,
    Run,
    Units,
    reason,
    run_command,
)
from nousergon_lib.yaml_strict import safe_load_unique

Argv = tuple[str, ...]

#: The names `fnmatch` matches a lock file by, which no host reads as a settings line.
LOCK_FILES = ("*.lock", "*.lock.*", "*-lock.*")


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


class Deploy(LockSource):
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
    #: What `host_release.Units` declares; every other unit file is only linked.
    workers: tuple[str, ...] = ()
    enable: tuple[str, ...] = ()
    prepare: tuple[Argv, ...] = ()
    render: Argv | None = None
    qualify: tuple[Argv, ...] = ()

    @model_validator(mode="after")
    def _complete(self) -> Self:
        if self.workers and self.health.report is None:
            raise ValueError("workers require health.report")
        return self


class OwnDeployer(LockSource):
    """A product whose own package reads its deploy section and installs it. Of that section only `release` is read."""

    #: Writes the units to `{units}`.
    render: Argv


class ProductCheck(_Section):
    """A product's `check.yaml`."""

    own_deployer: OwnDeployer | None = None
    #: Run in the built release. Each must exit 0. `{repository}` is the root of the configuration repository.
    commands: tuple[Argv, ...] = ()
    #: Its pin is 0.0.0 until its first release exists. Refused with any other pin, so it is removed then.
    first_release: bool = False
    #: The rendered units must equal the files in `expected-units/`, comments aside.
    expected_units: bool = False


class RepositorySettings(_Section):
    """What `check-repository` is given, in a file at the repository's root."""

    #: `fnmatch` patterns of every file the repository may track, and what to say of another; `*` crosses folders.
    allowed_files: Annotated[tuple[str, ...], Field(min_length=1)]
    refusal: str
    #: A longer file, unless it is a lock file, is named in a warning.
    warn_file_lines: Annotated[int, Field(gt=0)]
    #: Repositories the operator has retired: no file a host reads, and no rendered unit, may still name one.
    retired_repositories: tuple[str, ...] = ()
    #: Why a tracked file, or a folder above it, may still name one for now; a key that allows nothing is refused.
    retired_uses: dict[str, str] = {}


S = TypeVar("S", bound=_Section)


def _is_lock_file(name: str) -> bool:
    """Whether `name` is a lock file, which no host reads as a settings line."""
    return any(fnmatch.fnmatchcase(name, kind) for kind in LOCK_FILES)


def _used_retired(text: str, retired: Sequence[str]) -> list[tuple[int, str]]:
    """The 1-based number of each line that uses a retired repository, and the name it uses.

    A comment is dropped first: from a `#` at the start of the line or after white space to the
    end, and a whole line that starts with `;`. A name counts when it stands alone: not preceded
    by a letter, a digit, `_` or `-`, and not followed by an issue or pull request reference, or by
    a letter, a digit, `_` or `-`, so `old-home-2` and `my-old-home` are other names."""
    if not retired:
        return []
    names = sorted((re.escape(name) for name in retired), key=len, reverse=True)
    pattern = re.compile("(?<![A-Za-z0-9_-])(" + "|".join(names) + r")(?![A-Za-z0-9_-]|-[IP]R?\d|#\d|/issues/|/pull/)")
    found: list[tuple[int, str]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if line.lstrip().startswith(";"):
            continue
        stripped = re.sub(r"(^|\s)#.*$", "", line)
        found += [(number, match.group(1)) for match in pattern.finditer(stripped)]
    return found


def _uses_retired(
    settings: RepositorySettings, where: str, text: str, *, file: str | None
) -> tuple[list[str], set[str]]:
    """What `text`, which a host reads as `where`, is refused for naming a retired repository, and
    the `retired_uses` keys that allowed it.

    A tracked file is allowed by a key naming it or a folder above it. A rendered unit is allowed
    only by a key naming a folder above the product's `file`, since no tracked file holds it."""
    problems, used = [], set()
    for line, name in _used_retired(text, settings.retired_repositories):
        keys = {key for key in settings.retired_uses if Path(key) in Path(where).parents}
        if file is not None and file in settings.retired_uses:
            keys.add(file)
        if keys:
            used |= keys
        else:
            problems.append(f"{where}:{line}: uses {name}, which is retired")
    return problems, used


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
        return _filled(argv, {"release": release, "config": release / "config" / name})

    def render_units(release: Path, directory: Path, run: Run) -> None:
        render = release_block(release).render
        if static := static_units(release / "config", render):
            _ = shutil.copytree(static, directory)
        else:
            _ = run(_filled(filled(render or (), release), {"units": directory}))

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
    _ = steps.add_parser("check-repository", help="check every product of a configuration repository")
    contract = steps.add_parser("contract", help="print the published signals, or check an alarm against them")
    _ = contract.add_argument("--alarm", type=Path)
    args = parser.parse_args(argv)
    try:
        return step(args.step, args.config, getattr(args, "alarm", None))
    except Exception as failure:
        print(json.dumps({"ok": False, "reason": reason(failure)}, sort_keys=True), file=sys.stderr)
        return 1


def step(name: str, config: Path, alarm: Path | None) -> int:
    if name == "check-repository":
        return check_repository(config)
    block = load(config)
    if name == "deploy":
        return host_release.main(spec(block))
    if name == "contract":
        return host_release.describe(block.product, block.metric.namespace, alarm)
    check(config, block)
    if block.credentials:  # run in the release's environment, so it tests what the host installs
        app_signing_works()
    print(json.dumps({"ok": True}))
    return 0


def check(config: Path, block: Deploy) -> None:
    if units := static_units(config.parent, block.render):
        Units(block.workers, block.enable).check(units, staged=block.release.staged)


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


def _tracked(repository: Path) -> list[str]:
    return [name for name in run_command(["git", "-C", str(repository), "ls-files", "-z"]).split("\0") if name]


def _read_by_a_host(name: str) -> bool:
    """Whether a host reads a file's lines as settings: not a document, a lock file or a row for observability."""
    return not (name.endswith(".md") or "observability.d" in name or _is_lock_file(Path(name).name))


def check_repository(settings_file: Path) -> int:
    settings = _validated(RepositorySettings, _document(settings_file))
    repository = settings_file.resolve().parent
    tracked = _tracked(repository)
    problems = [
        f"{name}: {settings.refusal}"
        for name in tracked
        if not any(fnmatch.fnmatchcase(name, pattern) for pattern in settings.allowed_files)
    ]
    used: set[str] = set()
    for name in filter(_read_by_a_host, tracked):
        found, keys = _uses_retired(settings, name, (repository / name).read_text("utf-8", "replace"), file=name)
        problems += found
        used |= keys
    units: list[str] = []
    with tempfile.TemporaryDirectory(prefix="check-repository-") as temporary:
        # `Deployer` keeps its checkout in `source`. A file that was not added to Git is missing here too.
        root = Path(temporary).resolve()
        tree = root / "source"
        for name in tracked:
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            _ = shutil.copy2(repository / name, tree / name, follow_symlinks=False)
        for name in tracked:
            lines = (tree / name).read_bytes().count(b"\n")
            if lines > settings.warn_file_lines and not _is_lock_file(Path(name).name):
                print(f"::warning::{name} has {lines} lines, over {settings.warn_file_lines}")
        fetch = cache(host_release.download)
        paths = [Path(name) for name in tracked]
        for folder in sorted({p.parent for p in paths if p.name in ("config.yaml", "check.yaml", "deploy-alarm.json")}):
            try:
                rendered, keys = _check_product(root, folder / "config.yaml", fetch, settings)
                used |= keys
                if rendered is not None:
                    units.append(str(folder))
                print(json.dumps({"product": str(folder), "ok": True, "units": rendered or "waiting for a release"}))
            except Exception as failure:  # the other products are still checked
                problems.append(f"{folder}: {reason(failure)}")
        registries = sorted({tree / p.parent for p in paths if p.parent.name == "observability.d"})
        problems += [problem.replace(f"{tree}/", "") for problem in component_registry.check(registries)]
    problems += [f"{key}: retired_uses allows no use of a retired repository" for key in sorted(set(settings.retired_uses) - used)]
    if not units and not problems:
        problems.append("no product was checked")
    for problem in problems:
        print(problem, file=sys.stderr)
    print(json.dumps({"ok": not problems, "products": len(units), "registries": len(registries)}))
    return 1 if problems else 0


def _check_product(
    root: Path, file: Path, fetch: Callable[[str], bytes], settings: RepositorySettings | None = None
) -> tuple[list[str] | None, set[str]]:
    """The names of the units that the product at `<root>/source/<file>` renders; None when it is staged
    and waits for its first release, with the `retired_uses` keys its units needed. Raises when anything
    is wrong."""
    source = root / "source"
    config, beside = source / file, source / file.with_name("check.yaml")
    extra = _validated(ProductCheck, _document(beside), "check.yaml") if beside.exists() else ProductCheck()
    own, block = extra.own_deployer, None
    if own:
        release, wanted = _own_release(config), _own_spec(own, file)
    else:
        block = load(config, other_release=True)
        if block.source.config != file:
            raise Refused("deploy.source.config names another file than this one")
        release, wanted = block.release, spec(block)
    if (release.version == "0.0.0") != extra.first_release:
        raise Refused("deploy.release is 0.0.0 exactly while check.yaml says `first_release: true`")
    if (source / file.with_name("expected-units")).is_dir() != extra.expected_units:
        raise Refused("expected-units/ exists exactly when check.yaml says `expected_units: true`")
    if extra.first_release:
        if own or not release.staged:
            raise Refused("only a staged product may wait for its first release")
        check(config, load(config))
        return None, set()

    def load_pin(path: Path) -> ReleasePin:
        pin = wanted.load_pin(path)
        python = Path(pin.python).name  # the host's path; here, this interpreter or one on PATH
        same = python == f"python{sys.version_info.major}.{sys.version_info.minor}"
        return replace(pin, python=sys.executable if same or own else python, prepare=())

    run = partial(run_command, show_failure=True)
    deployer = Deployer(replace(wanted, root=root, load_pin=load_pin), run=run, fetch_url=fetch)
    _ = deployer.lock(load_pin(config))  # `build` skips it when another product installed the same lock
    built = root / "releases" / "+".join(file.parent.parts)
    built.parent.mkdir(exist_ok=True)
    deployer.build(built)

    python = str(built / "venv/bin/python")
    package = own.package if own else block.package if block else ""
    if not package:
        raise Refused("deploy.package is missing: it names what deploy.release.version is the version of")
    installed = run([python, "-I", "-c", "import importlib.metadata as m, sys; print(m.version(sys.argv[1]))", package])
    if installed != release.version:
        raise Refused("the lock installs another version of deploy.package than deploy.release.version")
    values = {"release": built, "config": built / "config" / file.name, "repository": source}
    checks = {f"check.yaml: commands[{number}]": _filled(argv, values) for number, argv in enumerate(extra.commands)}
    if block:
        host_deploy = [python, "-I", "-m", "nousergon_lib.host_deploy", "--config", str(values["config"])]
        checks["host_deploy check"] = [*host_deploy, "check"]
        if (alarm := built / "config/deploy-alarm.json").exists() or not release.staged:
            checks["deploy-alarm.json"] = [*host_deploy, "contract", "--alarm", str(alarm)]
    for place, argv in checks.items():
        try:
            _ = run(argv)
        except CommandFailed as failure:
            raise Refused(f"{place} exited {failure.returncode}") from None
    rendered = _unit_lines(built / "systemd")
    if extra.expected_units and _unit_lines(built / "config/expected-units") != rendered:
        raise Refused("the rendered units differ from expected-units/")
    return sorted(rendered), _refuse_retired_units(settings, file, rendered)


def _refuse_retired_units(
    settings: RepositorySettings | None, file: Path, rendered: Mapping[str, Sequence[str]]
) -> set[str]:
    """Refuses a rendered unit that uses a retired repository, unless `retired_uses` has the product's
    own folder; the keys those uses needed. Without `retired_repositories` nothing changes."""
    if settings is None or not settings.retired_repositories:
        return set()
    used: set[str] = set()
    for name, lines in rendered.items():
        found, keys = _uses_retired(settings, f"{file.parent}/{name}", "\n".join(lines), file=None)
        if found:
            raise Refused(f"{name}: {found[0]} (in the unit the product renders)")
        used |= keys
    return used


def _unit_lines(folder: Path) -> dict[str, list[str]]:
    """Each unit file's lines, without comments."""
    return {
        path.name: [line for line in path.read_text().splitlines() if not line.lstrip().startswith(("#", ";"))]
        for path in folder.iterdir()
    }


def _own_release(config: Path) -> Release:
    section = _deploy_section(config)
    release = cast(dict[str, object], section).get("release") if isinstance(section, dict) else None
    return _validated(Release, release, "deploy", "release")


def _own_spec(own: OwnDeployer, file: Path) -> ReleaseSpec:
    """Enough of a `ReleaseSpec` to build the product here. It is staged, because another deployer owns its units."""

    def load_pin(config: Path) -> ReleasePin:
        release = _own_release(config)
        return ReleasePin(
            version=release.version,
            lock_sha256=release.lock_sha256,
            units=Units(),
            python=sys.executable,
            user="",
            group="",
            home=Path("/"),
            health_seconds=0,
            package=own.package,
            lock_asset=own.lock_asset,
            release_url_template=own.release_url_template,
            lock_path=own.lock_path,
            staged=True,
        )

    def render_units(release: Path, directory: Path, run: Run) -> None:
        _ = run(_filled(own.render, {"release": release, "config": release / "config" / file.name, "units": directory}))

    def health_probe(_current: Path, _run: Run) -> HealthObservation:
        raise Refused("a product with its own deployer has no health probe here")

    return ReleaseSpec(
        product=own.package,
        root=Path("/"),
        source_repo="",
        config_path=file,
        load_pin=load_pin,
        render_units=render_units,
        qualify_argv=lambda _: (),
        health_probe=health_probe,
        metric_namespace="",
        metric_region="",
    )


if __name__ == "__main__":
    raise SystemExit(main())
