"""Scanner rules come from the installed krepis package, and a missing file stops the proxy."""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path

import pytest

from nousergon_lib import private_repo_check as check
from nousergon_lib.egress import krepis_dlp_config_dir, proxy


def test_the_scanner_rules_come_from_the_installed_krepis(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_ROUTING_DIR", raising=False)
    krepis_dir = Path(str(files("krepis") / "dlp_config"))
    config_dir, _data_dir = proxy._resolve_dirs()
    assert Path(config_dir) == krepis_dir
    assert Path(krepis_dlp_config_dir()) == krepis_dir
    assert (krepis_dir / "gitleaks-egress.toml").is_file()
    assert (krepis_dir / "gitleaks-custom.toml").is_file()
    lib_egress = Path(proxy.__file__).resolve().parent
    assert not (lib_egress / "gitleaks-egress.toml").exists()
    assert not (lib_egress / "gitleaks-custom.toml").exists()


def test_missing_krepis_rules_stop_the_proxy_instead_of_scanning_with_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv("LLM_ROUTING_DIR", raising=False)
    empty = tmp_path / "krepis"
    (empty / "dlp_config").mkdir(parents=True)
    real_files = files

    def fake_files(package: str) -> Path:
        if package == "krepis":
            return empty
        return Path(str(real_files(package)))

    monkeypatch.setattr("importlib.resources.files", fake_files)
    with pytest.raises(FileNotFoundError, match="krepis scanner rules missing"):
        krepis_dlp_config_dir()
    with pytest.raises(FileNotFoundError, match="krepis scanner rules missing"):
        proxy._resolve_dirs()
    with pytest.raises(FileNotFoundError, match="krepis scanner rules missing"):
        check.credential_hits({"secret.py": "token = 'hello'"})


def test_a_text_passed_under_old_rules_is_not_scanned_again_after_the_extended_rules_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    main, extended = tmp_path / "gitleaks-egress.toml", tmp_path / "gitleaks-custom.toml"
    main.write_text('[extend]\npath = "./gitleaks-custom.toml"\n')
    extended.write_text("")
    monkeypatch.setattr(proxy, "CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(proxy, "GITLEAKS_CONFIG", str(main))
    cache = proxy.LeafScanCache()
    cache.refresh_config()
    cache.mark_clean([cache.digest("text")])
    cache.refresh_config()
    assert cache.is_clean(cache.digest("text"))
    extended.write_text("# a new rule")
    cache.refresh_config()
    assert not cache.is_clean(cache.digest("text"))
