"""Each test names the production failure it prevents. The answers have the shape GitHub gave on 2026-12-29."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from nousergon_lib.review_request import Request, review_request

T0 = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
HOME = {"full_name": "Example/a"}
ONE, TWO = "1" * 40, "2" * 40


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def text(minutes: float) -> str:
    return at(minutes).strftime("%Y-%m-%dT%H:%M:%SZ")


class GitHub:
    """One pull request that asks for a review: pushed at 0, labelled at 1. A path nobody knows fails."""

    def __init__(self) -> None:
        self.pull: dict[str, Any] = {"state": "open", "draft": False, "labels": [{"name": "size:small"}, {"name": "judge me"}],
                                     "head": {"ref": "topic/x", "sha": ONE, "repo": HOME}, "base": {"repo": HOME}}
        self.pushes: list[dict[str, Any]] = [{"after": ONE, "timestamp": text(0)}]
        self.events: list[dict[str, Any]] = [{"event": "assigned", "created_at": text(0)}]
        self.reviews: list[dict[str, Any]] = []
        self.label(1)

    def push(self, sha: str, minutes: float) -> None:
        self.pull["head"]["sha"] = sha
        self.pushes.insert(0, {"after": sha, "timestamp": text(minutes)})

    def label(self, minutes: float, name: str = "judge me", event: str = "labeled") -> None:
        self.events.append({"event": event, "label": {"name": name}, "created_at": text(minutes)})

    def vote(self, state: str, minutes: float, *, who: str = "judge[bot]") -> None:
        self.reviews.append({"user": {"login": who}, "state": state, "commit_id": self.pull["head"]["sha"], "submitted_at": text(minutes)})

    def get(self, path: str) -> tuple[object, str]:
        if path == "/repos/example/a/pulls/7":
            return self.pull, ""
        if path == "/repos/Example/a/activity?per_page=100&ref=refs%2Fheads%2Ftopic%2Fx":
            return self.pushes, '<https://next>; rel="next"'
        rows = {"/repos/Example/a/issues/7/events": self.events, "/repos/Example/a/pulls/7/reviews": self.reviews}[path.partition("?")[0]]
        page = int(path.rpartition("page=")[2])  # one row a page, so a reader that stops early misses the newest
        return rows[page - 1:page], '<https://next>; rel="next"' if page < len(rows) else ""

    def ask(self) -> Request | None:
        return review_request(self.get, "example/a", 7, "judge me", "judge[bot]")


@pytest.fixture
def github() -> GitHub:
    return GitHub()


def test_a_wait_starts_before_the_newest_commit_the_label_or_the_end_of_the_draft(github: GitHub) -> None:
    assert github.ask() == Request(ONE, at(1), None, at(1))
    github.push(TWO, 5)
    assert github.ask() == Request(TWO, at(5), None, at(5))
    github.label(6, "judge me", "unlabeled")
    github.label(7)
    github.label(8, "other")
    assert github.ask() == Request(TWO, at(7), None, at(7))
    github.events.append({"event": "ready_for_review", "created_at": text(9)})
    assert github.ask() == Request(TWO, at(9), None, at(9))


@pytest.mark.parametrize("verdict", ["APPROVED", "CHANGES_REQUESTED"])
def test_a_verdict_is_missed_or_outlives_its_commit(github: GitHub, verdict: str) -> None:
    github.vote("CHANGES_REQUESTED", 2)
    github.vote(verdict, 3)
    github.vote("COMMENTED", 4)
    github.vote("DISMISSED", 4, who="somebody")
    github.reviews.append({"user": None, "state": "APPROVED", "commit_id": ONE, "submitted_at": text(4)})
    assert github.ask() == Request(ONE, at(1), verdict, at(3))
    github.push(TWO, 5)
    assert github.ask() == Request(TWO, at(5), None, at(5))


def test_a_vote_that_was_taken_back_or_is_not_the_reviewers_counts(github: GitHub) -> None:
    github.vote("APPROVED", 2, who="somebody")
    github.vote("DISMISSED", 3)
    assert github.ask() == Request(ONE, at(1), None, at(1))


def test_a_second_opinion_is_never_seen_as_open(github: GitHub) -> None:
    github.vote("CHANGES_REQUESTED", 2)
    github.label(3)
    assert github.ask() == Request(ONE, at(3), None, at(3))
    github.vote("APPROVED", 4)
    github.label(5)  # an approval stands: the merge gate counts it too
    assert github.ask() == Request(ONE, at(5), "APPROVED", at(4))


@pytest.mark.parametrize("over", [{"state": "closed"}, {"draft": True}, {"labels": [{"name": "other"}]},
                                  {"head": {"ref": "topic/x", "sha": ONE, "repo": {"full_name": "outsider/a"}}},
                                  {"head": {"ref": "topic/x", "sha": ONE, "repo": None}}])
def test_a_change_without_a_request_is_seen_as_awaiting_review(github: GitHub, over: dict[str, Any]) -> None:
    github.pull.update(over)
    assert github.ask() is None


def test_a_gap_in_githubs_answer_hides_a_review_or_makes_up_a_time(github: GitHub) -> None:
    github.vote("APPROVED", 2)
    gaps: list[tuple[dict[str, Any], str, object]] = [
        (github.pull, "state", None), (github.pull, "draft", None), (github.pull, "labels", None),
        (github.pull, "head", {"ref": "topic/x", "sha": ONE}), (github.pull, "head", {"ref": "topic/x", "sha": ONE, "repo": {"full_name": ""}}),
        (github.pull, "base", {"repo": {"full_name": None}}), (github.pushes[0], "after", TWO), (github.pushes[0], "timestamp", None),
        (github.events[-1], "label", None), (github.events[-1], "label", {"name": "renamed"}), (github.events[-1], "created_at", "2026-12-20"),
        (github.reviews[0], "state", "NEW"), (github.reviews[0], "commit_id", None),
        (github.reviews[0], "submitted_at", None), (github.reviews[0], "submitted_at", "2026-12-20T12:00:00")]
    for row, key, value in gaps:
        good = row[key]
        row[key] = value
        with pytest.raises((LookupError, ValueError)):
            github.ask()
        row[key] = good
    assert github.ask() == Request(ONE, at(1), "APPROVED", at(2))
