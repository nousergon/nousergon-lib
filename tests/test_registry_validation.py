"""Exercise registry console entry functions with synthetic inputs."""

import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

from nousergon_lib import action_pins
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

    monkeypatch.setattr(action_pins, "get_github_object", unexpected_resolution)
    workflow = tmp_path / "build.yml"
    workflow.write_text("# uses: example/ignored@v2\n- uses: example/build@v1\n", encoding="utf-8")
    args = ["--dir", str(tmp_path), "--root", str(tmp_path)]
    assert validate_sha_pins.main(args) == 1
    assert "build.yml:2" in capsys.readouterr().err

    workflow.write_text(f"- uses: example/build@{'1' * 40}\n", encoding="utf-8")
    assert validate_sha_pins.main(args) == 0
    assert "SHA pin shape OK" in capsys.readouterr().out


def test_sha_pin_cli_distinguishes_unmeasured_resolution(tmp_path, capsys, monkeypatch):
    workflow = tmp_path / "build.yml"
    workflow.write_text(f"- uses: example/build@{'1' * 40}\n", encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "synthetic-token")

    def unavailable(request, *, timeout):
        raise urllib.error.HTTPError(
            request.full_url, 503, "synthetic-token", None, None
        )

    monkeypatch.setattr("time.sleep", lambda _delay: None)
    monkeypatch.setattr(urllib.request, "urlopen", unavailable)
    assert validate_sha_pins.main(["--dir", str(tmp_path), "--mode", "resolve"]) == 3
    err = capsys.readouterr().err
    assert "RESOLUTION UNMEASURED" in err
    assert "HTTP 503" in err
    assert "synthetic-token" not in err


@pytest.mark.parametrize(
    ("object_type", "message"),
    [
        ("tag", "is an annotated tag object"),
        ("blob", "the SHA names a blob object"),
        ("missing", "no such object in that repository"),
        ("unreadable", "the repository is not visible to this token"),
    ],
)
def test_sha_pin_resolve_reports_shared_object_verdicts(tmp_path, object_type, message):
    sha = "1" * 40
    target_sha = "2" * 40
    workflow = tmp_path / "build.yml"
    workflow.write_text(
        f"# uses: example/ignored@{sha}\n"
        f"- uses: example/build/path@{sha}\n"
        f"- uses: example/build@{sha}-mutable\n",
        encoding="utf-8",
    )
    repository = "repos/example/build"
    commit_path = f"{repository}/commits/{sha}"
    tag_path = f"{repository}/git/tags/{sha}"
    blob_path = f"{repository}/git/blobs/{sha}"
    responses = {
        commit_path: (404, None),
        tag_path: (404, None),
        blob_path: (404, None),
        repository: (404, None) if object_type == "unreadable" else (200, {}),
    }
    if object_type == "tag":
        responses[tag_path] = (200, {"tag": "v1", "object": {"sha": target_sha}})
    if object_type == "blob":
        responses[blob_path] = (200, {})

    findings = validate_sha_pins.check_workflow_file(workflow, responses.__getitem__, root=tmp_path)
    resolved, shape = findings
    assert (resolved["file"], resolved["line"], resolved["ref"]) == (
        "build.yml", 2, "example/build/path"
    )
    assert resolved["severity"] == "violation"
    assert message in resolved["error"]
    if object_type == "tag":
        assert resolved["target_commit"] == target_sha
    assert shape["line"] == 3
    assert "supply-chain risk" in shape["error"]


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


def test_port_registry_drift_counts_release_capped_units_with_a_port(tmp_path, capsys):
    from nousergon_lib.registry_validation import check_port_registry_drift

    registry = write_yaml(
        tmp_path / "ports.yml",
        {
            "services": [
                {"service": "demo.service", "port": 8123, "status": "active", "owner_repo": "demo"},
                {"service": "pinned.service", "port": 8124, "status": "active", "owner_repo": "demo"},
            ]
        },
    )
    budget_doc = {
        "services": [{"unit": "demo.service", "port": 8123}],
        "release_capped": [
            {"unit": "pinned.service", "memory_max": "64M", "port": 8124},
            {"unit": "legacy.service", "memory_max": "64M"},
        ],
    }
    budget = write_yaml(tmp_path / "budget.yml", budget_doc)
    watchdog = tmp_path / "watchdog.sh"
    watchdog.write_text("SERVICES=(demo.service pinned.service)\nPORTS=(8123 8124)\n", encoding="utf-8")
    args = ["--registry", registry, "--budget", budget, "--watchdog", str(watchdog), "--owner", "demo"]
    assert check_port_registry_drift.main(args) == 0
    assert "2 budgeted services" in capsys.readouterr().out

    budget_doc["release_capped"][0]["port"] = 8125
    write_yaml(tmp_path / "budget.yml", budget_doc)
    with pytest.raises(SystemExit) as raised:
        check_port_registry_drift.main(args)
    assert raised.value.code == 1
    assert "'pinned.service' is port 8125 in budget.yaml" in capsys.readouterr().err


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


def test_sha_pin_resolve_uses_the_shared_secret_provider(tmp_path, capsys, monkeypatch):
    from io import BytesIO

    from krepis import secrets

    sha = "1" * 40
    workflow = tmp_path / "build.yml"
    workflow.write_text(f"- uses: example/build@{sha}\n", encoding="utf-8")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    lookups = []
    recorded = []

    def get_secret(name, *, required):
        lookups.append((name, required))
        return "synthetic-token"

    class Response(BytesIO):
        status = 200

    def urlopen(request, *, timeout):
        recorded.append((request.full_url, request.get_header("Authorization")))
        return Response(b"{}")

    monkeypatch.setattr(secrets, "get_secret", get_secret)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert validate_sha_pins.main(["--dir", str(tmp_path), "--mode", "resolve"]) == 0
    assert lookups == [("GITHUB_TOKEN", False)]
    assert recorded == [
        (f"https://api.github.com/repos/example/build/commits/{sha}", "Bearer synthetic-token")
    ]
    out, err = capsys.readouterr()
    assert "All SHA pins validated" in out
    assert not err
    assert "synthetic-token" not in out


def test_sha_pin_cli_exits_with_usage_error_for_missing_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert validate_sha_pins.main(["--dir", str(tmp_path / "absent")]) == 2
    assert "directory not found" in capsys.readouterr().err


def test_sha_pin_shape_skips_local_steps_and_reports_bad_external_references(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    workflow = tmp_path / "build.yml"
    workflow.write_text(
        "- uses: ./local-action\n- uses: example/build\n- uses: invalid@v1\n",
        encoding="utf-8",
    )
    assert validate_sha_pins.main(["--dir", str(tmp_path), "--root", str(tmp_path / "different-root")]) == 1
    message = capsys.readouterr().err
    assert "local-action" not in message
    assert f"{workflow.resolve()}:2" in message
    assert "carries no" in message
    assert "not a parseable" in message
