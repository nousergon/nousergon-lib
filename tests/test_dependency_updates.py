"""dependency_updates: a small update never waits without an alarm, and nothing else is asked for."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from nousergon_lib.dependency_updates import Settings, run
from tests.test_merge_policy import HEAD, dependabots

NOW = datetime(2027, 1, 20, tzinfo=timezone.utc)
SMALL = "version-update:semver-patch"


def _look(capsys, *, days=5, kind=SMALL, answer=None, broken="", **fields):
    """One repository `bad` that can't be read when asked for, then `app` with one pull request."""
    pull, commit = dependabots(kind)
    pull |= {"number": 7, "created_at": (NOW - timedelta(days=days)).isoformat()} | fields
    answers = {"/repos/o/app/pulls?state=open&per_page=100&page=1": [pull], "/repos/o/app/pulls?state=open&per_page=100&page=2": [],
               "/repos/o/app/pulls/7": pull, f"/repos/o/app/commits/{HEAD}": commit}
    asked = []

    def merge(name, number, head):
        asked.append((name, number, head))
        return answer or {"outcome": "ok"}

    settings = Settings.model_validate({"agent_pr_function": {"name": "f", "region": "r"}, "owner": "o",
                                        "repositories": [*([broken] if broken else []), "app"]})
    code = run(settings, answers.__getitem__, merge, NOW, "t")
    return code, [json.loads(line)["outcome"] for line in capsys.readouterr().out.splitlines()], asked


def test_a_small_update_waits_for_ever_because_nobody_asks_for_its_merge(capsys):
    assert _look(capsys) == (0, ["merged"], [("app", 7, HEAD)])


@pytest.mark.parametrize(("case", "outcomes"), [
    ({"days": 2}, ["young"]),
    ({"kind": "version-update:semver-major"}, ["needs_review"]),
    ({"labels": [{"name": "gate:operator"}]}, ["asked_owner"]),
    ({"user": {"login": "somebody"}}, []),
])
def test_a_new_large_or_held_update_is_merged_by_itself(capsys, case, outcomes):
    assert _look(capsys, **case) == (0, outcomes, [])


@pytest.mark.parametrize(("days", "code", "outcome"), [(14, 0, "waiting"), (15, 1, "late")])
def test_a_small_update_that_stays_red_goes_unnoticed(capsys, days, code, outcome):
    refused = {"outcome": "refused", "reason": "checks_not_green", "checks": ["test"]}
    assert _look(capsys, days=days, answer=refused)[:2] == (code, [outcome])


def test_a_repository_that_cannot_be_read_hides_the_others_or_itself(capsys):
    assert _look(capsys, broken="bad") == (1, ["failed", "merged"], [("app", 7, HEAD)])
