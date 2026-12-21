# Adapted from nousergon/praxis (src/praxis/release_channel.py).
# Modified to support multiple products. See NOTICE and LICENSE-praxis.
"""Bind a product's tested CI wheel and host lock to a hash-locked GitHub release that `host_release` installs.

Each product declares its channel once, in its own `pyproject.toml`; its workflows read the
resolved names from `metadata` and restate none of them:

    [tool.nousergon-release]
    package = "<repository name>"          # the `{package}` of the release URL
    manifest = "<product>-wheel.json"      # the CI binding: version, source SHA, wheel and lock SHA-256s
    host-lock = "<product>-host.lock"      # every transitive pin hashed, then the wheel itself
    tag-prefix = "<product>-version"       # version anchors are `<tag-prefix>/X.Y.Z`
    first-anchor = "0.0.1"
    first-anchor-commit = "<40-hex SHA>"
    extras = ["aws"]                           # optional; installed with the wheel on the host
    ci-workflow = ".github/workflows/ci.yml"   # optional
    ci-job = "checks"                          # optional

`[tool.setuptools_scm]` must match the same anchors (setuptools-scm cannot read this table, so
`load_channel` checks it). CI compiles the dependency pins (with hashes) into `host-deps.txt` in
the wheel directory; `record` appends the wheel at its release URL and writes the manifest.
`publish` refuses unless the repository's releases are immutable, then publishes (or, on a rerun,
finds) the release and verifies every asset against the manifest without changing anything.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from email.parser import BytesParser
from pathlib import Path
from typing import Any, Final, cast
from zipfile import ZipFile

from nousergon_lib.host_release import GITHUB_RELEASE_TAG_TEMPLATE, GITHUB_RELEASE_URL_TEMPLATE, release_asset_url

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

HOST_DEPS: Final = "host-deps.txt"
VERSION: Final = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:\.post[0-9]+)?")
ANCHOR_VERSION: Final = re.compile(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")
SHA: Final = re.compile(r"[0-9a-f]{40}")
CI_WAIT_SECONDS: Final = 720.0
GITHUB_API: Final = "https://api.github.com"


@dataclass(frozen=True)
class Channel:
    """One product's release channel, read from `[tool.nousergon-release]` in its pyproject."""

    dist: str
    package: str
    manifest: str
    host_lock: str
    tag_prefix: str
    first_anchor: str
    first_anchor_commit: str
    extras: tuple[str, ...] = ()
    ci_workflow: str = ".github/workflows/ci.yml"
    ci_job: str = "checks"

    @property
    def anchor(self) -> str:
        return f"{self.tag_prefix}/{self.first_anchor}"

    @property
    def wheel_stem(self) -> str:
        """The distribution name as it appears in a wheel file name (PEP 427)."""
        return normalized(self.dist)

    @property
    def ci_artifact(self) -> str:
        """The CI artifact holding the candidate; workflows suffix it with the run attempt."""
        return f"{self.package}-release-candidate"

    @property
    def requirement(self) -> str:
        """The host lock's requirement name for the wheel, with the extras the host installs."""
        return f"{self.dist}[{','.join(self.extras)}]" if self.extras else self.dist

    def metadata(self) -> dict[str, Any]:  # pyright: ignore[reportExplicitAny] -- JSON for workflows
        return {
            "dist": self.dist, "package": self.package, "manifest": self.manifest, "host_lock": self.host_lock,
            "tag_prefix": self.tag_prefix, "extras": list(self.extras), "requirement": self.requirement,
            "ci_workflow": self.ci_workflow, "ci_job": self.ci_job, "ci_artifact": self.ci_artifact,
        }


def release_tag(version: str) -> str:
    return GITHUB_RELEASE_TAG_TEMPLATE.format(version=version)


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "_", name).lower()


def tool(name: str) -> str:
    """The absolute path of a required command-line tool."""
    path = shutil.which(name)
    if path is None:
        raise ValueError(f"{name} is not on PATH")
    return path


def load_channel(pyproject: Path) -> Channel:
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    table = data.get("tool", {}).get("nousergon-release")
    if not isinstance(table, dict):
        raise ValueError(f"{pyproject} has no [tool.nousergon-release] table")
    fields: dict[str, Any] = {}  # pyright: ignore[reportExplicitAny] -- TOML wire data
    for key, value in table.items():  # pyright: ignore[reportUnknownVariableType] -- TOML wire data
        if key == "extras" and isinstance(value, list) and all(isinstance(x, str) for x in value):  # pyright: ignore[reportUnknownVariableType]
            fields[key] = tuple(value)  # pyright: ignore[reportUnknownArgumentType]
        elif isinstance(key, str) and isinstance(value, str) and key != "extras":
            fields[key.replace("-", "_")] = value
        else:
            raise ValueError(f"[tool.nousergon-release] {key!r} must be a string (extras: a list of strings)")
    channel = Channel(dist=str(data["project"]["name"]), **fields)
    if not ANCHOR_VERSION.fullmatch(channel.first_anchor) or channel.first_anchor == "0.0.0":
        raise ValueError("first-anchor must be a release version greater than 0.0.0")
    if not SHA.fullmatch(channel.first_anchor_commit):
        raise ValueError("first-anchor-commit must be a full lowercase SHA")
    scm_matches_channel(channel, data.get("tool", {}).get("setuptools_scm"))
    return channel


def toml_table(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def scm_matches_channel(channel: Channel, scm: object) -> None:
    """setuptools-scm must version from exactly this channel's anchors: its `tag_regex` reads the
    version out of `<tag-prefix>/X.Y.Z` and its `git describe` matches only those tags."""
    settings = toml_table(scm)
    sample = f"{channel.tag_prefix}/1.2.3"
    regex = settings.get("tag_regex")
    found = re.fullmatch(regex, sample) if isinstance(regex, str) else None
    if found is None or found.groupdict().get("version") != "1.2.3" or re.fullmatch(str(regex), f"x{sample}"):
        raise ValueError(f"[tool.setuptools_scm] tag_regex must read versions from {channel.tag_prefix}/X.Y.Z only")
    describe = toml_table(toml_table(settings.get("scm")).get("git")).get("describe_command")
    command = [str(part) for part in cast("list[object]", describe)] if isinstance(describe, list) else []
    if ["--match", f"{channel.tag_prefix}/*"] not in [command[n:n + 2] for n in range(len(command))]:
        raise ValueError(f"[tool.setuptools_scm.scm.git] describe_command must --match {channel.tag_prefix}/*")


def ensure_version_anchor(channel: Channel) -> None:
    """Restore the initial anchor locally when the checkout has no reachable version tag."""
    describe = subprocess.run(
        [tool("git"), "describe", "--tags", "--abbrev=0", "--match", f"{channel.tag_prefix}/*"],
        capture_output=True, text=True, timeout=30,
    )
    if describe.returncode == 0:
        anchor = describe.stdout.strip()
        version = anchor.removeprefix(f"{channel.tag_prefix}/")
        if anchor == version or not ANCHOR_VERSION.fullmatch(version):
            raise ValueError(f"invalid version anchor {anchor}")
        if version == "0.0.0":
            raise ValueError("version anchor must be greater than 0.0.0")
        return
    _ = subprocess.run([tool("git"), "merge-base", "--is-ancestor", channel.first_anchor_commit, "HEAD"],
                       check=True, timeout=30)
    _ = subprocess.run([tool("git"), "tag", channel.anchor, channel.first_anchor_commit], check=True, timeout=30)


def github(path: str) -> Any:  # noqa: ANN401  # pyright: ignore[reportExplicitAny] -- GitHub JSON wire result
    return json.loads(subprocess.check_output([tool("gh"), "api", path], text=True, timeout=30))


def github_optional(path: str) -> Any | None:  # noqa: ANN401  # pyright: ignore[reportExplicitAny] -- GitHub JSON wire result
    """A GitHub resource, or None when GitHub answers 404."""
    result = subprocess.run([tool("gh"), "api", path], capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        if "HTTP 404" in result.stderr:
            return None
        raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)
    return json.loads(result.stdout)


def immutable_releases_enabled(repo: str) -> bool:
    """Whether GitHub keeps this repository's published releases (assets and tag) unchangeable."""
    path = f"repos/{repo}/immutable-releases"
    try:
        answer = github(path)
    except subprocess.CalledProcessError:
        # The endpoint accepts administration:read, which a workflow's GITHUB_TOKEN cannot hold;
        # GitHub answers it without credentials for a public repository.
        with urllib.request.urlopen(f"{GITHUB_API}/{path}", timeout=30) as response:  # noqa: S310 -- fixed https URL
            answer = json.load(response)
    return answer.get("enabled") is True


def verify_release(channel: Channel, repo: str, sha: str, directory: Path, binding: dict[str, str]) -> None:
    """Read-only: the immutable release at the version's tag carries exactly the CI candidate's assets."""
    tag = release_tag(binding["version"])
    root = f"repos/{repo}"
    release = github(f"{root}/releases/tags/{tag}")
    if release.get("immutable") is not True:
        raise ValueError(f"Release {tag} is not immutable; it was left in place for an operator to inspect")
    if github(f"{root}/git/ref/tags/{tag}")["object"]["sha"] != sha:
        raise ValueError(f"Release {tag} tag does not match the source SHA")
    if release["draft"] is not False:
        raise ValueError(f"Release {tag} is a draft")
    published = {asset.get("name"): asset.get("digest") for asset in release["assets"]}
    expected = {
        binding["wheel"]: binding["sha256"],
        channel.host_lock: binding["host_lock_sha256"],
        channel.manifest: sha256_file(directory / channel.manifest),
    }
    for name, digest in expected.items():
        if published.get(name) != f"sha256:{digest}":
            raise ValueError(f"Release {tag} asset {name} is missing or differs from the tested candidate")


def publish(channel: Channel, repo: str, sha: str, directory: Path, ci_run: int, ci_attempt: int) -> str:
    """Publish the verified candidate as the immutable release at its version's tag, or, when a
    previous attempt already did, verify that release; deletes nothing. Returns the tag."""
    binding = verify_candidate(channel, directory, sha)
    if not immutable_releases_enabled(repo):
        raise ValueError(f"{repo} does not have immutable releases enabled; refusing to publish a changeable release")
    tag = release_tag(binding["version"])
    refs = github(f"repos/{repo}/git/matching-refs/tags/{tag}")
    tagged = [ref["object"]["sha"] for ref in refs if ref["ref"] == f"refs/tags/{tag}"]
    if not tagged:
        _ = subprocess.run([tool("gh"), "api", "--method", "POST", f"repos/{repo}/git/refs",
                            "-f", f"ref=refs/tags/{tag}", "-f", f"sha={sha}"],
                           check=True, capture_output=True, timeout=60)
    elif tagged != [sha]:
        raise ValueError(f"tag {tag} already names another commit")
    if github_optional(f"repos/{repo}/releases/tags/{tag}") is None:
        notes = "\n".join([
            f"- Version: {binding['version']}", f"- Source SHA: {sha}",
            f"- Wheel SHA-256: {binding['sha256']}", f"- {channel.host_lock} SHA-256: {binding['host_lock_sha256']}",
            f"- [Exact main CI](https://github.com/{repo}/actions/runs/{ci_run}/attempts/{ci_attempt})",
        ])
        assets = [str(directory / name) for name in (binding["wheel"], channel.manifest, channel.host_lock)]
        _ = subprocess.run([tool("gh"), "release", "create", tag, *assets, "--repo", repo, "--verify-tag",
                            "--title", f"{channel.dist} {binding['version']}", "--notes", notes],
                           check=True, timeout=300)
    verify_release(channel, repo, sha, directory, binding)
    return tag


def successful_checks(
    channel: Channel,
    run: dict[str, Any],  # pyright: ignore[reportExplicitAny] -- GitHub JSON wire result
    jobs: list[dict[str, Any]],  # pyright: ignore[reportExplicitAny] -- GitHub JSON wire result
    repo: str,
    sha: str,
) -> None:
    if (run["head_sha"] != sha or run["head_branch"] != "main" or run["event"] != "push"
            or run["head_repository"]["full_name"] != repo or run["path"] != channel.ci_workflow
            or run["status"] != "completed" or run["conclusion"] != "success"):
        raise ValueError("main CI did not succeed at the exact source SHA")
    checks = [job for job in jobs if job["name"] == channel.ci_job]
    if (len(checks) != 1 or checks[0]["head_sha"] != sha
            or checks[0]["status"] != "completed" or checks[0]["conclusion"] != "success"):
        raise ValueError("required checks job did not succeed at the exact source SHA")


def wait_for_ci(channel: Channel, repo: str, sha: str) -> tuple[int, int]:
    root = f"repos/{repo}/actions"
    workflow = Path(channel.ci_workflow).name
    end = time.monotonic() + CI_WAIT_SECONDS
    while time.monotonic() < end:
        matched = github(f"{root}/workflows/{workflow}/runs?branch=main&event=push&head_sha={sha}")
        if matched["total_count"] > 1:
            raise ValueError("multiple main CI runs for the same source SHA")
        if matched["total_count"] == 1:
            run = matched["workflow_runs"][0]
            if run["status"] == "completed":
                run_id, attempt = int(run["id"]), int(run["run_attempt"])
                jobs = github(f"{root}/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
                if jobs["total_count"] != len(jobs["jobs"]):
                    raise ValueError("incomplete CI jobs response")
                successful_checks(channel, run, jobs["jobs"], repo, sha)
                return run_id, attempt
        time.sleep(10)
    raise ValueError("timed out waiting for main CI at the exact source SHA")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as data:
        for chunk in iter(lambda: data.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def wheel_binding(channel: Channel, directory: Path, sha: str) -> dict[str, str]:
    wheels = list(directory.glob("*.whl"))
    if len(wheels) != 1:
        raise ValueError("expected exactly one tested wheel")
    wheel = wheels[0]
    with ZipFile(wheel) as archive:
        metadata, = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        headers = BytesParser().parsebytes(archive.read(metadata), headersonly=True)
    version = headers["Version"] or ""
    if (normalized(headers["Name"] or "") != channel.wheel_stem or not VERSION.fullmatch(version)
            or version.split(".post", 1)[0] == "0.0.0"
            or not re.fullmatch(rf"{channel.wheel_stem}-{re.escape(version)}-[A-Za-z0-9_.-]+[.]whl", wheel.name)):
        raise ValueError(f"invalid {channel.dist} wheel metadata")
    return {"version": version, "source_sha": sha, "sha256": sha256_file(wheel), "wheel": wheel.name}


def wheel_url(channel: Channel, wheel: dict[str, str]) -> str:
    return release_asset_url(GITHUB_RELEASE_URL_TEMPLATE, channel.package, wheel["version"], wheel["wheel"])


def lock_line(channel: Channel, wheel: dict[str, str]) -> str:
    return f"{channel.requirement} @ {wheel_url(channel, wheel)} \\\n    --hash=sha256:{wheel['sha256']}\n"


def record(channel: Channel, directory: Path, sha: str) -> dict[str, str]:
    """Write the host lock (the compiled dependencies, then the tested wheel at its release URL) and
    the manifest binding the wheel and that lock to the source SHA."""
    wheel = wheel_binding(channel, directory, sha)
    deps = (directory / HOST_DEPS).read_text(encoding="utf-8")
    lock = deps.rstrip("\n") + "\n" + lock_line(channel, wheel)
    _ = (directory / channel.host_lock).write_text(lock, encoding="utf-8")
    binding = {**wheel, "host_lock_sha256": hashlib.sha256(lock.encode()).hexdigest()}
    _ = (directory / channel.manifest).write_text(json.dumps(binding, sort_keys=True) + "\n", encoding="utf-8")
    return binding


def verify_candidate(channel: Channel, directory: Path, sha: str) -> dict[str, str]:
    """The manifest still matches the wheel, the lock and the source SHA."""
    actual = {**wheel_binding(channel, directory, sha), "host_lock_sha256": sha256_file(directory / channel.host_lock)}
    if json.loads((directory / channel.manifest).read_text(encoding="utf-8")) != actual:
        raise ValueError("release candidate manifest does not match the wheel, host lock and source SHA")
    return actual


def release_view(channel: Channel, binding: dict[str, str]) -> dict[str, str]:
    """The binding plus where the host finds it: the pin is `version` + `host_lock_sha256`."""
    return {**binding, "tag": release_tag(binding["version"]), "wheel_url": wheel_url(channel, binding)}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--pyproject", type=Path, default=Path("pyproject.toml"))
    commands = parser.add_subparsers(dest="command", required=True)
    _ = commands.add_parser("metadata")
    _ = commands.add_parser("ensure-version-anchor")
    wait_ci = commands.add_parser("wait-ci")
    _ = wait_ci.add_argument("repo")
    _ = wait_ci.add_argument("sha")
    for operation in ("record", "verify-candidate"):
        command = commands.add_parser(operation)
        _ = command.add_argument("directory", type=Path)
        _ = command.add_argument("sha")
    release = commands.add_parser("publish")
    _ = release.add_argument("repo")
    _ = release.add_argument("sha")
    _ = release.add_argument("directory", type=Path)
    _ = release.add_argument("--ci-run", type=int, required=True)
    _ = release.add_argument("--ci-attempt", type=int, required=True)
    args = parser.parse_args(argv)
    channel = load_channel(args.pyproject)
    if args.command == "metadata":
        print(json.dumps(channel.metadata(), sort_keys=True))
        return
    if args.command == "ensure-version-anchor":
        ensure_version_anchor(channel)
        return
    if not SHA.fullmatch(args.sha):
        parser.error("expected the full lowercase source SHA")
    if args.command == "wait-ci":
        run_id, attempt = wait_for_ci(channel, args.repo, args.sha)
        print(run_id, attempt)
    elif args.command == "publish":
        try:
            print(publish(channel, args.repo, args.sha, args.directory, args.ci_run, args.ci_attempt))
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            parser.exit(1, f"release publication failed: {exc}\n")
    elif args.command == "record":
        print(json.dumps(release_view(channel, record(channel, args.directory, args.sha)), sort_keys=True))
    else:
        print(json.dumps(release_view(channel, verify_candidate(channel, args.directory, args.sha)), sort_keys=True))


if __name__ == "__main__":
    main()
