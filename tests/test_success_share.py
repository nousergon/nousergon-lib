"""Each test names the production failure it prevents. All names and figures are invented.

What systemd really writes is proven by ``live_success_share.py``; here its entries are replayed.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import boto3
import pytest
import yaml
from hypothesis import given
from hypothesis import strategies as st
from moto import mock_aws

from nousergon_lib import fleet_check_result, success_share
from nousergon_lib.success_share import Counts, Occasion, Row, Run

T0 = datetime(2030, 3, 1, tzinfo=timezone.utc)
MINUTE, HOUR, DAY = timedelta(minutes=1), timedelta(hours=1), timedelta(days=1)
EVERY_MINUTE = success_share.Interval(MINUTE, False, delay=timedelta(0))
D = [date(2030, 3, day) for day in range(1, 10)]


@pytest.fixture(scope="module")
def database_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A throwaway local Postgres, so that the SQL meets a real server."""
    found = sorted(Path("/usr/lib/postgresql").glob("*/bin/pg_ctl")) or [Path(shutil.which("pg_ctl") or "")]
    if not found[-1].is_file() or not os.geteuid():
        assert not os.environ.get("CI"), "CI must run the Postgres tests"
        pytest.skip("no local Postgres, or running as root, which it refuses")
    root = tmp_path_factory.mktemp("pg")
    ctl = [str(found[-1]), "-D", str(root / "data"), "-w", "-s"]
    subprocess.run([*ctl, "initdb", "-o", "-A trust -U test"], check=True)
    subprocess.run([*ctl, "-l", str(root / "log"), "-o", f"-k {root} -c listen_addresses=''", "start"], check=True)
    yield f"host={root} user=test dbname=postgres"
    subprocess.run([*ctl, "-m", "immediate", "stop"], check=True)


def run(start: timedelta, outcome=None, *, length=timedelta(seconds=5), restart=False) -> Run:
    return Run(T0 + start, T0 + start + length, restart, outcome)


def goods(occasions: list[Occasion]) -> list[tuple[bool | None, bool]]:
    return [(occasion.good, occasion.rerun) for occasion in occasions]


def test_a_repaired_failure_counts_once_as_good_and_an_unrepaired_one_as_bad():
    due = [T0, T0 + DAY, T0 + 2 * DAY]
    runs = [run(MINUTE, "bad"), run(5 * HOUR, "good"), run(DAY + MINUTE, "bad"), run(2 * DAY + MINUTE, "good")]
    assert goods(success_share.calendar_occasions(due, runs)) == [(True, True), (False, False), (True, False)]


def test_a_day_without_a_run_or_a_result_is_never_good():
    due = [T0, T0 + DAY, T0 + 2 * DAY]
    runs = [run(MINUTE, "good"), run(2 * DAY + MINUTE)]  # the last is still going
    assert goods(success_share.calendar_occasions(due, runs)) == [(True, False), (None, False), (None, False)]


def test_a_run_longer_than_its_schedule_is_not_counted_as_missed_starts():
    due = [T0 + step * MINUTE for step in range(4)]
    runs = [run(timedelta(0), "good", length=2.5 * MINUTE), run(3 * MINUTE, "good")]
    assert goods(success_share.calendar_occasions(due, runs)) == [(True, False), (True, False)]


def test_a_hung_run_does_not_hide_the_starts_it_blocked():
    due = [T0 + step * HOUR for step in range(12)]
    runs = [run(timedelta(0), "bad", length=10.5 * HOUR), run(11 * HOUR, "good")]
    calendar = success_share.calendar_occasions(due, runs)
    interval = success_share.interval_occasions(success_share.Interval(HOUR, False, MINUTE), runs, T0, T0 + 12 * HOUR)
    for occasions in (calendar, interval):
        assert goods(occasions).count((None, False)) == 10
        assert [occasion.good for occasion in occasions if occasion.good is not None] == [False, True]


def test_a_restart_that_the_start_limit_refuses_does_not_make_the_next_run_a_rerun():
    entries = [entry(0, success_share.STARTING), entry(1, success_share.FAILED, UNIT_RESULT="exit-code"), entry(1, success_share.RESTARTING),
               entry(2, success_share.FAILED, UNIT_RESULT="exit-code"),  # systemd repeats the first run's result
               entry(2, "be02cf6855d2428ba40df7e9d022f03d", JOB_RESULT="failed"),
               entry(60, success_share.STARTING, "r2"), entry(61, success_share.SUCCEEDED, "r2")]
    runs = success_share.unit_runs(entries, False, "b1")
    assert goods(success_share.interval_occasions(EVERY_MINUTE, runs, T0, T0 + 2 * MINUTE)) == [(False, False), (True, False)]


@pytest.mark.parametrize("pending", ["restart", "run"])
def test_what_was_pending_when_a_boot_ended_does_not_reach_the_next(pending):
    """A failure, three missed starts and a success are not one repaired success."""
    before = [entry(0, success_share.STARTING, _BOOT_ID="b0")]
    if pending == "restart":
        before += [entry(1, success_share.FAILED, UNIT_RESULT="exit-code", _BOOT_ID="b0"), entry(2, success_share.RESTARTING, _BOOT_ID="b0")]
    after = [entry(240, success_share.STARTING, "r2"), entry(241, success_share.SUCCEEDED, "r2")]
    runs = success_share.unit_runs([*before, *after], False, "b1")
    found = success_share.interval_occasions(EVERY_MINUTE, runs, T0, T0 + 4.5 * MINUTE)
    assert goods(found) == [(False, False), *[(None, False)] * 3, (True, False)]
    # The same when the unit has not started since, and a run of the present boot is still going.
    assert [run.outcome for run in success_share.unit_runs(before, False, "b1")] == ["bad"]
    assert [run.outcome for run in success_share.unit_runs(after[:1], False, "b1")] == [None]


def test_a_restart_that_a_dependency_refuses_does_not_make_the_next_run_a_rerun():
    entries = [entry(0, success_share.STARTING), entry(1, success_share.FAILED, UNIT_RESULT="exit-code"), entry(2, success_share.RESTARTING),
               entry(3, "be02cf6855d2428ba40df7e9d022f03d", JOB_RESULT="dependency"),
               entry(60, success_share.STARTING, "r2"), entry(61, success_share.SUCCEEDED, "r2")]
    assert [run.restart for run in success_share.unit_runs(entries, False, "b1")] == [False, False]


def test_the_end_of_a_run_from_before_the_days_read_is_not_a_run_of_its_own():
    entries = [entry(0, success_share.FAILED, UNIT_RESULT="timeout"), entry(60, success_share.STARTING, "r2")]
    assert [run.start for run in success_share.unit_runs(entries, False, "b1")] == [T0 + MINUTE]


def test_a_journal_that_begins_shortly_before_the_days_read_adds_no_missed_start(monkeypatch):
    start = T0 + DAY
    shown = ("LoadState=loaded\nUnit=a.service\nTimersMonotonic={ OnUnitActiveUSec=6h ; next_elapse=0 }\n"
             "AccuracyUSec=1min\nRandomizedDelayUSec=0\n")
    spans = {"6h": 6 * HOUR, "1min": MINUTE, "0": timedelta(0)}
    monkeypatch.setattr(success_share, "_command", lambda *_: shown)
    monkeypatch.setattr(success_share, "_span", spans.__getitem__)
    monkeypatch.setattr(success_share, "_boot", lambda: "b1")
    monkeypatch.setattr(success_share, "_journal_begins", lambda: start - HOUR)
    first = int((DAY + 5 * HOUR).total_seconds())
    monkeypatch.setattr(success_share, "_journal", lambda *_: [
        entry(first, success_share.STARTING), entry(first + 5, success_share.SUCCEEDED)])
    _, days = success_share.timer_days("a.timer", False, start, start + 6 * HOUR, start + 6 * HOUR)
    assert days == {D[1]: Counts(due=1, good=1)}


def test_a_start_that_fails_before_its_process_begins_is_a_failed_run():
    """systemd logs no "Starting" for it, only the result under a new id."""
    def failed(second: int, run_id: str) -> dict[str, object]:
        return entry(second, success_share.FAILED, run_id, UNIT_RESULT="resources")

    entries = [entry(0, success_share.STARTING), entry(1, success_share.SUCCEEDED), failed(60, "r2"),
               entry(60, success_share.RESTARTING, "r2"), failed(61, "r3"), entry(61, success_share.RESTARTING, "r3"),
               entry(62, success_share.FAILED, "r3", UNIT_RESULT="resources")]  # the start limit refuses the next one
    runs = success_share.unit_runs(entries, False, "b1")
    assert [(run.outcome, run.restart) for run in runs] == [("good", False), ("bad", False), ("bad", True)]
    now = T0 + 1.5 * MINUTE
    assert goods(success_share.interval_occasions(EVERY_MINUTE, runs, T0, now)) == [(True, False), (False, False)]
    assert goods(success_share.calendar_occasions([T0, T0 + MINUTE], runs)) == [(True, False), (False, False)]


def test_a_refused_start_never_stretches_or_changes_the_run_before_it():
    """systemd logs each refusal under the id of the last run."""
    def good(hour: int, run_id: str) -> list[dict[str, object]]:
        return [entry(hour * 3600, success_share.STARTING, run_id), entry(hour * 3600 + 5, success_share.SUCCEEDED, run_id),
                entry(hour * 3600 + 5, success_share.STARTED, run_id, MESSAGE="Finished Example job.")]

    entries = [
        *good(0, "r1"),
        entry(3600, "be02cf6855d2428ba40df7e9d022f03d", JOB_RESULT="dependency", MESSAGE="Dependency failed for Example job."),
        entry(7200, None, MESSAGE="Start request repeated too quickly."),
        entry(7200, success_share.FAILED, UNIT_RESULT="start-limit-hit"),
        entry(10800, success_share.STARTED, JOB_RESULT="done", MESSAGE="Example job was skipped because of an unmet condition check (ConditionPathExists=/x)."),
        *good(4, "r2"),
    ]
    runs = success_share.unit_runs(entries, False, "b1")
    now = T0 + 4.5 * HOUR
    wanted = [(True, False), (None, False), (None, False), (True, False)]  # the skipped start was not due
    assert goods(success_share.calendar_occasions([T0 + step * HOUR for step in range(5)], runs)) == wanted
    for from_end in (True, False):
        timer = success_share.Interval(HOUR, from_end, delay=MINUTE)
        assert goods(success_share.interval_occasions(timer, runs, T0, now)) == wanted


def test_a_skipped_run_was_not_due():
    runs = [run(MINUTE, "skipped"), run(HOUR + MINUTE, "good")]
    assert goods(success_share.calendar_occasions([T0, T0 + HOUR], runs)) == [(True, False)]


@pytest.mark.parametrize("word, last, complete", [("Iter.", 4, True), ("Iteration", 4, True), ("Iteration", 2, False), ("Lap", 4, False)])
def test_a_calendar_read_only_in_part_is_an_error_and_not_one_long_occasion(monkeypatch, word, last, complete):
    """In another time zone than UTC, systemd-analyze gives each time twice."""
    lines = ["Normalized form: *-*-* 06:00:00", "    Next elapse: Fri 2030-03-01 06:00:00 PST", "       (in UTC): Fri 2030-03-01 14:00:00 UTC"]
    for day in range(2, last + 1):
        lines += [f"{word} #{day}: Sat 2030-03-0{day} 14:00:00 UTC"]
    monkeypatch.setattr(success_share, "_command", lambda *_: "\n".join(lines) + "\n")
    if not complete:
        with pytest.raises(ValueError, match="can't be read"):
            success_share._due_times("06:00", T0, T0 + 3 * DAY)
        return
    assert success_share._due_times("06:00", T0, T0 + 3 * DAY) == [T0 + 14 * HOUR + step * DAY for step in range(3)]


def test_an_interval_timer_that_drifts_misses_nothing_and_one_that_stops_does():
    runs = [run(step * 1.09 * MINUTE, "good") for step in range(10)]
    now = runs[-1].start + 1.05 * MINUTE
    assert goods(success_share.interval_occasions(EVERY_MINUTE, runs, T0, now)) == [(True, False)] * 10
    stopped = success_share.interval_occasions(EVERY_MINUTE, runs, T0, now + HOUR)
    assert sum(occasion.good is None for occasion in stopped) == 60


@pytest.mark.parametrize("from_end", [True, False])
def test_an_interval_timer_that_loses_every_second_start_does_not_read_as_whole(from_end):
    runs = [run(2 * step * MINUTE, "good") for step in range(5)]
    timer = success_share.Interval(MINUTE, from_end, delay=timedelta(seconds=30))
    found = success_share.interval_occasions(timer, runs, T0, runs[-1].end)
    assert goods(found) == [(True, False), (None, False)] * 4 + [(True, False)]


def test_a_failed_run_shorter_than_the_interval_blocks_no_start():
    runs = [run(timedelta(0), "bad", length=HOUR / 2), run(1.5 * HOUR, "good")]
    timer = success_share.Interval(HOUR, from_end=True, delay=MINUTE)
    assert goods(success_share.interval_occasions(timer, runs, T0, runs[-1].end)) == [(False, False), (True, False)]


def test_a_start_within_the_delay_the_timer_allows_is_not_missed():
    runs = [run(step * 1.4 * MINUTE, "good") for step in range(5)]
    timer = success_share.Interval(MINUTE, False, delay=timedelta(seconds=20))
    assert goods(success_share.interval_occasions(timer, runs, T0, runs[-1].end)) == [(True, False)] * 5


def test_one_slow_start_on_a_busy_host_reads_as_a_lost_start():
    runs = [run(moment * MINUTE, "good") for moment in (0, 1.4, 2.4, 3.4)]
    assert goods(success_share.interval_occasions(EVERY_MINUTE, runs, T0, runs[-1].end)) == [(True, False)] * 4


def test_an_automatic_restart_is_not_a_second_occasion():
    runs = [run(MINUTE, "bad"), run(1.2 * MINUTE, "good", restart=True), run(2 * MINUTE, "bad")]
    assert goods(success_share.interval_occasions(EVERY_MINUTE, runs, T0 + MINUTE, T0 + 3 * MINUTE)) == [(True, True), (False, False)]


def entry(second: int, kind: str | None, run_id: str = "r1", **fields: str) -> dict[str, object]:
    stamp = str(int((T0 + timedelta(seconds=second)).timestamp() * 1e6))
    return {"__REALTIME_TIMESTAMP": stamp, "MESSAGE_ID": kind, "INVOCATION_ID": run_id, "_BOOT_ID": "b1", **fields}


@pytest.mark.parametrize("status, result, outcome", [("3", "exit-code", "good"), ("4", "exit-code", "good"), ("1", "exit-code", "bad"), ("3", "timeout", "bad")])
def test_a_check_that_found_a_problem_worked_and_one_that_broke_did_not(status, result, outcome):
    entries = [
        entry(0, success_share.STARTING),
        entry(5, success_share.EXITED, COMMAND="ExecStart", EXIT_STATUS=status),
        entry(6, success_share.EXITED, COMMAND="ExecStopPost", EXIT_STATUS="7"),
        entry(7, success_share.FAILED, UNIT_RESULT=result),
    ]
    assert [found.outcome for found in success_share.unit_runs(entries, True, "b1")] == [outcome]
    assert [found.outcome for found in success_share.unit_runs(entries, False, "b1")] == ["bad"]


# ── the stored days ──


def test_a_new_component_is_not_blamed_for_the_days_before_its_first_run():
    read = {D[0]: Counts(due=24), D[1]: Counts(due=24, good=6), D[2]: Counts(due=24, good=23)}
    rows = success_share.merge({}, "hourly", read)
    assert {day: row.counts.due for day, row in rows.items()} == {D[1]: 6, D[2]: 24}
    again = success_share.merge(rows, "hourly", {D[1]: Counts(due=24, good=6), D[2]: Counts(due=24, good=23), D[3]: Counts(due=24)})
    assert {day: row.counts.due for day, row in again.items()} == {D[1]: 6, D[2]: 24, D[3]: 24}


def test_a_journal_that_lost_a_days_first_hours_does_not_hide_the_starts_missing_in_them():
    rows = {D[0]: Row("hourly", Counts(24, 24)), D[1]: Row("hourly", Counts(24, 12))}
    merged = success_share.merge(rows, "hourly", {D[1]: Counts(12, 12, whole=False), D[2]: Counts(9, 9, whole=False)})
    assert merged == {**rows, D[2]: Row("hourly", Counts(9, 9, whole=False))}


def test_a_long_run_that_ends_well_after_the_first_reading_repairs_its_day():
    rows = {D[0]: Row("hourly", Counts(24, 24)), D[1]: Row("hourly", Counts(24))}
    assert success_share.merge(rows, "hourly", {D[1]: Counts(1, 1)})[D[1]].counts == Counts(1, 1)


def test_a_changed_schedule_does_not_rewrite_the_days_of_the_old_one():
    rows = {D[0]: Row("daily", Counts(1, 1)), D[1]: Row("daily", Counts(1, 1))}
    read = {D[1]: Counts(due=24, good=1), D[2]: Counts(due=24, good=9), D[3]: Counts(due=24, good=24)}
    merged = success_share.merge(rows, "hourly", read)
    assert merged == {**rows, D[2]: Row("hourly", Counts(9, 9)), D[3]: Row("hourly", Counts(24, 24))}


def _grade(*days: Counts | None, target: float = 0.99) -> success_share.Grade:
    rows = {day: Row("s", counts) for day, counts in zip(D, days) if counts is not None}
    return success_share.grade(rows, target, D[: len(days)])


@pytest.mark.parametrize("days, state", [
    ([Counts(due=100, good=99, bad=1)], "ok"),
    ([Counts(due=100, good=98, bad=2)], "attention"),
    ([Counts(due=100, good=99)], "ok"),
    ([Counts(due=100, good=98)], "unknown"),  # the two without a result decide
    ([Counts(due=100)], "unknown"),
    ([Counts(due=100, good=98, bad=2), None], "attention"),
    ([Counts(due=100, good=100), None], "unknown"),  # a day nobody measured
    ([None, Counts(due=100, good=100)], "ok"),  # it did not exist yet
    ([None], "unknown"),
    ([Counts()], "unknown"),
    # GitHub started the run of one day on the next.
    ([Counts(due=1), Counts(due=1, good=2)], "ok"),
])
def test_missing_data_never_reads_as_healthy(days, state):
    assert _grade(*days).state == state


FINE, BROKEN = Counts(due=1, good=1), Counts(due=1, bad=1)


@pytest.mark.parametrize("source, newest, state", [
    ("timer", [BROKEN, FINE, FINE], "ok"),
    ("timer", [FINE, BROKEN, FINE], "attention"),
    ("timer", [BROKEN, FINE, Counts(due=1)], "attention"),  # a run without a result
    ("timer", [BROKEN, Counts(due=24, good=24), Counts(due=24, good=23)], "attention"),  # as well
    ("timer", [BROKEN, None, FINE], "attention"),  # a day that was not read
    ("timer", [BROKEN, Counts(due=1, good=1, whole=False), FINE], "attention"),  # the journal holds only a part of the day
    ("timer", [BROKEN, Counts(), Counts()], "attention"),  # nothing ran since
    ("workflow", [BROKEN, FINE, FINE], "attention"),  # GitHub doesn't say which day a late run belongs to
])
def test_a_broken_job_or_one_nobody_can_judge_looks_repaired(monkeypatch, source, newest, state):
    days = {day: counts for day, counts in zip(D, newest) if counts is not None}
    monkeypatch.setattr(success_share, "_read", lambda *_: ("daily", days))
    config = success_share.Config.model_validate({
        "check_id": "success-share", "bucket": "example-bucket", "cadence_minutes": 1440, "grace_minutes": 60, "target": 0.99, "window_days": 3,
        "recent_days": 2, "components": {"report": {"owner": "reports", **(
            {"timer": "report.timer"} if source == "timer" else {"repository": "acme/widgets", "workflow": "links.yml"})}}})
    [found] = success_share.measure(config, 3, False, T0 + 3 * DAY + HOUR)
    assert found.state == state
    assert ("repaired" in found.detail) is (state == "ok")


@given(st.lists(st.builds(Counts, due=st.integers(0, 300), good=st.integers(0, 300), bad=st.integers(0, 9)), min_size=1, max_size=9))
def test_nothing_short_of_every_run_reads_as_100_percent(days):
    result = _grade(*days)
    assert (result.share == 100) == (result.good > 0 and not result.bad and not result.missing)
    assert result.state != "ok" or result.good * 100 >= 99 * (result.good + result.bad + result.missing)


# ── the whole check ──


def github(monkeypatch: pytest.MonkeyPatch, runs: list[dict], text: str = "on:\n  schedule:\n    - cron: '0 6 * * *'\n") -> None:
    """GitHub's file and run list, filtered and paged as asked."""
    def api(_method, path, _token):
        if "/contents/" in path:
            return {"content": base64.b64encode(text.encode()).decode(), "encoding": "base64"}, ""
        if "/attempts/" in path:
            number, _, attempt = path.partition("/runs/")[2].partition("/attempts/")
            [found] = [item for item in runs if item["id"] == int(number)]
            conclusion = found["earlier"][int(attempt) - 1]
            if conclusion == "unreadable":
                raise OSError("HTTP 502")
            return {**found, "run_attempt": int(attempt), "status": "completed", "conclusion": conclusion}, ""
        query = dict(part.split("=") for part in path.partition("?")[2].split("&"))
        first, _, last = query["created"].replace("%3A", ":").partition("..")
        wanted = [item for item in runs if first <= item["created_at"] <= last]
        page = (int(query["page"]) - 1) * 100
        return {"total_count": len(wanted), "workflow_runs": wanted[page:page + 100]}, ""

    monkeypatch.setattr(success_share, "api_json", api)
    monkeypatch.setenv("GH_TOKEN", "t")


def gh_run(number: int, created: datetime, conclusion: str | None = "success", earlier: tuple[str, ...] = ()) -> dict:
    return {"id": number, "event": "schedule", "created_at": f"{created:%Y-%m-%dT%H:%M:%SZ}", "run_attempt": len(earlier) + 1, "earlier": earlier,
            "status": "completed" if conclusion else "in_progress", "conclusion": conclusion}


def test_a_rerun_is_counted_late_starts_even_out_and_a_long_run_list_is_read_whole(monkeypatch):
    github(monkeypatch, [gh_run(1, T0 + 30 * HOUR, earlier=("failure",)), gh_run(2, T0 + 31 * HOUR, "cancelled"),
                         *(gh_run(10 + step, T0 + 50 * HOUR + step * MINUTE) for step in range(150))])
    schedule, days = success_share.workflow_days("acme/widgets", "links.yml", T0, T0 + 3 * DAY, "t")
    assert schedule == "0 6 * * *"
    assert days == {D[0]: Counts(due=1), D[1]: Counts(due=1, good=1, rerun=1, bad=1), D[2]: Counts(due=1, good=150)}


@pytest.mark.parametrize("earlier, latest, counts", [
    (("success",), "failure", Counts(due=1, good=1)),
    (("success",), None, Counts(due=1, good=1)),  # the rerun is still going
    (("success",), "success", Counts(due=1, good=1)),  # it did not need the rerun
    (("failure", "success"), "cancelled", Counts(due=1, good=1, rerun=1)),
    (("failure",), "failure", Counts(due=1, bad=1)),
    (("skipped",), "skipped", Counts()),
])
def test_a_later_attempt_never_undoes_a_success(monkeypatch, earlier, latest, counts):
    github(monkeypatch, [gh_run(1, T0 + 7 * HOUR, latest, earlier)])
    assert success_share.workflow_days("acme/widgets", "links.yml", T0, T0 + DAY, "t")[1] == {D[0]: counts}


def test_an_earlier_attempt_that_cannot_be_read_is_an_error_and_neither_good_nor_bad(monkeypatch):
    github(monkeypatch, [gh_run(1, T0 + 7 * HOUR, "failure", ("unreadable",))])
    with pytest.raises(OSError):
        success_share.workflow_days("acme/widgets", "links.yml", T0, T0 + DAY, "t")


def test_a_short_answer_from_github_is_an_error_and_not_a_quiet_day(monkeypatch):
    github(monkeypatch, [])
    whole = success_share.api_json
    monkeypatch.setattr(success_share, "api_json", lambda *args: (
        whole(*args) if "/contents/" in args[1] else ({"total_count": 1, "workflow_runs": []}, "")))
    with pytest.raises(ValueError, match="own count"):
        success_share.workflow_days("acme/widgets", "links.yml", T0, T0 + DAY, "t")


def test_a_rerun_of_the_check_changes_nothing_and_one_unreadable_component_does_not_hide_the_others(
    database_url, monkeypatch, tmp_path, capsys
):
    now = datetime.now(timezone.utc)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    github(monkeypatch, [gh_run(back, midnight - back * DAY + 7 * HOUR, "failure" if back == 2 else "success") for back in (1, 2, 3)])

    def host(*argv):
        raise RuntimeError("journalctl exited 1")

    monkeypatch.setattr(success_share, "_journal_begins", lambda: midnight - 9 * DAY)
    monkeypatch.setattr(success_share, "_command", host)
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv(fleet_check_result.ALLOW_TEST_WRITES_ENV, "1")
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "example")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({
        "check_id": "success-share", "bucket": "example-bucket", "cadence_minutes": 1440, "grace_minutes": 60,
        "target": 0.99, "components": {
            "links": {"owner": "web", "repository": "acme/widgets", "workflow": "links.yml"},
            "report": {"owner": "reports", "timer": "report.timer"}}}))
    with mock_aws():
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket="example-bucket")
        found = []
        for _ in range(2):
            assert success_share.main(["--config", str(config), "--publish"]) == 1
            rows = json.loads(s3.get_object(
                Bucket="example-bucket", Key="ops/checks/success-share/components.json")["Body"].read())["rows"]
            record = json.loads(s3.get_object(
                Bucket="example-bucket", Key="ops/checks/success-share/latest.json")["Body"].read())
            found.append([{key: value for key, value in row.items() if key != "as_of"} for row in rows])
    assert found[0] == found[1]
    links, report = found[0]
    assert (links["state"], links["share"], links["good"], links["bad"], links["owner"]) == ("attention", 66.66, 2, 1, "web")
    assert (report["state"], report["share"]) == ("unknown", None)
    assert record["status"] == "error"
    assert "RuntimeError at" in record["summary"] and "journalctl" not in record["summary"] + capsys.readouterr().out


@pytest.mark.parametrize(("components", "not_counted", "installed", "state", "reason"), [
    ({"report": {"owner": "reports", "timer": "report.timer"}}, {},
     ["report.timer", "backup.timer"], "attention", "backup.timer is neither declared nor excused"),
    ({"report": {"owner": "reports", "timer": "report.timer"}}, {"backup.timer": "runs once a year"},
     ["report.timer", "backup.timer"], "ok", None),
    ({"report": {"owner": "reports", "timer": "report.timer"}}, {"gone.timer": "was removed"},
     ["report.timer"], "attention", "not_counted: gone.timer excuses nothing; remove it"),
    ({"report": {"owner": "reports", "timer": "report.timer"}}, {},
     [], "unknown", "no loaded timer comes from a release"),
], ids=["an-installed-timer-nobody-declared-goes-unseen", "an-excused-timer-is-not-blamed",
        "an-excuse-for-a-timer-that-is-gone-is-itself-a-fault", "a-timer-outside-the-release-folders-proves-nothing"])
def test_a_timer_that_nobody_declared_does_not_go_unseen(tmp_path, components, not_counted, installed, state, reason):
    releases = tmp_path / "releases"
    releases.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    units = []
    for name in ["report.timer", "backup.timer", "gone.timer", "stray.timer"]:
        folder = releases if name in installed else elsewhere
        file = folder / name
        file.write_text("[Unit]\n", encoding="utf-8")
        units.append(success_share.Unit(name, file, (), ""))
    if not installed:  # nothing comes from a release; a timer outside its folders is loaded
        units = [unit for unit in units if not unit.name.endswith(".timer")]
        units.append(success_share.Unit("stray.timer", elsewhere / "stray.timer", (), ""))
    config = success_share.Config.model_validate({
        "check_id": "success-share", "bucket": "example-bucket", "cadence_minutes": 1440, "grace_minutes": 60,
        "target": 0.99, "components": components, "releases": [str(releases / "*")], "not_counted": not_counted})
    found = success_share.undeclared(config, units, T0)
    assert (found.key, found.state) == ("undeclared", state)
    if reason is None:
        assert found.detail == "2 timers from releases, all declared or excused"
    else:
        assert reason in found.detail


def test_a_component_with_two_sources_or_half_a_source_is_refused():
    for bad in ({"timer": "a.timer", "repository": "o/r", "workflow": "w.yml"}, {"repository": "o/r"}, {},
                {"repository": "o/r", "workflow": "w.yml", "run_check": True}):
        with pytest.raises(ValueError):
            success_share.Component.model_validate({"owner": "x", **bad})
