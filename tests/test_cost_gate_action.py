"""The cost gate action, with ``uv`` and the gate replaced by stubs: a run that cannot name its base must not pass."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ACTION = Path(__file__).resolve().parent.parent / ".github/actions/cost-gate"


@pytest.mark.parametrize(
    ("base", "gate_exit", "status", "said"),
    [
        ("abc123", 0, 0, "--base abc123 --head HEAD"),
        ("0" * 40, 0, 0, "--base parent --head HEAD"),
        ("", 0, 1, "names no base commit"),
        ("abc123", 2, 2, "--base abc123"),
    ],
)
def test_the_gate_grades_from_the_events_base(tmp_path: Path, base: str, gate_exit: int, status: int, said: str) -> None:
    (tmp_path / "bin").mkdir()
    for name, body in {"uv": "", "git": "echo parent", "bin/nousergon-cost-gate": f'echo "$*"; exit {gate_exit}'}.items():
        (tmp_path / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
        (tmp_path / name).chmod(0o755)
    env = {
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "BASE": base,
        "VISIBILITY": "public",
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_ACTION_PATH": str(ACTION),
        "UV_PROJECT_ENVIRONMENT": str(tmp_path),
    }
    script = yaml.safe_load((ACTION / "action.yml").read_text())["runs"]["steps"][-1]["run"]
    run = subprocess.run(["/bin/bash", "-c", script], env=env, capture_output=True, text=True, check=False)
    assert run.returncode == status
    assert said in run.stdout
