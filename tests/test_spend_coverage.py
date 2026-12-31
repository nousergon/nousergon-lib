"""Paid-vendor credential coverage check. Each test names the production failure it prevents."""

from __future__ import annotations

import inspect
import json
from datetime import datetime, timezone
from pathlib import Path

import boto3
import pytest
import yaml
from botocore.exceptions import ClientError
from moto import mock_aws

from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV
from nousergon_lib.run_check import ATTENTION_EXIT, derive
from nousergon_lib.spend import coverage
from nousergon_lib.spend.coverage import CoverageConfig, list_parameter_names, measure

NOW = datetime(2031, 6, 15, 12, tzinfo=timezone.utc)

CONFIG: dict[str, object] = {
    "check_id": "example-vendor-coverage",
    "checks_bucket": "example-bucket",
    "cadence_minutes": 60,
    "grace_minutes": 20,
    "region": "us-east-1",
    "spend_sources": {
        "billing-alpha": ["/example/billing/API_KEY"],
        "billing-beta": ["/example/beta/ACCESS_TOKEN"],
    },
    "no_cost": {
        "/example/notify/WEBHOOK_SECRET": "free notification transport",
        "/example/db/LOCAL_PASSWORD": "self-hosted database with no per-call billing",
    },
}


def _evaluate(names: list[str], *, cfg: dict[str, object] | None = None) -> tuple[str, dict[str, str]]:
    parsed = CoverageConfig.model_validate(cfg or CONFIG)
    measured = measure(parsed, NOW, "run-1", list_names=lambda: names)
    status, _, findings = derive(measured, ("untracked", "stale"), NOW, NOW)
    return status, {f["key"]: f["detail"] for f in findings}


def test_an_untracked_credential_parameter_turns_the_check_attention_and_names_it() -> None:
    names = [
        "/example/billing/API_KEY",
        "/example/beta/ACCESS_TOKEN",
        "/example/notify/WEBHOOK_SECRET",
        "/example/db/LOCAL_PASSWORD",
        "/example/new-vendor/LIVE_API_KEY",
    ]
    status, findings = _evaluate(names)
    assert status == "attention"
    assert list(findings) == ["untracked"]
    assert "/example/new-vendor/LIVE_API_KEY" in findings["untracked"]


def test_a_parent_path_containing_secret_does_not_flag_a_non_credential_leaf() -> None:
    names = [
        "/example/billing/API_KEY",
        "/example/beta/ACCESS_TOKEN",
        "/example/notify/WEBHOOK_SECRET",
        "/example/db/LOCAL_PASSWORD",
        "/example/secrets/CONTACT_EMAIL",
        "/example/tokens/HOST_ID",
    ]
    assert _evaluate(names) == ("ok", {})


def test_a_listed_parameter_that_no_longer_exists_is_reported_as_stale() -> None:
    names = [
        "/example/billing/API_KEY",
        "/example/notify/WEBHOOK_SECRET",
        "/example/db/LOCAL_PASSWORD",
    ]
    status, findings = _evaluate(names)
    assert status == "attention"
    assert list(findings) == ["stale"]
    assert "/example/beta/ACCESS_TOKEN" in findings["stale"]


def test_slack_patterns_track_each_agent_without_crossing_path_segments() -> None:
    cfg = {
        **CONFIG,
        "spend_sources": {"slack": ["/example/agents/*/SLACK_*_TOKEN"]},
        "no_cost": {"/example/agents/beta/SLACK_BOT_*": "free bot"},
    }
    names = [
        "/example/agents/alpha/SLACK_APP_TOKEN",
        "/example/agents/beta/SLACK_BOT_TOKEN",
    ]
    assert _evaluate(names, cfg=cfg) == ("ok", {})
    nested = "/example/agents/beta/sub/SLACK_APP_TOKEN"
    secret = "/example/agents/beta/SLACK_SIGNING_SECRET"
    status, findings = _evaluate([*names, nested, secret], cfg=cfg)
    assert status == "attention"
    assert findings == {"untracked": f"2 untracked credential(s): {secret}, {nested}"}


def test_only_patterns_matching_no_discovered_name_are_stale() -> None:
    pattern = "/example/free/KEY_*"
    cfg = {**CONFIG, "spend_sources": {}, "no_cost": {pattern: "free", "/example/*/HOST_ID": "local"}}
    status, findings = _evaluate(["/example/db/HOST_ID"], cfg=cfg)
    assert status == "attention"
    assert list(findings) == ["stale"]
    assert pattern in findings["stale"]
    assert "HOST_ID" not in findings["stale"]


@pytest.mark.parametrize("pattern", ["/*", "**", "/*/*", "/example/**/x"])
def test_invalid_patterns_are_refused_at_load(pattern: str) -> None:
    with pytest.raises(ValueError):
        CoverageConfig.model_validate({**CONFIG, "no_cost": {pattern: "free"}})


def test_the_same_pattern_cannot_be_listed_twice() -> None:
    pattern = "/example/*/TOKEN"
    with pytest.raises(ValueError, match="listed twice"):
        CoverageConfig.model_validate({**CONFIG, "spend_sources": {"a": [pattern]}, "no_cost": {pattern: "free"}})


def test_zero_discovered_names_is_unknown_never_ok() -> None:
    status, findings = _evaluate([])
    assert status == "error"
    assert sorted(findings) == ["stale", "untracked"]
    assert "no parameter names discovered" in findings["untracked"]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ClientError({"Error": {"Code": "AccessDeniedException", "Message": "secret-arn"}}, "DescribeParameters"),
         "SSM answered AccessDeniedException"),
        (RuntimeError("secret-arn"), "RuntimeError at"),
    ],
)
def test_an_ssm_failure_is_unknown_without_leaking_raw_error_text(error: Exception, expected: str) -> None:
    parsed = CoverageConfig.model_validate(CONFIG)

    def broken() -> list[str]:
        raise error

    measured = measure(parsed, NOW, "run-1", list_names=broken)
    status, _, findings = derive(measured, ("untracked", "stale"), NOW, NOW)
    assert status == "error"
    assert all(expected in f["detail"] and "secret-arn" not in f["detail"] for f in findings)


def test_live_ssm_paginates_describe_parameters_and_never_reads_values(monkeypatch: pytest.MonkeyPatch) -> None:
    source = inspect.getsource(coverage)
    for forbidden in ("get_parameter", "get_parameters", "WithDecryption"):
        assert forbidden not in source
    for name, value in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_REGION": "us-east-1"}.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        ssm = boto3.client("ssm", region_name="us-east-1")
        expected = [f"/example/page/PARAM_{i:03d}_KEY" for i in range(60)]
        for param in expected:
            ssm.put_parameter(Name=param, Value="never-read-value", Type="SecureString")
        found = list_parameter_names(ssm)
        assert sorted(found) == expected


def test_names_file_can_dry_run_and_is_refused_with_publish(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, value in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_REGION": "us-east-1"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    cfg_path = tmp_path / "coverage.yaml"
    cfg_path.write_text(yaml.safe_dump(CONFIG), encoding="utf-8")
    names_path = tmp_path / "names.json"
    names_path.write_text(json.dumps([
        "/example/billing/API_KEY", "/example/beta/ACCESS_TOKEN",
        "/example/notify/WEBHOOK_SECRET", "/example/db/LOCAL_PASSWORD",
    ]), encoding="utf-8")
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="example-bucket")
        assert coverage.main(["--config", str(cfg_path), "--names-file", str(names_path)]) == 1
        assert "Contents" not in s3.list_objects_v2(Bucket="example-bucket")
        capsys.readouterr()
        assert coverage.main(["--config", str(cfg_path), "--names-file", str(names_path), "--publish"]) == 1
        assert "--names-file cannot be used with --publish" in capsys.readouterr().out
        assert "Contents" not in s3.list_objects_v2(Bucket="example-bucket")


def test_live_ssm_cli_publishes_ok_and_attention_records(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name, value in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_REGION": "us-east-1"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    cfg_path = tmp_path / "coverage.yaml"
    cfg_path.write_text(yaml.safe_dump(CONFIG), encoding="utf-8")
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="example-bucket")
        ssm = boto3.client("ssm", region_name="us-east-1")
        for param in (
            "/example/billing/API_KEY", "/example/beta/ACCESS_TOKEN",
            "/example/notify/WEBHOOK_SECRET", "/example/db/LOCAL_PASSWORD",
        ):
            ssm.put_parameter(Name=param, Value="v", Type="SecureString")
        assert coverage.main(["--config", str(cfg_path)]) == 1
        assert "Contents" not in s3.list_objects_v2(Bucket="example-bucket")
        assert coverage.main(["--config", str(cfg_path), "--publish"]) == 0
        body = s3.get_object(Bucket="example-bucket", Key="ops/checks/example-vendor-coverage/latest.json")["Body"].read()
        assert json.loads(body)["status"] == "ok"
        ssm.put_parameter(Name="/example/untracked/NEW_TOKEN", Value="v", Type="SecureString")
        assert coverage.main(["--config", str(cfg_path), "--publish"]) == ATTENTION_EXIT

@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"hidden-extra": 1}, "extra_forbidden"),
        ({"no_cost": {"/example/free/KEY": "   "}}, "no_cost: string_pattern_mismatch"),
        ({"spend_sources": {}, "no_cost": {}}, "top level: value_error"),
        ({"spend_sources": {"a": ["/example/dup/KEY"]}, "no_cost": {"/example/dup/KEY": "free"}}, "top level: value_error"),
        ({"spend_sources": {"a": ["/example/dup/KEY", "/example/dup/KEY"]}, "no_cost": {}}, "top level: value_error"),
        ({"check_id": ["hidden-value"]}, "check_id: string_type"),
    ],
)
def test_a_refused_config_names_the_place_and_never_the_value(
    change: dict[object, object], reason: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump({**CONFIG, **change}), encoding="utf-8")
    assert coverage.main(["--config", str(path)]) == 1
    out = "".join(capsys.readouterr())
    assert reason in out and "hidden-value" not in out and "hidden-extra" not in out
