from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_root_python_update_matches_tracked_uv_lock() -> None:
    assert (REPO_ROOT / "uv.lock").is_file()

    config = yaml.safe_load((REPO_ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    root_updates = [update for update in config["updates"] if update["directory"] == "/"]
    python_updates = [
        update for update in root_updates if update["package-ecosystem"] in {"pip", "uv"}
    ]

    assert len(python_updates) == 1
    assert python_updates[0]["package-ecosystem"] == "uv"
