"""Coverage must not report a missing or unreadable pre-merge control as healthy."""

import base64
import json
from datetime import date, datetime, timedelta, timezone
from urllib.error import HTTPError

import pytest

from nousergon_lib.cost_gate import cli, coverage

NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)
NAME = "example-org/widgets"
FOLDER = f"/repos/{NAME}/contents/.github/workflows"
CONFIG = {"check_id": "example-coverage", "checks_bucket": "example-checks", "cadence_minutes": 1440,
          "grace_minutes": 60, "org": "example-org"}


def workflow(body="run: nousergon-cost-gate", event="pull_request"):
    return f"on: {event}\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - {body}\n"


def answers(*texts):
    result = {FOLDER: []}
    for i, text in enumerate(texts):
        path = f".github/workflows/gate-{i}.yml"
        result[FOLDER].append({"type": "file", "name": f"gate-{i}.yml", "path": path})
        result[f"/repos/{NAME}/contents/{path}"] = {"content": base64.b64encode(text.encode()).decode()}
    return result


def measuring(data, *, exempt=None, repos=None):
    def get(path):
        value = data.get(path)
        if isinstance(value, Exception):
            raise value
        return value

    config = coverage.CoverageConfig.model_validate({**CONFIG, "exempt": exempt or {}})
    return {m.key: m for m in coverage.measure(
        config, repos if repos is not None else [{"full_name": NAME, "archived": False}], get, NOW, "example-run",
    )}


def test_a_gate_step_run_warn_only_is_not_covered():
    result = measuring(answers(workflow("run: nousergon-cost-gate --warn-only")))
    assert result["repos"].state == "attention"
    assert result["repos"].detail == f"{NAME}: warn-only"
    for body in ("run: |\n          # --warn-only\n          nousergon-cost-gate",
                 "run: nousergon-cost-gate\n      - run: lint --warn-only"):
        assert measuring(answers(workflow(body)))["repos"].state == "ok"


def test_a_gate_only_in_a_push_workflow_is_not_covered():
    result = measuring(answers(workflow(event="push")))["repos"]
    assert result.state == "attention"
    assert result.detail == f"{NAME}: no pull_request or merge_group trigger"
    for event in ("merge_group", "[push, pull_request]", "{merge_group: {}}"):
        assert measuring(answers(workflow(event=event)))["repos"].state == "ok"


def test_the_composite_action_caller_counts_as_covered():
    result = measuring(answers(workflow("uses: ./.github/actions/pre-merge-cost")))["repos"]
    assert result.state == "ok"
    assert result.detail == "1 repositories run a blocking gate"
    assert result.observed_at == result.final_at == NOW
    assert result.max_age == timedelta(hours=1)


def test_an_unreadable_workflow_folder_is_unknown(capsys):
    other = "example-org/other"
    result = measuring({FOLDER: RuntimeError("secret-error")},
                       repos=[{"full_name": NAME, "archived": False}, {"full_name": other, "archived": False}])
    assert result["repos"].state == "unknown"
    assert f"{NAME}: unreadable" in result["repos"].detail
    assert f"{other}: no workflows" in result["repos"].detail
    assert "secret-error" not in capsys.readouterr().out
    missing = measuring({})["repos"]
    assert missing.state == "attention"
    assert missing.detail == f"{NAME}: no workflows"
    assert measuring({FOLDER: {}})["repos"].state == "unknown"


def test_a_passed_reexam_is_attention():
    result = measuring({}, exempt={NAME: {"reason": "migration", "reexam": date(2026, 12, 19)}})
    assert result["exemptions"].state == "attention"
    assert result["exemptions"].detail == f"{NAME}: reexam has passed"
    assert result["repos"].state == "attention"
    assert measuring(answers(workflow()), exempt={
        NAME: {"reason": "migration", "reexam": NOW.date()}})["exemptions"].state == "ok"


def test_an_exempt_repository_that_now_runs_a_blocking_gate_is_attention():
    result = measuring(answers(workflow()), exempt={NAME: {"reason": "migration", "reexam": NOW.date()}})
    assert result["exemptions"].state == "attention"
    assert result["exemptions"].detail == f"{NAME}: now runs a blocking gate; remove exemption"


@pytest.mark.parametrize("repos", [[], [{"full_name": NAME, "archived": True}]])
def test_missing_or_archived_exemptions_are_not_silently_kept(repos):
    result = measuring({}, repos=repos, exempt={NAME: {"reason": "migration", "reexam": NOW.date()}})
    assert result["repos"].state == "ok"
    assert result["exemptions"].state == "attention"
    assert "missing from organization or archived" in result["exemptions"].detail


def test_bad_yaml_cannot_be_hidden_by_another_blocking_workflow():
    assert measuring(answers(workflow(), "jobs: ["))["repos"].state == "unknown"
    assert measuring(answers(workflow("run: echo hello")))["repos"].detail == f"{NAME}: no cost gate step"


@pytest.mark.parametrize("body", [
    "uses: example-org/tools/.github/workflows/cost-gate.yml@main\n        with:\n          warn-only: true",
    "run: python -m nousergon_lib.cost_gate --warn-only",
    "run: python scripts/check_diff_cost.py --warn-only",
])
def test_supported_invocations_do_not_hide_warning_posture(body):
    assert measuring(answers(workflow(body)))["repos"].detail == f"{NAME}: warn-only"


@pytest.mark.parametrize("extra", [
    "exempt:\n  example-org/widgets:\n    reason: migration\n    reexam: '2026-12-20'\n",
    "secret-field: secret-value\n",
    "cadence_minutes: 2\n",
])
def test_config_refusal_never_echoes_values(tmp_path, capsys, extra):
    path = tmp_path / "coverage.yaml"
    path.write_text("check_id: example\nchecks_bucket: example-checks\ncadence_minutes: 1\n"
                    "grace_minutes: 1\norg: example-org\n" + extra)
    assert coverage.main(["--config", str(path)]) == 1
    refusal = json.loads(capsys.readouterr().out)
    assert refusal["step"] == "config"
    assert "secret-field" not in refusal["error"]
    assert "secret-value" not in refusal["error"]
    assert "2026-12-20" not in refusal["error"]


def test_console_dispatch_preserves_check_options(monkeypatch):
    seen = []
    monkeypatch.setattr(coverage, "main", lambda argv: seen.append(argv) or 3)
    assert cli.main(["coverage", "--config", "example.yaml", "--publish"]) == 3
    monkeypatch.setattr("sys.argv", ["nousergon-cost-gate", "coverage", "--config", "example.yaml"])
    assert cli.main() == 3
    assert seen == [["--config", "example.yaml", "--publish"], ["--config", "example.yaml"]]


def test_list_failure_is_owned_by_run_check(tmp_path, monkeypatch, capsys):
    path = tmp_path / "coverage.yaml"
    path.write_text("check_id: example\nchecks_bucket: example-checks\ncadence_minutes: 1\n"
                    "grace_minutes: 1\norg: example-org\n")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    seen = []

    def run_check(check_id, measure, **kwargs):
        seen.append((check_id, kwargs))
        with pytest.raises(KeyError):
            measure()
        return 1

    monkeypatch.setattr(coverage, "run_check", run_check)
    assert coverage.main(["--config", str(path), "--publish"]) == 1
    assert seen[0][1] == {"label": "Cost gate coverage", "expected": ("repos", "exemptions"),
                          "bucket": "example-checks", "cadence_minutes": 1, "grace_minutes": 1, "publish": True}
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["step"] for line in logs] == ["config", "list"]
    assert all(line["component"] == "example" and line["run_id"] for line in logs)


def test_reader_only_treats_http_404_as_absent(monkeypatch):
    status = [404]

    def fail(*args, **kwargs):
        assert kwargs == {"absent_ok": True}
        raise HTTPError("https://example.invalid", status[0], "example failure", None, None)

    monkeypatch.setattr(coverage.github_http, "safe_urlopen", fail)
    assert coverage._reader("example-token")("/repos/example-org/widgets/contents/.github/workflows") is None
    status[0] = 403
    with pytest.raises(HTTPError):
        coverage._reader("example-token")("/repos/example-org/widgets/contents/.github/workflows")
