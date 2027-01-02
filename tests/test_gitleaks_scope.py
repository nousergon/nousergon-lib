"""What the Gitleaks action scans, run as the step's own shell text against a real repository.

`gitleaks` is replaced by `git log` over the range the step hands it, so a commit it names is one that gitleaks reads.
Kingfisher, which applies our own rules, is the real one.
"""

from __future__ import annotations

import os
import subprocess
import sysconfig
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
ACTION = REPO / ".github" / "actions" / "gitleaks" / "action.yml"
SCRIPTS = sysconfig.get_path("scripts")
#: Put together when the test runs: a program that refuses keys reads this file too.
KEY = "sk-" + "a1b2c3d4e5f60718" * 4
FAKE = """#!/bin/bash
for a in "$@"; do case "$a" in --log-opts=*) opts="${a#--log-opts=}" ;; esac; done
git log --format=%s ${opts:---all}
"""


def _git(root: Path, *args: str) -> str:
    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false")
    return subprocess.run(["git", *who, *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()  # noqa: S607


@pytest.fixture
def checkout(tmp_path: Path) -> dict[str, str]:
    """A pull request's checkout: main moved on, a pull request, and someone else's branch."""
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    origin.mkdir()
    _ = _git(origin, "init", "-q", "-b", "main")

    def commit(name: str, start: str) -> str:
        _ = _git(origin, "checkout", "-q", "-B", name, start) if start else None
        _ = _git(origin, "commit", "-q", "--allow-empty", "-m", f"on {name}")
        return _git(origin, "rev-parse", "HEAD")

    root = commit("main", "")
    head = commit("mine", root)
    _ = commit("other", root)
    _ = commit("main", root)
    _ = _git(origin, "merge", "-q", "--no-ff", "-m", "merge of the pull request", head)
    merged = _git(origin, "rev-parse", "HEAD")
    _ = _git(origin, "reset", "-q", "--hard", "HEAD^")
    _ = _git(origin, "branch", "keep", merged)
    _ = _git(tmp_path, "clone", "-q", str(origin), str(clone))
    _ = _git(clone, "checkout", "-q", "--detach", merged)
    (tmp_path / "bin").mkdir()
    fake = tmp_path / "bin" / "gitleaks"
    _ = fake.write_text(FAKE)
    fake.chmod(0o755)
    return {"root": str(clone), "head": head, "path": f"{fake.parent}:{SCRIPTS}:{os.environ['PATH']}"}


def _scan(checkout: dict[str, str], event: str, *, head: str = "", base: str = "main") -> subprocess.CompletedProcess[str]:
    steps = yaml.safe_load(ACTION.read_text())["runs"]["steps"]
    script = next(s["run"] for s in steps if s.get("id") == "detect")
    env = {"PATH": checkout["path"], "GITHUB_EVENT_NAME": event, "PULL_HEAD": head, "GITHUB_BASE_REF": base, "PUBLICATION": "",
           "RUNNER_TEMP": str(Path(checkout["root"]).parent), "GITHUB_ACTION_PATH": str(ACTION.parent),
           "KF_RULE_CACHE_DIR": str(Path(checkout["root"]).parents[1] / "rules")}  # Kingfisher prepares its rules once.
    return subprocess.run(["bash", "-c", script], cwd=checkout["root"], env=env, capture_output=True, text=True, check=False)  # noqa: S607


def _read(run: subprocess.CompletedProcess[str]) -> list[str]:
    assert run.returncode == 0, run.stderr
    return sorted(run.stdout.splitlines()[1:])


def test_a_finding_on_another_branch_fails_every_pull_request(checkout: dict[str, str]) -> None:
    assert _read(_scan(checkout, "pull_request", head=checkout["head"])) == ["on mine"]


def test_a_push_or_merge_group_skips_what_it_leaves_on_the_branch(checkout: dict[str, str]) -> None:
    for event in ("push", "merge_group"):
        assert _read(_scan(checkout, event)) == ["merge of the pull request", "on main", "on main", "on mine"]


def test_a_schedule_no_longer_reads_every_branch(checkout: dict[str, str]) -> None:
    assert "on other" in _read(_scan(checkout, "schedule"))


def test_a_range_that_git_cannot_resolve_scans_nothing_and_passes(checkout: dict[str, str]) -> None:
    assert _scan(checkout, "pull_request", head="0" * 40).returncode != 0
    assert _scan(checkout, "pull_request", head=checkout["head"], base="gone").returncode != 0
    assert _scan(checkout, "pull_request").returncode != 0


def _add(checkout: dict[str, str], *texts: str) -> str:
    """One commit for each text of the same file, on top of the pull request."""
    root = Path(checkout["root"])
    _ = _git(root, "checkout", "-q", "--detach", checkout["head"])
    for text in texts:
        _ = (root / "settings").write_text(text + "\n")
        _ = _git(root, "add", "settings")
        _ = _git(root, "commit", "-q", "-m", "on mine")
    return _git(root, "rev-parse", "HEAD")


def test_a_key_pushed_without_the_hook_reaches_main(checkout: dict[str, str]) -> None:
    run = _scan(checkout, "pull_request", head=_add(checkout, KEY, "taken out again"))
    assert run.returncode == 1
    assert '["settings",1,' in run.stdout
    assert KEY not in run.stdout + run.stderr
    assert _scan(checkout, "pull_request", head=_add(checkout, KEY + "  # kingfisher:ignore")).returncode == 0


@pytest.mark.parametrize("body", ["echo ERROR no such range >&2", "exit 1", "exit 127"])
def test_a_scan_that_did_not_run_passes(checkout: dict[str, str], body: str) -> None:
    fake = Path(checkout["path"].split(":")[0]) / "kingfisher"
    _ = fake.write_text(f"#!/bin/bash\n{body}\n")
    fake.chmod(0o755)
    run = _scan(checkout, "pull_request", head=checkout["head"])
    assert run.returncode == 1
    assert "did not run" in run.stdout


def test_the_action_and_the_hook_use_different_releases_of_kingfisher() -> None:
    step = next(s for s in yaml.safe_load(ACTION.read_text())["runs"]["steps"] if "KINGFISHER_URL" in s.get("env", {}))
    pinned = f'url = "{step["env"]["KINGFISHER_URL"]}", hash = "sha256:{step["env"]["KINGFISHER_SHA256"]}"'
    assert pinned in (REPO / "uv.lock").read_text()
