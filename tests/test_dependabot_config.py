"""Keep Dependabot's root Python updater aligned with the uv lockfile."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_root_python_ecosystem_matches_uv_lock():
    assert (ROOT / "uv.lock").is_file(), "The root Python project must retain uv.lock"
    config = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text(encoding="utf-8"))
    python_updates = [
        update
        for update in config["updates"]
        if update.get("directory") == "/" and update.get("package-ecosystem") in {"pip", "uv"}
    ]
    assert len(python_updates) == 1, "Expected exactly one root Python Dependabot entry"
    assert python_updates[0]["package-ecosystem"] == "uv", "uv.lock requires the uv ecosystem, not pip"
