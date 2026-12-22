from datetime import datetime, timezone

import pytest

from nousergon_lib.cron import Schedule, cron_interval_minutes, last_fires, read_schedule, schedule_crons

DAY = 1440


@pytest.mark.parametrize(
    ("crons", "minutes"),
    [
        (["*/15 * * * *"], 15),
        (["0 */6 * * *"], 360),
        (["0 7 * * *"], DAY),
        (["0 9 * * 6"], 7 * DAY),
        # A weekday cron sleeps Fri 07:30 -> Mon 07:30, however the days are written.
        (["30 7 * * 1-5"], 3 * DAY),
        (["30 7 * * MON-FRI"], 3 * DAY),
        (["30 7 * * mon,Tue,3-5"], 3 * DAY),
        (["0 12 * * MON"], 7 * DAY),
        # 08:00 -> 03:00 next day is 19 h; Sat 08:50 -> Thu 07:05.
        (["0 3,6,8 * * *"], 1140),
        (["5,20,35,50 7-8 * * 4,5,6"], 7095),
        (["0 8-16/4 * * *"], 960),
        # cron's 7 is Sunday, the same day as 0.
        (["0 9 * * 0,7"], 7 * DAY),
        # Expressions are read together, whatever fields they restrict.
        (["0 7 * * 1-5", "0 7 * * 6"], 2 * DAY),
        (["0 12 * * MON", "0 7 * * *"], DAY),
        (["0 0 1 * *", "0 7 * * *"], DAY),
        # Days of the month and months are walked on the calendar, not averaged.
        (["0 0 1 * *"], 31 * DAY),
        (["17 2 1-3 * *"], 29 * DAY),
        (["0 8 1 */3 *"], 92 * DAY),
        (["0 8 1 JAN,JUL *"], 184 * DAY),
        (["0 0 29 2 *"], (4 * 365 + 1) * DAY),
        # With both day fields restricted, either one matching fires.
        (["0 0 1 * MON"], 7 * DAY),
    ],
)
def test_the_interval_is_the_true_longest_gap(crons: list[str], minutes: int) -> None:
    assert cron_interval_minutes(crons) == minutes


@pytest.mark.parametrize("crons", [
    [], ["not a cron"], ["0 7 * * *", "not a cron"], ["0 7 * * FUNDAY"], ["0 7 * * FRI-MON"], ["0 25 * * *"],
    ["*/0 * * * *"], ["1/ * * * *"], ["0 0 30 2 *"], ["MON 7 * * *"], ["+5 7 * * *"], ["1_0 7 * * *"], ["*/MON 7 * * *"],
    ["0 7 * * */MON"]])
def test_an_unreadable_or_impossible_cron_has_no_interval(crons: list[str]) -> None:
    assert cron_interval_minutes(crons) is None


@pytest.mark.parametrize("text", [
    "on:\n  schedule:\n    - cron: '0 7 * * *'  # daily\n",
    "on:\n  schedule:\n    - cron: 0 7 * * * # daily\n",
    "'on':\n  schedule:\n  -   cron: \"0 7 * * *\"\n",
    "on: {schedule: [{cron: '0 7 * * *'}]}\n",
    "on:\n  schedule:\n    - timezone: Europe/Paris\n      cron: '0 7 * * *'\n",
    "on:\n  schedule:\n    -\n      cron: >-\n        0 7 * * *\n",
    "on:\n  schedule: &s\n    - cron: '0 7 * * *'\n",
])
def test_every_yaml_spelling_of_a_schedule_is_read(text: str) -> None:
    assert [schedule.cron for schedule in read_schedule(text)] == ["0 7 * * *"]


@pytest.mark.parametrize("text", [
    "on: push\n", "on: [push, pull_request]\n", "on:\n  pull_request:\n", "on:\n",
    "on:\n  push:\n# - cron: '0 7 * * *'\njobs:\n  a:\n    schedule:\n      - cron: '0 7 * * *'\n",
])
def test_a_workflow_without_a_schedule_trigger_declares_none(text: str) -> None:
    assert read_schedule(text) == []


@pytest.mark.parametrize("text", [
    "", "- a\n", "on: schedule\n", "on: [push, schedule]\n", "on:\n  schedule:\n", "on:\n  schedule: []\n",
    "on:\n  schedule:\n    cron: '0 7 * * *'\n", "on:\n  schedule:\n    - cron: '0 7 * * *'\n    - corn: x\n",
    "on:\n  schedule:\n    - cron: '0 7 * * *\n",
    "on:\n  schedule:\n    - cron: '0 7 * * *'\non: push\n",
    "on:\n  schedule:\n    - {cron: '0 7 * * *', timezone: 5}\n",
    # Each of these makes PyYAML raise something other than a YAMLError.
    "a: !!bool zz\n", "a: !!int ''\n", "a: !!timestamp zz\n", "a: " + "[" * 3000 + "]" * 3000,
])
def test_an_unreadable_schedule_raises_and_never_stops_a_caller_of_schedule_crons(text: str) -> None:
    with pytest.raises(ValueError):
        read_schedule(text)
    # A caller that publishes many workflows in one run asks this way, and reports None as unreadable.
    # An exception here would stop it for all of them.
    assert cron_interval_minutes(schedule_crons(text)) is None


def test_fires_follow_the_declared_timezone_across_daylight_saving() -> None:
    text = "on:\n  schedule:\n    - {cron: '30 5 * * *', timezone: America/New_York}\n    - cron: '0 12 9 * *'\n"
    schedules = read_schedule(text)
    assert schedules == [Schedule("30 5 * * *", "America/New_York"), Schedule("0 12 9 * *")]
    # Clocks went forward on 8 March 2026: 05:30 is 10:30 UTC before and 09:30 UTC from then on.
    fires = last_fires(schedules, datetime(2026, 3, 9, 13, tzinfo=timezone.utc), 4)
    assert [fire.astimezone(timezone.utc).strftime("%d %H:%M") for fire in fires] == [
        "09 12:00", "09 09:30", "08 09:30", "07 10:30"]


@pytest.mark.parametrize("schedule", [
    Schedule("nonsense"), Schedule("0 0 30 2 *"), Schedule("0 7 * * *", "Mars/Olympus"), Schedule("0 7 * * *", "../x"),
    Schedule("0 0 7 * * *")])
def test_a_schedule_that_cannot_be_followed_raises(schedule: Schedule) -> None:
    with pytest.raises(ValueError):
        last_fires([schedule], datetime(2026, 3, 9, tzinfo=timezone.utc), 1)
