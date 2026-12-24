import pytest

from nousergon_lib.cron import schedule_crons


def test_schedule_crons_strips_only_comments_outside_quotes() -> None:
    text = """
    schedule:
      - cron: '0 7 * * 1-5' # weekday run
      - cron: "15 8 * * *" # quoted expression
      - cron: '30 9 * * * # retained'
    """

    assert schedule_crons(text) == [
        "0 7 * * 1-5",
        "15 8 * * *",
        "30 9 * * * # retained",
    ]


DAILY = "on:\n  schedule:\n    - cron: '0 7 * * *'\n"
UNSCHEDULED = "on:\n  pull_request:\n"
NO_CRON = "on:\n  schedule:\n"


def test_schedule_crons_reads_only_scheduled_workflows() -> None:
    assert schedule_crons(UNSCHEDULED) == []
    assert schedule_crons(DAILY) == ["0 7 * * *"]


# --- Fallback is the MIN of per-expression averages, never a rate sum -------


def test_a_schedule_key_without_cron_entries_declares_no_crons() -> None:
    assert schedule_crons(NO_CRON) == []


def test_a_cron_line_in_a_workflow_without_a_schedule_key_is_not_a_schedule() -> None:
    assert schedule_crons("on:\n  push:\n# - cron: '0 7 * * *'\nsteps:\n  - cron: '0 7 * * *'\n") == []


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("    - cron: 0 7 * * * # daily", "0 7 * * *"),
        ("    - cron: '0 7 * * *'   # daily", "0 7 * * *"),
        ('    - cron: "0 7 * * *"', "0 7 * * *"),
        ("    - cron: '0 7 * * *", "0 7 * * *"),
    ],
)
def test_cron_line_unquoting(line: str, expected: str) -> None:
    assert schedule_crons(f"on:\n  schedule:\n{line}\n") == [expected]
