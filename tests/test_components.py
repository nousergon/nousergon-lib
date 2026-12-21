"""A component whose signals would not work once deployed is refused before it is deployed."""

import json
from pathlib import Path

import pytest

from nousergon_lib import components

WRITER = "ExecStopPost=-/opt/venv/bin/python -I -m nousergon_lib.unit_outcome"
FLAGS = "--namespace Example/Infra --region eu-west-1 --bucket example-bucket"
ROWS = {
    "shop_worker": "origin: systemd:shop.service\ncadence_minutes: 2\nmetric: {name: shop_beat}\n"
    "alert: {alarm: shop/beat-alarm.json}",
    "shop_beat": "origin: systemd:shop-beat.service\nparent_component: shop_worker",
    "shop_deploy": "origin: systemd:shop-deploy.service\nalert: {alarm: shop/deploy-alarm.json}",
    "nightly": "origin: systemd:nightly.service\ncadence_minutes: 1500\nalert: {alarm: shop/nightly-alarm.json}",
    "bench-blue": "origin: systemd:bench@blue.service\ncadence_minutes: 60\nalert: {none: retries by itself}",
    "blue": "origin: systemd:blue-live.service\nparent_component: bench-blue\ninstalled_by: bench-blue",
}
UNITS = {
    "shop.service": "[Service]\nExecStart=/bin/shop",
    "shop-beat.service": "[Service]\nExecStart=/bin/beat",
    "shop-beat.timer": "[Timer]\nOnActiveSec=60",
    "shop-deploy.service": "[Service]\nExecStart=/bin/deploy",
    "shop-deploy.timer": "[Timer]\nOnActiveSec=300",
    "nightly.service": f"[Service]\nType=oneshot\nExecStart=/bin/x\n{WRITER} nightly {FLAGS} --cadence-minutes 1500",
    "nightly.timer": "[Timer]\nOnCalendar=daily",
    "bench@.service": f"[Service]\nType=oneshot\nExecStart=/bin/x %i\n{WRITER} bench-%i {FLAGS} --cadence-minutes 60",
    "bench@.timer": "[Timer]\nUnit=bench@%i.service",
}
WORKER, NIGHTLY, BENCH = "components/shop_worker.yaml", "components/nightly.yaml", "components/bench-blue.yaml"
BEAT_ALARM, NIGHTLY_ALARM = "shop/beat-alarm.json", "shop/nightly-alarm.json"


def alarm(metric: str, statistic: str = "Sum", period: int = 3600, periods: int = 2) -> str:
    return json.dumps(
        {
            "AlarmName": f"{metric}-missing",
            "AlarmDescription": "Restart the shop.",
            "MetricName": metric,
            "Namespace": "Example/Infra",
            "Statistic": statistic,
            "Period": period,
            "EvaluationPeriods": periods,
            "Threshold": 1,
            "ComparisonOperator": "LessThanThreshold",
            "TreatMissingData": "breaching",
            "ActionsEnabled": True,
            "AlarmActions": ["example-topic"],
        }
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    files = {f"components/{name}.yaml": f"component_id: {name}\nowning_repo: shop\n{row}" for name, row in ROWS.items()}
    files |= {f"units/{name}": body for name, body in UNITS.items()}
    files |= {BEAT_ALARM: alarm("shop_beat"), "shop/deploy-alarm.json": alarm("shop_deploy_ok")}
    files[NIGHTLY_ALARM] = alarm("nightly_ok", "Minimum", 93600, 1)
    for name, body in files.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(body)
    return tmp_path


def run(repo: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, list[str]]:
    units, rows = str(repo / "units"), str(repo / "components")
    target = ["--namespace", "Example/Infra", "--bucket", "example-bucket"]
    code = components.main(["check", rows, "--units", units, "--alarms", str(repo), *target])
    return code, capsys.readouterr().err.splitlines()


def test_agreeing_rows_units_and_alarms_pass(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(repo, capsys) == (0, [])


@pytest.mark.parametrize(
    ("file", "old", "new", "said"),
    [
        # The row itself.
        (WORKER, "owning_repo: shop", "owning_repo: unknown", "'unknown' is not a declaration"),
        (WORKER, "owning_repo", "log_location: journald:other\nowning_repo", "log_location: Extra inputs"),
        (WORKER, "component_id: shop_worker", "component_id: other", "belongs in other.yaml"),
        (WORKER, "shop.service", "shop.timer", "origin: String should match"),
        (WORKER, "cadence_minutes: 2\n", "", "cadence_minutes: missing"),
        (WORKER, "cadence_minutes: 2", "cadence_minutes: null", "missing-data alarm needs"),
        (WORKER, "{alarm: shop/beat-alarm.json}", "{none: it is quiet}", "only an alarm can show"),
        ("components/shop_deploy.yaml", "alert:", "cadence_minutes: 5\nalert:", "set by host_release.contract"),
        ("components/shop_beat.yaml", "parent", "cadence_minutes: 5\nparent", "part of shop_worker"),
        ("components/shop_beat.yaml", "shop_worker", "gone", "parent_component gone has no row"),
        ("components/shop_beat.yaml", "shop_worker", "blue", "blue is itself part of another"),
        (BENCH, "alert: {none: retries by itself}", "", "alert: missing"),
        (BENCH, "retries by itself}", "x, alarm: y}", "exactly one of"),
        (BENCH, "cadence", "installed_by: nightly\ncadence", "no rendered unit shows its outcome"),
        (NIGHTLY, "nightly.service", "shop.service", "already declared by"),
        # Rows against rendered units.
        (BENCH, "bench@blue", "bench2@blue", "no rendered unit bench2@.service"),
        (BENCH, "cadence_minutes: 60", "cadence_minutes: null", "a timer starts bench@.service"),
        (WORKER, "metric: {name: shop_beat}\n", "", "only a plain Type=oneshot run"),
        ("components/blue.yaml", "\ninstalled_by: bench-blue", "", "no rendered unit blue-live.service"),
        ("components/shop_beat.yaml", "parent", "installed_by: nightly\nparent", "installed_by does not apply"),
        ("units/bench@.service", "bench-%i", "bench-other", "component 'bench-other', not 'bench-blue'"),
        ("units/bench@.service", "minutes 60", "minutes 5", "--cadence-minutes 5, not 60"),
        ("units/bench@.service", "example-bucket", "other-bucket", "--bucket other-bucket, not example-bucket"),
        ("units/bench@.service", "/opt/venv/bin/python", "/bin/echo", "does not run `python -m"),
        ("units/bench@.service", "ExecStopPost=", "ExecStopPost=/bin/rm \\\nExecStopPost=", "does not run `python -m"),
        ("units/bench@.service", "minutes 60", "minutes 60\nExecStopPost=", "0 ExecStopPost= lines run"),
        ("units/bench@.service", "oneshot", "oneshot\nRemainAfterExit=yes", "only a plain Type=oneshot run"),
        ("units/bench@.timer", "bench@%i", "gone@%i", "starts gone@.service, which is not rendered"),
        ("units/shop.service", "/bin/shop", "/bin/shop\nExecStart=", "it has no ExecStart="),
        ("units/shop.service", "[Service]", "[Service]\nStandardOutput=append:/var/log/x", "not in journald:shop"),
        ("units/shop.service", "[Service]", "[Service]\nStandardOutput=inherit", "not in journald:shop"),
        ("units/shop.service", "[Service]", "[Service]\nStandardError=null", "not in journald:shop"),
        ("units/shop.service", "[Service]", "[Service]\nLogNamespace=shop", "not in journald:shop"),
        # Rows against alarm files.
        (WORKER, "beat-alarm", "gone-alarm", "gone-alarm.json: no such"),
        (WORKER, "beat-alarm", "deploy-alarm", "beat-alarm.json: no component file names"),
        (WORKER, "beat-alarm", "deploy-alarm", "already pages for shop_deploy"),
        (BEAT_ALARM, '"shop_beat"', '"shop_ok"', "MetricName: alarm 'shop_ok', contract 'shop_beat'"),
        (BEAT_ALARM, "shop_beat-missing", "shop_deploy_ok-missing", "one would overwrite the other"),
        (BEAT_ALARM, "Restart the shop.", " ", "AlarmDescription: Value error"),
        (BEAT_ALARM, '"Threshold": 1', '"Threshold": 0', "Threshold: Input should be greater than 0"),
        (BEAT_ALARM, '"Threshold": 1', '"Threshold": 2', "Threshold: Input should be less than"),
        (BEAT_ALARM, "LessThanThreshold", "GreaterThanThreshold", "ComparisonOperator: Input should be"),
        (BEAT_ALARM, '"Sum"', '"Minimum"', "use Sum with every period breaching"),
        (BEAT_ALARM, "{", '{"DatapointsToAlarm": 1, ', "use Sum with every period breaching"),
        (BEAT_ALARM, "{", '{"Dimensions": [{"Name": "a", "Value": "b"}], ', "Dimensions: List should"),
        (BEAT_ALARM, "{", '{"Unit": "Seconds", ', "Unit: Input should be"),
        (BEAT_ALARM, "{", '{"Metrics": [], ', "Metrics: Extra inputs"),
        (NIGHTLY_ALARM, '"Minimum"', '"Maximum"', "Statistic: Input should be"),
        (NIGHTLY_ALARM, '"Minimum"', '"Sum"', "one failed run must fire it"),
        (NIGHTLY_ALARM, '"EvaluationPeriods": 1', '"EvaluationPeriods": 2', "one failed run must fire it"),
        (NIGHTLY_ALARM, "93600", "86400", "a healthy run would page"),
    ],
)
def test_a_signal_that_would_not_work_names_the_file_and_the_fault(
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


def test_installers_that_only_name_each_other_are_refused(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for name, other in (("ping", "pong"), ("pong", "ping")):
        row = f"component_id: {name}\nowning_repo: shop\norigin: systemd:{name}.service\n"
        (repo / f"components/{name}.yaml").write_text(f"{row}parent_component: nightly\ninstalled_by: {other}")
    code, problems = run(repo, capsys)
    assert code == 1
    assert problems == [
        "ping.yaml: installed_by pong, which has no rendered unit itself",
        "pong.yaml: installed_by ping, which has no rendered unit itself",
    ]


def test_a_drop_in_is_refused_because_it_could_undo_a_checked_setting(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "units/bench@blue.service.d").mkdir()
    (repo / "units/bench@blue.service.d/10-quiet.conf").write_text("[Service]\nExecStopPost=")
    code, problems = run(repo, capsys)
    assert code == 1 and any("drop-ins are not read" in line for line in problems)


@pytest.mark.parametrize(("folder", "said"), [("components", "no component files"), ("units", "no rendered units")])
def test_an_empty_directory_never_passes(
    repo: Path, capsys: pytest.CaptureFixture[str], folder: str, said: str
) -> None:
    for path in (repo / folder).iterdir():
        path.unlink()
    code, problems = run(repo, capsys)
    assert code == 1 and any(said in line for line in problems)


def test_a_reader_gets_the_identities_a_row_does_not_state(repo: Path) -> None:
    rows = components.load(repo / "components")
    assert rows["nightly"].log_location == "journald:nightly.service"
    published = rows["nightly"].signals("Example/Infra", "example-bucket")
    assert published is not None and published["metric"]["name"] == "nightly_ok"
    assert published["envelope"].startswith("s3://example-bucket/")
