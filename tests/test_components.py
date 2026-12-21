"""A component whose signal is undeclared, unwired or unwatched is refused before it is deployed."""

import json
from pathlib import Path

import pytest

from nousergon_lib import components

WRITER = "ExecStopPost=/opt/venv/bin/python -m nousergon_lib.unit_outcome"
ROWS = {
    "shop_worker": "origin: systemd:shop.service\ncadence_minutes: 2\nmetric: {name: shop_beat}\n"
    "alert: {alarm: shop/beat-alarm.json}",
    "shop_beat": "origin: systemd:shop-beat.service\nparent_component: shop_worker",
    "shop_deploy": "origin: systemd:shop-deploy.service\nalert: {alarm: shop/deploy-alarm.json}",
    "bench-blue": "origin: systemd:bench@blue.service\ncadence_minutes: 60\nalert: {none: retries by itself}",
    "blue": "origin: systemd:blue-live.service\nparent_component: bench-blue\ninstalled_by: bench-blue",
    "resize": "origin: aws:lambda:resize\ncadence_minutes: null\nalert: {none: the caller sees the error}",
}
UNITS = {
    "shop.service": "[Service]\nExecStart=/bin/shop",
    "shop-beat.service": "[Service]\nExecStart=/bin/beat",
    "shop-beat.timer": "[Timer]\nOnActiveSec=60",
    "shop-deploy.service": "[Service]\nExecStart=/bin/deploy",
    "shop-deploy.timer": "[Timer]\nOnActiveSec=300",
    "bench@.service": f"[Service]\nExecStart=/bin/bench %i\n{WRITER} bench-%i --namespace Example/Infra --cadence-minutes 60",
    "bench@.timer": "[Timer]\nUnit=bench@%i.service",
}


def alarm(metric: str, **change: object) -> str:
    return json.dumps(
        {
            "MetricName": metric,
            "Namespace": "Example/Infra",
            "Statistic": "Sum",
            "Period": 3600,
            "EvaluationPeriods": 2,
            "Threshold": 1,
            "ComparisonOperator": "LessThanThreshold",
            "TreatMissingData": "breaching",
            "ActionsEnabled": True,
            "AlarmActions": ["example-topic"],
            "AlarmDescription": "Restart the shop.",
            **change,
        }
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    files = {
        f"components/{name}.yaml": f"component_id: {name}\nowning_repo: shop\n{body}" for name, body in ROWS.items()
    }
    files |= {f"units/{name}": body for name, body in UNITS.items()}
    files |= {"shop/beat-alarm.json": alarm("shop_beat"), "shop/deploy-alarm.json": alarm("shop_deploy_ok")}
    for name, body in files.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(body)
    return tmp_path


def run(repo: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, list[str]]:
    units, rows = str(repo / "units"), str(repo / "components")
    code = components.main(["check", rows, "--units", units, "--alarms", str(repo), "--namespace", "Example/Infra"])
    return code, capsys.readouterr().err.splitlines()


def test_agreeing_rows_units_and_alarms_pass(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(repo, capsys) == (0, [])


@pytest.mark.parametrize(
    ("file", "old", "new", "said"),
    [
        # The row itself.
        ("components/shop_worker.yaml", "owning_repo: shop", "owning_repo: unknown", "'unknown' is not a declaration"),
        ("components/shop_worker.yaml", "owning_repo", "owner: x\nowning_repo", "owner: Extra inputs"),
        ("components/shop_worker.yaml", "component_id: shop_worker", "component_id: other", "belongs in other.yaml"),
        ("components/shop_worker.yaml", "shop.service", "shop.timer", "origin: String should match"),
        ("components/shop_worker.yaml", "cadence_minutes: 2\n", "", "cadence_minutes: missing"),
        ("components/shop_worker.yaml", "cadence_minutes: 2", "cadence_minutes: null", "missing-data alarm needs"),
        ("components/shop_deploy.yaml", "alert:", "cadence_minutes: 5\nalert:", "set by host_release.contract"),
        ("components/shop_beat.yaml", "shop_worker", "gone", "parent_component gone has no row"),
        ("components/shop_beat.yaml", "shop_worker", "blue", "blue is itself part of another"),
        ("components/bench-blue.yaml", "alert: {none: retries by itself}", "", "alert: missing"),
        ("components/bench-blue.yaml", "retries by itself}", "x, alarm: y}", "exactly one of"),
        ("components/resize.yaml", "aws:lambda:resize", "systemd:shop.service", "already declared by"),
        ("components/resize.yaml", "aws:lambda", "aws:events", "log_location: missing"),
        # Rows against rendered units.
        ("components/bench-blue.yaml", "bench@blue", "bench2@blue", "no rendered unit bench2@.service"),
        ("components/blue.yaml", "\ninstalled_by: bench-blue", "", "no rendered unit blue-live.service"),
        ("components/shop_beat.yaml", "parent", "installed_by: blue\nparent", "installed_by does not apply"),
        (
            "components/shop_worker.yaml",
            "metric: {name: shop_beat}\n",
            "",
            "metric shop_worker_ok: shop.service: no ExecStopPost=",
        ),
        ("units/bench@.service", "bench-%i", "bench-other", "metric bench-blue_ok: bench@.service: no ExecStopPost="),
        ("units/bench@.service", "minutes 60", "minutes 5", "says --cadence-minutes '5'"),
        ("units/bench@.timer", "bench@%i", "gone@%i", "starts gone@.service, which is not rendered"),
        ("units/shop.service", "[Service]", "[Service]\nStandardOutput=append:/var/log/shop", "not its journal"),
        # Rows against alarm files.
        ("components/shop_worker.yaml", "beat-alarm", "gone-alarm", "gone-alarm.json: no such"),
        ("components/shop_worker.yaml", "beat-alarm", "deploy-alarm", "beat-alarm.json: no component file names"),
        ("components/shop_worker.yaml", "beat-alarm", "deploy-alarm", "already pages for shop_deploy"),
        ("shop/beat-alarm.json", "shop_beat", "shop_ok", "MetricName: alarm 'shop_ok', contract 'shop_beat'"),
        ("shop/beat-alarm.json", "Restart the shop.", " ", "AlarmDescription is empty"),
        ("shop/beat-alarm.json", '"Threshold": 1', '"Threshold": 0', "a failed run's 0 does not fire it"),
    ],
)
def test_a_missing_or_wrong_signal_names_the_file_and_the_fault(
    repo: Path, capsys: pytest.CaptureFixture[str], file: str, old: str, new: str, said: str
) -> None:
    body = (repo / file).read_text()
    assert old in body
    (repo / file).write_text(body.replace(old, new, 1))
    code, problems = run(repo, capsys)
    assert code == 1
    assert any(said in line for line in problems), problems
    assert all(Path(line.split(": ")[0]).suffix in {".yaml", ".service", ".timer", ".json"} for line in problems)


def test_a_rendered_unit_with_no_component_file_is_refused(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / "units/stray.service").write_text("[Service]\nExecStart=/bin/stray")
    assert run(repo, capsys) == (1, ["stray.service: rendered, but no component file has origin systemd:stray.service"])


@pytest.mark.parametrize(("folder", "said"), [("components", "no component files"), ("units", "no rendered units")])
def test_an_empty_directory_never_passes(
    repo: Path, capsys: pytest.CaptureFixture[str], folder: str, said: str
) -> None:
    for path in (repo / folder).iterdir():
        path.unlink()
    code, problems = run(repo, capsys)
    assert code == 1 and any(said in line for line in problems)


def test_a_reader_gets_the_facts_a_row_leaves_to_their_own_home(repo: Path) -> None:
    rows = components.load(repo / "components")
    assert rows["shop_worker"].log_location == "journald:shop.service"
    assert rows["resize"].log_location == "cloudwatch-logs:/aws/lambda/resize"
    published = rows["shop_deploy"].signals("Example/Infra")
    assert published is not None and published["metric"]["name"] == "shop_deploy_ok"
