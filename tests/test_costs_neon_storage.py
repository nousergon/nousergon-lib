"""Billed storage and the hard quota as a line in the Neon check. Each test names the production failure it catches.
All names and figures are invented."""

from __future__ import annotations

from typing import Any

import pytest

from nousergon_lib.costs import neon
from tests.test_costs_neon import NOW, PERIOD, A, B, FakeNeon, FakeS3, config, healthy_history, run

GB = 1e9


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeNeon, FakeS3]:
    fake = FakeNeon()
    monkeypatch.setattr(neon, "request_with_retry", fake)
    return fake, FakeS3()


def _storage_period(**bytes_month: float) -> dict[str, Any]:
    metrics = [
        {"metric_name": "compute_unit_seconds", "value": 3600.0},
        {"metric_name": "public_network_transfer_bytes", "value": 1e9},
        *({"metric_name": name, "value": value} for name, value in bytes_month.items()),
    ]
    return {"period_start": PERIOD, "consumption": [{"metrics": metrics}]}


def test_storage_is_the_billed_byte_months_not_the_size_neon_reports_as_zero(world):
    """The incident: every database read 0.00 GB and ok, though one held about 3.5 GB."""
    fake, s3 = world
    healthy_history(s3)
    fake.projects[A]["synthetic_storage_size"] = 0
    # the month splits between the daily and the hourly query, and the fake answers each with this frame:
    # each query holds half of the 1.0 + 0.5 GB-months billed, and the two halves add up once
    fake.v2_periods[A] = [_storage_period(root_branch_bytes_month=0.5 * GB, instant_restore_bytes_month=0.25 * GB)]
    measured = run(world)
    assert measured[f"{A}:storage"].state == "ok"
    assert measured[f"{A}:storage"].detail.startswith(f"alpha ({A}): 1.50 of 5 GB-month")
    axis = s3.snapshot("latest")["projects"][A]["axes"]["storage"]
    assert (axis["used"], axis["unit"]) == (1.5, "GB-month")
    assert "GB-months billed this period" in measured[f"{A}:storage"].detail


def test_billed_storage_at_the_alert_level_is_attention(world):
    fake, s3 = world
    healthy_history(s3)
    fake.v2_periods[A] = [_storage_period(root_branch_bytes_month=1.0 * GB, child_branch_bytes_month=1.0 * GB)]
    assert run(world)[f"{A}:storage"].state == "attention"


def test_a_storage_of_zero_is_unknown_never_ok(world):
    fake, s3 = world
    healthy_history(s3)
    fake.projects[A]["synthetic_storage_size"] = 0
    measured = run(world)
    assert measured[f"{A}:storage"].state == "unknown"
    assert "synthetic_storage_size reads 0" in measured[f"{A}:storage"].detail


def test_billed_storage_of_zero_for_a_project_with_a_compute_is_unknown(world):
    fake, s3 = world
    healthy_history(s3)
    fake.v2_periods[A] = [_storage_period(root_branch_bytes_month=0.0)]
    assert run(world)[f"{A}:storage"].state == "unknown"


def test_billed_storage_of_zero_for_a_project_without_a_compute_is_unknown_too(world):
    fake, s3 = world
    healthy_history(s3)
    fake.endpoints[A] = []
    fake.v2_periods[A] = [_storage_period(root_branch_bytes_month=0.0)]
    measured = run(world)
    assert measured[f"{A}:storage"].state == "unknown"
    assert "storage" not in s3.snapshot("latest")["projects"][A]["axes"]


def test_compute_is_graded_against_a_hard_quota_below_its_line(world):
    """A project Neon stops at its quota must warn before the quota, not before a line it never reaches."""
    fake, s3 = world
    healthy_history(s3)
    quota = 81509  # 22.6 CU-h
    fake.projects[A]["settings"] = {"quota": {"compute_time_seconds": quota}}
    cfg = config()
    spec = cfg.projects[A].model_copy(update={"quota_compute_time_seconds": quota})
    cfg = cfg.model_copy(update={"projects": {**cfg.projects, A: spec}})
    fake.v2[A] = (19.0 * 3600, 1e9)  # 19 CU-h: 19% of the line, 84% of the quota
    measured = run(world, cfg)
    assert measured[f"{A}:compute"].state == "attention"
    assert "of 22.6414 CU-h" in measured[f"{A}:compute"].detail
    assert measured[f"{B}:compute"].state == "ok"


def test_an_alert_only_project_keeps_its_line() -> None:
    spec = config().projects[B]
    assert neon.lines_of(spec, NOW)["compute"] == spec.compute_cu_hours
