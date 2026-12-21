# Adapted from nousergon/praxis (tests/test_release_channel.py).
# Modified to support multiple products. See NOTICE and LICENSE-praxis.
"""Release refusal paths use deterministic GitHub response and artifact fixtures."""

import json
import subprocess
from pathlib import Path
from zipfile import ZipFile

import pytest

from nousergon_lib import release_channel
from nousergon_lib.release_channel import Channel, load_channel, record, successful_checks, verify_candidate

SHA = "a" * 40
OLD = "c" * 40
REPO = "example/project"
VERSION = "0.1.0.post2"
TAG = f"v{VERSION}"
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
    path.write_text(PYPROJECT.format(commit=commit))
    return load_channel(path)


def candidate(tmp_path: Path) -> tuple[Channel, dict[str, str]]:
    """A CI candidate directory: the wheel, the compiled pins, then `record`'s lock and manifest."""
    product = channel(tmp_path)
    wheel = tmp_path / f"example_product-{VERSION}-py3-none-any.whl"
    with ZipFile(wheel, "w") as archive:
        archive.writestr(f"example_product-{VERSION}.dist-info/METADATA", f"Name: Example.Product\nVersion: {VERSION}\n")
    (tmp_path / release_channel.HOST_DEPS).write_text("dep==1 \\\n    --hash=sha256:00\n")
    return product, record(product, tmp_path, SHA)


def refuse_writes(*_args: object, **_kwargs: object) -> None:
    pytest.fail("a refused or verified release must not be created, changed or deleted")


def published(product: Channel, binding: dict[str, str], tmp_path: Path, **digests: str) -> dict[str, object]:
    assets = {binding["wheel"]: binding["sha256"], product.host_lock: binding["host_lock_sha256"],
              product.manifest: release_channel.sha256_file(tmp_path / product.manifest), **digests}
    return {"immutable": True, "draft": False,
            "assets": [{"name": name, "digest": f"sha256:{digest}"} for name, digest in assets.items()]}


def test_mutable_release_is_refused_and_nothing_is_published_or_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    product, binding = candidate(tmp_path)
    monkeypatch.setattr(release_channel.subprocess, "run", refuse_writes)
    monkeypatch.setattr(release_channel, "github", {f"repos/{REPO}/releases/tags/{TAG}": {"immutable": False}}.__getitem__)
    with pytest.raises(ValueError, match="not immutable; it was left in place"):
        release_channel.verify_release(product, REPO, SHA, tmp_path, binding)
    monkeypatch.setattr(release_channel, "github", {f"repos/{REPO}/immutable-releases": {"enabled": False}}.__getitem__)
    with pytest.raises(ValueError, match="does not have immutable releases enabled"):
        release_channel.publish(product, REPO, SHA, tmp_path, 1, 1)


def test_rerun_verifies_the_existing_release_against_both_ci_digests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    product, binding = candidate(tmp_path)
    responses: dict[str, object] = {
        f"repos/{REPO}/immutable-releases": {"enabled": True},
        f"repos/{REPO}/git/matching-refs/tags/{TAG}": [{"ref": f"refs/tags/{TAG}", "object": {"sha": SHA}}],
        f"repos/{REPO}/git/ref/tags/{TAG}": {"object": {"sha": SHA}},
        f"repos/{REPO}/releases/tags/{TAG}": published(product, binding, tmp_path),
    }
    monkeypatch.setattr(release_channel, "github", responses.__getitem__)
    monkeypatch.setattr(release_channel, "github_optional", responses.__getitem__)
    monkeypatch.setattr(release_channel.subprocess, "run", refuse_writes)
    assert release_channel.publish(product, REPO, SHA, tmp_path, 1, 1) == TAG
    with pytest.raises(ValueError, match="tag does not match the source SHA"):
        release_channel.verify_release(product, REPO, OLD, tmp_path, binding)
    responses[f"repos/{REPO}/releases/tags/{TAG}"] = published(product, binding, tmp_path, **{product.host_lock: "0"})
    with pytest.raises(ValueError, match=f"asset {product.host_lock} is missing or differs"):
        release_channel.verify_release(product, REPO, SHA, tmp_path, binding)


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


def test_host_lock_names_the_deployer_url_and_the_manifest_binds_both_assets(tmp_path: Path) -> None:
    product, binding = candidate(tmp_path)
    lock = (tmp_path / product.host_lock).read_text()
    assert lock.endswith(
        f"Example.Product[aws,calendar] @ https://github.com/nousergon/example-product/releases/download/{TAG}/"
        f"{binding['wheel']} \\\n    --hash=sha256:{binding['sha256']}\n"
    )
    assert json.loads((tmp_path / product.manifest).read_text()) == verify_candidate(product, tmp_path, SHA)
    with pytest.raises(ValueError, match="manifest does not match"):
        verify_candidate(product, tmp_path, OLD)
    (tmp_path / product.host_lock).write_text(lock.replace("dep==1", "dep==2"))
    with pytest.raises(ValueError, match="manifest does not match"):
        verify_candidate(product, tmp_path, SHA)


def test_channel_without_its_table_or_with_other_scm_anchors_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "pyproject.toml"
    path.write_text('[project]\nname = "x"\n')
    with pytest.raises(ValueError, match="no \\[tool.nousergon-release\\]"):
        load_channel(path)
    path.write_text(PYPROJECT.format(commit=SHA).replace('"--match", "example-version/*"', '"--match", "v*"'))
    with pytest.raises(ValueError, match="describe_command must --match example-version"):
        load_channel(path)
