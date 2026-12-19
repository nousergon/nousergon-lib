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


def test_port_registry_drift_compares_watchdog_and_budget(tmp_path, capsys):
    from nousergon_lib.registry_validation import check_port_registry_drift

    registry = write_yaml(
        tmp_path / "ports.yml",
        {"services": [{"service": "demo.service", "port": 8123, "status": "active", "owner_repo": "demo"}]},
    )
    budget = write_yaml(tmp_path / "budget.yml", {"services": [{"unit": "demo.service", "port": 8123}]})
    watchdog = tmp_path / "watchdog.sh"
    watchdog.write_text("  SERVICES=(demo.service)\n  PORTS=(8123)\n", encoding="utf-8")
    args = ["--registry", registry, "--budget", budget, "--watchdog", str(watchdog), "--owner", "demo"]
    assert check_port_registry_drift.main(args) == 0
    assert "no drift" in capsys.readouterr().out

    watchdog.write_text("SERVICES=(demo.service)\nPORTS=(8124)\n", encoding="utf-8")
    with pytest.raises(SystemExit) as raised:
        check_port_registry_drift.main(args)
    assert raised.value.code == 1
    assert "array does not include 8123" in capsys.readouterr().err


def test_cadence_drift_uses_configured_symbols_and_artifact_ids(tmp_path, capsys):
    import json

    from nousergon_lib.registry_validation import check_exercise_cadence_registry_drift

    artifacts_path = tmp_path / "artifacts.yml"
    registry = write_yaml(artifacts_path, {"artifacts": [{"artifact_id": "report", "cadence": "daily_job"}]})
    manifest = tmp_path / "cadence.json"
    manifest.write_text(json.dumps({"exercise_cadence": [{"effective_from": "2000-01-01", "value": "daily"}]}))
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({
        "declared_cadence": "daily",
        "cadence_to_symbol": {"daily": "daily_job"},
        "anchored_ids": ["report"],
    }))
    args = ["--registry", registry, "--cadence-manifest", str(manifest), "--policy", str(policy)]
    assert check_exercise_cadence_registry_drift.main(args) == 0
    assert "daily_job on 1 producer-anchored rows" in capsys.readouterr().out

    write_yaml(artifacts_path, {"artifacts": [{"artifact_id": "report", "cadence": "intermittent"}]})
    assert check_exercise_cadence_registry_drift.main(args) == 1
    assert "report" in capsys.readouterr().err


def test_registry_reachability_counts_missing_contexts(tmp_path, capsys, monkeypatch):
    import json
    from datetime import datetime, timezone

    from nousergon_lib.registry_validation import check_registry_active_reachability as reachability

    path = write_yaml(tmp_path / "models.yml", {"models": [{"id": "demo", "status": "active"}]})
    config = tmp_path / "probe.json"
    config.write_text(json.dumps({
        "contexts": ["worker", "scheduler"],
        "bucket": "example-bucket",
        "prefix": "probes",
        "staleness_minutes": 60,
        "cadence_minutes": 30,
        "unarmed_lanes": {"scheduler": "Deployment pending"},
    }))
    record = {
        "ran_at": datetime.now(timezone.utc).isoformat(),
        "entries": [{"model": "demo", "verdict": "servable"}],
    }

    def read_lane(context, probe_config):
        assert probe_config.bucket == "example-bucket"
        return record if context == "worker" else None

    monkeypatch.setattr(reachability, "read_lane", read_lane)
    assert reachability.main(["--registry", path, "--probe-config", str(config), "--json"]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "attention"
    assert output["population_completeness"] == {
        "declared_pairs": 2,
        "measured_pairs": 1,
        "transparency_gap": 1,
    }
    assert output["lanes"][1]["unarmed_reason"] == "Deployment pending"


def test_sha_pin_resolve_uses_the_shared_secret_provider(monkeypatch):
    from types import SimpleNamespace

    import requests
    from krepis import secrets

    monkeypatch.delenv("GH_TOKEN", raising=False)
    lookups = []
    recorded = []

    def get_secret(name, *, required):
        lookups.append((name, required))
        return "synthetic-token"

    def get(_url, *, headers: dict[str, str], timeout):
        recorded.append(headers)
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(secrets, "get_secret", get_secret)
    monkeypatch.setattr(requests, "get", get)
    assert validate_sha_pins.resolve_pin("example", "build", "1" * 40).status == validate_sha_pins.COMMIT
    assert lookups == [("GITHUB_TOKEN", False)]
    assert recorded == [{"Authorization": "Bearer synthetic-token"}]
