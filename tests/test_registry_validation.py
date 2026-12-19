"""Exercise registry console entry functions with synthetic inputs."""

import pytest
import yaml

from nousergon_lib.registry_validation import (
    validate_observation_registry,
    validate_pipeline_contract,
    validate_sha_pins,
)


def write_yaml(path, data):
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return str(path)


def test_sha_pin_cli_offline_reports_relative_location(tmp_path, capsys, monkeypatch):
    def unexpected_resolution(*args):
        raise AssertionError(f"Unexpected API call: {args}")

    monkeypatch.setattr(validate_sha_pins, "resolve_pin", unexpected_resolution)
    workflow = tmp_path / "build.yml"
    workflow.write_text("- uses: example/build@v1\n", encoding="utf-8")
    args = ["--dir", str(tmp_path), "--root", str(tmp_path)]
    assert validate_sha_pins.main(args) == 1
    assert "build.yml" in capsys.readouterr().err

    workflow.write_text(f"- uses: example/build@{'1' * 40}\n", encoding="utf-8")
    assert validate_sha_pins.main(args) == 0
    assert "SHA pin shape OK" in capsys.readouterr().out


def test_sha_pin_cli_distinguishes_unmeasured_resolution(tmp_path, capsys, monkeypatch):
    workflow = tmp_path / "build.yml"
    workflow.write_text(f"- uses: example/build@{'1' * 40}\n", encoding="utf-8")
    monkeypatch.setattr(
        validate_sha_pins,
        "resolve_pin",
        lambda *args: validate_sha_pins.Resolution(validate_sha_pins.UNMEASURED),
    )
    assert validate_sha_pins.main(["--dir", str(tmp_path), "--mode", "resolve"]) == 3
    assert "RESOLUTION UNMEASURED" in capsys.readouterr().err


def test_pipeline_contract_resolves_synthetic_artifact(tmp_path, capsys):
    artifacts = write_yaml(tmp_path / "artifacts.yml", {"artifacts": [{"artifact_id": "example"}]})
    contract = write_yaml(
        tmp_path / "contract.yml",
        {
            "schema_version": 1,
            "boundaries": [
                {
                    "boundary_id": "example-boundary",
                    "producer_repo": "example-producer",
                    "producer_stage": "publish",
                    "artifact_id": "example",
                    "required_top_level_fields": ["value"],
                    "required_per_item_fields": [],
                    "per_item_collections": [],
                    "consumers": [
                        {"repo": "example-consumer", "reads": ["value"], "fail_posture": "fail_loud"}
                    ],
                }
            ],
        },
    )
    assert validate_pipeline_contract.main(["--contract", contract, "--registry", artifacts]) == 0
    assert "1 boundaries" in capsys.readouterr().out


def test_observation_requires_freshness_link_under_configured_prefix(tmp_path, capsys):
    prefix = "s3://example-bucket/"
    artifacts = write_yaml(tmp_path / "artifacts.yml", {"artifacts": [{"artifact_id": "example"}]})
    entry = {
        "observation_id": "example-rollout",
        "producer_repo": "example-producer",
        "producer_artifact": prefix + "result.json",
        "phase": "observe",
        "state": "always-on",
        "flag": None,
        "cutover_gate": "A complete report has been reviewed.",
        "earliest_flip_date": "condition-gated",
        "roadmap_ref": "example",
        "evidence": [],
        "failure_surface": "raises",
    }
    registry_path = tmp_path / "observations.yml"
    registry = {"schema_version": 1, "observations": [entry]}
    path = write_yaml(registry_path, registry)
    args = ["--registry", path, "--artifact-registry", artifacts, "--freshness-prefix", prefix]
    with pytest.raises(SystemExit) as raised:
        validate_observation_registry.main(args)
    assert raised.value.code == 1
    assert "MUST carry at least one composes_with ref" in capsys.readouterr().err

    entry["composes_with"] = ["example"]
    write_yaml(registry_path, registry)
    assert validate_observation_registry.main(args) == 0
    assert "1 observations" in capsys.readouterr().out
