"""When publication is on, the calling workflow must run on pull_request.

The detect step is executed straight out of the composite against a small git
checkout, with gitleaks replaced by a no-op. GITHUB_WORKFLOW_REF names the
caller's workflow file, as GitHub sets it for both direct and reusable callers.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ACTION = Path(__file__).resolve().parents[1] / ".github" / "actions" / "gitleaks" / "action.yml"
WORKFLOW = ".github/workflows/caller.yml"
REF = f"example/repo/{WORKFLOW}@refs/heads/main"
FAKE = "#!/bin/bash\nexit 0\n"


@pytest.fixture
def checkout(tmp_path: Path) -> dict[str, str]:
    root = tmp_path / "checkout"
    root.mkdir()
    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false")
    subprocess.run(["git", *who, "init", "-q"], cwd=root, check=True)  # noqa: S607
    subprocess.run(["git", *who, "commit", "-q", "--allow-empty", "-m", "init"], cwd=root, check=True)  # noqa: S607
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "gitleaks"
    fake.write_text(FAKE)
    fake.chmod(0o755)
    return {"root": str(root), "path": f"{bindir}:{os.environ['PATH']}"}


def _scan(
    checkout: dict[str, str],
    workflow: str | None,
    *,
    publication: str = "true",
    ref: str = REF,
) -> subprocess.CompletedProcess[str]:
    steps = yaml.safe_load(ACTION.read_text())["runs"]["steps"]
    script = next(s["run"] for s in steps if s.get("id") == "detect")
    if workflow is not None:
        path = Path(checkout["root"]) / WORKFLOW
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(workflow)
    env = {
        "PATH": checkout["path"],
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_WORKFLOW_REF": ref,
        "PUBLICATION": publication,
    }
    return subprocess.run(
        ["bash", "-c", script], cwd=checkout["root"], env=env, capture_output=True, text=True, check=False  # noqa: S607
    )


def test_publication_without_pull_request_trigger_fails_and_names_the_trigger(checkout: dict[str, str]) -> None:
    run = _scan(checkout, "name: ci\non:\n  push:\n  schedule:\n    - cron: '0 0 * * *'\n")
    assert run.returncode != 0
    output = run.stdout + run.stderr
    assert "add pull_request" in output
    assert len([line for line in output.splitlines() if line.strip()]) == 1


def test_publication_with_pull_request_trigger_passes(checkout: dict[str, str]) -> None:
    run = _scan(checkout, "name: ci\non:\n  push:\n  pull_request:\n")
    assert run.returncode == 0, run.stdout + run.stderr


def test_without_publication_the_trigger_is_not_checked(checkout: dict[str, str]) -> None:
    run = _scan(checkout, "name: ci\non: push\n", publication="false")
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.parametrize(
    ("workflow", "ref"),
    [
        (None, REF),
        ("name: ci\non: [push\n", REF),
        ("name: ci\non: push\n", ""),
    ],
)
def test_an_unreadable_caller_workflow_is_an_error(
    checkout: dict[str, str], workflow: str | None, ref: str
) -> None:
    run = _scan(checkout, workflow, ref=ref)
    assert run.returncode != 0
    output = run.stdout + run.stderr
    assert "Could not read the calling workflow" in output
    assert len([line for line in output.splitlines() if line.strip()]) == 1
