"""Failure contracts for the shared cadence, port and reachability checks."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from nousergon_lib.registry_validation import (
    check_exercise_cadence_registry_drift as cadence,
)
from nousergon_lib.registry_validation import (
    check_port_registry_drift as ports,
)
from nousergon_lib.registry_validation import (
    check_registry_active_reachability as reachability,
)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (None, "no usable 'exercise_cadence'"),
        (" ", "no usable 'exercise_cadence'"),
        (3, "no usable 'exercise_cadence'"),
        ([], "no usable 'exercise_cadence'"),
        (["daily"], "expected an object"),
        ([{"effective_from": "2020-01-01"}], "no usable 'value'"),
        ([{"value": "daily"}], "no usable 'effective_from'"),
        ([{"value": "daily", "effective_from": "tomorrow"}], "unparseable"),
        ([{"value": "daily", "effective_from": "2099-01-01"}], "no usable 'exercise_cadence'"),
    ],
)
def test_unusable_cadence_cannot_fall_back(tmp_path: Path, value: object, message: str) -> None:
    manifest = tmp_path / "cadence.json"
    manifest.write_text(json.dumps({"exercise_cadence": value}), encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        cadence.read_declared_cadence(manifest, today=date(2024, 2, 1))


def test_cadence_cannot_skip_a_malformed_new_entry(tmp_path: Path) -> None:
    manifest = tmp_path / "cadence.json"
    manifest.write_text(
        json.dumps(
            {
                "exercise_cadence": [
                    {"value": "off", "effective_from": "2024-01-01"},
                    {"value": "daily", "effective_from": "2024-02-30"},
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unparseable"):
        cadence.read_declared_cadence(manifest, today=date(2024, 3, 1))


@pytest.mark.parametrize(
    ("day", "expected"),
    [(date(2024, 1, 1), "off"), (date(2024, 2, 1), "daily"), (date(2099, 1, 1), "weekly")],
)
def test_cadence_uses_latest_effective_date_and_last_row_for_ties(tmp_path: Path, day: date, expected: str) -> None:
    manifest = tmp_path / "cadence.json"
    manifest.write_text(
        json.dumps(
            {
                "exercise_cadence": [
                    {"value": "weekly", "effective_from": "2024-02-01"},
                    {"value": "daily", "effective_from": "2024-02-01"},
                    {"value": "off", "effective_from": "2024-01-01"},
                    {"value": "weekly", "effective_from": "2099-01-01"},
                ]
            }
        ),
        encoding="utf-8",
    )
    assert cadence.read_declared_cadence(manifest, today=day) == expected


def test_legacy_scalar_cadence_is_still_read(tmp_path: Path) -> None:
    manifest = tmp_path / "cadence.json"
    manifest.write_text('{"exercise_cadence": " off "}', encoding="utf-8")
    assert cadence.read_declared_cadence(manifest) == "off"


@pytest.fixture
def port_inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    registry, watchdog, budget = (tmp_path / name for name in ("ports.yml", "health.sh", "budget.yml"))
    registry.write_text(
        yaml.safe_dump(
            {"services": [{"service": "demo.service", "port": 8123, "status": "active", "owner_repo": "demo"}]}
        ),
        encoding="utf-8",
    )
    watchdog.write_text("SERVICES=(demo.service)\nPORTS=(8123)\n", encoding="utf-8")
    budget.write_text("services: [{unit: demo.service, port: 8123}]\n", encoding="utf-8")
    return registry, watchdog, budget


@pytest.mark.parametrize("missing", [0, 1, 2], ids=["registry", "watchdog", "budget"])
def test_missing_port_input_exits_unmeasured(
    port_inputs: tuple[Path, Path, Path], missing: int, capsys: pytest.CaptureFixture[str]
) -> None:
    port_inputs[missing].unlink()
    with pytest.raises(SystemExit) as error:
        ports.check(*port_inputs, owner="demo")
    assert error.value.code == 2
    assert "COULD NOT MEASURE" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("index", "contents"),
    [(0, "services: ["), (1, "export WATCHDOG_PORTS=8123"), (2, "services: ["), (2, "services: {}")],
    ids=["broken-registry-yaml", "missing-watchdog-arrays", "broken-budget-yaml", "bad-budget-shape"],
)
def test_unparseable_port_input_exits_unmeasured(
    port_inputs: tuple[Path, Path, Path], index: int, contents: str, capsys: pytest.CaptureFixture[str]
) -> None:
    port_inputs[index].write_text(contents, encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        ports.check(*port_inputs, owner="demo")
    assert error.value.code == 2
    assert "COULD NOT MEASURE" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ("{unit: other.service, port: 8124}", "no active PORT_REGISTRY.yaml row"),
        ("{unit: demo.service, port: 8124}", "conflicting ports"),
    ],
    ids=["unregistered-budget-service", "conflicting-budget-rows"],
)
def test_conflicting_port_budgets_fail(
    port_inputs: tuple[Path, Path, Path], extra: str, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    port_inputs[2].write_text(f"services: [{{unit: demo.service, port: 8123}}, {extra}]\n", encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        ports.check(*port_inputs, owner="demo")
    assert error.value.code == 1
    assert message in capsys.readouterr().err


def test_port_budget_opt_out_does_not_require_a_registry_row(port_inputs: tuple[Path, Path, Path]) -> None:
    port_inputs[2].write_text(
        "services: [{unit: demo.service, port: 8123}, {unit: batch.service, port: none}]\n",
        encoding="utf-8",
    )
    assert ports.check(*port_inputs, owner="demo") == 0


@pytest.fixture
def probe_config(tmp_path: Path) -> Path:
    path = tmp_path / "probe.json"
    path.write_text(
        json.dumps(
            {
                "bucket": "synthetic-bucket",
                "prefix": "probes",
                "contexts": ["worker"],
                "cadence_minutes": 30,
                "staleness_minutes": 60,
            }
        ),
        encoding="utf-8",
    )
    return path


def test_denied_probe_read_is_distinct_from_missing_key(probe_config: Path) -> None:
    settings = reachability.ProbeConfig.load(probe_config)
    client = Mock()
    client.get_object.side_effect = PermissionError("AccessDenied")
    with pytest.raises(reachability.CannotRun, match="could not look"):
        reachability.read_lane("worker", settings, s3=client)
    client.get_object.side_effect = LookupError("NoSuchKey")
    assert reachability.read_lane("worker", settings, s3=client) is None


def test_empty_probe_population_exits_with_a_finding(
    tmp_path: Path, probe_config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = tmp_path / "models.yml"
    registry.write_text("models: []\n", encoding="utf-8")
    monkeypatch.setattr(reachability, "read_lane", Mock(return_value=None))
    assert reachability.main(["--registry", str(registry), "--probe-config", str(probe_config)]) == 1
    assert "empty" in capsys.readouterr().out.lower()


def test_unmeasurable_probe_run_exits_two(
    tmp_path: Path, probe_config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = tmp_path / "models.yml"
    registry.write_text("models: [{id: demo, status: active}]\n", encoding="utf-8")
    monkeypatch.setattr(reachability, "read_lane", Mock(side_effect=reachability.CannotRun("denied")))
    assert reachability.main(["--registry", str(registry), "--probe-config", str(probe_config)]) == 2
    assert "COULD NOT RUN: denied" in capsys.readouterr().err
    assert reachability.main(["--registry", str(tmp_path / "missing.yml"), "--probe-config", str(probe_config)]) == 2
    assert "COULD NOT RUN" in capsys.readouterr().err


def test_chaos_records_count_and_native_routes_do_not_create_transparency_gaps(
    tmp_path: Path, probe_config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = tmp_path / "models.yml"
    registry.write_text(
        "models:\n"
        "  - {id: ordinary, status: active}\n"
        "  - {id: drill, status: active, chaos_probe: true}\n"
        "  - {id: native, status: active, native_egress: true}\n"
        "  - {id: retired, status: deprecated, native_egress: true}\n",
        encoding="utf-8",
    )
    record = {
        "ran_at": datetime.now(timezone.utc).isoformat(),
        "entries": [{"model": "ordinary", "verdict": "servable"}],
        "chaos_probe": {"entries": [{"model": "drill", "verdict": "route_unconfigured"}]},
    }
    monkeypatch.setattr(reachability, "read_lane", Mock(return_value=record))
    args = ["--registry", str(registry), "--probe-config", str(probe_config)]
    assert reachability.main(args) == 0
    assert "native@worker" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("declaration", "message"),
    [
        pytest.param("weekly", "effective cadence: 'weekly', registry cadence: 'daily'", id="weekly-only-knob"),
        pytest.param("unknown", "not a value this registry knows", id="unknown-knob"),
        pytest.param(None, "cadence manifest not found", id="missing-manifest"),
        pytest.param("{", "could not read the declared exercise cadence", id="unreadable-manifest"),
    ],
)
def test_drift_or_unmeasurable_cadence_exits_nonzero(
    tmp_path: Path,
    declaration: str | None,
    message: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = tmp_path / "artifacts.yml"
    registry.write_text("artifacts: [{artifact_id: report, cadence: daily_job}]\n", encoding="utf-8")
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "declared_cadence": "daily",
                "cadence_to_symbol": {"daily": "daily_job", "weekly": "weekly_job"},
                "anchored_ids": ["report"],
            }
        ),
        encoding="utf-8",
    )
    manifest = tmp_path / "manifest.json"
    if declaration is not None:
        text = declaration if declaration == "{" else json.dumps({"exercise_cadence": declaration})
        manifest.write_text(text, encoding="utf-8")
    assert (
        cadence.main(["--registry", str(registry), "--policy", str(policy), "--cadence-manifest", str(manifest)]) == 1
    )
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("source", "contents", "exit_code", "message"),
    [
        pytest.param(
            2,
            "services: [{unit: demo.service, port: 8124}]",
            1,
            "is port 8124 in budget.yaml and port 8123",
            id="budget-port-disagrees",
        ),
        pytest.param(
            0,
            "services: [{service: demo.service, status: active, port: 8123}, {service: extra.service, status: active, port: 8124}]",
            1,
            "budget.yaml declares no such service",
            id="active-service-absent-from-budget",
        ),
        pytest.param(0, "services: []", 2, "no non-empty", id="empty-registry"),
        pytest.param(0, "services: [{service: demo.service}]", 2, "without a service or port", id="row-without-port"),
        pytest.param(
            2,
            "services: [null, {unit: batch.service, port: none}]",
            2,
            "declared no port-bearing services",
            id="budget-without-ports",
        ),
        pytest.param(1, "SERVICES=()\nPORTS=(8123)\n", 1, "array does not watch it", id="watchdog-omits-service"),
        pytest.param(
            1,
            "SERVICES=(demo.service)\nPORTS=(8123 8124)\n",
            1,
            "array watches port 8124",
            id="watchdog-port-unregistered",
        ),
    ],
)
def test_port_comparison_rejects_drift_and_vacuous_inputs(
    port_inputs: tuple[Path, Path, Path],
    source: int,
    contents: str,
    exit_code: int,
    message: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    port_inputs[source].write_text(contents, encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        ports.check(*port_inputs, owner="demo")
    assert error.value.code == exit_code
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("verdict", "chaos", "status", "summary", "finding"),
    [
        pytest.param("unfunded", False, "error", "MEASURED NOT TO SERVE", "unfunded", id="false-active-claim"),
        pytest.param("servable", True, "error", "SERVED", "always-fail seam", id="chaos-serves"),
        pytest.param(
            "cooled_down", False, "attention", "TRANSIENTLY unavailable", "transient this cycle", id="cooldown"
        ),
        pytest.param(None, False, "attention", "worker reported nothing usable", "no_lane", id="missing-lane"),
    ],
)
def test_reachability_preserves_distinct_failure_classes(
    probe_config: Path,
    verdict: str | None,
    chaos: bool,
    status: str,
    summary: str,
    finding: str,
) -> None:
    now = datetime(2025, 1, 1, tzinfo=timezone.utc)
    models = {
        "models": [
            {"id": "demo", "status": "active", "chaos_probe": chaos},
            {"id": "healthy", "status": "active"},
        ]
    }
    record: reachability._LaneRecord | None = None
    if verdict is not None:
        record = {
            "ran_at": now.isoformat(),
            "entries": [
                {"model": "demo", "verdict": verdict},
                {"model": "healthy", "verdict": "servable"},
            ],
        }
    result = reachability.evaluate(models, {"worker": record}, reachability.ProbeConfig.load(probe_config), now)
    reported_status, details = reachability.summarize(result)
    assert reported_status == status
    assert summary in details
    assert any(finding in row["detail"] for row in reachability.findings(result))


@pytest.mark.parametrize(
    ("stamp", "state"),
    [
        pytest.param(None, "stale", id="missing-timestamp"),
        pytest.param("yesterday", "stale", id="malformed-timestamp"),
        pytest.param("2024-12-31T00:00:00Z", "stale", id="expired-record"),
        pytest.param("2025-01-01T00:00:00", "live", id="legacy-naive-utc"),
    ],
)
def test_lane_freshness_uses_the_probe_timestamp(
    probe_config: Path,
    stamp: str | None,
    state: str,
) -> None:
    record: reachability._LaneRecord = {}
    if stamp is not None:
        record["ran_at"] = stamp
    now = datetime(2025, 1, 1, tzinfo=timezone.utc)
    result = reachability.evaluate(
        {"models": [{"id": "drill", "status": "active", "chaos_probe": True}]},
        {"worker": record},
        reachability.ProbeConfig.load(probe_config),
        now,
    )
    assert result["lanes"][0]["state"] == state
    assert result["cells"][0]["outcome"] == ("unmeasured" if state == "live" else "stale")


@pytest.mark.parametrize(
    ("replacement", "message"),
    [
        pytest.param({"contexts": []}, "non-empty list", id="no-contexts"),
        pytest.param({"contexts": ["worker", 7]}, "non-empty names", id="bad-context"),
        pytest.param({"contexts": ["worker", "worker"]}, "unique", id="duplicate-context"),
        pytest.param({"prefix": ""}, "bucket and prefix", id="missing-prefix"),
        pytest.param({"cadence_minutes": 0}, "must be positive", id="zero-cadence"),
    ],
)
def test_invalid_probe_configuration_is_an_unmeasured_run(
    tmp_path: Path,
    probe_config: Path,
    replacement: dict[str, object],
    message: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = json.loads(probe_config.read_text(encoding="utf-8"))
    config.update(replacement)
    probe_config.write_text(json.dumps(config), encoding="utf-8")
    assert reachability.main(["--registry", str(tmp_path / "unused.yml"), "--probe-config", str(probe_config)]) == 2
    assert message in capsys.readouterr().err


def test_native_transport_and_other_contexts_do_not_enter_the_denominator() -> None:
    registry = {
        "models": [
            {"id": "local", "status": "active", "execution_transport": "native"},
            {"id": "remote", "status": "active", "reachable_from": ["worker"]},
        ]
    }
    assert reachability.declared_pairs(registry, ("worker", "scheduler")) == {"worker": ["remote"], "scheduler": []}


def test_read_lane_requests_the_configured_key_and_decodes_the_response(
    probe_config: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Mock()
    client.get_object.return_value = {"Body": BytesIO(b'{"entries": []}')}
    open_client = Mock(return_value=client)
    monkeypatch.setattr("boto3.client", open_client)
    config = reachability.ProbeConfig.load(probe_config)
    assert reachability.read_lane("worker", config) == {"entries": []}
    open_client.assert_called_once_with("s3", region_name=config.region)
    client.get_object.assert_called_once_with(Bucket=config.bucket, Key="probes/hosts/worker/latest.json")


def test_cli_emits_the_result_when_requested(
    tmp_path: Path,
    probe_config: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = tmp_path / "models.yml"
    registry.write_text("models: []", encoding="utf-8")
    monkeypatch.setattr(reachability, "read_lane", Mock(return_value=None))
    emit = Mock()
    monkeypatch.setattr(reachability, "emit", emit)
    assert (
        reachability.main(
            [
                "--registry",
                str(registry),
                "--probe-config",
                str(probe_config),
                "--emit-check-result",
            ]
        )
        == 1
    )
    emit.assert_called_once()
    assert emit.call_args.args[1] == "attention"


@pytest.mark.parametrize("failure", [None, OSError("transport unavailable"), ValueError("bad envelope")])
def test_check_envelope_reports_transport_failures_without_swallowing_schema_errors(
    probe_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: Exception | None,
) -> None:
    config = reachability.ProbeConfig.load(probe_config)
    publisher = Mock(side_effect=failure)
    monkeypatch.setattr(reachability.fleet_check_result, "emit_result", publisher)
    result = reachability.evaluate({}, {}, config)
    if isinstance(failure, ValueError):
        with pytest.raises(ValueError, match="bad envelope"):
            reachability.emit(result, "attention", "empty", config)
    else:
        reachability.emit(result, "attention", "empty", config)
        publisher.assert_called_once()
        assert ("REGISTRY_ACTIVE_REACHABILITY_ENVELOPE_FAILED" in caplog.text) == (failure is not None)
