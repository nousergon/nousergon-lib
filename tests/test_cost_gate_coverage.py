"""Tests for `nousergon_lib.cost_gate.coverage`, one per failure it prevents.

Every test calls `measure` with a fake `get`: a dict from API path to its answer, where a
missing path returns `None` and a value of `Exception` raises it. No test reaches the network.
"""

from __future__ import annotations

import base64
from datetime import date, datetime, timezone
from typing import Any

from nousergon_lib.cost_gate.coverage import Config, Exemption, measure

NOW = datetime(2026, 5, 20, 12, 0, tzinfo=timezone.utc)
RUN_ID = "test-run"


def _config(**overrides: Any) -> Config:
    base: dict[str, Any] = {
        "check_id": "cost-gate-coverage",
        "checks_bucket": "example-checks",
        "cadence_minutes": 1440,
        "grace_minutes": 120,
        "org": "example-org",
        "exempt": {},
    }
    base.update(overrides)
    return Config.model_validate(base)


def _repo(name: str, *, archived: bool = False) -> dict[str, object]:
    return {"full_name": name, "archived": archived}


def _workflow_file(content: str) -> dict[str, object]:
    return {
        "type": "file",
        "name": "gate.yml",
        "path": ".github/workflows/gate.yml",
        "content": base64.b64encode(content.encode()).decode(),
    }


def _folder(content: str) -> list[dict[str, object]]:
    return [_workflow_file(content)]


def _get(mapping: dict[str, object]):
    def get(path: str) -> object | None:
        value = mapping.get(path)
        if isinstance(value, Exception):
            raise value
        return value

    return get


def _paths(name: str, content: str) -> dict[str, object]:
    return {
        f"/repos/{name}/contents/.github/workflows": _folder(content),
        f"/repos/{name}/contents/.github/workflows/gate.yml": _workflow_file(content),
    }


def _states(measurements: list[Any]) -> dict[str, Any]:
    return {m.key: m for m in measurements}


PULL_REQUEST_GATE = """\
on: pull_request
jobs:
  gate:
    runs-on: ubuntu-latest
    steps:
      - run: nousergon-cost-gate --base origin/main --head HEAD
"""


def test_a_gate_step_run_warn_only_is_not_covered() -> None:
    warn_only = """\
on: pull_request
jobs:
  gate:
    runs-on: ubuntu-latest
    steps:
      - run: nousergon-cost-gate --warn-only
"""
    commented = """\
on: pull_request
jobs:
  gate:
    runs-on: ubuntu-latest
    steps:
      - run: |
          # nousergon-cost-gate --warn-only is not used here
          nousergon-cost-gate --base origin/main
"""
    other_step = """\
on: pull_request
jobs:
  gate:
    runs-on: ubuntu-latest
    steps:
      - run: ruff check --warn-only .
      - run: nousergon-cost-gate --base origin/main
"""
    repos = [
        _repo("example-org/warn"),
        _repo("example-org/commented"),
        _repo("example-org/other"),
    ]
    mapping: dict[str, object] = {}
    mapping.update(_paths("example-org/warn", warn_only))
    mapping.update(_paths("example-org/commented", commented))
    mapping.update(_paths("example-org/other", other_step))
    states = _states(measure(_config(), repos, _get(mapping), NOW, RUN_ID))
    assert states["repos"].state == "attention"
    assert states["repos"].detail == "example-org/warn: warn-only"


def test_a_gate_only_in_a_push_workflow_is_not_covered() -> None:
    push_only = PULL_REQUEST_GATE.replace("on: pull_request", "on: push")
    repos = [_repo("example-org/push-only")]
    states = _states(
        measure(_config(), repos, _get(_paths("example-org/push-only", push_only)), NOW, RUN_ID)
    )
    assert states["repos"].state == "attention"
    assert states["repos"].detail == (
        "example-org/push-only: no pull_request or merge_group trigger"
    )


def test_the_composite_action_caller_counts_as_covered() -> None:
    caller = """\
on: pull_request
jobs:
  gate:
    runs-on: ubuntu-latest
    steps:
      - uses: ./.github/actions/pre-merge-cost
"""
    repos = [_repo("example-org/caller")]
    states = _states(
        measure(_config(), repos, _get(_paths("example-org/caller", caller)), NOW, RUN_ID)
    )
    assert states["repos"].state == "ok"
    assert states["repos"].detail == "1 repositories run a blocking gate"


def test_an_unreadable_workflow_folder_is_unknown() -> None:
    repos = [_repo("example-org/broken"), _repo("example-org/empty")]
    mapping: dict[str, object] = {
        "/repos/example-org/broken/contents/.github/workflows": RuntimeError("boom"),
        "/repos/example-org/empty/contents/.github/workflows": None,
    }
    states = _states(measure(_config(), repos, _get(mapping), NOW, RUN_ID))
    assert states["repos"].state == "unknown"
    assert "example-org/broken" in states["repos"].detail
    assert "example-org/empty: no workflows" in states["repos"].detail


def test_a_passed_reexam_is_attention() -> None:
    config = _config(
        exempt={
            "example-org/legacy": Exemption(reason="adopting", reexam=date(2026, 5, 1)),
        }
    )
    repos = [_repo("example-org/legacy")]
    mapping: dict[str, object] = {
        "/repos/example-org/legacy/contents/.github/workflows": None,
    }
    states = _states(measure(config, repos, _get(mapping), NOW, RUN_ID))
    assert states["exemptions"].state == "attention"
    assert "example-org/legacy" in states["exemptions"].detail
    # The stale exemption still excuses the uncovered repository from `repos`.
    assert states["repos"].state == "ok"


def test_an_exempt_repository_that_now_runs_a_blocking_gate_is_attention() -> None:
    config = _config(
        exempt={
            "example-org/adopted": Exemption(reason="adopting", reexam=date(2099, 1, 1)),
        }
    )
    repos = [_repo("example-org/adopted")]
    states = _states(
        measure(
            config, repos, _get(_paths("example-org/adopted", PULL_REQUEST_GATE)), NOW, RUN_ID
        )
    )
    assert states["exemptions"].state == "attention"
    assert "example-org/adopted" in states["exemptions"].detail
    assert states["repos"].state == "ok"
