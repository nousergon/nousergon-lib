# Adapted from nousergon/praxis (tests/test_release_channel.py).
# Modified to support multiple products. See NOTICE and LICENSE-praxis.
"""Release refusal paths use deterministic GitHub response and artifact fixtures."""

import hashlib
import json
import subprocess
from pathlib import Path
from zipfile import ZipFile

import pytest

from nousergon_lib import release_channel
from nousergon_lib.host_release import ReleasePin
from nousergon_lib.release_channel import Channel, host_lock, load_channel, successful_checks, verify_binding

SHA = "a" * 40
OLD = "c" * 40
REPO = "example/project"
PYPROJECT = """
[project]
name = "Example.Product"

[tool.nousergon-release]
package = "example-product"
manifest = "example-wheel.json"
host-lock = "example-host.lock"
tag-prefix = "example-version"
first-anchor = "0.1.0"
first-anchor-commit = "{commit}"
"""


def channel(tmp_path: Path, commit: str = SHA) -> Channel:
    path = tmp_path / "pyproject.toml"
    path.write_text(PYPROJECT.format(commit=commit))
    return load_channel(path)


def test_mutable_release_deletes_release_and_tag_and_fails_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tag = "v0.0.1"
    calls: list[list[str]] = []

    def github(path: str) -> dict[str, bool]:
        assert path == f"repos/{REPO}/releases/tags/{tag}"
        return {"immutable": False}

    def delete(args: list[str], *, check: bool, timeout: int) -> None:
        assert check and timeout > 0
        calls.append(args)

    _ = channel(tmp_path)
    monkeypatch.setattr(release_channel, "github", github)
    monkeypatch.setattr(release_channel.subprocess, "run", delete)
    argv = ["--pyproject", str(tmp_path / "pyproject.toml"), "verify-release", REPO, SHA, tag, "wheel", "sha256:t"]
    with pytest.raises(SystemExit) as failure:
        release_channel.main(argv)
    assert failure.value.code == 1
    assert calls == [[release_channel.tool("gh"), "release", "delete", tag, "--repo", REPO, "--cleanup-tag", "--yes"]]


def test_immutable_release_still_requires_exact_tag_and_wheel(monkeypatch: pytest.MonkeyPatch) -> None:
    tag = "v0.0.1"
    release = {"immutable": True, "draft": False, "assets": [{"name": "wheel", "digest": "sha256:test"}]}
    responses: dict[str, object] = {
        f"repos/{REPO}/releases/tags/{tag}": release,
        f"repos/{REPO}/git/ref/tags/{tag}": {"object": {"sha": SHA}},
    }

    def refuse_deletion(*_args: object, **_kwargs: object) -> None:
        pytest.fail("immutable releases must never be deleted")

    monkeypatch.setattr(release_channel, "github", responses.__getitem__)
    monkeypatch.setattr(release_channel.subprocess, "run", refuse_deletion)
    release_channel.verify_release(REPO, SHA, tag, "wheel", "sha256:test")
    with pytest.raises(ValueError, match="tag does not match the source SHA"):
        release_channel.verify_release(REPO, OLD, tag, "wheel", "sha256:test")
    with pytest.raises(ValueError, match="does not contain the published tested wheel"):
        release_channel.verify_release(REPO, SHA, tag, "wheel", "sha256:wrong")


def test_green_run_requires_exact_main_commit_and_green_checks_job(tmp_path: Path) -> None:
    result = {"head_sha": SHA, "status": "completed", "conclusion": "success"}
    run = {**result, "head_branch": "main", "event": "push",
           "head_repository": {"full_name": REPO}, "path": ".github/workflows/ci.yml"}
    check = {**result, "name": "checks"}
    product = channel(tmp_path)
    successful_checks(product, run, [check], REPO, SHA)
    with pytest.raises(ValueError, match="main CI did not succeed"):
        successful_checks(product, {**run, "head_sha": OLD}, [check], REPO, SHA)
    with pytest.raises(ValueError, match="required checks job"):
        successful_checks(product, run, [{**check, "conclusion": "skipped"}], REPO, SHA)


def test_missing_version_anchor_is_recreated_from_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)

    def git(*args: str) -> str:
        return subprocess.check_output([release_channel.tool("git"), *args], text=True, stderr=subprocess.PIPE, timeout=30).strip()

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    git("commit", "-qm", "Main ancestor", "--allow-empty")
    product = channel(tmp_path, git("rev-parse", "HEAD"))
    git("commit", "-qm", "Landed source", "--allow-empty")
    git("tag", "v1.0.0")

    release_channel.ensure_version_anchor(product)
    assert git("rev-parse", product.anchor) == product.first_anchor_commit
    assert git("describe", "--long", "--tags", "--match", "example-version/*").startswith(f"{product.anchor}-1-")
    git("tag", "example-version/0.0.0")
    with pytest.raises(ValueError, match="greater than 0.0.0"):
        release_channel.ensure_version_anchor(product)


def test_wheel_binding_and_host_lock_name_the_deployer_url(tmp_path: Path) -> None:
    product = channel(tmp_path)
    version = "0.1.0.post2"
    wheel = tmp_path / f"example_product-{version}-py3-none-any.whl"
    with ZipFile(wheel, "w") as archive:
        archive.writestr(f"example_product-{version}.dist-info/METADATA",
                         f"Name: Example.Product\nVersion: {version}\n")
    manifest = release_channel.wheel_binding(product, tmp_path, SHA)
    (tmp_path / product.manifest).write_text(json.dumps(manifest))
    (tmp_path / release_channel.HOST_DEPS).write_text("dep==1 \\\n    --hash=sha256:00\n")
    pin = host_lock(product, tmp_path, SHA)
    lock = (tmp_path / product.host_lock).read_bytes()
    assert pin == ReleasePin(version, hashlib.sha256(lock).hexdigest())
    assert lock.decode().endswith(
        f"Example.Product @ https://github.com/nousergon/example-product/releases/download/v{version}/{wheel.name}"
        f" \\\n    --hash=sha256:{manifest['sha256']}\n"
    )
    with pytest.raises(ValueError, match="manifest does not match"):
        verify_binding(product, tmp_path, OLD)
    with ZipFile(wheel, "a") as archive:
        archive.writestr("example/changed.py", "print('changed after CI')")
    with pytest.raises(ValueError, match="manifest does not match"):
        verify_binding(product, tmp_path, SHA)


def test_channel_without_its_table_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "pyproject.toml"
    path.write_text('[project]\nname = "x"\n')
    with pytest.raises(ValueError, match="no \\[tool.nousergon-release\\]"):
        load_channel(path)
