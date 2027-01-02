"""dependency_updates: a small update never stays open without an alarm, and nothing else is asked for."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from nousergon_lib.dependency_updates import Settings, main, run
from tests.test_merge_policy import HEAD, dependabots

NOW = datetime(2027, 1, 20, tzinfo=timezone.utc)
PATCH = "version-update:semver-patch"


def _look(capsys, *, days=(5,), kind=PATCH, answer="ok", repositories=("app",), **fields):
    """The exit status, each line's outcome and lateness, and the pull requests asked for. Only `app` can be read."""
    pulls, answers = [], {"/repos/o/app/pulls?state=open&per_page=100&page=2": []}
    for number, age in enumerate(days, 1):
        pull, answers[f"/repos/o/app/commits/{HEAD}"] = dependabots(kind)
        pulls.append(pull | {"number": number, "created_at": (NOW - timedelta(days=age)).isoformat(), "mergeable_state": "clean"} | fields)
        answers[f"/repos/o/app/pulls/{number}"] = pulls[-1]
    answers["/repos/o/app/pulls?state=open&per_page=100&page=1"] = pulls
    asked = []

    def merge(name, number, head):
        asked.append((name, number, head))
        return {"outcome": answer, "reason": "https://x/?t=private"}

    settings = Settings.model_validate({"agent_pr_function": {"name": "f", "region": "r"}, "owner": "o", "repositories": repositories})
    code = run(settings, answers.__getitem__, merge, NOW, "t")
    out = capsys.readouterr().out
    assert "private" not in out
    return code, [(row["outcome"], row.get("late")) for row in map(json.loads, out.splitlines())], asked


def test_a_small_update_stays_open_because_nobody_asks_for_its_merge(capsys):
    assert _look(capsys) == (0, [("ok", False)], [("app", 1, HEAD)])


def test_a_second_merge_meets_a_moved_main(capsys):
    assert _look(capsys, days=(5, 4)) == (0, [("ok", False), ("next_run", False)], [("app", 1, HEAD)])


@pytest.mark.parametrize(("case", "outcomes"), [
    ({"days": (2,)}, [("young", False)]),
    ({"days": (40,), "kind": "version-update:semver-major"}, [("needs_review", False)]),
    ({"labels": [{"name": "gate:operator"}]}, [("asked_owner", False)]),
    ({"mergeable_state": "behind"}, [("behind", False)]),
    ({"user": {"login": "somebody"}}, []),
])
def test_a_new_large_or_held_update_is_merged_by_itself(capsys, case, outcomes):
    assert _look(capsys, **case) == (0, outcomes, [])


@pytest.mark.parametrize(("case", "outcome"), [
    ({"answer": "refused"}, "refused"), ({"answer": "ok"}, "ok"), ({"mergeable_state": "behind"}, "behind"),
    ({"labels": [{"name": "gate:operator"}]}, "asked_owner")])
def test_a_small_update_that_stays_open_goes_unnoticed(capsys, case, outcome):
    assert _look(capsys, days=(14,), **case)[:2] == (0, [(outcome, False)])
    assert _look(capsys, days=(15,), **case)[:2] == (1, [(outcome, True)])


@pytest.mark.parametrize("answer", ["failed", None, "a private text"])
def test_a_broken_bot_looks_like_a_refusal(capsys, answer):
    assert _look(capsys, answer=answer)[:2] == (1, [("failed", False)])


def test_github_still_merges_after_the_bot_gave_up_and_a_second_merge_follows(capsys):
    assert _look(capsys, days=(5, 15), answer="failed") == (1, [("failed", False), ("next_run", True)], [("app", 1, HEAD)])


def test_a_refused_update_blocks_the_next_one(capsys):
    assert len(_look(capsys, days=(5, 4), answer="refused")[2]) == 2


def test_a_repository_that_cannot_be_read_hides_the_others_or_itself(capsys):
    assert _look(capsys, repositories=("bad", "app")) == (1, [("failed", None), ("ok", False)], [("app", 1, HEAD)])


@pytest.mark.parametrize("text", ["token: private\n", "a: [private\n"])
def test_the_text_of_a_broken_settings_file_gets_into_the_log(tmp_path, capsys, text):
    (tmp_path / "s.yaml").write_text(text)
    assert main(["--config", str(tmp_path / "s.yaml")]) == 1
    said = capsys.readouterr()
    assert json.loads(said.out)["outcome"] == "failed" and "private" not in said.out + said.err
