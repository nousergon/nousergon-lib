"""Synthetic contracts for observation and pipeline validation failures."""

from __future__ import annotations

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


@pytest.mark.parametrize(
    ("patch", "message"),
    [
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
    tmp_path: Path, patch: dict[str, object], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    artifacts = _yaml(tmp_path / "artifacts.yml", {"artifacts": [{"artifact_id": "report"}]})
    row = {
        "boundary_id": "input",
        "producer_repo": "producer",
        "producer_stage": "publish",
        "artifact_id": "report",
        "required_top_level_fields": ["value"],
        "required_per_item_fields": [],
        "per_item_collections": [],
        "consumers": [{"repo": "consumer", "reads": ["value"], "fail_posture": "fail_loud"}],
        **patch,
    }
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
