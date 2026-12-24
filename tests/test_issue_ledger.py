"""Each test names the production failure it prevents. The answers have the shape GitHub gave on 2026-12-24; names are invented."""

from __future__ import annotations

import io
import json
import re
import urllib.error
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.message import Message
from typing import Any

import psycopg2
import pytest

from nousergon_lib import issue_ledger
from nousergon_lib.run_check import Measurement

T0 = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
SETTINGS = issue_ledger.Settings.model_validate({
    "org": "example", "start_labels": ["started", "asked"], "holding_labels": ["started"], "track_repository": "plans",
    "claims": ["SELECT repo, number, 'queue', since FROM public.claimed"], "run_records": [r"https://runs\.example/\d+"], "quiet_hours": 24, "left_out": {"old": "archived soon"}})


def iso(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


class World:
    """GitHub, as the REST lists show it. Every change also moves ``updated_at``, as GitHub does."""

    def __init__(self) -> None:
        self.now = T0
        self.items: dict[tuple[str, int], dict[str, Any]] = {}
        self.events: dict[str, list[dict[str, Any]]] = {}
        self.moved: dict[tuple[str, int], tuple[str, int]] = {}
        self.broken = ""
        self.asked: list[str] = []

    def add(self, repo: str, number: int, *, body: str = "", pull: bool = False) -> dict[str, Any]:
        item = {
            "node_id": f"{'PR' if pull else 'I'}_{repo}{number}", "number": number, "state": "open", "state_reason": None,
            "repository_url": f"https://api.github.com/repos/example/{repo}", "body": body, "user": {"login": "ann"},
            "html_url": f"https://github.com/example/{repo}/{'pull' if pull else 'issues'}/{number}", "labels": [],
            "created_at": iso(self.now), "updated_at": iso(self.now), "closed_at": None, "closed_by": None, "assignees": [],
            "sub_issues_summary": {"total": 0, "completed": 0}, "parent_issue_url": None,
            **({"pull_request": {"merged_at": None}} if pull else {})}
        self.items[repo, number] = item
        self.events[item["node_id"]] = []
        for name in re.findall(r"(?<!\w)#(\d+)", body) if pull else []:
            self.events[self.items[repo, int(name)]["node_id"]].append(
                {"event": "cross-referenced", "created_at": iso(self.now), "source": {"type": "issue", "issue": item}})
        return item

    def event(self, item: dict[str, Any], kind: str, **fields: object) -> None:
        item["updated_at"] = iso(self.now)
        events = self.events[item["node_id"]]
        events.append({"event": kind, "id": len(events) + 1, "created_at": iso(self.now), "actor": {"login": "bob"}, **fields})

    def label(self, item: dict[str, Any], name: str, *, on: bool = True) -> None:
        item["labels"] = [*item["labels"], {"name": name}] if on else [one for one in item["labels"] if one["name"] != name]
        self.event(item, "labeled" if on else "unlabeled", label={"name": name})

    def say(self, item: dict[str, Any], body: str, *, who: str = "bob", trust: str = "MEMBER") -> None:
        self.event(item, "commented", body=body, html_url=f"{item['html_url']}#said", author_association=trust,
                   user={"login": who, "type": "User"})

    def close(self, item: dict[str, Any], *, reason: str | None = "completed", merged: bool = False) -> None:
        item.update(state="closed", closed_at=iso(self.now), closed_by={"login": "bob"}, state_reason=reason)
        if merged:
            item["pull_request"]["merged_at"] = iso(self.now)
        self.event(item, "closed")

    def api(self, _method: str, path: str, _token: str) -> tuple[object, str]:
        self.asked.append(path)
        if self.broken and self.broken in path:
            raise urllib.error.HTTPError(path, 502, "secret text", Message(), None)
        if timeline := re.search(r"/repos/example/(\w+)/issues/(\d+)/timeline", path):
            return self.events[self.items[timeline[1], int(timeline[2])]["node_id"]], ""
        repo = path.split("/")[3]
        since = re.search(r"since=(\S+)", path)
        found = [item for (name, _), item in self.items.items() if name == repo
                 and ("state=all" in path or item["state"] == "open") and (not since or item["updated_at"] >= since[1])]
        first, page = path.endswith("page=2"), found[1:] if path.endswith("page=2") else found[:1]
        return page, "" if first or len(found) < 2 else f'<{path}&page=2>; rel="next"'

    def urlopen(self, request: Any, *, absent_ok: bool) -> io.BytesIO:
        assert absent_ok
        place = re.search(r"/repos/example/(\w+)/issues/(\d+)$", request.full_url)
        assert place
        key = (place[1], int(place[2]))
        if (item := self.items.get(self.moved.get(key, key))) is None:
            raise urllib.error.HTTPError(request.full_url, 404, "secret text", Message(), None)
        return io.BytesIO(json.dumps(item).encode())


class Ledger:
    def __init__(self, world: World, url: str) -> None:
        self.world, self.url = world, url

    def run(self, hours: float = 1) -> dict[str, Measurement]:
        """A pass, ``hours`` after whatever happened last."""
        self.world.now += timedelta(hours=hours)
        return {one.key: one for one in issue_ledger.measure(SETTINGS, "issue-ledger", "console", True, self.world.now)}

    def ask(self, query: str) -> list[tuple[Any, ...]]:
        with closing(psycopg2.connect(self.url)) as conn, conn, conn.cursor() as cursor:
            cursor.execute(query)
            return cursor.fetchall()

    def items(self) -> dict[str, tuple[Any, ...]]:
        rows = self.ask("SELECT split_part(repo, '/', 2) || '#' || number, state, waits_for, evidence FROM console.issue_item")
        return {row[0]: row[1:] for row in rows}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    world = World()
    monkeypatch.setattr(issue_ledger, "api_json", world.api)
    monkeypatch.setattr(issue_ledger, "safe_urlopen", world.urlopen)
    monkeypatch.setattr(issue_ledger, "org_repos", lambda _org, _token: [
        {"full_name": f"example/{name}", "name": name, "archived": name == "past"} for name in ("a", "b", "plans", "old", "past")])
    return world


@pytest.fixture
def ledger(world: World, server: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Ledger]:
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("DATABASE_URL", server)
    with closing(psycopg2.connect(server)) as conn, conn, conn.cursor() as cursor:
        cursor.execute("DROP SCHEMA IF EXISTS nousergon CASCADE; DROP SCHEMA IF EXISTS console CASCADE")
        cursor.execute("DROP TABLE IF EXISTS public.claimed; CREATE TABLE public.claimed (repo text, number int, since timestamptz)")
    yield Ledger(world, server)


def test_finished_and_dropped_issues_leave_the_books_out_of_balance(world: World, ledger: Ledger) -> None:
    merged, recorded, linked, dropped, unproven, untouched = (world.add("a", number) for number in range(1, 7))
    pull = world.add("a", 7, body="Closes #1", pull=True)
    praxis = world.add("b", 1, body="Tracker: a-I3", pull=True)
    for item in (recorded, linked, dropped, unproven):
        world.label(item, "started")
    first = ledger.run()
    assert (first["books"].state, first["started"].value, first["in_progress"].value) == ("ok", 5, 5)
    world.close(pull, merged=True)
    world.close(merged)
    world.say(recorded, "Seen working: https://runs.example/42")
    world.close(recorded)
    world.close(praxis, merged=True)
    world.say(linked, f"Landed: {praxis['html_url']}")
    world.close(linked)
    world.say(dropped, "Not needed any more.")
    world.close(dropped, reason="not_planned")
    world.close(unproven)
    world.close(untouched)
    second = ledger.run()
    assert (second["books"].state, second["books"].detail) == ("ok", "5 items agree with GitHub in 3 repositories")
    assert ledger.items() == {
        "a#1": ("done", None, pull["html_url"]), "a#2": ("done", None, "https://runs.example/42"),
        "a#3": ("done", None, praxis["html_url"]), "a#4": ("dropped", None, f"{dropped['html_url']}#said"),
        "a#5": ("waiting", "proof", None)}
    assert second["proven_percent"].value == 75
    with pytest.raises(psycopg2.errors.RaiseException):
        ledger.ask("DELETE FROM nousergon.issue_move RETURNING 1")


def test_an_issue_whose_only_pull_request_was_abandoned_long_ago_is_lost(world: World, ledger: Ledger) -> None:
    issue = world.add("a", 1)
    world.close(world.add("a", 2, body="Tracker: #1", pull=True), reason=None)
    world.now += timedelta(days=90)
    ledger.run()
    assert ledger.items() == {"a#1": ("waiting", "a new owner", None)}
    # And one that a worker leaves without a word is found by the clock.
    world.label(issue, "started")
    ledger.run()
    assert ledger.items()["a#1"][0] == "in progress"
    ledger.run(hours=24)
    assert ledger.items()["a#1"] == ("waiting", "a new owner", None)


def test_a_failed_page_leaves_a_hole_in_the_ledger(world: World, ledger: Ledger) -> None:
    ledger.run()
    world.now += timedelta(hours=1)
    issue = world.add("b", 1)
    world.label(issue, "started")
    world.label(issue, "started", on=False)
    world.add("b", 2)
    world.broken = "page=2"
    with pytest.raises(urllib.error.HTTPError):
        ledger.run()
    assert (ledger.items(), ledger.ask("SELECT count(*) FROM nousergon.issue_pass")) == ({}, [(1,)])
    world.broken = ""
    # Its start is over and GitHub lists it as an ordinary open issue, so only reading that hour again finds it.
    assert ledger.run()["books"].state == "ok"
    assert ledger.items() == {"b#1": ("waiting", "a new owner", None)}


def test_an_item_freezes_when_github_no_longer_shows_its_start(world: World, ledger: Ledger) -> None:
    finished, claimed, other = world.add("a", 1), world.add("a", 2), world.add("b", 1)
    world.now += timedelta(hours=1)
    # The names that GitHub does not turn into links: its timeline never shows these two pull requests.
    pull, second = world.add("b", 2, body="Closes a-I1", pull=True), world.add("a", 4, body="**Tracker:** b#1", pull=True)
    ledger.ask("INSERT INTO public.claimed VALUES ('example/a', 2, '2026-12-01T13:00:00Z') RETURNING 1")
    ledger.run()
    assert {name: row[0] for name, row in ledger.items().items()} == dict.fromkeys(["a#1", "a#2", "b#1"], "in progress")
    world.close(pull, merged=True)
    world.close(second, merged=True)
    ledger.ask("DELETE FROM public.claimed RETURNING 1")
    ledger.run()
    assert {row[:2] for row in ledger.items().values()} == {("waiting", "a new owner")}
    # Days later, long after both pull requests left the list of changes, a person closes the issue.
    world.now += timedelta(days=3)
    world.close(finished)
    world.say(claimed, "Waiting for: the vendor until 2027-02-29")
    world.say(other, "Waiting for: the vendor until 2027-02-28")
    ledger.run()
    for _ in range(2):
        assert ledger.run()["books"].state == "ok"
        assert ledger.items() == {"a#1": ("done", None, pull["html_url"]),
                                  "a#2": ("waiting", "the vendor", f"{claimed['html_url']}#said"),
                                  "b#1": ("waiting", "the vendor", f"{other['html_url']}#said")}
    assert ledger.ask("SELECT until::text FROM console.issue_item WHERE waits_for = 'the vendor' ORDER BY repo") == [(None,), ("2027-02-28",)]
    assert ledger.ask("SELECT max(seq) FROM nousergon.issue_move") == [(3,)]


def test_a_moved_or_deleted_issue_vanishes(world: World, ledger: Ledger) -> None:
    moved, deleted = world.add("a", 1), world.add("a", 2)
    for item in (moved, deleted):
        world.label(item, "started")
    ledger.run()
    del world.items["a", 1], world.items["a", 2]
    world.items["b", 9] = {**moved, "node_id": "I_new", "number": 9, "repository_url": "https://api.github.com/repos/example/b",
                           "html_url": "https://github.com/example/b/issues/9"}
    world.events["I_new"], world.moved["a", 1] = world.events["I_a1"], ("b", 9)
    for _ in range(2):  # the second pass finds it at its new place
        assert ledger.run()["books"].state == "ok"
        assert ledger.items() == {"b#9": ("in progress", None, None), "a#2": ("waiting", "cannot be found", None)}
    assert ledger.ask("SELECT count(DISTINCT item), max(seq) FROM nousergon.issue_move") == [(2, 2)]


def test_a_reopened_issue_stays_done(world: World, ledger: Ledger) -> None:
    issue, pull = world.add("a", 1), world.add("a", 2, body="Fixes #1", pull=True)
    ledger.run()
    world.close(pull, merged=True)
    world.close(issue)
    ledger.run()
    issue.update(state="open", closed_at=None, state_reason="reopened")
    world.event(issue, "reopened")
    assert ledger.run()["books"].state == "ok"
    # The fix did not work, so the old merge is no proof for closing it again. Naming that merge anew is.
    world.close(issue)
    ledger.run()
    assert ledger.items() == {"a#1": ("waiting", "proof", None)}
    world.say(issue, f"It was the wrong alarm; {pull['html_url']} holds.")
    ledger.run()
    assert ledger.items() == {"a#1": ("done", None, pull["html_url"])}
    moves = "SELECT from_state, to_state FROM nousergon.issue_move WHERE number = 1 ORDER BY seq"
    assert ledger.ask(moves) == [("pool", "in progress"), ("in progress", "done"), ("done", "waiting"),
                                 ("waiting", "waiting"), ("waiting", "done")]


def test_a_remark_or_an_outsider_ends_an_issue(world: World, ledger: Ledger) -> None:
    thanked, outside, late = (world.add("a", number) for number in range(1, 4))
    for item in (thanked, outside, late):
        world.label(item, "started")
    ledger.run()
    world.say(thanked, "I need this.", who="ann")
    world.say(outside, "Seen working: https://runs.example/42", trust="COLLABORATOR")
    for item in (thanked, late):
        world.close(item, reason="not_planned")
    world.close(outside)
    # In the same second: only GitHub's order of the two says that it came after the close.
    world.say(thanked, "Thanks!")
    world.say(late, "Dropped: the vendor does it now.")
    ledger.run()
    assert ledger.items() == {"a#1": ("waiting", "proof", None), "a#2": ("waiting", "proof", None),
                              "a#3": ("dropped", None, f"{late['html_url']}#said")}


def test_a_pull_request_ends_issues_that_it_did_not_finish(world: World, ledger: Ledger) -> None:
    finished, mentioned, left = world.add("a", 1), world.add("a", 2), world.add("a", 3)
    pull = world.add("a", 4, body="Closes #1\nTracker: #2", pull=True)
    unmerged = world.add("a", 5, body="Closes #3", pull=True)
    alone = world.add("a", 6, pull=True)
    # GitHub still gives old pull requests an id that does not say what they are.
    world.events["MDExOlB1bGw2"] = world.events.pop(alone["node_id"])
    alone["node_id"] = "MDExOlB1bGw2"
    ledger.run()
    kinds = ledger.ask("SELECT number, kind FROM console.issue_item ORDER BY number")
    assert kinds == [(1, "issue"), (2, "issue"), (3, "issue"), (6, "pull request")]
    world.close(pull, merged=True)
    world.close(finished)
    world.close(unmerged, reason=None)
    world.close(alone, reason=None, merged=True)
    assert ledger.run()["books"].state == "ok"
    assert (mentioned["state"], left["state"]) == ("open", "open")
    assert ledger.items() == {
        "a#1": ("done", None, pull["html_url"]), "a#2": ("waiting", "a new owner", None),
        "a#3": ("waiting", "a new owner", None), "a#6": ("done", None, alone["html_url"])}
