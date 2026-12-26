"""`success_share` against a real systemd and its journal, on a throwaway machine.

The CI job `success_share on a real systemd` names this file. The suite does not collect it, and it
fails instead of skipping where it may not run, so that job cannot pass without running it. It
installs units in /etc/systemd/system: never run it on a machine you keep.
"""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from nousergon_lib import box_units, success_share

#: While it exists, the starts that depend on it are refused.
BROKEN = Path("/run/share-broken")
UNITS = Path("/etc/systemd/system")
RUN_CHECK = """
import os, sys
from datetime import datetime, timedelta, timezone
import boto3
from moto import mock_aws
from nousergon_lib.run_check import Measurement, run_check
now = datetime.now(timezone.utc)
with mock_aws():
    boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="example-bucket")
    fact = Measurement(key="a", state=sys.argv[1], detail="d", observed_at=now, max_age=timedelta(hours=1), final_at=now)
    code = run_check("live", lambda: [fact], label="Live", expected=("a",), bucket="example-bucket",
                     cadence_minutes=60, grace_minutes=30, publish=True)
sys.exit(code)
"""
PYTHON = f"Environment=AWS_ACCESS_KEY_ID=example AWS_SECRET_ACCESS_KEY=example AWS_DEFAULT_REGION=us-east-1\nExecStart={sys.executable} /opt/share/check.py"
#: Service name to the body of its [Service] section. Each runs from a timer of its own.
SERVICES = {
    "good": "ExecStart=/usr/bin/true",
    "bad": "ExecStart=/usr/bin/false",
    # Fails at its first start and succeeds at the automatic restart.
    "restarts": "Restart=on-failure\nRestartSec=100ms\nStateDirectory=share-restarts\n"
                "ExecStart=/bin/sh -c 'test -e /var/lib/share-restarts/x || { touch /var/lib/share-restarts/x; exit 1; }'",
    "killed": "TimeoutStartSec=1\nExecStart=/usr/bin/sleep 60",
    "declined": "ExecCondition=/usr/bin/false\nExecStart=/usr/bin/true",
    "finds": f"{PYTHON} attention",
    "breaks": f"{PYTHON} unknown",
    "refused": "ExecStart=/usr/bin/true",  # started once more than its start limit allows
    "unready": "Restart=on-failure\nRestartSec=100ms\nEnvironmentFile=/run/share-no-such-file\nExecStart=/usr/bin/true",
    "needed": f"ExecStart=/usr/bin/test ! -e {BROKEN}",
    "depends": "ExecStart=/usr/bin/true",
    "conditional": "ExecStart=/usr/bin/true",
    # Its one allowed start fails, and the start limit refuses the restart.
    "limited": "Restart=on-failure\nRestartSec=100ms\nStateDirectory=share-limited\n"
               "ExecStart=/bin/sh -c 'test -e /var/lib/share-limited/x || { touch /var/lib/share-limited/x; exit 1; }'",
    # Its own exit is a finding, but its clean-up fails with another status.
    "cleanup": "ExecStart=/bin/sh -c 'exit 3'\nExecStopPost=/bin/sh -c 'exit 7'",
}
#: The interval timer's spacing, in seconds. A start more than half of it late is counted as a
#: missed one, so 30s gives a start 15s of slack. A busy machine made starts late enough to turn
#: two merge runs on 12-25 red at a 10s spacing.
INTERVAL_SECONDS = 30
#: What some of them have in [Unit].
UNIT_LINES = {
    "limited": "StartLimitIntervalSec=600\nStartLimitBurst=1",
    "refused": "StartLimitIntervalSec=600\nStartLimitBurst=1",
    "depends": "Requires=share-needed.service\nAfter=share-needed.service",
    "conditional": f"ConditionPathExists=!{BROKEN}",
}


def sh(*argv: str) -> str:
    return subprocess.run(argv, check=True, capture_output=True, text=True).stdout


def install(name: str, service: str, timer: str) -> None:
    _ = (UNITS / f"share-{name}.service").write_text(f"[Unit]\n{UNIT_LINES.get(name, '')}\n[Service]\nType=oneshot\n{service}\n")
    _ = (UNITS / f"share-{name}.timer").write_text(f"[Timer]\nAccuracySec=100ms\n{timer}\n")


@pytest.fixture(scope="module", autouse=True)
def installed():
    if os.environ.get("SUCCESS_SHARE_LIVE") != "1" or os.geteuid() or not Path("/run/systemd/system").is_dir():
        pytest.fail("needs SUCCESS_SHARE_LIVE=1, root and a running systemd, on a machine to throw away")
    Path("/opt/share").mkdir(parents=True, exist_ok=True)
    _ = Path("/opt/share/check.py").write_text(RUN_CHECK)
    for name, service in SERVICES.items():
        install(name, service, "OnActiveSec=100ms")
    install("calendar", "ExecStart=/usr/bin/true", "OnCalendar=*-*-* *:*:00 UTC")
    install("interval", "ExecStart=/usr/bin/true", f"OnActiveSec=100ms\nOnUnitActiveSec={INTERVAL_SECONDS}s")
    _ = sh("systemctl", "daemon-reload")


def runs(name: str, check: bool = False) -> list[success_share.Run]:
    entries = success_share._journal(f"UNIT=share-{name}.service")
    print(name, json.dumps([{key: entry.get(key) for key in (
        "MESSAGE_ID", "INVOCATION_ID", "UNIT_RESULT", "COMMAND", "EXIT_CODE", "EXIT_STATUS", "MESSAGE")}
        for entry in entries], indent=1))
    return success_share.unit_runs(entries, check, success_share._boot())


def test_the_journal_says_how_each_kind_of_run_ended():
    _ = sh("systemctl", "start", *(f"share-{name}.timer" for name in SERVICES))
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and any(
        not found or found[-1].outcome is None for found in (runs(name) for name in SERVICES)
    ):
        time.sleep(1)
    time.sleep(2)  # the restart, and the last lines about each run

    assert [run.outcome for run in runs("good")] == ["good"]
    assert [run.outcome for run in runs("bad")] == ["bad"]
    assert [(run.outcome, run.restart) for run in runs("restarts")] == [("bad", False), ("good", True)]
    _ = sh("systemctl", "reset-failed", "share-limited.service")
    _ = sh("systemctl", "start", "share-limited.service")  # the timer's next start, once the limit has passed
    limited = [entry["MESSAGE"] for entry in success_share._journal("UNIT=share-limited.service")]
    assert any("Start request repeated too quickly" in str(message) for message in limited)
    assert [(run.outcome, run.restart) for run in runs("limited")] == [("bad", False), ("good", False)]
    with pytest.raises(subprocess.CalledProcessError):
        _ = sh("systemctl", "start", "share-refused.service")
    assert [run.outcome for run in runs("refused")] == ["good"]  # the refusal is logged under the good run
    assert {entry["_BOOT_ID"] for entry in success_share._journal("UNIT=share-good.service")} == {success_share._boot()}
    # systemd logs only a result for a start that fails before its process begins.
    unready = success_share._journal("UNIT=share-unready.service")
    assert not {entry.get("MESSAGE_ID") for entry in unready} & {success_share.STARTING, success_share.STARTED}
    assert "resources" in {entry.get("UNIT_RESULT") for entry in unready}
    first, *restarts = [(run.outcome, run.restart) for run in runs("unready")]
    assert (first, set(restarts)) == (("bad", False), {("bad", True)})
    assert [run.outcome for run in runs("killed")] == ["bad"]
    assert [run.outcome for run in runs("declined")] == ["skipped"]
    assert [(run.outcome, run.exit_status) for run in runs("finds", check=True)] == [("good", "3")]
    assert [run.outcome for run in runs("finds")] == ["bad"]  # only a declared run_check gets this reading
    assert [(run.outcome, run.exit_status) for run in runs("breaks", check=True)] == [("bad", "1")]
    assert [run.outcome for run in runs("cleanup", check=True)] == ["good"]


def test_box_units_reads_when_a_timer_last_started_its_service():
    """It read a property that systemd writes as a date, so on every host the field was empty."""
    config = box_units.Config(check_id="live", bucket="example-bucket", cadence_minutes=5, grace_minutes=5,
                              unit_paths=["/etc/systemd/", "/run/systemd/"])
    now = datetime.now(timezone.utc)
    document, measured, _ = box_units.read_units(config, now)
    last = {row.unit: row.last_trigger for row in document.rows if row.kind == "timer"}
    assert measured.state == "ok"
    assert last["share-calendar.timer"] is None  # not started yet
    assert timedelta(0) < now - datetime.fromisoformat(str(last["share-good.timer"])) < timedelta(minutes=10)


def test_a_start_refused_by_a_dependency_or_a_condition_does_not_change_the_run_before_it():
    names = ("depends", "conditional")
    for name in names:
        _ = sh("systemctl", "start", f"share-{name}.service")
    before = {name: runs(name)[-1] for name in names}
    assert [run.outcome for run in before.values()] == ["good", "good"]
    time.sleep(1)
    BROKEN.touch()
    with pytest.raises(subprocess.CalledProcessError):
        _ = sh("systemctl", "start", "share-depends.service")
    _ = sh("systemctl", "start", "share-conditional.service")
    time.sleep(1)

    said = " ".join(str(entry["MESSAGE"]) for entry in success_share._journal("UNIT=share-depends.service"))
    assert "Dependency failed" in said
    assert runs("depends")[-1] == before["depends"]
    *_, last, skipped = runs("conditional")
    assert last == before["conditional"]
    assert (skipped.outcome, skipped.start) == ("skipped", skipped.end)
    assert skipped.start > last.end


def finished(name: str) -> int:
    return sum(run.outcome is not None for run in runs(name))


def test_a_timer_that_stops_shows_as_occasions_without_a_result():
    assert not runs("calendar") and not runs("interval")  # the counts below are the runs of this boot
    begin = datetime.now(timezone.utc)
    _ = sh("systemctl", "start", "share-calendar.timer", "share-interval.timer")
    # Both timers run in the same wait, until the calendar timer has one result (it fires only at
    # the start of a minute) and the interval timer has two. The deadline is longer than a minute.
    deadline = time.monotonic() + 3 * INTERVAL_SECONDS
    while time.monotonic() < deadline and (finished("calendar") < 1 or finished("interval") < 2):
        time.sleep(1)
    assert finished("calendar") >= 1 and finished("interval") >= 2
    _ = sh("systemctl", "stop", "share-calendar.timer", "share-interval.timer")
    stopped = datetime.now(timezone.utc)

    # What each timer missed while it was stopped shows only once the occasion after the stop has
    # passed: the calendar timer's at the start of the next minute, the interval timer's at most
    # one and a half intervals after the stop. One sleep covers the later of the two.
    now = datetime.now(timezone.utc)
    until = max(now.replace(second=0, microsecond=0) + timedelta(minutes=1),
                now + timedelta(seconds=1.5 * INTERVAL_SECONDS)) + timedelta(seconds=2)
    time.sleep((until - now).total_seconds())
    now = datetime.now(timezone.utc)

    schedule, days = success_share.timer_days("share-calendar.timer", False, begin, now, now)
    assert schedule == "*-*-* *:*:00 UTC"
    assert sum(counts.good for counts in days.values()) == len(runs("calendar"))
    assert sum(counts.due - counts.good for counts in days.values()) >= 1  # what it missed after it was stopped

    schedule, days = success_share.timer_days("share-interval.timer", False, begin, now, now)
    assert schedule == f"OnUnitActive={INTERVAL_SECONDS}s"
    assert sum(counts.bad for counts in days.values()) == 0
    before = success_share.timer_days("share-interval.timer", False, begin, stopped, stopped)[1]
    # The starts the test expects are the ones the journal shows, not a number of its own that a
    # slow machine could change.
    assert sum(counts.good for counts in before.values()) == len(runs("interval"))
    assert sum(counts.due - counts.good for counts in before.values()) == 0  # drift alone is not a missed start
    assert sum(counts.due - counts.good for counts in days.values()) >= 1  # what it missed after it was stopped


def test_a_period_the_journal_does_not_cover_is_not_graded():
    now, begins = datetime.now(timezone.utc), success_share._journal_begins()
    assert begins is not None
    with pytest.raises(ValueError, match="does not reach back"):
        _ = success_share.timer_days("share-calendar.timer", False, begins - timedelta(seconds=1), now, now)
