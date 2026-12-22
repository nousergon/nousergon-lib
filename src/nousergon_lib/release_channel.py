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
    extras = ["aws"]                       # optional; installed with the wheel on the host

`[tool.setuptools_scm]` must match the same anchors (setuptools-scm cannot read this table, so
`load_channel` checks it). CI compiles the dependency pins (with hashes) into `host-deps.txt` in
the wheel directory; `record` appends the wheel at its release URL and writes the manifest.

The published release is the record; a release is never compared with a rebuilt candidate.
`publish` reads the release state for the version's tag once: absent (create a draft at the
source SHA), one draft (reuse it), or published (verify only). It uploads all three assets with
`--clobber`, checks the draft's asset set and digests and the tag, and only then publishes; GitHub's
immutable releases create and lock the tag and the assets. `verify_release` checks a published
release against its own manifest, and `reconcile` does that for the newest settled main tip: the
`after` commit of the newest update to main in GitHub's repository activity, so a commit that main
only gained inside a merge or a rebase-merged branch, never a release candidate, is never graded.

A refusal exits 2 with `<command> refused: <code>`; any other failure exits 1 with the exception
type and its line here, never gh's command line or output.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import traceback
import urllib.request
from dataclasses import dataclass, fields
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from pathlib import Path
from typing import Any, Final, Literal, cast
from zipfile import BadZipFile, ZipFile

from nousergon_lib.host_release import GITHUB_RELEASE_TAG_TEMPLATE, GITHUB_RELEASE_URL_TEMPLATE, release_asset_url

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

HOST_DEPS: Final = "host-deps.txt"
VERSION: Final = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:\.post[0-9]+)?")
ANCHOR_VERSION: Final = re.compile(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")
SHA: Final = re.compile(r"[0-9a-f]{40}")
GITHUB_API: Final = "https://api.github.com"
#: `reconcile` grades the newest main tip pushed before this, so a publish still in flight is not red.
RECONCILE_GRACE: Final = timedelta(hours=2)
MANIFEST_KEYS: Final = frozenset({"version", "source_sha", "sha256", "wheel", "host_lock_sha256"})

Code = Literal[
    "channel-table", "first-anchor", "first-anchor-commit", "scm-anchors", "version-anchor", "tool-missing",
    "wheel-count", "wheel-metadata", "version-zero", "manifest-drift", "host-deps-missing",
    "immutable-releases-off", "drafts", "not-a-draft", "draft-sha", "draft-assets", "tag-moved",
    "release-mutable", "release-draft", "release-tag", "release-manifest", "release-assets",
    "no-settled-commit", "unreleased", "tags-ambiguous",
]
State = Literal["absent", "draft", "published"]


class Refused(Exception):
    """A check refused the input; `code` names which, and is the only text that leaves the process."""

    def __init__(self, code: Code) -> None:
        super().__init__(code)
        self.code: Code = code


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
            "ci_artifact": self.ci_artifact,
        }


def release_tag(version: str) -> str:
    return GITHUB_RELEASE_TAG_TEMPLATE.format(version=version)


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "_", name).lower()


def tool(name: str) -> str:
    """The absolute path of a required command-line tool."""
    path = shutil.which(name)
    if path is None:
        raise Refused("tool-missing")
    return path


def load_channel(pyproject: Path) -> Channel:
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    table = data.get("tool", {}).get("nousergon-release")
    if not isinstance(table, dict):
        raise Refused("channel-table")
    known = {field.name for field in fields(Channel)} - {"dist"}
    values: dict[str, Any] = {}  # pyright: ignore[reportExplicitAny] -- TOML wire data
    for key, value in table.items():  # pyright: ignore[reportUnknownVariableType] -- TOML wire data
        name = str(key).replace("-", "_")  # pyright: ignore[reportUnknownArgumentType]
        if name == "extras" and isinstance(value, list) and all(isinstance(x, str) for x in value):  # pyright: ignore[reportUnknownVariableType]
            values[name] = tuple(value)  # pyright: ignore[reportUnknownArgumentType]
        elif name in known and name != "extras" and isinstance(value, str):
            values[name] = value
        else:
            raise Refused("channel-table")
    if known - {"extras"} - values.keys():
        raise Refused("channel-table")
    channel = Channel(dist=str(data["project"]["name"]), **values)
    if not ANCHOR_VERSION.fullmatch(channel.first_anchor) or channel.first_anchor == "0.0.0":
        raise Refused("first-anchor")
    if not SHA.fullmatch(channel.first_anchor_commit):
        raise Refused("first-anchor-commit")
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
        raise Refused("scm-anchors")
    describe = toml_table(toml_table(settings.get("scm")).get("git")).get("describe_command")
    command = [str(part) for part in cast("list[object]", describe)] if isinstance(describe, list) else []
    if ["--match", f"{channel.tag_prefix}/*"] not in [command[n:n + 2] for n in range(len(command))]:
        raise Refused("scm-anchors")


def run(*argv: str, timeout: float = 60) -> bytes:
    """A tool's stdout; a nonzero exit or a timeout raises. Its stderr is captured and never echoed."""
    return subprocess.run([tool(argv[0]), *argv[1:]], capture_output=True, check=True, timeout=timeout).stdout


def ensure_version_anchor(channel: Channel) -> None:
    """Restore the initial anchor locally when the checkout has no reachable version tag."""
    describe = subprocess.run(
        [tool("git"), "describe", "--tags", "--abbrev=0", "--match", f"{channel.tag_prefix}/*"],
        capture_output=True, text=True, timeout=30,
    )
    if describe.returncode == 0:
        anchor = describe.stdout.strip()
        version = anchor.removeprefix(f"{channel.tag_prefix}/")
        if anchor == version or not ANCHOR_VERSION.fullmatch(version) or version == "0.0.0":
            raise Refused("version-anchor")
        return
    _ = run("git", "merge-base", "--is-ancestor", channel.first_anchor_commit, "HEAD")
    _ = run("git", "tag", channel.anchor, channel.first_anchor_commit)


def gh_json(*argv: str) -> Any:  # noqa: ANN401  # pyright: ignore[reportExplicitAny] -- GitHub JSON wire result
    return json.loads(run("gh", *argv))


def gh_lines(*argv: str) -> list[str]:
    return [line for line in run("gh", *argv).decode().splitlines() if line]


def immutable_releases_enabled(repo: str) -> bool:
    """Whether GitHub keeps this repository's published releases (assets and tag) unchangeable. The
    endpoint needs administration:read, which a workflow token cannot hold, and answers a public
    repository without credentials; any failure raises."""
    with urllib.request.urlopen(f"{GITHUB_API}/repos/{repo}/immutable-releases", timeout=30) as response:  # noqa: S310 -- fixed https URL
        answer = json.load(response)
    enabled = answer["enabled"]
    if not isinstance(enabled, bool):
        raise TypeError("enabled")
    return enabled


def release_state(repo: str, tag: str) -> tuple[State, dict[str, Any] | None]:  # pyright: ignore[reportExplicitAny] -- GitHub JSON wire result
    """The releases for the tag, in one paginated read: absent, one draft, or published."""
    select = f".[] | select(.tag_name == {json.dumps(tag)}) | tojson"
    releases = [json.loads(line) for line in gh_lines("api", "--paginate", f"repos/{repo}/releases?per_page=100",
                                                      "--jq", select)]
    published = [release for release in releases if release["draft"] is False]
    drafts = [release for release in releases if release["draft"] is True]
    if len(published) + len(drafts) != len(releases) or len(published) > 1:
        raise TypeError("draft")
    if published:
        return "published", published[0]
    if len(drafts) > 1:
        raise Refused("drafts")
    return ("draft", drafts[0]) if drafts else ("absent", None)


def tag_commit(repo: str, tag: str) -> str | None:
    """The commit the tag names, or None when GitHub answers 404 for the ref."""
    result = subprocess.run([tool("gh"), "api", f"repos/{repo}/git/ref/tags/{tag}"],
                            capture_output=True, text=True, timeout=60)
    if result.returncode == 1 and "(HTTP 404)" in result.stderr:
        return None
    result.check_returncode()
    answer = json.loads(result.stdout)
    refs = cast("list[dict[str, Any]]", answer if isinstance(answer, list) else [answer])  # pyright: ignore[reportExplicitAny]
    exact = [ref["object"] for ref in refs if ref["ref"] == f"refs/tags/{tag}"]
    if not exact:
        return None
    if exact[0]["type"] != "commit":
        raise Refused("tag-moved")
    return str(exact[0]["sha"])


def asset_digests(release: dict[str, Any]) -> dict[str, str]:  # pyright: ignore[reportExplicitAny] -- GitHub JSON wire result
    return {str(asset["name"]): str(asset.get("digest")) for asset in release["assets"]}


def expected_digests(channel: Channel, binding: dict[str, str], manifest_sha256: str) -> dict[str, str]:
    """The exact asset set of a release, by name, with GitHub's `sha256:` digest of each."""
    return {
        binding["wheel"]: f"sha256:{binding['sha256']}",
        channel.host_lock: f"sha256:{binding['host_lock_sha256']}",
        channel.manifest: f"sha256:{manifest_sha256}",
    }


def own_draft(repo: str, tag: str, sha: str) -> dict[str, Any]:  # pyright: ignore[reportExplicitAny] -- GitHub JSON wire result
    """The tag's draft, checked to be this SHA's before any asset is written and again before publish:
    `--clobber` deletes a same-named asset first, so a draft left for another commit is never touched."""
    state, draft = release_state(repo, tag)
    if state != "draft" or draft is None:
        raise Refused("not-a-draft")
    if draft.get("target_commitish") != sha:
        raise Refused("draft-sha")
    if tag_commit(repo, tag) not in (None, sha):
        raise Refused("tag-moved")
    return draft


def publish(channel: Channel, repo: str, sha: str, directory: Path) -> str:
    """R2-R7: bind the candidate, then create or reuse the draft, upload, check and publish it, or,
    when the tag is already published, only verify it. Deletes nothing. Returns the tag."""
    binding = verify_candidate(channel, directory, sha)
    tag = release_tag(binding["version"])
    state, _ = release_state(repo, tag)
    if state != "published":
        if not immutable_releases_enabled(repo):
            raise Refused("immutable-releases-off")
        if state == "absent":
            _ = run("gh", "api", "--method", "POST", f"repos/{repo}/releases", "-f", f"tag_name={tag}",
                    "-f", f"target_commitish={sha}", "-f", f"name={channel.dist} {binding['version']}",
                    "-f", f"body=Source SHA {sha}. The digests are in {channel.manifest}.", "-F", "draft=true")
        _ = own_draft(repo, tag, sha)
        assets = [str(directory / name) for name in (binding["wheel"], channel.manifest, channel.host_lock)]
        _ = run("gh", "release", "upload", tag, *assets, "--repo", repo, "--clobber", timeout=600)
        draft = own_draft(repo, tag, sha)
        if asset_digests(draft) != expected_digests(channel, binding, sha256_file(directory / channel.manifest)):
            raise Refused("draft-assets")
        _ = run("gh", "release", "edit", tag, "--repo", repo, "--draft=false")
    verify_release(channel, repo, sha, tag)
    return tag


def verify_release(channel: Channel, repo: str, sha: str, tag: str) -> None:
    """R7, read-only: the published release is immutable, its tag names the SHA, and its assets are
    exactly the three files of its own manifest, which binds that SHA and the tag's version."""
    release = gh_json("api", f"repos/{repo}/releases/tags/{tag}")
    if release.get("immutable") is not True:
        raise Refused("release-mutable")
    if release.get("draft") is not False:
        raise Refused("release-draft")
    if tag_commit(repo, tag) != sha:
        raise Refused("release-tag")
    raw = run("gh", "release", "download", tag, "--repo", repo, "-p", channel.manifest, "-O", "-")
    try:
        manifest = json.loads(raw)
    except ValueError:
        raise Refused("release-manifest") from None
    if (not isinstance(manifest, dict) or manifest.keys() != MANIFEST_KEYS
            or not all(isinstance(value, str) for value in manifest.values())):  # pyright: ignore[reportUnknownVariableType]
        raise Refused("release-manifest")
    binding = cast("dict[str, str]", manifest)
    if (binding["source_sha"] != sha or release_tag(binding["version"]) != tag
            or not wheel_name_matches(channel, binding["version"], binding["wheel"])):
        raise Refused("release-manifest")
    if asset_digests(release) != expected_digests(channel, binding, hashlib.sha256(raw).hexdigest()):
        raise Refused("release-assets")


def reconcile(channel: Channel, repo: str, grace: timedelta = RECONCILE_GRACE) -> str:
    """RC: the newest main tip older than `grace` has exactly one `v*` tag, and R7 passes on it.

    A tip is the `after` commit of an update to main in the repository activity API, newest first
    (pushes, pull request merges, merge-queue merges), never a commit listed by date: a merge
    brings in branch commits that were never main's head and never had a release run."""
    until = (datetime.now(timezone.utc) - grace).strftime("%Y-%m-%dT%H:%M:%SZ")
    tips = gh_lines("api", "--paginate", f"repos/{repo}/activity?ref=refs/heads/main&per_page=100",
                    "--jq", f".[] | select(.timestamp <= {json.dumps(until)}) | .after")
    if not tips:
        raise Refused("no-settled-commit")
    sha = tips[0]
    if not SHA.fullmatch(sha):
        raise TypeError("sha")
    tags = [ref.removeprefix("refs/tags/") for ref in gh_lines(
        "api", "--paginate", f"repos/{repo}/git/matching-refs/tags/v",
        "--jq", f'.[] | select(.object.sha == "{sha}") | .ref')]
    if not tags:
        raise Refused("unreleased")
    if len(tags) > 1:
        raise Refused("tags-ambiguous")
    verify_release(channel, repo, sha, tags[0])
    return tags[0]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as data:
        for chunk in iter(lambda: data.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def wheel_name_matches(channel: Channel, version: str, name: str) -> bool:
    return re.fullmatch(rf"{channel.wheel_stem}-{re.escape(version)}-[A-Za-z0-9_.-]+[.]whl", name) is not None


def wheel_binding(channel: Channel, directory: Path, sha: str) -> dict[str, str]:
    wheels = list(directory.glob("*.whl"))
    if len(wheels) != 1:
        raise Refused("wheel-count")
    wheel = wheels[0]
    try:
        with ZipFile(wheel) as archive:
            metadata = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
            if len(metadata) != 1:
                raise Refused("wheel-metadata")
            headers = BytesParser().parsebytes(archive.read(metadata[0]), headersonly=True)
    except BadZipFile:
        raise Refused("wheel-metadata") from None
    version = headers["Version"] or ""
    if (normalized(headers["Name"] or "") != channel.wheel_stem or not VERSION.fullmatch(version)
            or not wheel_name_matches(channel, version, wheel.name)):
        raise Refused("wheel-metadata")
    if version.split(".post", 1)[0] == "0.0.0":
        raise Refused("version-zero")
    return {"version": version, "source_sha": sha, "sha256": sha256_file(wheel), "wheel": wheel.name}


def wheel_url(channel: Channel, wheel: dict[str, str]) -> str:
    return release_asset_url(GITHUB_RELEASE_URL_TEMPLATE, channel.package, wheel["version"], wheel["wheel"])


def lock_line(channel: Channel, wheel: dict[str, str]) -> str:
    return f"{channel.requirement} @ {wheel_url(channel, wheel)} \\\n    --hash=sha256:{wheel['sha256']}\n"


def record(channel: Channel, directory: Path, sha: str) -> dict[str, str]:
    """Write the host lock (the compiled dependencies, then the tested wheel at its release URL) and
    the manifest binding the wheel and that lock to the source SHA."""
    wheel = wheel_binding(channel, directory, sha)
    if not (directory / HOST_DEPS).is_file():
        raise Refused("host-deps-missing")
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
        raise Refused("manifest-drift")
    return actual


def release_view(channel: Channel, binding: dict[str, str]) -> dict[str, str]:
    """The binding plus where the host finds it: the pin is `version` + `host_lock_sha256`."""
    return {**binding, "tag": release_tag(binding["version"]), "wheel_url": wheel_url(channel, binding)}


def command(args: argparse.Namespace) -> str | None:
    channel = load_channel(args.pyproject)
    if args.command == "metadata":
        return json.dumps(channel.metadata(), sort_keys=True)
    if args.command == "ensure-version-anchor":
        ensure_version_anchor(channel)
        return None
    if args.command == "reconcile":
        return reconcile(channel, args.repo)
    if args.command == "record":
        return json.dumps(release_view(channel, record(channel, args.directory, args.sha)), sort_keys=True)
    return publish(channel, args.repo, args.sha, args.directory)


def failure_line(exc: BaseException) -> int:
    """The last line of this module that the exception passed through."""
    here = [frame.lineno or 0 for frame in traceback.extract_tb(exc.__traceback__) if frame.filename == __file__]
    return here[-1] if here else 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--pyproject", type=Path, default=Path("pyproject.toml"))
    commands = parser.add_subparsers(dest="command", required=True)
    _ = commands.add_parser("metadata")
    _ = commands.add_parser("ensure-version-anchor")
    recording = commands.add_parser("record")
    _ = recording.add_argument("directory", type=Path)
    _ = recording.add_argument("sha")
    release = commands.add_parser("publish")
    _ = release.add_argument("repo")
    _ = release.add_argument("sha")
    _ = release.add_argument("directory", type=Path)
    reconciling = commands.add_parser("reconcile")
    _ = reconciling.add_argument("repo")
    args = parser.parse_args(argv)
    if args.command in ("record", "publish") and not SHA.fullmatch(args.sha):
        parser.error("expected the full lowercase source SHA")
    try:
        output = command(args)
    except Refused as exc:
        parser.exit(2, f"{args.command} refused: {exc.code}\n")
    except Exception as exc:  # noqa: BLE001 -- one handler: type and line only, never the text (1e)
        parser.exit(1, f"{args.command} failed: {type(exc).__name__} at release_channel.py:{failure_line(exc)}\n")
    if output is not None:
        print(output)


if __name__ == "__main__":
    main()
