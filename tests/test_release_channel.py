# Adapted from nousergon/praxis (tests/test_release_channel.py).
# Modified to support multiple products. See NOTICE and LICENSE-praxis.
"""Each test injects one named production failure into a fake GitHub (`release_channel_fake.py`, a
`gh` executable on PATH that replays real gh output) and runs the channel as a subprocess, so a
SIGKILL after any write leaves the state a real dead run would."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest

from nousergon_lib import release_channel
from nousergon_lib.release_channel import Channel, Refused, load_channel, record, verify_candidate

FAKE = Path(__file__).with_name("release_channel_fake.py")
SHA = "a" * 40
OLD = "c" * 40
REPO = "example/project"
VERSION = "0.1.0.post2"
TAG = f"v{VERSION}"
WHEEL = f"example_product-{VERSION}-py3-none-any.whl"
PYPROJECT = """
[project]
name = "Example.Product"

[tool.setuptools_scm]
tag_regex = "^example-version/(?P<version>[0-9]+[.][0-9]+[.][0-9]+)$"

[tool.setuptools_scm.scm.git]
describe_command = ["git", "describe", "--tags", "--long", "--match", "example-version/*"]

[tool.nousergon-release]
package = "example-product"
manifest = "example-wheel.json"
host-lock = "example-host.lock"
tag-prefix = "example-version"
first-anchor = "0.1.0"
first-anchor-commit = "{commit}"
extras = ["aws", "calendar"]
"""


def channel(tmp_path: Path, commit: str = SHA) -> Channel:
    path = tmp_path / "pyproject.toml"
    _ = path.write_text(PYPROJECT.format(commit=commit))
    return load_channel(path)


def candidate(directory: Path, version: str = VERSION, wheel_bytes: bytes = b"") -> Path:
    """A CI candidate directory: the wheel, the compiled pins, then `record`'s lock and manifest."""
    directory.mkdir(parents=True, exist_ok=True)
    product = channel(directory)
    with ZipFile(directory / f"example_product-{version}-py3-none-any.whl", "w") as archive:
        archive.writestr(f"example_product-{version}.dist-info/METADATA", f"Name: Example.Product\nVersion: {version}\n")
        archive.writestr("example_product/build.txt", wheel_bytes)
    _ = (directory / release_channel.HOST_DEPS).write_text("dep==1 \\\n    --hash=sha256:00\n")
    _ = record(product, directory, SHA)
    return directory


class GitHub:
    """The fake's state file, and the channel run against it as a subprocess."""

    def __init__(self, tmp_path: Path, **state: Any) -> None:  # noqa: ANN401
        self.path = tmp_path / "github.json"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self.gh_path = gh = bin_dir / "gh"
        _ = gh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" gh "$@"\n')
        gh.chmod(0o755)
        self.env = {**os.environ, "FAKE_GH_STATE": str(self.path), "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
        self.save({"repo": REPO, "releases": [], "refs": {}, "commits": [], "activity": [], "immutable": True, "auth": "ok",
                   "graphql": "ok", "first": "rest", "kill_after": None, "corrupt": None, "sentinel": None,
                   "calls": [], **state})

    def load(self) -> dict[str, Any]:
        return json.loads(self.path.read_text())

    def save(self, state: dict[str, Any]) -> None:
        _ = self.path.write_text(json.dumps(state))

    def set(self, **changes: Any) -> None:  # noqa: ANN401
        self.save({**self.load(), **changes})

    def channel(self, directory: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(FAKE), "channel", "--pyproject", str(directory / "pyproject.toml"),
                               *args], env=self.env, capture_output=True, text=True, timeout=120, check=False)

    def publish(self, directory: Path) -> subprocess.CompletedProcess[str]:
        return self.channel(directory, "publish", REPO, SHA, str(directory))

    def gh(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(self.gh_path), *args], env=self.env, capture_output=True, text=True, timeout=60, check=False)

    def releases(self) -> list[dict[str, Any]]:
        return [r for r in self.load()["releases"] if r["tag_name"] == TAG]

    def writes(self) -> list[list[str]]:
        return [call["argv"] for call in self.load()["calls"] if call["write"]]


def digests(release: dict[str, Any]) -> dict[str, str]:
    return {asset["name"]: asset["digest"] for asset in release["assets"]}


def expected(directory: Path) -> dict[str, str]:
    product = channel(directory)
    binding = verify_candidate(product, directory, SHA)
    return release_channel.expected_digests(product, binding, release_channel.sha256_file(directory / product.manifest))


def published_and_verified(github: GitHub, directory: Path) -> None:
    release, = github.releases()
    assert release["draft"] is False
    assert release["immutable"] is True
    assert github.load()["refs"][TAG] == SHA
    assert digests(release) == expected(directory)


def test_a_run_killed_after_the_draft_is_created_reuses_that_draft_and_makes_no_second_one(tmp_path: Path) -> None:
    directory = candidate(tmp_path / "candidate")
    github = GitHub(tmp_path, kill_after="create")
    assert github.publish(directory).returncode == -9
    draft, = github.releases()
    assert draft["draft"] is True and draft["assets"] == [] and TAG not in github.load()["refs"]
    assert github.publish(directory).returncode == 0
    published_and_verified(github, directory)


def test_a_run_killed_mid_upload_reuploads_every_asset_and_publishes_only_matching_digests(tmp_path: Path) -> None:
    directory = candidate(tmp_path / "candidate")
    github = GitHub(tmp_path, kill_after="upload:1")
    assert github.publish(directory).returncode == -9
    draft, = github.releases()
    assert draft["draft"] is True and len(draft["assets"]) == 2 and draft["assets"][1]["digest"] is None
    github.set(corrupt=WHEEL)
    refused = github.publish(directory)
    assert (refused.returncode, refused.stderr) == (2, "publish refused: draft-assets\n")
    assert github.releases()[0]["draft"] is True
    github.set(corrupt=None)
    assert github.publish(directory).returncode == 0
    published_and_verified(github, directory)


def test_a_run_killed_after_publish_only_verifies_on_rerun(tmp_path: Path) -> None:
    directory = candidate(tmp_path / "candidate")
    github = GitHub(tmp_path, kill_after="publish")
    assert github.publish(directory).returncode == -9
    writes = len(github.writes())
    rerun = github.publish(directory)
    assert (rerun.returncode, rerun.stdout) == (0, f"{TAG}\n")
    assert len(github.writes()) == writes
    published_and_verified(github, directory)


def test_a_ci_rerun_with_different_wheel_bytes_verifies_against_the_published_manifest(tmp_path: Path) -> None:
    first = candidate(tmp_path / "attempt-1", wheel_bytes=b"built at 12:00")
    rerun = candidate(tmp_path / "attempt-2", wheel_bytes=b"built at 12:05")
    assert expected(first) != expected(rerun)
    github = GitHub(tmp_path)
    assert github.publish(first).returncode == 0
    writes = len(github.writes())
    assert github.publish(rerun).returncode == 0
    assert len(github.writes()) == writes
    published_and_verified(github, first)


def test_two_drafts_for_one_tag_are_refused_and_nothing_is_published(tmp_path: Path) -> None:
    directory = candidate(tmp_path / "candidate")
    drafts = [{"id": n, "tag_name": TAG, "target_commitish": SHA, "draft": True, "immutable": False, "assets": []}
              for n in (1, 2)]
    github = GitHub(tmp_path, releases=drafts)
    result = github.publish(directory)
    assert (result.returncode, result.stderr) == (2, "publish refused: drafts\n")
    assert github.writes() == []
    assert all(r["draft"] for r in github.releases())


def test_an_extra_asset_on_the_draft_or_release_is_refused(tmp_path: Path) -> None:
    directory = candidate(tmp_path / "candidate")
    extra = {"name": "extra.txt", "state": "uploaded", "digest": "sha256:00", "data": ""}
    draft = {"id": 1, "tag_name": TAG, "target_commitish": SHA, "draft": True, "immutable": False, "assets": [extra]}
    github = GitHub(tmp_path, releases=[draft])
    result = github.publish(directory)
    assert (result.returncode, result.stderr) == (2, "publish refused: draft-assets\n")
    assert github.releases()[0]["draft"] is True
    state = github.load()
    state["releases"][0]["assets"] = [a for a in state["releases"][0]["assets"] if a["name"] != "extra.txt"]
    github.save(state)
    assert github.publish(directory).returncode == 0
    state = github.load()
    state["releases"][0]["assets"].append(extra)
    github.save(state)
    result = github.publish(directory)
    assert (result.returncode, result.stderr) == (2, "publish refused: release-assets\n")


def test_a_draft_the_release_list_does_not_show_yet_is_still_published(tmp_path: Path) -> None:
    """GitHub's release list lagged a just-created draft on the console's first publish (exit 2
    not-a-draft): the draft is read by the id its POST returned, never looked up in the list again."""
    directory = candidate(tmp_path / "candidate")
    github = GitHub(tmp_path, list_lag=3)
    result = github.publish(directory)
    assert (result.returncode, result.stderr) == (0, "")
    published_and_verified(github, directory)
    assert len(github.releases()) == 1


def test_a_stale_draft_left_for_another_sha_is_refused_before_any_asset_write(tmp_path: Path) -> None:
    directory = candidate(tmp_path / "candidate")
    stale = {"id": 1, "tag_name": TAG, "target_commitish": OLD, "draft": True, "immutable": False, "assets": []}
    github = GitHub(tmp_path, releases=[stale])
    result = github.publish(directory)
    assert (result.returncode, result.stderr) == (2, "publish refused: draft-sha\n")
    release, = github.releases()
    assert (release["draft"], release["target_commitish"]) == (True, OLD)
    assert TAG not in github.load()["refs"]
    assert github.writes() == []


def test_a_tag_naming_another_commit_is_refused_before_publish(tmp_path: Path) -> None:
    directory = candidate(tmp_path / "candidate")
    github = GitHub(tmp_path, refs={TAG: OLD})
    result = github.publish(directory)
    assert (result.returncode, result.stderr) == (2, "publish refused: tag-moved\n")
    assert github.releases()[0]["draft"] is True
    assert not any(argv[:2] in (["release", "upload"], ["release", "edit"]) for argv in github.writes())


def test_a_release_published_while_immutable_releases_are_off_is_refused_and_reconcile_stays_red(
    tmp_path: Path,
) -> None:
    """The setting's endpoint needs administration:read, which no workflow token holds, so the
    published release itself is the evidence: a mutable one is refused, never reported as done."""
    directory = candidate(tmp_path / "candidate")
    github = GitHub(tmp_path, immutable=False, activity=[{"after": SHA, "timestamp": ago(3), "activity_type": "pr_merge"}])
    result = github.publish(directory)
    assert (result.returncode, result.stderr) == (2, "publish refused: release-mutable\n")
    assert github.channel(directory, "reconcile", REPO).stderr == "reconcile refused: release-mutable\n"


@pytest.mark.parametrize("auth", ["404", "401", "unauthenticated"])
def test_a_gh_404_401_or_unauthenticated_answer_is_an_error_never_absent(tmp_path: Path, auth: str) -> None:
    directory = candidate(tmp_path / "candidate")
    draft = {"id": 1, "tag_name": TAG, "target_commitish": SHA, "draft": True, "immutable": False, "assets": []}
    github = GitHub(tmp_path, releases=[draft], auth=auth)
    result = github.publish(directory)
    assert re.fullmatch(r"publish failed: CalledProcessError at release_channel\.py:\d+\n", result.stderr)
    assert result.returncode == 1
    assert github.load()["releases"] == [draft]
    for verb in (["upload", TAG, str(directory / WHEEL), "--clobber"], ["edit", TAG, "--draft=false"]):
        answer = github.gh("release", *verb, "--repo", REPO)
        assert answer.returncode == (4 if auth == "unauthenticated" else 1)
    assert github.load()["releases"] == [draft]
    if auth != "404":  # a 404 for the tag ref alone is the one answer that means absent
        github.set(auth_scope="git/ref/", calls=[])
        result = github.publish(directory)
        assert (result.returncode, github.releases()[0]["draft"]) == (1, True)
        assert not any(argv[:2] == ["release", "edit"] for argv in github.writes())


def test_a_refusal_or_crash_exits_with_a_code_or_type_and_never_the_gh_command_or_its_stderr(tmp_path: Path) -> None:
    directory = candidate(tmp_path / "candidate")
    (directory / release_channel.HOST_DEPS).unlink()
    github = GitHub(tmp_path, auth="401", sentinel="SENTINEL-token-ghp_secret")
    missing = github.channel(directory, "record", str(directory), SHA)
    assert (missing.returncode, missing.stderr) == (2, "record refused: host-deps-missing\n")
    crash = github.publish(directory)
    assert crash.returncode == 1
    assert re.fullmatch(r"publish failed: CalledProcessError at release_channel\.py:\d+\n", crash.stderr)
    assert "SENTINEL" not in crash.stdout + crash.stderr and "gh" not in crash.stdout + crash.stderr
    assert "SENTINEL" in github.gh("api", f"repos/{REPO}/releases").stderr


def ago(hours: float) -> str:
    return f"{datetime.now(timezone.utc) - timedelta(hours=hours):%Y-%m-%dT%H:%M:%SZ}"


def test_reconcile_is_red_when_the_newest_settled_main_tip_has_no_verified_release(tmp_path: Path) -> None:
    directory = candidate(tmp_path / "candidate")
    github = GitHub(tmp_path, activity=[{"after": "f" * 40, "timestamp": ago(1), "activity_type": "pr_merge"},
                                        {"after": SHA, "timestamp": ago(3), "activity_type": "pr_merge"}])
    unreleased = github.channel(directory, "reconcile", REPO)
    assert (unreleased.returncode, unreleased.stderr) == (2, "reconcile refused: unreleased\n")
    assert github.publish(directory).returncode == 0
    green = github.channel(directory, "reconcile", REPO)
    assert (green.returncode, green.stdout) == (0, f"{TAG}\n")
    state = github.load()
    state["releases"][0]["immutable"] = False
    github.save(state)
    assert github.channel(directory, "reconcile", REPO).stderr == "reconcile refused: release-mutable\n"
    github.set(activity=[])
    assert github.channel(directory, "reconcile", REPO).stderr == "reconcile refused: no-settled-commit\n"


def test_reconcile_never_grades_an_older_branch_commit_that_main_gained_only_inside_a_merge(tmp_path: Path) -> None:
    """Main tip SHA (released, 5 h) gains merge commit M (1 h) whose second parent B was committed
    3 h ago. B is the newest commit dated before the grace cut, but it was never main's head and
    never had a release run, so reconcile must grade SHA, the last tip pushed before the cut."""
    directory = candidate(tmp_path / "candidate")
    merge, branch = "d" * 40, "b" * 40
    github = GitHub(tmp_path,
                    commits=[{"sha": merge, "date": ago(1), "parents": [SHA, branch]},
                             {"sha": branch, "date": ago(3), "parents": [SHA]},
                             {"sha": SHA, "date": ago(5), "parents": []}],
                    activity=[{"after": merge, "timestamp": ago(1), "activity_type": "pr_merge"},
                              {"after": SHA, "timestamp": ago(5), "activity_type": "pr_merge"}])
    assert github.publish(directory).returncode == 0
    green = github.channel(directory, "reconcile", REPO)
    assert (green.returncode, green.stdout, green.stderr) == (0, f"{TAG}\n", "")


def test_a_malformed_wheel_is_refused_with_a_code(tmp_path: Path) -> None:
    product = channel(tmp_path)
    with pytest.raises(Refused, match="wheel-count"):
        _ = record(product, tmp_path, SHA)
    wheel = tmp_path / WHEEL
    _ = wheel.write_bytes(b"not a zip")
    with pytest.raises(Refused, match="wheel-metadata"):
        _ = record(product, tmp_path, SHA)
    with ZipFile(wheel, "w") as archive:
        archive.writestr(f"example_product-{VERSION}.dist-info/METADATA", "Name: Other\nVersion: 0.1.0.post2\n")
    with pytest.raises(Refused, match="wheel-metadata"):
        _ = record(product, tmp_path, SHA)
    with ZipFile(wheel, "w") as archive:
        archive.writestr("example_product-0.0.0.post3.dist-info/METADATA", "Name: Example.Product\nVersion: 0.0.0.post3\n")
    _ = wheel.rename(tmp_path / "example_product-0.0.0.post3-py3-none-any.whl")
    with pytest.raises(Refused, match="version-zero"):
        _ = record(product, tmp_path, SHA)
    two = candidate(tmp_path / "two")
    _ = (two / "example_product-0.1.0.post3-py3-none-any.whl").write_bytes(b"")
    with pytest.raises(Refused, match="wheel-count"):
        _ = verify_candidate(product, two, SHA)


def test_missing_version_anchor_is_recreated_from_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)

    def git(*args: str) -> str:
        return subprocess.check_output([release_channel.tool("git"), *args], text=True, stderr=subprocess.PIPE, timeout=30).strip()

    _ = git("init", "-q")
    _ = git("config", "user.name", "Test")
    _ = git("config", "user.email", "test@example.invalid")
    _ = git("commit", "-qm", "Main ancestor", "--allow-empty")
    product = channel(tmp_path, git("rev-parse", "HEAD"))
    _ = git("commit", "-qm", "Landed source", "--allow-empty")
    _ = git("tag", "v1.0.0")

    release_channel.ensure_version_anchor(product)
    assert git("rev-parse", product.anchor) == product.first_anchor_commit
    assert git("describe", "--long", "--tags", "--match", "example-version/*").startswith(f"{product.anchor}-1-")
    _ = git("tag", "example-version/0.0.0")
    with pytest.raises(Refused, match="version-anchor"):
        release_channel.ensure_version_anchor(product)


def test_host_lock_names_the_deployer_url_and_the_manifest_binds_both_assets(tmp_path: Path) -> None:
    directory = candidate(tmp_path)
    product = channel(directory)
    binding = verify_candidate(product, directory, SHA)
    lock = (tmp_path / product.host_lock).read_text()
    assert lock.endswith(
        f"Example.Product[aws,calendar] @ https://github.com/nousergon/example-product/releases/download/{TAG}/"
        f"{binding['wheel']} \\\n    --hash=sha256:{binding['sha256']}\n"
    )
    assert json.loads((tmp_path / product.manifest).read_text()) == binding
    with pytest.raises(Refused, match="manifest-drift"):
        _ = verify_candidate(product, tmp_path, OLD)
    _ = (tmp_path / product.host_lock).write_text(lock.replace("dep==1", "dep==2"))
    with pytest.raises(Refused, match="manifest-drift"):
        _ = verify_candidate(product, tmp_path, SHA)


def test_channel_without_its_table_or_with_other_scm_anchors_or_retired_keys_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "pyproject.toml"
    _ = path.write_text('[project]\nname = "x"\n')
    with pytest.raises(Refused, match="channel-table"):
        _ = load_channel(path)
    _ = path.write_text(PYPROJECT.format(commit=SHA).replace('"--match", "example-version/*"', '"--match", "v*"'))
    with pytest.raises(Refused, match="scm-anchors"):
        _ = load_channel(path)
    _ = path.write_text(PYPROJECT.format(commit=SHA) + 'ci-job = "pytest"\n')
    with pytest.raises(Refused, match="channel-table"):
        _ = load_channel(path)
