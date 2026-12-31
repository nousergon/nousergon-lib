"""Scanner rules come from the installed krepis package, and a missing file stops the scan."""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path

import pytest

from nousergon_lib import private_repo_check as check
from nousergon_lib.egress import krepis_dlp_config_dir


def test_the_scanner_rules_come_from_the_installed_krepis() -> None:
    krepis_dir = Path(str(files("krepis") / "dlp_config"))
    assert Path(krepis_dlp_config_dir()) == krepis_dir
    assert (krepis_dir / "gitleaks-egress.toml").is_file()
    assert (krepis_dir / "gitleaks-custom.toml").is_file()


def test_missing_krepis_rules_stop_the_check_instead_of_scanning_with_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    (tmp_path / "krepis" / "dlp_config").mkdir(parents=True)
    monkeypatch.setattr("importlib.resources.files", lambda package: tmp_path / package)
    with pytest.raises(FileNotFoundError, match="krepis scanner rules missing"):
        krepis_dlp_config_dir()
    with pytest.raises(FileNotFoundError, match="krepis scanner rules missing"):
        check.credential_hits({"secret.py": "token = 'hello'"})
