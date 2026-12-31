"""The ledger's rules on hand-made values, without a database or the network."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from nousergon_lib.issue_ledger import (
    DONE,
    DROPPED,
    IN_PROGRESS,
    NEW_OWNER,
    PROOF,
    SUB_ISSUES,
    WAITING,
    Claim,
    Comment,
    Event,
    History,
    Key,
    Reading,
    Row,
    Settings,
    Thing,
    _closed,
    _holding,
    disagreements,
    history,
    read_tracks,
    stand,
)

T0 = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
SETTINGS = Settings.model_validate({
    "org": "example",
    "start_labels": ["started", "asked"],
    "holding_labels": ["started"],
    "ignored_authors": ["helper"],
    "track_repository": "plans",
    "run_records": [r"https://runs\.example/\d+"],
    "quiet_hours": 24,
})


def iso(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def thing(
    number: int = 1,
    *,
    repo: str = "example/a",
    is_pull: bool = False,
    is_open: bool = True,
    author: str = "ann",
    created: datetime = T0,
    updated: datetime = T0,
    closed: datetime | None = None,
    closed_by: str | None = "bob",
    merged: bool = False,
    not_planned: bool = False,
    labels: frozenset[str] = frozenset(),
    assignees: tuple[str, ...] = (),
    names: frozenset[Key] = frozenset(),
    closes: frozenset[Key] = frozenset(),
    sub_issues: int = 0,
    open_sub_issues: bool = False,
) -> Thing:
    key = Key(repo, number)
    return Thing(
        id=f"{'PR' if is_pull else 'I'}_{repo}_{number}",
        key=key,
        url=f"https://github.com/{repo}/{'pull' if is_pull else 'issues'}/{number}",
        title=f"{repo} {number}",
        milestone=None,
        due=None,
        is_pull=is_pull,
        is_open=is_open,
        not_planned=not_planned,
        author=author,
        ours=True,
        automatic=False,
        created=created,
        updated=updated,
        closed=closed,
        closed_by=closed_by,
        merged=merged,
        labels=labels,
        assignees=assignees,
        parent=None,
        sub_issues=sub_issues,
        open_sub_issues=open_sub_issues,
        closes=closes,
        names=names,
        finish_line=False,
    )


def row(
    item: Thing,
    *,
    state: str = IN_PROGRESS,
    waits_for: str | None = None,
    owner: str | None = None,
    evidence: str | None = None,
) -> Row:
    return Row(item.id, 1, item.key, item.kind, None, state, waits_for, owner, None, evidence, (), T0, T0)


def reading_of(*things: Thing, naming: dict[Key, dict[str, Thing]] | None = None) -> Reading:
    return Reading(
        {one.key: one for one in things},
        {one.id: one for one in things},
        {} if naming is None else naming,
    )


def empty_history() -> History:
    return History((), (), (), (), None, 0, 0)


def raw(number: int = 1, *, repo: str = "example/a", is_pull: bool = False) -> dict[str, Any]:
    return {
        "node_id": f"{'PR' if is_pull else 'I'}_{repo}_{number}",
        "number": number,
        "title": f"{repo} {number}",
        "milestone": None,
        "state": "open",
        "state_reason": None,
        "repository_url": f"https://api.github.com/repos/{repo}",
        "body": "",
        "user": {"login": "ann", "type": "User"},
        "author_association": "MEMBER",
        "html_url": f"https://github.com/{repo}/{'pull' if is_pull else 'issues'}/{number}",
        "labels": [],
        "created_at": iso(T0),
        "updated_at": iso(T0),
        "closed_at": None,
        "closed_by": None,
        "assignees": [],
        "sub_issues_summary": {"total": 0, "completed": 0},
        "parent_issue_url": None,
        **({"pull_request": {"merged_at": None}} if is_pull else {}),
    }


def test_disagreements_names_every_missing_start_and_mismatched_state() -> None:
    assigned = thing(1, assignees=("ann",))
    labeled = thing(2, labels=frozenset({"started"}))
    issue = thing(3)
    pull = thing(4, is_pull=True, names=frozenset({issue.key}))
    orphan = thing(5, is_pull=True)
    ended_issue = thing(6)
    ended_pull = thing(7, is_pull=True)
    closed = thing(8, is_open=False, closed=T0)
    reading = reading_of(assigned, labeled, issue, pull, orphan, ended_issue, ended_pull, closed,
                         naming={issue.key: {pull.id: pull}})
    rows = {
        ended_issue.id: row(ended_issue, state=DONE),
        ended_pull.id: row(ended_pull, state=DONE),
        closed.id: row(closed, state=IN_PROGRESS),
    }
    assert disagreements(reading, rows, SETTINGS) == sorted([
        f"{assigned.key} started, not on the ledger",
        f"{labeled.key} started, not on the ledger",
        f"{issue.key} started, not on the ledger",
        f"{orphan.key} started, not on the ledger",
        f"{ended_issue.key} is open, the ledger says done",
        f"{ended_pull.key} is open, the ledger says done",
        f"{closed.key} is closed, the ledger says in progress",
    ])


def test_disagreements_leaves_agreeing_items_and_dropped_pull_requests_alone() -> None:
    started = thing(1)
    named = thing(2)
    pull = thing(3, is_pull=True, names=frozenset({named.key}))
    dropped_pull = thing(4, is_pull=True)
    unproven = thing(5, is_open=False, closed=T0)
    idle = thing(6)
    reading = reading_of(started, named, pull, dropped_pull, unproven, idle)
    rows = {
        started.id: row(started, state=IN_PROGRESS),
        named.id: row(named, state=IN_PROGRESS),
        dropped_pull.id: row(dropped_pull, state=DROPPED),
        unproven.id: row(unproven, state=WAITING, waits_for=PROOF),
    }
    assert disagreements(reading, rows, SETTINGS) == []


def test_holding_prefers_a_claim_then_an_assignee_then_an_open_pull_request() -> None:
    item = thing(1, assignees=("ann",))
    pull = thing(2, is_pull=True, author="bob")
    claim = Claim(item.key, "claire", T0)
    assert _holding(item, [pull], [claim], SETTINGS) == (True, "claire", claim)
    assert _holding(item, [pull], [], SETTINGS) == (True, "ann", None)
    assert _holding(thing(1), [pull], [], SETTINGS) == (True, "bob", None)


def test_holding_ignores_ended_claims_and_unusable_pull_requests() -> None:
    ended = Claim(Key("example/a", 1), "claire", T0, ended=T0 + timedelta(minutes=5))
    closed_pull = thing(2, is_pull=True, is_open=False, closed=T0, author="bob")
    ignored_pull = thing(3, is_pull=True, author="helper")
    other_org_pull = thing(4, is_pull=True, repo="elsewhere/a", author="bob")
    assert _holding(thing(1), [], [ended], SETTINGS) == (False, None, None)
    assert _holding(thing(1), [closed_pull], [], SETTINGS) == (False, None, None)
    assert _holding(thing(1), [ignored_pull], [], SETTINGS) == (False, None, None)
    assert _holding(thing(1), [other_org_pull], [], SETTINGS) == (False, None, None)


def test_a_holding_label_holds_without_naming_anybody() -> None:
    item = thing(1, labels=frozenset({"started"}))
    assert _holding(item, [], [], SETTINGS) == (True, None, None)


def test_stand_waits_for_a_new_owner_since_the_latest_of_its_events() -> None:
    item = thing(1)
    begun = [Event("started", T0, "ann")]
    closed_pull = thing(2, is_pull=True, is_open=False, closed=T0 + timedelta(hours=2), author="bob")
    result = stand(item, empty_history(), [closed_pull], None, begun, None, SETTINGS, T0 + timedelta(hours=3))
    assert (result.state, result.waits_for, result.at, result.event_id) == (
        WAITING, NEW_OWNER, closed_pull.closed, f"{closed_pull.id}:closed")

    ended_claim = Claim(item.key, "claire", T0 + timedelta(minutes=10), ended=T0 + timedelta(hours=3))
    result = stand(item, empty_history(), [], ended_claim, begun, None, SETTINGS, T0 + timedelta(hours=4))
    assert (result.state, result.waits_for, result.at, result.event_id) == (
        WAITING, NEW_OWNER, ended_claim.ended, f"claim:claire@{ended_claim.since.isoformat()}:ended")

    open_pull = thing(3, is_pull=True, author="helper", updated=T0 + timedelta(hours=2))
    result = stand(item, empty_history(), [open_pull], None, begun, None, SETTINGS, T0 + timedelta(hours=3))
    assert (result.state, result.at, result.event_id) == (WAITING, T0, "started")


def test_stand_quiet_hours_end_and_an_open_pull_request_starts_them_again() -> None:
    item = thing(1, labels=frozenset({"started"}))
    begun = [Event("started", T0, "ann")]
    quiet_at = T0 + timedelta(hours=SETTINGS.quiet_hours)
    before = stand(item, empty_history(), [], None, begun, None, SETTINGS, quiet_at - timedelta(seconds=1))
    assert (before.state, before.owner) == (IN_PROGRESS, "ann")
    at = stand(item, empty_history(), [], None, begun, None, SETTINGS, quiet_at)
    assert (at.state, at.waits_for) == (WAITING, NEW_OWNER)

    pull = thing(2, is_pull=True, author="bob", updated=T0 + timedelta(hours=12))
    pull_quiet = pull.updated + timedelta(hours=SETTINGS.quiet_hours)
    assert stand(item, empty_history(), [pull], None, begun, None, SETTINGS, quiet_at).state == IN_PROGRESS
    assert stand(item, empty_history(), [pull], None, begun, None, SETTINGS,
                 pull_quiet - timedelta(seconds=1)).state == IN_PROGRESS
    assert stand(item, empty_history(), [pull], None, begun, None, SETTINGS, pull_quiet).state == WAITING


def test_a_closed_track_waits_for_its_open_parts_only_in_the_track_repository() -> None:
    track = thing(1, repo="example/plans", is_open=False, closed=T0, labels=frozenset({"track:console"}),
                  open_sub_issues=True)
    result = _closed(track, empty_history(), [], None, SETTINGS)
    assert (result.state, result.waits_for, result.at, result.event_id, result.owner) == (
        WAITING, SUB_ISSUES, T0, f"{track.id}:closed", "bob")

    elsewhere = thing(1, is_open=False, closed=T0, labels=frozenset({"track:console"}), open_sub_issues=True)
    assert (_closed(elsewhere, empty_history(), [], None, SETTINGS).state,
            _closed(elsewhere, empty_history(), [], None, SETTINGS).waits_for) == (WAITING, PROOF)

    complete = thing(1, repo="example/plans", is_open=False, closed=T0, labels=frozenset({"track:console"}),
                     open_sub_issues=False)
    assert (_closed(complete, empty_history(), [], None, SETTINGS).state,
            _closed(complete, empty_history(), [], None, SETTINGS).waits_for) == (WAITING, PROOF)


def test_a_pull_request_closed_without_a_merge_is_not_done() -> None:
    pull = thing(1, is_pull=True, is_open=False, closed=T0, merged=False)
    result = _closed(pull, empty_history(), [], None, SETTINGS)
    assert (result.state, result.waits_for, result.evidence) == (WAITING, PROOF, None)
    merged = replace(pull, merged=True)
    assert _closed(merged, empty_history(), [], None, SETTINGS).state == DONE


def test_a_comment_before_the_last_reopening_is_not_proof() -> None:
    item = thing(1, is_open=False, closed=T0 + timedelta(minutes=30))
    merged_pull = thing(2, is_pull=True, is_open=False, closed=T0 + timedelta(minutes=15), merged=True)
    old_link = Comment("c1", T0 + timedelta(minutes=10), "bob", "https://github.com/example/a/issues/1#c1",
                       f"Landed: {merged_pull.url}")
    old_run = Comment("c2", T0 + timedelta(minutes=10), "bob", "https://github.com/example/a/issues/1#c2",
                      "Seen working: https://runs.example/42")
    reopened_at = T0 + timedelta(minutes=20)
    past = History((), (), (old_link, old_run), (), reopened_at, 2, 0)
    result = _closed(item, past, [merged_pull], None, SETTINGS)
    assert (result.state, result.waits_for) == (WAITING, PROOF)

    new_link = Comment("c3", T0 + timedelta(minutes=25), "bob", "https://github.com/example/a/issues/1#c3",
                       f"Landed: {merged_pull.url}")
    later = replace(past, comments=(old_link, old_run, new_link))
    assert _closed(item, later, [merged_pull], None, SETTINGS).state == DONE


def test_reading_add_keeps_the_newer_version_in_either_order() -> None:
    older = thing(1, updated=T0)
    newer = thing(1, updated=T0 + timedelta(minutes=5))
    for first, second in ((older, newer), (newer, older)):
        reading = Reading({}, {}, {})
        reading.add(first)
        reading.add(second)
        assert reading.things[older.key].updated == newer.updated
        assert reading.ids[newer.id].updated == newer.updated


def test_history_takes_only_pull_request_cross_references() -> None:
    past = history([
        {"event": "cross-referenced", "created_at": iso(T0),
         "source": {"type": "issue", "issue": raw(1)}},
        {"event": "cross-referenced", "created_at": iso(T0),
         "source": {"type": "issue", "issue": raw(2, is_pull=True)}},
    ], SETTINGS)
    assert [pull.key for pull in past.pulls] == [Key("example/a", 2)]


def test_history_leaves_out_a_stranger_and_keeps_a_bot() -> None:
    def said(identifier: int, login: str, association: str, kind: str) -> dict[str, Any]:
        return {"event": "commented", "id": str(identifier), "created_at": iso(T0),
                "html_url": f"https://github.com/example/a/issues/1#c{identifier}", "body": "hi",
                "author_association": association, "user": {"login": login, "type": kind}}

    past = history([
        said(1, "ann", "MEMBER", "User"),
        said(2, "stranger", "NONE", "User"),
        said(3, "bot", "NONE", "Bot"),
    ], SETTINGS)
    assert [(comment.who, comment.body) for comment in past.comments] == [("ann", "hi"), ("bot", "hi")]


class _TrackGitHub:
    def __init__(self, track: dict[str, Any], children: list[dict[str, Any]]) -> None:
        self.track, self.children = track, children

    def pages(self, path: str) -> Any:
        if "/sub_issues" in path:
            yield from self.children
        elif path.endswith("state=open"):
            yield self.track


def test_read_tracks_refuses_when_github_shows_fewer_parts_than_the_track_has() -> None:
    track = raw(1, repo="example/plans")
    track["labels"] = [{"name": "track:console"}]
    track["body"] = "## Goal\nIt works."
    track["sub_issues_summary"] = {"total": 2, "completed": 0}
    github = _TrackGitHub(track, [raw(2)])
    with ThreadPoolExecutor(max_workers=1) as pool, pytest.raises(ValueError, match="2 sub-issues and 1"):
        read_tracks(github, SETTINGS, T0, pool)  # type: ignore[arg-type]


def test_a_plan_item_names_each_issue_that_blocks_it_with_its_live_state_and_refuses_a_partial_list() -> None:
    from nousergon_lib import issue_ledger

    item = raw(2) | {"issue_dependencies_summary": {"blocked_by": 1, "total_blocked_by": 2}}
    done = raw(3, repo="example/b") | {"state": "closed", "state_reason": "completed", "closed_at": "2026-12-01T00:00:00Z"}

    class Stub:
        def __init__(self, shown: list[dict[str, Any]]) -> None:
            self.shown = shown

        def pages(self, path: str) -> Any:
            assert path.startswith("/repos/example/a/issues/2/dependencies/blocked_by")
            yield from self.shown

    track = issue_ledger.thing(raw(1, repo="example/plans"))
    tracks = [(track, [issue_ledger.thing(item)])]
    with ThreadPoolExecutor(max_workers=1) as pool:
        blocked = issue_ledger.blockers(Stub([raw(4), done]), tracks, pool)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="blocked by 2 issues and 1 can be read"):
            issue_ledger.blockers(Stub([raw(4)]), tracks, pool)  # type: ignore[arg-type]
    rows = issue_ledger.plan(tracks, {}, SETTINGS, T0, blocked=blocked)
    assert rows[1]["blocked_by"] == [
        {"item": "a#4", "title": "example/a 4", "url": "https://github.com/example/a/issues/4", "open": True},
        {"item": "b#3", "title": "example/b 3", "url": "https://github.com/example/b/issues/3", "open": False}]
