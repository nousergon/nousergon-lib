"""Each test is one way a broken host could read as healthy, or a healthy one could page."""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from nousergon_lib import host_health
from nousergon_lib.host_release import CommandFailed

NOW = datetime(2030, 1, 8, 12, 2, tzinfo=timezone.utc)  # inside the hourly write window
WIRED = (
    "{ path=/opt/py ; argv[]=/opt/py -m nousergon_lib.unit_outcome job ; ignore_errors=yes ; start_time=[n/a] ; pid=0 }"
)
SERVICE = {"LoadState": "loaded", "ActiveState": "inactive", "SubState": "dead", "Result": "success", "Type": "oneshot"}
TIMER = {
    "LoadState": "loaded",
    "ActiveState": "active",
    "SubState": "waiting",
    "UnitFileState": "enabled",
    "Unit": "job.service",
    "NextElapseUSecRealtime": "Tue 2030-01-08 13:00:00 UTC",
    "NextElapseUSecMonotonic": "0",
    "LastTriggerUSec": "Tue 2030-01-08 11:00:00 UTC",
}


class Host:
    """A host as `systemctl show` and `openssl x509` print it."""

    def __init__(self, tmp_path: Path) -> None:
        self.dir = tmp_path / "units"
        self.dir.mkdir()
        self.units: dict[str, dict[str, str]] = {}
        self.cert_end = "Mar  1 12:00:00 2030 GMT"
        self.down = False
        self.add("job.service", SERVICE)
        self.add("job.timer", TIMER, "[Unit]\nX-DeadManStaleness=1h 30min\n")
        self.config = host_health.Config(
            check_id="example_host",
            label="Example host",
            cadence_minutes=10,
            region="eu-west-1",
            metric_namespace="Example/Host",
            database_url_parameter="example",
            table="example_runs",
            state_dir=tmp_path,
            unit_dir=self.dir,
            certificates=(Path("/example.pem"),),
            legacy_prefixes=("/srv/old",),
        )

    def add(self, unit: str, props: dict[str, str], text: str = "[Unit]\n") -> None:
        (self.dir / unit).write_text(text)
        self.units[unit] = {"Id": unit, "FragmentPath": str(self.dir / unit), "DropInPaths": "", **props}

    def run(self, argv: Any) -> str:
        if argv[0] == "openssl":
            return f"notAfter={self.cert_end}"
        if self.down:
            raise CommandFailed("systemctl", 1, "")
        return "\n\n".join("\n".join(f"{k}={v}" for k, v in props.items()) for props in self.units.values())

    def check(self) -> host_health.Checker:
        checker = host_health.Checker(self.config, run=self.run, now=NOW)
        checker.collect()
        return checker


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


def test_a_healthy_host_has_no_findings(host: Host) -> None:
    checker = host.check()
    assert (checker.status(), checker.findings) == ("ok", {})


@pytest.mark.parametrize(
    ("unit", "change", "key", "said"),
    [
        ("job.timer", {"LastTriggerUSec": "Tue 2030-01-08 10:31:00 UTC"}, "timer/job.service", "late: last fired"),
        (
            "job.timer",
            {"LastTriggerUSec": "", "ActiveEnterTimestamp": "Mon 2030-01-07 12:00:00 UTC"},
            "timer/job.service",
            "late: last fired or armed",
        ),
        ("job.timer", {"ActiveState": "inactive"}, "timer/job.service", "it will not fire"),
        ("job.timer", {"NextElapseUSecRealtime": ""}, "timer/job.service", "never fire again"),
        ("job.service", {"LoadState": "not-found"}, "timer/job.service", "cannot start"),
        ("job.service", {"Result": "timeout"}, "timer/job.service", "result=timeout"),
        (
            "job.service",
            {"Type": "simple", "UnitFileState": "enabled", "LoadState": "bad-setting"},
            "timer/job.service",
            "cannot start",
        ),
        ("web.service", {"ActiveState": "inactive"}, "service/web.service", "long-running service is inactive"),
        (
            "web.service",
            {"ActiveState": "failed", "Result": "exit-code", "ExecStopPost": WIRED},
            "service/web.service",
            "long-running service is failed",
        ),
        ("job.timer", {"Unit": "gone.service"}, "unknown/job.timer", "ValueError"),
        ("job.timer", {"LastTriggerUSec": "yesterday"}, "unknown/job.timer", "ValueError"),
    ],
)
def test_a_unit_that_stopped_working_is_found(
    host: Host, unit: str, change: dict[str, str], key: str, said: str
) -> None:
    host.add(
        "web.service",
        {**SERVICE, "ActiveState": "active", "SubState": "running", "Type": "simple", "UnitFileState": "enabled"},
    )
    host.units[unit] |= change
    findings = host.check().findings
    assert list(findings) == [key]
    assert said in findings[key]


@pytest.mark.parametrize(
    "change",
    [
        {"Result": "exit-code", "ExecStopPost": WIRED},  # unit_outcome already reports it
        {"Result": "exec-condition"},  # systemd declined the run
        {"ActiveState": "activating", "SubState": "start"},  # no verdict yet
    ],
)
def test_a_unit_that_is_not_this_checks_to_report_does_not_page(host: Host, change: dict[str, str]) -> None:
    host.units["job.service"] |= change
    assert host.check().findings == {}


def test_a_drop_in_overrides_the_staleness_its_unit_declares(host: Host) -> None:
    drop_in = host.dir / "job.timer.d/limit.conf"
    drop_in.parent.mkdir()
    drop_in.write_text("[Unit]\n# X-DeadManStaleness=9d\nX-DeadManStaleness=30m\n")
    host.units["job.timer"]["DropInPaths"] = str(drop_in)
    assert "limit 30m" in host.check().findings["timer/job.service"]


def test_an_expiring_certificate_is_found_before_it_expires(host: Host) -> None:
    host.cert_end = "Jan 20 12:00:00 2030 GMT"
    assert host.check().findings == {"certificate//example.pem": "11 days left"}


def test_units_reached_only_by_link_or_drop_in_still_count_as_legacy(host: Host, tmp_path: Path) -> None:
    old = tmp_path / "old/linked.service"
    old.parent.mkdir()
    old.write_text("[Unit]\n")
    (host.dir / "linked.service").symlink_to(old)
    (host.dir / "web.service.d").mkdir()
    (host.dir / "web.service.d/env.conf").write_text("[Service]\nWorkingDirectory=/srv/old\n")
    (host.dir / "moved.service").write_text("[Service]\n# was /srv/old/bin\nExecStart=/srv/old-but-new/bin\n")
    host.config = host.config.model_copy(update={"legacy_prefixes": ("/srv/old", str(old.parent))})
    checker = host.check()
    assert checker.legacy == {"linked.service", "web.service"}
    assert checker.status() == "ok"


@pytest.mark.parametrize("broken", ["systemctl", "database", "envelope"])
def test_a_check_that_could_not_do_its_job_is_never_healthy(
    host: Host, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], broken: str
) -> None:
    host.down = broken == "systemctl"
    sent: list[tuple[str, object]] = []
    written: list[Any] = []

    class Store:
        def execute(self, sql: str, params: Any = None) -> None:
            written.append(params)

        def cursor(self) -> "Store":
            return self

        def commit(self) -> None: ...
        def close(self) -> None: ...
        def client(self, service_name: str, *, region_name: str) -> "Store":
            return self

        def put_metric_data(self, *, Namespace: str, MetricData: Any) -> None:
            sent.append((MetricData[0]["MetricName"], MetricData[0]["Value"]))

    def connect(parameter: str, *, region: str) -> Store:
        if broken == "database":
            raise RuntimeError("postgres://user:hunter2@db")
        return Store()

    def emit(**envelope: Any) -> str | None:
        sent.append(("envelope", envelope["status"]))
        return None if broken == "envelope" else "s3://example"

    config = tmp_path / "config.yaml"
    config.write_text(host.config.model_dump_json())
    checker = host_health.Checker
    monkeypatch.setattr(host_health, "Checker", lambda config: checker(config, run=host.run, now=NOW))
    monkeypatch.setattr("krepis.agent_slot.metrics.connect_store", connect)
    monkeypatch.setattr(host_health.importlib, "import_module", lambda name: Store())
    monkeypatch.setattr(host_health, "emit_result", emit)

    assert host_health.main(["--config", str(config)]) == 1
    status = "ok" if broken == "envelope" else "error"
    assert sent == [("example_host_healthy", int(broken == "envelope")), ("envelope", status)]
    assert "hunter2" not in capsys.readouterr().out
    if broken == "envelope":  # the row keeps the shape its readers query
        assert json.loads(written[1][2])["units"] == [
            {"unit": "job.service", "timer": "job.timer", "last_result": "success", "silent": "ran"}
        ]
    else:  # nothing committed the healthy receipt, so the next run writes again
        assert (tmp_path / "recorded").exists() == (broken == "systemctl")
