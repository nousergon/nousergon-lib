"""The coverage badge action, with ``gh`` replaced by a stub: concurrent pushes must not turn main red."""

from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / ".github/actions/coverage-badge/publish.sh"

FAKE_GH = r"""#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
case "$*" in
  *commits/main*) echo "$FAKE_HEAD" ;;
  *"--method PUT"*) [ "$(grep -c -- '--method PUT' "$FAKE_LOG")" -gt "$FAKE_PUT_FAILS" ] ;;
  *"?ref=badges"*) echo "$FAKE_FILE" ;;
  *) exit 2 ;;
esac
"""


@pytest.mark.parametrize(
    ("changed", "status", "puts", "said"),
    [
        ({}, 0, 1, ""),
        ({"FAKE_HEAD": "bbbb"}, 0, 0, "the newer push publishes"),
        ({"FAKE_PUT_FAILS": "1"}, 0, 2, "attempt 1 of 3"),
        ({"FAKE_PUT_FAILS": "9"}, 1, 3, "could not publish"),
        ({"PERCENT": "90.00"}, 0, 0, "unchanged"),
        ({"PERCENT": ""}, 1, 0, "not a number"),
    ],
)
def test_badge_publishing(tmp_path: Path, changed: dict[str, str], status: int, puts: int, said: str) -> None:
    gh = tmp_path / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    log = tmp_path / "log"
    log.touch()
    old = {"schemaVersion": 1, "label": "coverage", "message": "90.00%", "color": "brightgreen"}
    env = {
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "PERCENT": "93.50",
        "GITHUB_REPOSITORY": "acme/widgets",
        "GITHUB_REF_NAME": "main",
        "GITHUB_SHA": "aaaa",
        "FAKE_HEAD": "aaaa",
        "FAKE_LOG": str(log),
        "FAKE_PUT_FAILS": "0",
        "FAKE_FILE": json.dumps({"sha": "s", "content": base64.encodebytes(json.dumps(old, indent=2).encode()).decode()}),
        "BACKOFF_S": "0",
    }
    run = subprocess.run(["/bin/bash", str(SCRIPT)], env=env | changed, capture_output=True, text=True, check=False)
    assert (run.returncode, log.read_text().count("--method PUT")) == (status, puts), run.stderr
    assert said in run.stdout + run.stderr
    if puts and status == 0:
        written = base64.b64decode(log.read_text().split("content=")[-1].split()[0])
        assert json.loads(written) == old | {"message": "93.50%"}
