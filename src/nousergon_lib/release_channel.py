# Adapted from nousergon/praxis (src/praxis/release_channel.py).
# Modified to support multiple products. See NOTICE and LICENSE-praxis.
"""Bind a product's tested CI wheel to a hash-locked GitHub release that `host_release` installs.

Each product declares its channel once, in its own `pyproject.toml`:

    [tool.nousergon-release]
    package = "<repository name>"          # the `{package}` of the release URL template
    manifest = "<product>-wheel.json"      # version, source SHA, wheel name and SHA-256
    host-lock = "<product>-host.lock"      # every transitive pin hashed, then the wheel itself
    tag-prefix = "<product>-version"       # version anchors are `<tag-prefix>/X.Y.Z`
    first-anchor = "0.0.1"
    first-anchor-commit = "<40-hex SHA>"
    ci-workflow = ".github/workflows/ci.yml"   # optional
    ci-job = "checks"                          # optional
    release-url-template = "..."               # optional; host_release.GITHUB_RELEASE_URL_TEMPLATE

CI compiles the dependency pins (with hashes) into `host-deps.txt` in the wheel directory;
`host-lock` appends the wheel at its release URL and prints the `ReleasePin` a host config pins.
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
from dataclasses import asdict, dataclass
from email.parser import BytesParser
from pathlib import Path
from typing import Any, Final
from zipfile import ZipFile

from nousergon_lib.host_release import GITHUB_RELEASE_URL_TEMPLATE, ReleasePin, release_asset_url

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

HOST_DEPS: Final = "host-deps.txt"
VERSION: Final = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:\.post[0-9]+)?")
ANCHOR_VERSION: Final = re.compile(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")
SHA: Final = re.compile(r"[0-9a-f]{40}")
CI_WAIT_SECONDS: Final = 720.0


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
    ci_workflow: str = ".github/workflows/ci.yml"
    ci_job: str = "checks"
    release_url_template: str = GITHUB_RELEASE_URL_TEMPLATE

    @property
    def anchor(self) -> str:
        return f"{self.tag_prefix}/{self.first_anchor}"

    @property
    def wheel_stem(self) -> str:
        """The distribution name as it appears in a wheel file name (PEP 427)."""
        return normalized(self.dist)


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
    fields: dict[str, str] = {}
    for key, value in table.items():  # pyright: ignore[reportUnknownVariableType] -- TOML wire data
        if not isinstance(key, str) or not isinstance(value, str):
            raise ValueError(f"[tool.nousergon-release] {key!r} must be a string")
        fields[key.replace("-", "_")] = value
    channel = Channel(dist=str(data["project"]["name"]), **fields)
    if not ANCHOR_VERSION.fullmatch(channel.first_anchor) or channel.first_anchor == "0.0.0":
        raise ValueError("first-anchor must be a release version greater than 0.0.0")
    if not SHA.fullmatch(channel.first_anchor_commit):
        raise ValueError("first-anchor-commit must be a full lowercase SHA")
    return channel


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


def verify_release(repo: str, sha: str, tag: str, wheel: str, digest: str) -> None:
    root = f"repos/{repo}"
    release = github(f"{root}/releases/tags/{tag}")
    if release.get("immutable") is not True:
        _ = subprocess.run([tool("gh"), "release", "delete", tag, "--repo", repo, "--cleanup-tag", "--yes"],
                           check=True, timeout=60)
        raise ValueError(
            f"Release {tag} was not immutable and was deleted with its tag. Enable release immutability."
        )
    if github(f"{root}/git/ref/tags/{tag}")["object"]["sha"] != sha:
        raise ValueError(f"Release {tag} tag does not match the source SHA")
    if release["draft"] is not False or not any(
        asset.get("name") == wheel and asset.get("digest") == digest for asset in release["assets"]
    ):
        raise ValueError(f"Release {tag} does not contain the published tested wheel")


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


def verify_binding(channel: Channel, directory: Path, sha: str) -> dict[str, str]:
    actual = wheel_binding(channel, directory, sha)
    if json.loads((directory / channel.manifest).read_text(encoding="utf-8")) != actual:
        raise ValueError("tested wheel manifest does not match the wheel and source SHA")
    return actual


def host_lock(channel: Channel, directory: Path, sha: str) -> ReleasePin:
    """Write the host lock: the compiled dependencies, then the tested wheel at its release URL."""
    wheel = verify_binding(channel, directory, sha)
    deps = (directory / HOST_DEPS).read_text(encoding="utf-8")
    url = release_asset_url(channel.release_url_template, channel.package, wheel["version"], wheel["wheel"])
    line = f"{channel.dist} @ {url} \\\n    --hash=sha256:{wheel['sha256']}\n"
    lock = deps.rstrip("\n") + "\n" + line
    _ = (directory / channel.host_lock).write_text(lock, encoding="utf-8")
    return ReleasePin(version=wheel["version"], lock_sha256=hashlib.sha256(lock.encode()).hexdigest())


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--pyproject", type=Path, default=Path("pyproject.toml"))
    commands = parser.add_subparsers(dest="command", required=True)
    _ = commands.add_parser("ensure-version-anchor")
    wait_ci = commands.add_parser("wait-ci")
    _ = wait_ci.add_argument("repo")
    _ = wait_ci.add_argument("sha")
    verify = commands.add_parser("verify-release")
    for name in ("repo", "sha", "tag", "wheel", "digest"):
        _ = verify.add_argument(name)
    for operation in ("record-wheel", "verify-wheel", "host-lock"):
        command = commands.add_parser(operation)
        _ = command.add_argument("directory", type=Path)
        _ = command.add_argument("sha")
    args = parser.parse_args(argv)
    channel = load_channel(args.pyproject)
    if args.command == "ensure-version-anchor":
        ensure_version_anchor(channel)
        return
    if not SHA.fullmatch(args.sha):
        parser.error("expected the full lowercase source SHA")
    if args.command == "wait-ci":
        run_id, attempt = wait_for_ci(channel, args.repo, args.sha)
        print(run_id, attempt)
    elif args.command == "verify-release":
        try:
            verify_release(args.repo, args.sha, args.tag, args.wheel, args.digest)
        except (ValueError, subprocess.SubprocessError) as exc:
            parser.exit(1, f"release verification failed: {exc}\n")
    elif args.command == "record-wheel":
        manifest = wheel_binding(channel, args.directory, args.sha)
        _ = (args.directory / channel.manifest).write_text(json.dumps(manifest, sort_keys=True) + "\n",
                                                         encoding="utf-8")
    elif args.command == "host-lock":
        print(json.dumps(asdict(host_lock(channel, args.directory, args.sha)), sort_keys=True))
    else:
        print(json.dumps(verify_binding(channel, args.directory, args.sha), sort_keys=True))


if __name__ == "__main__":
    main()
