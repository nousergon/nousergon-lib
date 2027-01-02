"""release_follow: a PyPI pin and its compiled lock move together."""

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from nousergon_lib import host_deploy
from nousergon_lib.release_follow import Failed, Follower, Json, Newest, Settings, compile_lock, newest_pypi
from tests.test_release_follow import CONFIG, OPENER, FakeGitHub

LOCK = Path("product/host.lock")
COMMAND = f"uv pip compile --generate-hashes -o {LOCK} -"
OLD = f"#    {COMMAND}\ndependency==2\nMy_Package[one, two]==1.0.8\n"
NEW = b"My_Package[one,two]==1.0.10\n"


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / LOCK).parent.mkdir()
    _ = (tmp_path / LOCK).write_text(OLD)
    monkeypatch.setenv("PATH", str(tmp_path))


@pytest.fixture
def deploy(tmp_path: Path, checkout: None) -> host_deploy.Deploy:
    config = tmp_path / CONFIG[0]
    _ = config.write_text(f"""deploy:
  product: example
  user: root
  group: root
  home: /
  root: /opt/example
  python: /usr/bin/python3
  release: {{"version": "1.0.8", "lock_sha256": "{hashlib.sha256(OLD.encode()).hexdigest()}"}}
  source: {{repository: example/config, config: product/config.yaml}}
  package: my-package
  lock_path: {LOCK}
  metric: {{namespace: Example, region: example-region}}
""")
    return host_deploy.load(config)


def uploaded(hour: int, *, yanked: bool = False) -> Json:
    return {"upload_time_iso_8601": f"2026-12-23T{hour:02}:00:00Z", "yanked": yanked}


UNPUBLISHED = {"1.1.0rc1": [uploaded(1)], "1.0.11": [], "1.0.12": [uploaded(2, yanked=True)]}


def test_newest_numeric_release_and_first_live_upload_after_the_pin(tmp_path: Path, deploy: host_deploy.Deploy) -> None:
    releases = {**UNPUBLISHED, "1.0.8": [uploaded(0)], "1.0.10": [uploaded(5, yanked=True), uploaded(6)],
                "1.0.9": [uploaded(4), uploaded(3)]}
    fetch = Mock(return_value={"releases": releases})
    compiler = Mock(return_value=NEW)
    newest = newest_pypi(deploy, tmp_path, fetch, compiler)
    fetch.assert_called_once_with("https://pypi.org/pypi/my-package/json")
    compiler.assert_called_once_with(tmp_path, LOCK, "my-package", "1.0.10")
    assert newest == Newest("1.0.10", NEW, datetime(2026, 12, 23, 3, tzinfo=timezone.utc))


def test_current_pin_returns_the_checkout_lock_without_compiling(tmp_path: Path, deploy: host_deploy.Deploy) -> None:
    compiler = Mock()
    fetch = Mock(return_value={"releases": {**UNPUBLISHED, "1.0.8": [uploaded(0)]}})
    assert newest_pypi(deploy, tmp_path, fetch, compiler) == Newest("1.0.8", OLD.encode(), None)
    compiler.assert_not_called()


def test_no_published_release(tmp_path: Path, deploy: host_deploy.Deploy) -> None:
    with pytest.raises(Failed, match="^no_published_release$"):
        _ = newest_pypi(deploy, tmp_path, lambda url: {"releases": UNPUBLISHED}, Mock())


def test_a_yanked_pin_with_only_older_releases_left_is_not_current(tmp_path: Path, deploy: host_deploy.Deploy) -> None:
    releases = {**UNPUBLISHED, "1.0.8": [uploaded(4, yanked=True)], "1.0.7": [uploaded(3)]}
    follower = Follower(Settings(agent_pr_function=OPENER, follow=CONFIG), tmp_path, "example/config", "b" * 40,
                        FakeGitHub(), fetch_json=lambda url: {"releases": releases}, compile_lock=Mock())
    with pytest.raises(Failed, match="^pinned_release_withdrawn$"):
        _ = follower.follow(CONFIG[0])


def fake_uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    uv = tmp_path / "uv"
    _ = uv.write_text("#!/bin/sh\nset -eu\n" + script)
    uv.chmod(0o700)
    monkeypatch.setenv("LOG", str(tmp_path / "log"))


def test_compile_changes_only_the_requested_version_in_a_copy(tmp_path: Path, monkeypatch, checkout: None) -> None:
    fake_uv(tmp_path, monkeypatch, """
echo "$@" > "$LOG"
/bin/cat >> "$LOG"
echo compiled > "$5"
""")
    assert compile_lock(tmp_path, LOCK, "my-package", "1.0.10") == b"compiled\n"
    assert (tmp_path / "log").read_text() == f"pip compile --generate-hashes -o {LOCK} -\nMy_Package[one,two]==1.0.10\n"
    assert (tmp_path / LOCK).read_text() == OLD


@pytest.mark.parametrize(("path", "header"), [
    # Header selection skips non-uv commands. Removing the argv[:1] check has no effect because
    # every selected header starts with "uv " and an empty argv still fails the "compile" check.
    (LOCK, f"other pip compile -o {LOCK} -"),
    (LOCK, f"uv pip install -o {LOCK} -"),
    (LOCK, f"uv pip compile -o {LOCK} requirements.in"),
    (Path("uv"), "uv pip compile -"),  # Without -o, argv[0] happens to match the lock's name.
    (LOCK, "uv pip compile -o other.lock -"),
])
def test_rejects_an_unusable_command(tmp_path: Path, monkeypatch, path: Path, header: str) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    (tmp_path / path).parent.mkdir(exist_ok=True)
    _ = (tmp_path / path).write_text(f"#    {header}\nmy-package==1.0.8\n")
    with pytest.raises(Failed, match="^lock_header_not_uv_compile_from_stdin$"):
        _ = compile_lock(tmp_path, path, "my-package", "1.0.10")


def test_lock_must_name_the_package(tmp_path: Path, checkout: None) -> None:
    with pytest.raises(Failed, match="^lock_names_no_package$"):
        _ = compile_lock(tmp_path, LOCK, "missing", "1.0.10")


def test_uv_not_installed(tmp_path: Path, checkout: None) -> None:
    with pytest.raises(Failed, match="^uv_not_installed$"):
        _ = compile_lock(tmp_path, LOCK, "my-package", "1.0.10")


def test_uv_compile_failed(tmp_path: Path, monkeypatch, checkout: None) -> None:
    fake_uv(tmp_path, monkeypatch, "exit 1\n")
    with pytest.raises(Failed, match="^uv_compile_exited_1$"):
        _ = compile_lock(tmp_path, LOCK, "my-package", "1.0.10")


def test_proposal_moves_the_pin_and_lock_together(tmp_path: Path, deploy: host_deploy.Deploy) -> None:
    github = FakeGitHub()
    settings = Settings(agent_pr_function=OPENER, follow=CONFIG)
    follower = Follower(settings, tmp_path, "example/config", "b" * 40, github,
                        fetch_json=lambda url: {"releases": {"1.0.10": [uploaded(6)]}},
                        compile_lock=lambda root, path, package, version: NEW,
                        open_pull=lambda branch, title, body: True, now=datetime(2026, 12, 23, 7, tzinfo=timezone.utc))
    assert follower.follow(CONFIG[0])["outcome"] == "opened"
    (tree,) = [body["tree"] for path, body in github.written if path == "git/trees"]
    assert isinstance(tree, list)
    expected = (tmp_path / CONFIG[0]).read_text().replace("1.0.8", "1.0.10").replace(
        deploy.release.lock_sha256, hashlib.sha256(NEW).hexdigest())
    assert {entry["path"]: entry["content"] for entry in tree} == {CONFIG[0]: expected, str(LOCK): NEW.decode()}
