"""Which live repositories run a blocking pre-merge cost gate (`cost_gate.coverage`).

Each test is named for the failure it prevents. No network: `measure` takes an
injected `get`, a dict from API path to the answer, where a missing path answers
`None` and a value of `Exception` raises it.
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from datetime import date, datetime, timezone

from nousergon_lib.cost_gate.coverage import CoverageConfig, Measurement, measure

NOW = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
ORG = "example-org"


def config(**exempt: dict) -> CoverageConfig:
    return CoverageConfig.model_validate({
        "check_id": "cost-gate-coverage",
        "checks_bucket": "example-checks",
        "cadence_minutes": 1440,
        "grace_minutes": 60,
        "org": ORG,
        "exempt": exempt,
    })


def repo(name: str, archived: bool = False) -> dict:
    return {"full_name": f"{ORG}/{name}", "archived": archived}


def folder(*names: str) -> list[dict]:
    return [
        {"type": "file", "name": n, "path": f".github/workflows/{n}"}
        for n in names
    ]


def files(name: str, *names: str, contents: dict[str, str]) -> dict:
    """The API answers for one repository's folder and its files."""
    out: dict = {f"/repos/{ORG}/{name}/contents/.github/workflows": folder(*names)}
    for n in names:
        out[f"/repos/{ORG}/{name}/contents/.github/workflows/{n}"] = {
            "content": base64.b64encode(contents[n].encode()).decode(),
        }
    return out


def getter(answers: dict) -> Callable[[str], object | None]:
    def get(path: str) -> object | None:
        value = answers.get(path)
        if isinstance(value, Exception):
            raise value
        return value
    return get


def states(config_: CoverageConfig, repos: list[dict], answers: dict) -> dict[str, Measurement]:
    return {m.key: m for m in measure(config_, repos, getter(answers), NOW, "run-1")}


PULL_REQUEST_GATE = """
on: pull_request
jobs:
  cost:
    runs-on: ubuntu-latest
    steps:
      - run: nousergon-cost-gate --base origin/main
"""

#: A `--warn-only` in a comment line of the gate step is not an argument.
_COMMENTED_WARN_ONLY = """
on: pull_request
jobs:
  cost:
    runs-on: ubuntu-latest
    steps:
      - run: |
          # nousergon-cost-gate --warn-only is how this repo started
          nousergon-cost-gate --base origin/main
"""

#: Another step's own `--warn-only` must not downgrade the gate step.
_OTHER_STEP_WARN_ONLY = """
on: pull_request
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: nousergon-cost-gate --base origin/main
      - run: ruff check --warn-only .
"""

WARN_ONLY_GATE = """
on: pull_request
jobs:
  cost:
    runs-on: ubuntu-latest
    steps:
      - run: nousergon-cost-gate --base origin/main --warn-only
"""

WORKFLOWS = {
    "warn-only.yml": WARN_ONLY_GATE,
    "commented.yml": _COMMENTED_WARN_ONLY,
    "other.yml": _OTHER_STEP_WARN_ONLY,
}


def test_a_gate_step_run_warn_only_is_not_covered():
    # One repository whose only gate is warn-only.
    m = states(config(), [repo("only-warn")], files("only-warn", "warn-only.yml", contents=WORKFLOWS))
    assert m["repos"].state == "attention"
    assert "warn-only" in m["repos"].detail

    # A `--warn-only` in a comment line of the gate step, or only in another step,
    # is still a blocking gate: each repository is covered on its own.
    for name in ("commented", "other"):
        source = WORKFLOWS[f"{name}.yml"]
        only = files(name, f"{name}.yml", contents={f"{name}.yml": source})
        assert states(config(), [repo(name)], only)["repos"].state == "ok"


def test_a_gate_only_in_a_push_workflow_is_not_covered():
    push_only = """
on: push
jobs:
  cost:
    runs-on: ubuntu-latest
    steps:
      - run: nousergon-cost-gate --base origin/main
"""
    answers = files("a", "gate.yml", contents={"gate.yml": push_only})
    m = states(config(), [repo("a")], answers)
    assert m["repos"].state == "attention"
    assert "no pull_request or merge_group trigger" in m["repos"].detail


def test_the_composite_action_caller_counts_as_covered():
    caller = """
on: pull_request
jobs:
  cost:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: ./.github/actions/pre-merge-cost
"""
    answers = files("a", "gate.yml", contents={"gate.yml": caller})
    m = states(config(), [repo("a")], answers)
    assert m["repos"].state == "ok"
    assert "1 repositories run a blocking gate" in m["repos"].detail


def test_an_unreadable_workflow_folder_is_unknown():
    answers = {
        f"/repos/{ORG}/bad/contents/.github/workflows": OSError("boom"),
        f"/repos/{ORG}/none/contents/.github/workflows": None,
    }
    m = states(config(), [repo("bad"), repo("none")], answers)
    assert m["repos"].state == "unknown"
    assert f"{ORG}/bad" in m["repos"].detail
    # A `None` folder is a measured "no workflows", named in the same detail.
    assert f"{ORG}/none: no workflows" in m["repos"].detail


def test_a_passed_reexam_is_attention():
    m = states(
        config(**{"example-org/widgets": {"reason": "not yet adopted", "reexam": date(2026, 4, 1)}}),
        [repo("widgets")],
        {},
    )
    assert m["exemptions"].state == "attention"
    assert f"{ORG}/widgets" in m["exemptions"].detail
    # An exemption with a future reexam still holds, and its repo is not graded.
    m = states(
        config(**{"example-org/widgets": {"reason": "not yet adopted", "reexam": date(2026, 6, 1)}}),
        [repo("widgets")],
        {},
    )
    assert m["exemptions"].state == "ok"
    assert m["repos"].state == "ok"


def test_an_exempt_repository_that_now_runs_a_blocking_gate_is_attention():
    answers = files("widgets", "gate.yml", contents={"gate.yml": PULL_REQUEST_GATE})
    m = states(
        config(**{"example-org/widgets": {"reason": "not yet adopted", "reexam": date(2026, 6, 1)}}),
        [repo("widgets")],
        answers,
    )
    assert m["exemptions"].state == "attention"
    assert m["exemptions"].detail.count(f"{ORG}/widgets") == 1
    assert "remove the exemption" in m["exemptions"].detail
