"""Failure contracts for the shared cadence, port and reachability checks."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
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
