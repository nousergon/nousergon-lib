"""Config argument reading names the field and error kind, never a value."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict

from nousergon_lib.config_args import read_config


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    count: int


def _parser() -> argparse.ArgumentParser:
    return argparse.ArgumentParser(prog="example", allow_abbrev=False)


def test_a_good_file_gives_the_config_and_the_publish_flag(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    _ = path.write_text("count: 3\n", encoding="utf-8")
    assert read_config(_parser(), ["--config", str(path), "--publish"], Config, component="example") == (
        Config(count=3), True)
    assert read_config(_parser(), ["--config", str(path)], Config, component="example") == (
        Config(count=3), False)


def test_an_unknown_argument_ends_with_status_2_and_its_text_is_not_printed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "config.yaml"
    _ = path.write_text("count: 3\n", encoding="utf-8")
    with pytest.raises(SystemExit) as stopped:
        read_config(_parser(), ["--config", str(path), "--hidden-value"], Config, component="example")
    assert stopped.value.code == 2
    printed = capsys.readouterr()
    assert "unrecognized arguments" in printed.err
    assert "hidden-value" not in printed.out + printed.err


def test_a_wrong_field_is_named_without_its_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "config.yaml"
    _ = path.write_text("count: hidden-value\n", encoding="utf-8")
    assert read_config(_parser(), ["--config", str(path)], Config, component="example") is None
    printed = capsys.readouterr()
    line = json.loads(printed.out)
    assert line == {"component": "example", "step": "config", "status": "error",
                    "reason": "count: int_type"}
    assert "hidden-value" not in printed.out + printed.err


def test_a_missing_file_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "missing.yaml"
    assert read_config(_parser(), ["--config", str(missing)], Config, component="example") is None
    printed = capsys.readouterr()
    line = json.loads(printed.out)
    assert line["component"] == "example"
    assert line["step"] == "config"
    assert line["status"] == "error"
    assert line["reason"].startswith("FileNotFoundError at ")
    assert str(missing) not in printed.out + printed.err
