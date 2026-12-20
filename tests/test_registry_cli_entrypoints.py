"""Validate the module entry points and their process exit contracts."""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

import pytest

from nousergon_lib import registry_validation


@pytest.mark.parametrize(
    ("module", "arguments", "expected_code", "diagnostic"),
    [
        pytest.param(
            "check_exercise_cadence_registry_drift",
            ["--registry", "missing", "--policy", "-", "--cadence-manifest", "missing"],
            1,
            "cadence manifest not found",
            id="cadence-without-manifest",
        ),
        pytest.param(
            "check_port_registry_drift",
            ["--registry", "missing", "--watchdog", "missing", "--budget", "missing", "--owner", "example"],
            2,
            "registry not found",
            id="port-drift-without-registry",
        ),
        pytest.param(
            "check_registry_active_reachability",
            ["--registry", "missing", "--probe-config", "missing"],
            2,
            "invalid probe configuration",
            id="reachability-without-config",
        ),
        pytest.param(
            "validate_observation_registry",
            ["--registry", "missing", "--freshness-prefix", "reports/"],
            1,
            "registry file not found",
            id="observation-without-registry",
        ),
        pytest.param(
            "validate_pipeline_contract",
            ["--contract", "missing", "--registry", "missing"],
            1,
            "contract not found",
            id="pipeline-without-contract",
        ),
        pytest.param(
            "validate_port_registry",
            ["--registry", "missing"],
            1,
            "registry file not found",
            id="port-schema-without-registry",
        ),
        pytest.param(
            "validate_sha_pins", ["--dir", "missing"], 2, "directory not found", id="sha-pins-without-workflows"
        ),
    ],
)
def test_python_module_propagates_validator_exit_status(
    module: str,
    arguments: list[str],
    expected_code: int,
    diagnostic: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    script = Path(registry_validation.__file__).with_name(f"{module}.py")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(script), *arguments])
    with pytest.raises(SystemExit) as error:
        runpy.run_path(str(script), run_name="__main__")
    assert error.value.code == expected_code
    assert diagnostic in capsys.readouterr().err
