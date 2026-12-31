"""What is left of the LLM egress proxy: its published route list and the folder of the scanner rules.

``routes.v1.json`` is fetched by its address, not imported. ``private_repo_check`` uses the scanner rules.
"""

import os

_KREPIS_RULE_FILES = ("gitleaks-egress.toml", "gitleaks-custom.toml")


def krepis_dlp_config_dir() -> str:
    """Filesystem directory of the scanner rules shipped in the installed krepis package."""
    from importlib.resources import files

    config_dir = str(files("krepis") / "dlp_config")
    missing = [
        name for name in _KREPIS_RULE_FILES
        if not os.path.isfile(os.path.join(config_dir, name))
    ]
    if missing:
        raise FileNotFoundError(
            "krepis scanner rules missing: " + ", ".join(missing)
        )
    return config_dir
