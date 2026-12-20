"""Synthetic contracts for observation and pipeline validation failures."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
import yaml

from nousergon_lib.registry_validation import (
    validate_observation_registry as observation,
)
from nousergon_lib.registry_validation import (
    validate_pipeline_contract as pipeline,
)


def _yaml(path: Path, data: object) -> Path:
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


@pytest.fixture
def observation_row() -> dict[str, object]:
    return {
        "observation_id": "parent",
        "producer_repo": "example",
        "producer_artifact": "reports/daily.json",
        "phase": "observe",
        "state": "gated-on",
        "flag": "ENABLE_REPORT=1",
        "cutover_gate": "report is present",
        "earliest_flip_date": "2024-01-01",
        "roadmap_ref": "L1",
        "evidence": ["docs/report.md"],
    }


@pytest.mark.parametrize(
    ("patch", "message"),
    [
        ({"phase": "rollout"}, "phase="),
        pytest.param({"observation_id": ""}, "observation_id must be", id="blank-observation-id"),
        pytest.param({"cutover_gate": " "}, "cutover_gate must be", id="blank-cutover-gate"),
        pytest.param({"earliest_flip_date": 3}, "must be a string or ISO date", id="non-date-flip-date"),
        pytest.param({"roadmap_ref": " "}, "roadmap_ref must be", id="blank-roadmap-ref"),
        pytest.param({"composes_with": "report"}, "must be a list", id="scalar-cross-links"),
        pytest.param({"composes_with": [" "]}, "must be a non-empty string", id="empty-cross-link"),
        ({"state": "off"}, "state="),
        ({"state": "gated-off", "cutover_gate": "TBD"}, "placeholder"),
        ({"earliest_flip_date": "next week"}, "earliest_flip_date"),
        ({"verification_status": "anything"}, "verification_status"),
        ({"evidence": "docs/report.md"}, "evidence must be a list"),
        ({"evidence": [3]}, "must be a non-empty string"),
    ],
)
def test_observation_rejects_invalid_state_or_evidence(
    tmp_path: Path,
    observation_row: dict[str, object],
    patch: dict[str, object],
    message: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = _yaml(
        tmp_path / "observations.yml",
        {
            "schema_version": 1,
            "observations": [{**observation_row, **patch}],
        },
    )
    with pytest.raises(SystemExit) as error:
        observation.validate(path, freshness_prefix="s3://example-bucket/")
    assert error.value.code == 1
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("schema", "schema_version"),
        ("scalar", "top-level YAML"),
        ("defaults", "defaults' must be a mapping"),
        ("row", "is not a mapping"),
        ("empty", "non-empty list"),
        ("missing", "roadmap_ref"),
        ("duplicate", "duplicate observation_id"),
    ],
)
def test_observation_rejects_invalid_registry_shape(
    tmp_path: Path,
    observation_row: dict[str, object],
    case: str,
    message: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    incomplete = {key: value for key, value in observation_row.items() if key != "roadmap_ref"}
    data = {
        "schema": {"observations": [observation_row]},
        "scalar": [],
        "defaults": {"schema_version": 1, "observations": [observation_row], "defaults": "bad"},
        "row": {"schema_version": 1, "observations": ["bad"]},
        "empty": {"schema_version": 1, "observations": []},
        "missing": {"schema_version": 1, "observations": [incomplete]},
        "duplicate": {"schema_version": 1, "observations": [observation_row, observation_row]},
    }
    with pytest.raises(SystemExit) as error:
        observation.validate(_yaml(tmp_path / "observations.yml", data[case]), freshness_prefix="s3://example-bucket/")
    assert error.value.code == 1
    assert message in capsys.readouterr().err


def test_observation_resolves_sibling_and_artifact_but_rejects_unknown_id(
    tmp_path: Path, observation_row: dict[str, object], capsys: pytest.CaptureFixture[str]
) -> None:
    artifacts = _yaml(tmp_path / "artifacts.yml", {"artifacts": [{"artifact_id": "report"}]})
    child = {**observation_row, "observation_id": "child", "composes_with": ["parent", "report"]}
    data = {"schema_version": 1, "observations": [observation_row, child]}
    path = tmp_path / "observations.yml"
    assert observation.validate(_yaml(path, data), artifacts, freshness_prefix="s3://example-bucket/") == 0
    child["composes_with"] = ["parent", "unknown"]
    with pytest.raises(SystemExit) as error:
        observation.validate(_yaml(path, data), artifacts, freshness_prefix="s3://example-bucket/")
    assert error.value.code == 1
    assert "unknown" in capsys.readouterr().err


@pytest.fixture
def boundary_row() -> dict[str, object]:
    return {
        "boundary_id": "input",
        "producer_repo": "producer",
        "producer_stage": "publish",
        "artifact_id": "report",
        "required_top_level_fields": ["value"],
        "required_per_item_fields": [],
        "per_item_collections": [],
        "consumers": [{"repo": "consumer", "reads": ["value"], "fail_posture": "fail_loud"}],
    }


@pytest.mark.parametrize(
    ("patch", "message"),
    [
        pytest.param({"boundary_id": ""}, "boundary_id must be", id="blank-boundary-id"),
        pytest.param({"required_top_level_fields": []}, "must be a non-empty list", id="empty-top-level-fields"),
        pytest.param({"required_top_level_fields": [""]}, "entries must be non-empty strings", id="blank-field"),
        pytest.param({"consumers": ["consumer"]}, "is not a mapping", id="non-mapping-consumer"),
        pytest.param({"consumers": [{"repo": ""}]}, "missing repo", id="blank-consumer-repo"),
        ({"artifact_id": "missing"}, "dangling reference"),
        ({"consumers": []}, "consumers must be a non-empty list"),
        (
            {"consumers": [{"repo": "consumer", "reads": ["undeclared"], "fail_posture": "fail_loud"}]},
            "contract does not declare",
        ),
        (
            {"consumers": [{"repo": "consumer", "reads": ["value"], "fail_posture": "continue"}]},
            "fail_posture=",
        ),
        ({"per_item_collections": ["absent"]}, "per_item_collections entry"),
        ({"required_top_level_fields": ["value", "orphan"]}, "no consumer reads"),
        ({"producer_only_fields": ["absent"]}, "not in required_top_level_fields"),
        ({"producer_only_fields": ["value"]}, "BOTH consumed"),
    ],
)
def test_pipeline_rejects_invalid_boundary(
    tmp_path: Path,
    boundary_row: dict[str, object],
    patch: dict[str, object],
    message: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    artifacts = _yaml(tmp_path / "artifacts.yml", {"artifacts": [{"artifact_id": "report"}]})
    row = {**boundary_row, **patch}
    contract = _yaml(tmp_path / "contract.yml", {"schema_version": 1, "boundaries": [row]})
    with pytest.raises(SystemExit) as error:
        pipeline.validate(contract, artifacts)
    assert error.value.code == 1
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ([], "top-level YAML is not a mapping"),
        ({}, "missing top-level"),
        ({"schema_version": 1, "boundaries": []}, "boundaries' must be a non-empty list"),
        ({"schema_version": 1, "boundaries": [{}]}, "missing required key"),
        ({"schema_version": 1, "boundaries": ["input"]}, "is not a mapping"),
    ],
)
def test_pipeline_rejects_malformed_contract(
    tmp_path: Path, data: object, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    artifacts = _yaml(tmp_path / "artifacts.yml", {"artifacts": [{"artifact_id": "report"}]})
    contract = _yaml(tmp_path / "contract.yml", data)
    with pytest.raises(SystemExit) as error:
        pipeline.validate(contract, artifacts)
    assert error.value.code == 1
    assert message in capsys.readouterr().err


def test_duplicate_boundary_id_fails(
    tmp_path: Path,
    boundary_row: dict[str, object],
    capsys: pytest.CaptureFixture[str],
) -> None:
    artifacts = _yaml(tmp_path / "artifacts.yml", {"artifacts": [{}, None, {"artifact_id": "report"}]})
    contract = _yaml(tmp_path / "contract.yml", {"schema_version": 1, "boundaries": [boundary_row, boundary_row]})
    with pytest.raises(SystemExit) as error:
        pipeline.validate(contract, artifacts)
    assert error.value.code == 1
    assert "duplicate boundary_id(s): ['input']" in capsys.readouterr().err


def test_pipeline_cannot_validate_without_artifact_registry(
    tmp_path: Path,
    boundary_row: dict[str, object],
    capsys: pytest.CaptureFixture[str],
) -> None:
    contract = _yaml(tmp_path / "contract.yml", {"schema_version": 1, "boundaries": [boundary_row]})
    with pytest.raises(SystemExit) as error:
        pipeline.validate(contract, tmp_path / "missing.yml")
    assert error.value.code == 1
    assert "ARTIFACT_REGISTRY.yaml not found" in capsys.readouterr().err


def test_pipeline_allows_a_declared_collection(
    tmp_path: Path,
    boundary_row: dict[str, object],
) -> None:
    artifacts = _yaml(tmp_path / "artifacts.yml", {"artifacts": [{"artifact_id": "report"}]})
    boundary_row["per_item_collections"] = ["value"]
    contract = _yaml(tmp_path / "contract.yml", {"schema_version": 1, "boundaries": [boundary_row]})
    assert pipeline.validate(contract, artifacts) == 0


@pytest.mark.parametrize(
    ("state", "producer", "copy_of_catalog"),
    [
        pytest.param("gated-on", "s3://example-bucket/report", None, id="standalone-without-artifact-registry"),
        pytest.param("gated-off", "s3://example-bucket/report", "artifacts: []", id="gated-off"),
        pytest.param("gated-on", "local/report", "artifacts: []", id="producer-outside-prefix"),
        pytest.param("gated-on", {}, "artifacts: []", id="non-string-producer"),
        pytest.param("gated-on", "s3://example-bucket/report", "{", id="unparseable-optional-catalog"),
        pytest.param("gated-on", "s3://example-bucket/report", "[]", id="optional-catalog-not-mapping"),
        pytest.param("gated-on", "s3://example-bucket/report", "artifacts: false", id="optional-artifacts-not-list"),
    ],
)
def test_tripwire_skips_observations_outside_its_scope(
    tmp_path: Path,
    observation_row: dict[str, object],
    state: str,
    producer: object,
    copy_of_catalog: str | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = _yaml(
        tmp_path / "observations.yml",
        {
            "schema_version": 1,
            "observations": [
                {**observation_row, "state": state, "producer_artifact": producer},
            ],
        },
    )
    artifact_path = None
    if copy_of_catalog is not None:
        artifact_path = tmp_path / "artifacts.yml"
        artifact_path.write_text(copy_of_catalog, encoding="utf-8")
    assert observation.validate(path, artifact_path, freshness_prefix="s3://example-bucket/") == 0
    assert "validated" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("document", "message"),
    [(None, "registry file not found"), ("{", "YAML parse error")],
)
def test_observation_cli_rejects_missing_or_malformed_registry(
    tmp_path: Path,
    document: str | None,
    message: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "observations.yml"
    if document is not None:
        path.write_text(document, encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        observation.main(["--registry", str(path), "--freshness-prefix", "s3://example-bucket/"])
    assert error.value.code == 1
    assert message in capsys.readouterr().err


def test_observation_audit_warns_on_missing_or_owed_failure_surfaces(
    tmp_path: Path,
    observation_row: dict[str, object],
    capsys: pytest.CaptureFixture[str],
) -> None:
    row = {**observation_row, "state": "always-on"}
    path = _yaml(
        tmp_path / "observations.yml",
        {
            "schema_version": 1,
            "observations": [
                {**row, "observation_id": "missing", "earliest_flip_date": date(2025, 1, 1)},
                {
                    **row,
                    "observation_id": "debt",
                    "earliest_flip_date": "condition-gated",
                    "failure_surface": "owed: alarm",
                },
                {**row, "observation_id": "covered", "failure_surface": "raises"},
            ],
        },
    )
    assert (
        observation.main(
            [
                "--registry",
                str(path),
                "--artifact-registry",
                str(tmp_path / "missing.yml"),
                "--freshness-prefix",
                "s3://example-bucket/",
            ]
        )
        == 0
    )
    warning = capsys.readouterr().err
    assert "MISSING failure_surface (1): ['missing']" in warning
    assert "incomplete (owed/WARN-log, 1): ['debt']" in warning


def test_pipeline_rejects_a_missing_contract(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        pipeline.validate(tmp_path / "missing-contract.yml", tmp_path / "artifacts.yml")
    assert error.value.code == 1
    assert "contract not found" in capsys.readouterr().err
