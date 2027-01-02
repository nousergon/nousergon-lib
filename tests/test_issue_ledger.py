"""Each test names the production failure it prevents. The answers have the shape GitHub gave on 2026-12-24; names are invented."""

from __future__ import annotations

import base64
import io
import json
import re
import urllib.error
import urllib.parse
from collections.abc import Iterator
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from email.message import Message
from typing import Any, cast

import boto3
import psycopg2
import pytest
from moto import mock_aws
from pydantic import ValidationError

from nousergon_lib import issue_ledger
from nousergon_lib.fleet_check_result import key_for
from nousergon_lib.run_check import Measurement, rows_key, store_rows

T0 = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
SETTINGS = issue_ledger.Settings.model_validate({
    "org": "example", "start_labels": ["started", "asked"], "holding_labels": ["started"], "track_repository": "plans", "priorities": "order.md",
    "claims": ["SELECT repo, number, 'queue', since FROM public.claimed"], "run_records": [r"https://runs\.example/\d+"], "quiet_hours": 24, "left_out": {"old": "archived soon"},
    "ignored_authors": ["helper"]})


def iso(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def with_records(*records: tuple[str, str]) -> issue_ledger.Settings:
    return issue_ledger.Settings.model_validate({**SETTINGS.model_dump(), "claim_records": [
        {"owner": owner, "key": key} for owner, key in records]})


def with_share(**share: object) -> issue_ledger.Settings:
    return issue_ledger.Settings.model_validate({**SETTINGS.model_dump(), "share": {
        "author": "app/some-bot", "left_out_repos": ["old"], "left_out_titles": ["skip me"], **share}})

GOAL = "## Goal\n\nIt works."
REVIEW_LABEL = "review: please / now"
REVIEW_KEY = "reviewer/items.json"


def with_reviews(settings: issue_ledger.Settings = SETTINGS, hours: float = 3) -> issue_ledger.Settings:
    return issue_ledger.Settings.model_validate({**settings.model_dump(), "reviews": {
        "key": REVIEW_KEY, "hours": hours}})


def write_record(key: str, payload: object) -> None:
    client = boto3.client("s3", region_name="us-east-1")
    if "bucket" not in [bucket["Name"] for bucket in client.list_buckets()["Buckets"]]:
        client.create_bucket(Bucket="bucket")
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    client.put_object(Bucket="bucket", Key=key, Body=body)


class World:
    """GitHub, as the REST lists show it. Every change also moves ``updated_at``, as GitHub does."""

    def __init__(self) -> None:
        self.now = T0
        self.items: dict[tuple[str, int], dict[str, Any]] = {}
        self.events: dict[str, list[dict[str, Any]]] = {}
        self.moved: dict[tuple[str, int], tuple[str, int]] = {}
        self.broken = ""
        self.asked: list[str] = []
        self.children: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.milestones: list[dict[str, Any]] = []
        self.cycles: list[list[dict[str, Any]]] = []
        self.sprints: list[list[dict[str, Any]]] = []
        self.plans: list[list[dict[str, Any]]] = []
        self.paths: list[list[dict[str, Any]]] = []
        self.merges: list[Any] = []
        self.levels: list[list[dict[str, Any]]] = []
        self.settled: list[list[dict[str, Any]]] = []
        self.live: list[list[dict[str, Any]]] = []
        self.comparisons: dict[str, str] = {}
        self.shares: list[list[dict[str, Any]]] = []
        self.reviews: list[list[dict[str, Any]]] = []
        self.incomplete = False
        self.incomplete_counts = False
        self.priorities: str | None = "Not a rank: #1\n"
        self.archived = {"past"}

    def add(self, repo: str, number: int, *, body: str = "", pull: bool = False) -> dict[str, Any]:
        item = {
            "node_id": f"{'PR' if pull else 'I'}_{repo}{number}", "number": number, "title": f"{repo} {number}", "milestone": None, "state": "open", "state_reason": None,
            "repository_url": f"https://api.github.com/repos/example/{repo}", "body": body, "user": {"login": "ann"},
            "author_association": "MEMBER", "html_url": f"https://github.com/example/{repo}/{'pull' if pull else 'issues'}/{number}", "labels": [],
            "created_at": iso(self.now), "updated_at": iso(self.now), "closed_at": None, "closed_by": None, "assignees": [],
            "sub_issues_summary": {"total": 0, "completed": 0}, "parent_issue_url": None,
            **({"pull_request": {"merged_at": None}} if pull else {})}
        self.items[repo, number] = item
        self.events[item["node_id"]] = []
        for name in re.findall(r"(?<!\w)#(\d+)", body) if pull else []:
            self.events[self.items[repo, int(name)]["node_id"]].append(
                {"event": "cross-referenced", "created_at": iso(self.now), "source": {"type": "issue", "issue": item}})
        return item

    def request(self, repo: str, number: int, *, body: str = "") -> dict[str, Any]:
        item = self.add(repo, number, body=body, pull=True)
        self.label(item, REVIEW_LABEL)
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

    def _search(self, query: str) -> list[dict[str, Any]]:
        if milestone := re.search(r'milestone:"([^"]+)"', query):
            return [item for item in self.items.values() if "pull_request" not in item
                    and (item["milestone"] or {}).get("title") == milestone[1]]
        if "no:milestone" in query:
            assert "label:ad-hoc" in query and "is:open" in query
            return [item for item in self.items.values() if not item["milestone"] and item["state"] == "open"
                    and "pull_request" not in item and {"name": "ad-hoc"} in item["labels"]]
        if rated := re.fullmatch(r'org:example is:issue label:"([^"]+)" updated:>=(\S+) created:(?:<(\S+)|(\S+)\.\.(\S+))', query):
            return [item for item in self.items.values() if "pull_request" not in item
                    and {"name": rated[1]} in item["labels"] and item["updated_at"] >= rated[2]
                    and (item["created_at"] < rated[3] if rated[3] else rated[4] <= item["created_at"] <= rated[5])]
        if closed := re.fullmatch(r"org:example is:issue closed:(\S+)\.\.(\S+)", query):
            return [item for item in self.items.values() if "pull_request" not in item
                    and item["state"] == "closed" and closed[1] <= item["closed_at"] <= closed[2]]
        span = re.search(r"merged:(\S+)", query)
        assert span
        window = span[1]
        if window.startswith(">="):
            def within(when: str) -> bool:
                return when >= window[2:]
        else:
            start, end = window.split("..")
            def within(when: str) -> bool:
                return start <= when <= end
        repos = set(re.findall(r"-repo:\S+/([^\s]+)", query))
        only = re.search(r"^repo:(\S+)", query)
        phrases = [phrase.lower() for phrase in re.findall(r'NOT "([^"]*)"', query)]
        author = re.search(r"\bauthor:(\S+)", query)
        found = []
        for item in self.items.values():
            merged_at = (item.get("pull_request") or {}).get("merged_at") or ""
            if not merged_at or not within(merged_at):
                continue
            if only and not item["repository_url"].endswith("/" + only[1]):
                continue
            if item["repository_url"].rsplit("/", 1)[-1] in repos:
                continue
            if any(phrase in item["title"].lower() for phrase in phrases):
                continue
            if author and item["user"]["login"] != author[1]:
                continue
            found.append(item)
        return found

    def api(self, _method: str, path: str, _token: str) -> tuple[object, str]:
        self.asked.append(path)
        if self.broken and self.broken in path:
            raise urllib.error.HTTPError(path, 502, "secret text", Message(), None)
        if pull := re.fullmatch(r"/repos/example/(\w+)/pulls/(\d+)", path):
            return {"merge_commit_sha": f"{int(pull[2]):040x}"}, ""
        if "/compare/" in path:
            return {"status": self.comparisons[path]}, ""
        if path == "/repos/example/plans/contents/order.md":
            if self.priorities is None:
                raise urllib.error.HTTPError(path, 404, "secret text", Message(), None)
            return {"content": base64.b64encode(self.priorities.encode()).decode()}, ""
        if timeline := re.search(r"/repos/example/(\w+)/issues/(\d+)/timeline", path):
            return self.events[self.items[timeline[1], int(timeline[2])]["node_id"]], ""
        if path.startswith("/search/issues?"):
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            query = params["q"][0]
            if params.get("per_page") == ["1"]:
                return {"incomplete_results": self.incomplete or self.incomplete_counts,
                        "total_count": len(self._search(query)), "items": []}, ""
            items, page = self._search(query), int(params.get("page", ["1"])[0])
            # GitHub gives the newest first, at most 100 in a page and 1,000 in all.
            given = sorted(items, key=lambda item: str(item["created_at"]), reverse=True)[:1000][(page - 1) * 100:page * 100]
            more = f'<{path.split("&page=")[0]}&page={page + 1}>; rel="next"' if page * 100 < min(len(items), 1000) else ""
            return {"incomplete_results": self.incomplete, "total_count": len(items), "items": given}, more
        if path.startswith("/repos/example/plans/milestones?"):
            return self.milestones, ""
        repo = path.split("/")[3]
        since = re.search(r"since=([^\s&]+)", path)
        found = [item for (name, _), item in self.items.items() if name == repo
                 and ("state=all" in path or f"state={item['state']}" in path) and (not since or item["updated_at"] >= since[1])]
        if "labels=sprint" in path:
            found = [item for item in found if {"name": "sprint"} in item["labels"]]
        if children := re.search(r"/repos/example/\w+/issues/(\d+)/sub_issues", path):
            found = self.children.get((repo, int(children[1])), [])
        first, page = path.endswith("page=2"), found[1:] if path.endswith("page=2") else found[:1]
        return page, "" if first or len(found) < 2 else f'<{path}&page=2>; rel="next"'

    def urlopen(self, request: Any, *, absent_ok: bool) -> io.BytesIO:
        assert absent_ok
        self.asked.append(request.full_url)
        place = re.search(r"/repos/example/(\w+)/issues/(\d+)$", request.full_url)
        assert place
        key = (place[1], int(place[2]))
        if (item := self.items.get(self.moved.get(key, key))) is None:
            raise urllib.error.HTTPError(request.full_url, 404, "secret text", Message(), None)
        return io.BytesIO(json.dumps(item).encode())


class Ledger:
    def __init__(self, world: World, url: str) -> None:
        self.world, self.url = world, url

    def run(self, hours: float = 1, settings: issue_ledger.Settings = SETTINGS) -> dict[str, Measurement]:
        """A pass, ``hours`` after whatever happened last."""
        self.world.now += timedelta(hours=hours)
        return {one.key: one for one in issue_ledger.measure(settings, "issue-ledger", "console", "bucket", True, self.world.now)}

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
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setattr(issue_ledger, "api_json", world.api)
    monkeypatch.setattr(issue_ledger, "safe_urlopen", world.urlopen)
    def capture(_id: str, rows: Any, *, name: str = "rows", **_: object) -> None:
        {"live": world.live, "cycle": world.cycles, "sprints": world.sprints, "rows": world.plans, "merged": world.merges,
         "settled": world.settled, "levels": world.levels, "share": world.shares, "paths": world.paths, "reviews": world.reviews}[name].append(rows)
    monkeypatch.setattr(issue_ledger, "store_rows", capture)
    monkeypatch.setattr(issue_ledger, "org_repos", lambda _org, _token: [
        {"full_name": f"example/{name}", "name": name, "archived": name in world.archived} for name in ("a", "b", "plans", "old", "past")])
    return world


@pytest.fixture
def ledger(world: World, server: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Ledger]:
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
    assert (second["books"].state, second["books"].detail) == ("ok", "5 items agree with GitHub in 3 repositories, 18 requests")
    assert ledger.items() == {
        "a#1": ("done", None, pull["html_url"]), "a#2": ("done", None, "https://runs.example/42"),
        "a#3": ("done", None, praxis["html_url"]), "a#4": ("dropped", None, f"{dropped['html_url']}#said"),
        "a#5": ("waiting", "proof", None)}
    assert second["proven_percent"].value == 75
    with pytest.raises(psycopg2.errors.RaiseException):
        ledger.ask("DELETE FROM nousergon.issue_move RETURNING 1")


def test_an_archived_repository_keeps_its_unfinished_items_open_on_the_books_forever(world: World, ledger: Ledger) -> None:
    left, finished = world.add("b", 1), world.add("b", 2)
    for item in (left, finished):
        world.label(item, "started")
    assert ledger.run()["in_progress"].value == 2
    world.say(finished, "Seen working: https://runs.example/42")
    world.close(finished)
    world.archived.add("b")
    after = ledger.run()
    assert (after["books"].state, after["in_progress"].value, after["dropped"].value, after["done"].value) == ("ok", 0, 1, 1)
    assert ledger.items()["b#1"] == ("dropped", None, "https://github.com/example/b")
    assert ledger.items()["b#2"] == ("done", None, "https://runs.example/42")
    world.add("a", 3, body="Fixes example/b#1", pull=True)
    asked = len(world.asked)
    assert ledger.run()["in_progress"].value == 1  # the new pull request alone, not b#1 again
    assert not any("/b/issues/1" in path for path in world.asked[asked:])
    assert ledger.items()["b#1"][0] == "dropped"


def test_an_issue_moved_out_of_a_repository_just_before_its_archive_starts_again_and_drops(world: World, ledger: Ledger) -> None:
    moved = world.add("a", 1)
    world.label(moved, "started")
    ledger.run()
    del world.items["a", 1]
    world.items["b", 9] = {**moved, "node_id": "I_new", "number": 9, "repository_url": "https://api.github.com/repos/example/b",
                           "html_url": "https://github.com/example/b/issues/9"}
    world.events["I_new"], world.moved["a", 1] = world.events["I_a1"], ("b", 9)
    world.archived.add("a")
    for _ in range(2):
        assert ledger.run()["books"].state == "ok"
        assert ledger.items() == {"b#9": ("in progress", None, None)}
    assert ledger.ask("SELECT count(DISTINCT item), count(*) FILTER (WHERE to_state = 'dropped') FROM nousergon.issue_move") == [(1, 0)]
    # Its path keeps the moves made before the transfer, under the key it has now.
    assert {row["item"] for row in world.paths[-1]} == {"b#9"}
    assert [row["seq"] for row in world.paths[-1]] == list(range(1, len(world.paths[-1]) + 1))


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


def test_waiting_items_that_nobody_touches_use_up_githubs_hourly_limit(world: World, ledger: Ledger) -> None:
    owned, unowned, unproven = world.add("a", 1), world.add("a", 2), world.add("a", 3)
    child = world.add("plans", 2)
    for item in (owned, unowned, unproven, child):
        world.label(item, "started")
    world.label(unowned, "started", on=False)
    ledger.run()
    world.close(unproven)
    ledger.run()

    def read() -> set[str]:
        """The items whose history a pass reads."""
        world.asked.clear()
        assert ledger.run()["books"].state == "ok"
        return {"/".join(path.split("/")[3:6:2]) for path in world.asked if "/timeline" in path}

    assert read() == {"a/1", "plans/2"}
    # What GitHub's own time of the last change doesn't show: a pull request that names it, a claim, a new parent.
    pull = world.add("b", 1, body=f"Closes {unowned['html_url']}", pull=True)
    assert read() == {"a/1", "a/2", "plans/2"}
    assert ledger.items()["a#2"] == ("in progress", None, pull["html_url"])
    world.close(pull, merged=True)
    assert "a/2" in read()
    assert ledger.items()["a#2"] == ("waiting", "a new owner", None)
    unowned["parent_issue_url"] = "https://api.github.com/repos/example/plans/issues/2"
    assert "a/2" in read()
    assert "a/2" not in read()
    ledger.ask("INSERT INTO public.claimed VALUES ('example/a', 2, now()) RETURNING 1")
    assert "a/2" in read()
    ledger.ask("DELETE FROM public.claimed RETURNING 1")
    # The first pass of a day repairs what the others can't see.
    world.now = world.now.replace(hour=23, minute=5)
    assert {"a/1", "a/2", "a/3", "plans/2"} <= read()
    assert "a/3" not in read()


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


def test_an_issue_closed_as_not_planned_without_a_comment_waits_for_proof(world: World, ledger: Ledger) -> None:
    item = world.add("a", 1)
    world.label(item, "started")
    ledger.run()
    world.close(item, reason="not_planned")
    ledger.run()
    assert ledger.items() == {"a#1": ("dropped", None, item["html_url"])}
    assert ledger.ask("SELECT reason FROM console.issue_item") == [("no reason given",)]


@pytest.mark.parametrize(("reason", "children", "waits_for"), [
    ("not_planned", 0, None), ("not_planned", 2, None), ("duplicate", 2, None),
    ("completed", 2, "its open sub-issues"), ("completed", 0, "proof")])
def test_a_dropped_issue_waits_like_a_completed_one(world: World, reason: str, children: int, waits_for: str | None) -> None:
    item = world.add("plans", 1)
    item["sub_issues_summary"]["total"] = children
    world.label(item, "started")
    world.close(item, reason=reason)
    past = issue_ledger.history(world.events[item["node_id"]], SETTINGS)
    result = issue_ledger.stand(issue_ledger.thing(item), past, [], None, past.starts, None, SETTINGS, world.now)
    assert (result.state, result.waits_for, result.evidence) == (
        ("waiting", waits_for, None) if waits_for else ("dropped", None, item["html_url"]))


def test_a_drop_comment_is_lost_when_sub_issues_are_open(world: World) -> None:
    item = world.add("plans", 1)
    item["sub_issues_summary"]["total"] = 2
    world.label(item, "started")
    world.close(item, reason="not_planned")
    world.say(item, "Dropped: vendor has no data")
    past = issue_ledger.history(world.events[item["node_id"]], SETTINGS)
    result = issue_ledger.stand(issue_ledger.thing(item), past, [], None, past.starts, None, SETTINGS, world.now)
    assert (result.state, result.waits_for, result.evidence) == ("dropped", None, f"{item['html_url']}#said")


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
    assert ledger.items() == {"a#1": ("dropped", None, thanked["html_url"]), "a#2": ("waiting", "proof", None),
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


def test_nested_items_count_once_for_their_own_track(world: World) -> None:
    top, nested = (world.add("plans", i, body=GOAL) for i in (1, 2))
    for track in top, nested:
        world.label(track, "track:work")
    parent, sibling = world.add("plans", 3), world.add("plans", 4)
    first, second, other = (world.add("a", i) for i in (1, 2, 3))
    world.children["plans", 1] = [parent, sibling]
    world.children["plans", 3] = [first, second, nested]
    world.children["plans", 4] = [first]
    world.children["plans", 2] = [other]
    for item in top, nested, parent, sibling:
        item["sub_issues_summary"]["total"] = len(world.children["plans", item["number"]])
    parent["sub_issues_summary"]["total"] += 1
    world.children["plans", 3].append(first)  # A repeated result cannot make up for a missing child.
    with pytest.raises(ValueError, match="plans#3 has 4 sub-issues and 3"):
        issue_ledger.measure(SETTINGS, "issue-ledger", "console", "bucket", False, world.now)
    parent["sub_issues_summary"]["total"] -= 1
    issue_ledger.measure(SETTINGS, "issue-ledger", "console", "bucket", False, world.now)
    assert [(row["track"], row["item"]) for row in world.plans[-1] if row["table"] == "item"] == [
        ("plans#1", "plans#3"), ("plans#1", "a#1"), ("plans#1", "a#2"), ("plans#1", "plans#4"),
        ("plans#2", "a#3")]


@pytest.mark.parametrize("repo", ["plans", "b"])
def test_a_nested_close_without_a_start_counts_its_proof_for_the_top_track(world: World, repo: str) -> None:
    track, parent, child = world.add("plans", 1, body=GOAL), world.add(repo, 2), world.add("a", 3)
    world.label(track, "track:work")
    world.label(parent, "started")
    for name, above, below in (("plans", track, parent), (repo, parent, child)):
        world.children[name, above["number"]] = [below]
        above["sub_issues_summary"]["total"] = 1
        below["parent_issue_url"] = f'{above["repository_url"]}/issues/{above["number"]}'
    world.now += timedelta(hours=1)
    world.close(child)
    parent["sub_issues_summary"]["completed"] = 1
    world.say(child, "Seen working: https://runs.example/42")
    github = issue_ledger.GitHub("t")
    repos = ["example/plans", "example/b", "example/a"]
    with issue_ledger.ThreadPoolExecutor(2) as pool:
        tracks = issue_ledger.read_tracks(github, SETTINGS, world.now, pool)
        _, moves = issue_ledger.work_out(github, repos, {}, T0, T0, [], SETTINGS, world.now, pool, tracks=tracks)
        rows = {move.row.item: move.row for move in moves}
        assert {str(row.key): (row.track, row.state) for row in rows.values()} == {
            f"{repo}#2": ("plans#1", "in progress"), "a#3": ("plans#1", "done")}
        # Even after the track leaves the plan, its parent links give the same ledger rows.
        _, repeated = issue_ledger.work_out(github, repos, rows, T0, T0, [], SETTINGS, world.now, pool)
        assert not repeated


def test_the_plan_stops_at_githubs_nesting_limit(world: World) -> None:
    parent = world.add("plans", 1, body=GOAL)
    world.label(parent, "track:work")
    for number in range(2, 11):
        parent["sub_issues_summary"]["total"] = 1
        child = world.add("plans", number)
        world.children["plans", parent["number"]] = [child]
        parent = child
    issue_ledger.measure(SETTINGS, "issue-ledger", "console", "bucket", False, world.now)
    assert [row["item"] for row in world.plans[-1] if row["table"] == "item"] == [
        f"plans#{number}" for number in range(2, 10)]


def test_the_plan_leaves_out_part_of_a_track_or_calls_an_item_what_it_is_not(world: World, ledger: Ledger) -> None:
    ledger.run()
    assert world.plans == [[]]
    track, old, held, idle = world.add("plans", 1), world.add("plans", 2, body=GOAL), world.add("b", 1), world.add("a", 1)
    track["milestone"] = {"title": "Week 1", "due_on": "2027-01-07T08:00:00Z"}
    track["user"] = {"login": "helper"}
    track["body"] = ("## Goal\r\n\r\nIt runs alone.\r\nMore words.\r\n\r\n## Priorities\r\n- [ ] The first\r\n- [x] The second\r\n"
                     "- [X] The third (dropped: not needed)\r\n- a note\r\n\r\n## Done when\r\n- [ ] Not a priority\r\n")
    world.label(track, "focus")
    # An ordinary issue that only names its track is no track.
    named = world.add("plans", 3, body="## Files\n\n- one")
    for name in ("focus", "track:console"):
        world.label(named, name)
    for item in (track, old):
        world.label(item, "track:console")
    world.close(old)
    world.label(held, "started")
    world.now += timedelta(hours=1)
    world.say(held, "Waiting for: the vendor until 2027-02-28")
    held["body"] = "Why.\n\n**Done when:** it runs."
    skipped, unproven = world.add("a", 2), world.add("a", 3)
    unproven["user"] = {"login": "helper"}  # On the plan, but ignored by the ledger.
    for item in (skipped, unproven):
        world.close(item)
    skipped["state_reason"] = "not_planned"
    world.children["plans", 1] = [held, idle, skipped, unproven]
    track["sub_issues_summary"] = {"total": 5, "completed": 2}
    with pytest.raises(ValueError, match="5 sub-issues and 4"):
        ledger.run()
    track["sub_issues_summary"]["total"] = 4
    world.broken = "sub_issues?per_page=100&page=2"
    with pytest.raises(urllib.error.HTTPError):
        ledger.run()
    assert (len(world.plans), ledger.items()) == (1, {})
    world.broken = ""
    world.priorities = "# Order\n1. #2 track:old | first\n2. #1 track:console | second\n3. #2 listed again\n"
    ledger.run(hours=24)
    # By now the closed track is no longer among the changes since the last run.
    ledger.run()
    item = {"table": "item", "track": "plans#1"}
    assert world.plans[-1] == [
        {"table": "track", "track": "plans#1", "title": "plans 1", "url": track["html_url"], "state": "open",
         "due": "2027-01-07", "milestone": "Week 1", "rank": 2, "goal": "It runs alone.", "focus": True,
         "priorities": [{"text": "The first", "state": "open"}, {"text": "The second", "state": "done"},
                        {"text": "The third (dropped: not needed)", "state": "dropped"}], "most": 15, "open": 2, "opened_7d": 4, "closed_7d": 2, "overdue": 0,
         "no_finish_line": 1},
        {**item, "item": "b#1", "title": "b 1", "url": held["html_url"], "order": 1, "state": "waiting",
         "waits_for": "the vendor", "blocked_by": [], "owner": "bob", "until": "2027-02-28", "moved_at": "2026-12-01T14:00:00+00:00"},
        {**item, "item": "a#1", "title": "a 1", "url": idle["html_url"], "order": 2, "state": "not started",
         "waits_for": None, "blocked_by": [], "owner": None, "until": None, "moved_at": "2026-12-01T13:00:00+00:00"},
        {**item, "item": "a#2", "title": "a 2", "url": skipped["html_url"], "order": 3, "state": "dropped",
         "waits_for": None, "blocked_by": [], "owner": None, "until": None, "moved_at": "2026-12-01T14:00:00+00:00"},
        {**item, "item": "a#3", "title": "a 3", "url": unproven["html_url"], "order": 4, "state": "waiting",
         "waits_for": "proof: it was closed without the ledger", "blocked_by": [], "owner": None, "until": None,
         "moved_at": "2026-12-01T14:00:00+00:00"},
        {"table": "track", "track": "plans#2", "title": "plans 2", "url": old["html_url"], "state": "closed",
         "due": None, "milestone": None, "rank": 1, "goal": "It works.", "focus": False, "priorities": None, "most": 15, "open": 0, "opened_7d": 0, "closed_7d": 0, "overdue": 0,
         "no_finish_line": 0}]
    # Each plan item's whole path, for the console's one-click view of it.
    assert [(row["seq"], row["from"], row["to"], row["waits_for"]) for row in world.paths[-1] if row["item"] == "b#1"] == [
        (1, "pool", "in progress", None), (2, "in progress", "waiting", "the vendor")]
    ledger.run(hours=24 * 7)
    assert [row["track"] for row in world.plans[-1] if row["table"] == "track"] == ["plans#1"]


def test_ranks_the_token_cannot_read_show_as_unknown_not_as_unlisted(world: World, ledger: Ledger) -> None:
    world.label(world.add("plans", 1, body=GOAL), "track:console")
    world.priorities = None
    books = ledger.run()["books"]
    assert books.detail is not None and "the tracks' ranks can't be read" in books.detail
    assert [row["rank"] for row in world.plans[-1] if row["table"] == "track"] == [None]


def test_a_merged_pull_request_is_missing_from_the_last_24_hours(world: World, ledger: Ledger) -> None:
    pulls = [world.add(repo, 1, pull=True) for repo in ("a", "b")]
    world.close(pulls[0], merged=True)
    _ = ledger.run(20)
    world.close(pulls[1], merged=True)
    _ = ledger.run(1)
    _ = ledger.run(5)
    assert [[row["repo"] for row in rows] for rows in world.merges] == [["example/a"], ["example/b", "example/a"], ["example/b"]]
    assert world.merges[-1][0]["merged_at"] == pulls[1]["pull_request"]["merged_at"]


def test_closed_issues_are_repeated_or_out_of_order_across_search_pages(world: World) -> None:
    oldest, middle, newest = world.add("a", 1), world.add("b", 1), world.add("a", 2)
    world.close(oldest, reason=None)
    world.now += timedelta(hours=1)
    world.close(middle, reason="duplicate")
    world.now += timedelta(hours=1)
    world.close(newest)
    first = {"total_count": 3, "incomplete_results": False, "items": [middle, oldest]}
    last = {**first, "items": [middle, newest]}
    pages = iter([(first, ""), (first, '<https://x/2>; rel="next"'), (last, "")])
    github = issue_ledger.GitHub("t", read=lambda path: next(pages))
    assert issue_ledger.settled(github, SETTINGS, world.now) == [
        {"repo": "example/a", "number": 2, "url": newest["html_url"], "closed_at": newest["closed_at"], "how": "completed"},
        {"repo": "example/b", "number": 1, "url": middle["html_url"], "closed_at": middle["closed_at"], "how": "not_planned"},
        {"repo": "example/a", "number": 1, "url": oldest["html_url"], "closed_at": oldest["closed_at"], "how": "completed"}]


def test_more_closed_issues_than_a_search_gives_end_the_whole_run(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(issue_ledger, "SEARCH_HALVES", 2)
    given: list[int] = []

    def read(path: str) -> tuple[object, str]:
        page, link = world.api("GET", path, "t")
        if not path.endswith("&per_page=1"):
            given.append(cast("dict[str, int]", page)["total_count"])
        return page, link

    # Two on each edge of a half, so that none is lost or read twice between them.
    for number, seconds in enumerate((0, 4 * 86400, 4 * 86400 + 1, 6 * 86400, 6 * 86400 + 1, 8 * 86400), 1):
        world.now = T0 + timedelta(seconds=seconds)
        world.close(world.add("a", number))
    rows = issue_ledger.settled(issue_ledger.GitHub("t", read=read), SETTINGS, world.now)
    assert [row["number"] for row in rows] == [6, 5, 4, 3, 2, 1]
    assert max(given) <= 2 and sum(given) == 6


@pytest.mark.parametrize("bad", [{"closed_at": iso(T0 - timedelta(seconds=1))}, {"html_url": "https://github.com/example/a/issues/2"}])
def test_a_stale_or_mismatched_search_result_enters_settled(world: World, bad: dict[str, str]) -> None:
    item = world.add("a", 1)
    world.close(item)
    page = {"total_count": 1, "incomplete_results": False, "items": [{**item, **bad}]}
    github = issue_ledger.GitHub("t", read=lambda path: (page, ""))
    with pytest.raises(ValueError, match="invalid issue"):
        issue_ledger.settled(github, SETTINGS, T0 + timedelta(days=8))


def test_blank_levels_label_can_replace_the_file_with_an_empty_search() -> None:
    with pytest.raises(ValidationError):
        issue_ledger.Settings.model_validate({**SETTINGS.model_dump(), "levels_label": "   "})


def test_unconfigured_levels_search_or_write_a_file(world: World) -> None:
    _ = issue_ledger.measure(SETTINGS, "issue-ledger", "console", "bucket", False, world.now)
    assert not any("updated:>=" in urllib.parse.unquote(path) for path in world.asked)
    assert not world.levels


def test_levels_change_on_rerun_or_make_an_issue_without_text_look_easy(world: World) -> None:
    settings = issue_ledger.Settings.model_validate({**SETTINGS.model_dump(), "levels_label": REVIEW_LABEL})
    world.label(world.add("a", 1), REVIEW_LABEL)
    world.now += timedelta(seconds=1)
    body = "It doesn't retry.\n- ```bash\n  echo this is code\n  ```\n" + "Keep all rows together. " * 15
    reason = "the two halves share one file format"
    item = world.add("b", 1, body=body + f"\n## Cases\nNot split because: {reason}")
    world.label(item, REVIEW_LABEL)
    world.close(item)
    empty = world.add("a", 2)
    empty["body"] = None
    world.label(empty, REVIEW_LABEL)
    world.now += timedelta(days=28)
    for _ in range(2):
        issue_ledger.measure(settings, "issue-ledger", "console", "bucket", False, world.now)
    written = (T0 + timedelta(seconds=1)).isoformat()
    assert world.levels == [[{"repo": "example/a", "number": 2, "demands": 0, "level": None, "whole": None,
                              "written_at": written, "landed_at": None},
                             {"repo": "example/b", "number": 1, "demands": 15, "level": 2, "whole": reason,
                              "written_at": written, "landed_at": written}]] * 2


def test_levels_count_a_completion_on_the_day_it_was_written_or_count_a_drop(world: World, ledger: Ledger) -> None:
    settings = SETTINGS.model_copy(update={"levels_label": REVIEW_LABEL})
    written = world.now = datetime(2028, 3, 1, 23, tzinfo=timezone.utc)
    item = world.add("a", 1, body="Keep all rows together. " * 18)
    world.label(item, REVIEW_LABEL)
    landed = world.now = written + timedelta(hours=2)
    world.close(item)
    ledger.run(settings=settings)
    query = "SELECT item, demands, level, written_at, landed_at FROM nousergon.issue_level"
    days = "SELECT day, level, written, landed FROM console.issue_level_day ORDER BY day"
    assert ledger.ask(query) == [(item["node_id"], 18, 2, written, landed)]
    assert ledger.ask(days) == [(written.date(), 2, 1, 0), (landed.date(), 2, 0, 1)]
    world.close(item, reason="not_planned")
    ledger.run(settings=settings)
    assert ledger.ask(query) == [(item["node_id"], 18, 2, written, None)]
    assert world.levels[-1][0]["landed_at"] is None
    assert ledger.ask(days) == [(written.date(), 2, 1, 0)]


def test_an_edit_transfer_or_late_pass_duplicates_or_reverts_a_level(world: World, ledger: Ledger) -> None:
    settings = SETTINGS.model_copy(update={"levels_label": REVIEW_LABEL})
    item = world.add("a", 1, body="Keep all rows together. " * 18)
    world.label(item, REVIEW_LABEL)
    ledger.run(settings=settings)
    item.update(body="Keep all rows together. " * 40, updated_at=iso(world.now))
    ledger.run(settings=settings)
    query = "SELECT item, repo, number, demands, level, read_to FROM nousergon.issue_level"
    assert ledger.ask(query) == [(item["node_id"], "example/a", 1, 40, 5, world.now)]
    del world.items["a", 1]
    world.items["b", 9] = {**item, "number": 9, "repository_url": "https://api.github.com/repos/example/b",
                           "html_url": "https://github.com/example/b/issues/9", "updated_at": iso(world.now)}
    ledger.run(settings=settings)
    latest = world.now
    world.items["b", 9]["body"] = ""
    ledger.run(hours=-1, settings=settings)
    assert ledger.ask(query) == [(item["node_id"], "example/b", 9, 40, 5, latest)]


def test_a_missing_level_disappears_or_a_bad_date_replaces_it(world: World, ledger: Ledger) -> None:
    settings = SETTINGS.model_copy(update={"levels_label": REVIEW_LABEL})
    item = world.add("a", 1)
    world.label(item, REVIEW_LABEL)
    ledger.run(settings=settings)
    assert ledger.ask("SELECT * FROM console.issue_level_day") == [(T0.date(), None, 1, 0)]
    item.update(body="Keep all rows together.", created_at="2026-12-01")
    with pytest.raises(ValueError):
        ledger.run(settings=settings)
    assert ledger.ask("SELECT demands, level FROM nousergon.issue_level") == [(0, None)]
    assert len(world.levels) == 1


@pytest.mark.parametrize("failure", ["overflow", "pull", "bare list", "missing count", "part count",
                                     "missing body", "bad body", "repeated id", "written after update", "closed before written"])
def test_a_cut_or_invalid_search_replaces_levels(world: World, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    settings = SETTINGS.model_copy(update={"levels_label": REVIEW_LABEL})
    world.label(world.add("a", 1), REVIEW_LABEL)
    _ = issue_ledger.measure(settings, "issue-ledger", "console", "bucket", False, world.now)
    pull = world.request("b", 2)

    def api(method: str, path: str, token: str) -> tuple[object, str]:
        page, link = world.api(method, path, token)
        if "created:20" in urllib.parse.unquote(path) and not path.endswith("&per_page=1"):
            assert isinstance(page, dict)
            if failure == "bare list":
                return page["items"], link
            if failure == "overflow":
                page["total_count"] = 1001
            elif failure == "part count":
                page["total_count"] = 0.5
            elif failure == "pull":
                page["items"] = [pull]
            elif failure == "missing body":
                page["items"] = [world.items["a", 1].copy()]
                del page["items"][0]["body"]
            elif failure == "bad body":
                page["items"] = [{**world.items["a", 1], "body": False}]
            elif failure == "written after update":
                page["items"] = [{**world.items["a", 1], "created_at": iso(T0 + timedelta(days=1))}]
            elif failure == "closed before written":
                page["items"] = [{**world.items["a", 1], "state": "closed", "state_reason": "completed",
                                  "closed_at": iso(T0 - timedelta(days=1))}]
            elif failure == "repeated id":
                page["total_count"] = 2
                page["items"].append({**world.items["a", 1], "number": 2, "html_url": "https://github.com/example/a/issues/2"})
            else:
                del page["total_count"]
        return page, link

    monkeypatch.setattr(issue_ledger, "api_json", api)
    with pytest.raises(ValueError):
        issue_ledger.measure(settings, "issue-ledger", "console", "bucket", False, world.now)
    assert len(world.levels) == 1


def labelled(world: World, count: int) -> issue_ledger.Settings:
    """Issues with the label, one a minute, the first of them older than the 28 days that are read."""
    for number in range(1, count + 1):
        world.label(world.add("a", number), REVIEW_LABEL)
        world.now += timedelta(minutes=1)
    world.now += timedelta(days=28, minutes=-count // 2)
    for item in world.items.values():
        item["updated_at"] = iso(world.now)
    return SETTINGS.model_copy(update={"levels_label": REVIEW_LABEL})


def test_more_labelled_issues_than_a_search_gives_end_the_whole_run(world: World) -> None:
    settings = labelled(world, 1500)
    rows = issue_ledger.levels(issue_ledger.GitHub("t", read=lambda path: world.api("GET", path, "t")), settings, world.now)
    assert rows and [row["number"] for row in rows.values()] == list(range(1, 1501))


@pytest.mark.parametrize("change", ["edited", "labelled", "unlabelled", "another order"])
@pytest.mark.parametrize("always", [False, True])
def test_an_issue_that_changes_between_two_pages_ends_the_run_or_hides_another(
        world: World, change: str, always: bool) -> None:
    settings = labelled(world, 500)
    world.label(world.add("b", 1), "other")
    late, newest, turns = world.items["b", 1], world.items["a", 500], 0

    def read(path: str) -> tuple[object, str]:
        nonlocal turns
        page, link = deepcopy(world.api("GET", path, "t"))
        if "created:<" in urllib.parse.unquote(path) or path.endswith("&per_page=1") or not (always or turns < 2):
            return page, link
        if "&page=" not in path:  # between the first page and the second
            turns += 1
            if change == "edited":
                newest["body"] = "Keep all rows together."
            elif change == "labelled":
                world.label(late, REVIEW_LABEL, on=turns % 2 == 1)
            elif change == "unlabelled":
                world.label(newest, REVIEW_LABEL, on=turns % 2 == 0)
        elif change == "another order" and "&page=2" in path:
            page["items"][0] = newest  # type: ignore[index]
        return page, link

    github = issue_ledger.GitHub("t", read=read)
    if always and change != "edited":
        with pytest.raises(ValueError, match="different results of its"):
            issue_ledger.levels(github, settings, world.now)
    else:
        rows = issue_ledger.levels(github, settings, world.now)
        assert rows and [row["number"] for row in rows.values()] == list(range(1, 501))


def test_a_failed_read_replaces_settled_or_a_reopened_issue_stays(world: World) -> None:
    item = world.add("a", 1)
    world.close(item, reason="not_planned")
    world.now += timedelta(days=8)
    _ = issue_ledger.measure(SETTINGS, "issue-ledger", "console", "bucket", False, world.now)
    assert [urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["q"][0]
            for path in world.asked if "closed%3A" in path] == [f"org:example is:issue closed:{iso(T0)}..{iso(world.now)}"] * 2
    assert world.settled[-1][0]["how"] == "not_planned"
    item["state_reason"] = "unknown"
    with pytest.raises(ValueError, match="unknown issue close reason"):
        issue_ledger.measure(SETTINGS, "issue-ledger", "console", "bucket", False, world.now)
    assert len(world.settled) == 1
    item.update(state="open", closed_at=None, state_reason="reopened")
    world.event(item, "reopened")
    _ = issue_ledger.measure(SETTINGS, "issue-ledger", "console", "bucket", False, world.now)
    assert world.settled[-1] == []


def with_deploys(*products: str) -> issue_ledger.Settings:
    return issue_ledger.Settings.model_validate({**SETTINGS.model_dump(), "deploys": {
        f"deploy-{name}": {"product": name, "repo": "example/a", "package": "example"} for name in products}})


def deployed(version: str, activated: datetime) -> dict[str, Any]:
    return {"ran_at": iso(datetime.now(timezone.utc)), "cadence_minutes": 10,
            "release": {"package": "example", "version": version}, "live_since": iso(activated)}


def live_pass(world: World, settings: issue_ledger.Settings, hours: float = 1) -> Measurement:
    world.now += timedelta(hours=hours)
    books = issue_ledger.measure(settings, "issue-ledger", "console", "bucket", False, world.now)[0]
    store_rows("issue-ledger", world.live[-1], name="live", bucket="bucket", now=world.now, publish=True)
    return books


@mock_aws
def test_live_attributes_an_issue_to_the_wrong_repository(world: World) -> None:
    world.now = datetime.now(timezone.utc) - timedelta(hours=2)
    world.add("b", 3)
    world.close(world.add("a", 1, pull=True), merged=True)
    world.close(world.add("a", 2, body="Closes example/b#3", pull=True), merged=True)
    write_record(rows_key("issue-ledger", "live"), {"rows": [
        {"repo": "example/a", "pull": 2, "merge_sha": f"{2:040x}", "merged_at": iso(world.now),
         "issues": ["b#3"], "products": [], "included": {}}]})
    live_pass(world, with_deploys("one"))
    assert {row["pull"]: row["issues"] for row in world.live[-1]} == {1: [], 2: ["example/b#3"]}


@mock_aws
def test_more_merged_pull_requests_than_a_search_gives_end_the_whole_run(world: World) -> None:
    world.now = datetime.now(timezone.utc) - timedelta(days=4)
    for number in range(1, 1501):
        world.close(world.add("a", number, pull=True), merged=True)
        world.now += timedelta(minutes=3)
    write_record(key_for("deploy-one"), deployed("1.0.0", world.now))
    world.comparisons = {f"/repos/example/a/compare/{number:040x}...v1.0.0": "ahead" for number in range(1, 1501)}
    live_pass(world, with_deploys("one"))
    assert sorted(row["pull"] for row in world.live[-1]) == list(range(1, 1501))


@mock_aws
def test_a_rollback_resets_the_activation_of_an_unaffected_product(world: World) -> None:
    settings = with_deploys("one", "two")
    first = datetime.now(timezone.utc) - timedelta(days=2)
    world.now = first - timedelta(days=46)
    world.close(world.add("a", 4, pull=True), merged=True)
    world.now = first - timedelta(hours=2)
    world.add("a", 1)
    world.close(world.add("a", 2, body="Closes #1", pull=True), merged=True)
    world.close(world.add("b", 3, pull=True), merged=True)
    compare = f"/repos/example/a/compare/{2:040x}...v"
    world.comparisons = {compare + "1.0.0": "identical", compare + "1.0.1": "ahead", compare + "0.9.0": "behind"}
    for check in settings.deploys:
        write_record(key_for(check), deployed("1.0.0", first))
    assert live_pass(world, settings, 2 + 1 / 3).state == "ok"
    row, = world.live[-1]
    assert (row["repo"], row["pull"], row["issues"], row["merged_at"]) == (
        "example/a", 2, ["example/a#1"], iso(first - timedelta(hours=2)))
    assert [p["live_since"] for p in row["products"]] == [iso(first)] * 2
    for name, version in (("one", "0.9.0"), ("two", "1.0.1")):
        write_record(key_for(f"deploy-{name}"), deployed(version, world.now))
    live_pass(world, settings, 25)
    live_pass(world, settings)
    assert not world.merges[-1]
    one, two = world.live[-1][0]["products"]
    assert not one["unknown"] and one["live_since"] is one["proven_since"] is None
    assert two["live_since"] == iso(first)
    write_record(key_for("deploy-one"), deployed("1.0.0", world.now))
    live_pass(world, settings)
    assert world.live[-1][0]["products"][0]["live_since"] == iso(world.now - timedelta(hours=1))
    assert sorted(path for path in world.asked if "/compare/" in path) == sorted(world.comparisons)
    assert sum("repo:example/a " in urllib.parse.unquote(path) and not path.endswith("&per_page=1") for path in world.asked) == 4


@mock_aws
def test_a_failed_lookup_loses_proof_or_is_cached_as_an_exclusion(world: World) -> None:
    settings = with_deploys("one")
    first = world.now = datetime.now(timezone.utc) - timedelta(days=1)
    for number in (1, 2):
        world.close(world.add("a", number, pull=True), merged=True)
        for version in ("1.0.0", "1.0.1"):
            world.comparisons[f"/repos/example/a/compare/{number:040x}...v{version}"] = "ahead"
    key = key_for("deploy-one")
    write_record(key, deployed("1.0.0", first))
    live_pass(world, settings)
    write_record(key, b"secret text")
    for failure in ("", "/compare/", "/pulls/"):
        world.broken = failure
        books = live_pass(world, settings)
        assert books.state == "attention" and "secret text" not in books.detail and "," not in books.detail
        for row in world.live[-1]:
            product, = row["products"]
            assert product["unknown"] and product["live_since"] is None and product["proven_since"] == iso(first)
        write_record(key, deployed("1.0.1", world.now))
    world.broken = ""
    assert live_pass(world, settings).state == "ok"
    assert all(row["products"][0]["live_since"] == iso(first) for row in world.live[-1])
    del world.items["a", 1]
    with pytest.raises(ValueError, match="omitted"):
        live_pass(world, settings)
    write_record(rows_key("issue-ledger", "live"), b"broken")
    with pytest.raises(ValidationError):
        live_pass(world, settings)


@mock_aws
def test_a_stale_or_wrong_release_reads_as_live_or_a_legacy_record_alarms(world: World) -> None:
    settings = with_deploys("one")
    world.now = datetime.now(timezone.utc) - timedelta(hours=1)
    world.close(world.add("a", 1, pull=True), merged=True)
    world.comparisons[f"/repos/example/a/compare/{1:040x}...v1.0.0"] = "diverged"
    now = datetime.now(timezone.utc)
    record = deployed("1.0.0", now - timedelta(minutes=30))
    # The deploy ran after the ledger started, and its explicit deadline overrides cadence.
    record.update(ran_at=iso(now - timedelta(minutes=15)), valid_until=iso(now + timedelta(minutes=5)))
    write_record("other", {})
    for change in (None, {"check_id": "other"}, {"valid_until": iso(now - timedelta(minutes=1))}, {"valid_until": None},
                   {"live_since": iso(now + timedelta(hours=1))}, {"ran_at": iso(now + timedelta(minutes=6)),
                    "valid_until": iso(now + timedelta(hours=1))},
                   {"release": {"package": "other", "version": "1.0.0"}}, {"live_since": "bad"}, {}):
        if change is not None:
            write_record(key_for("deploy-one"), {**record, **change})
        books = issue_ledger.measure(settings, "issue-ledger", "console", "bucket", False, world.now)[0]
        product, = world.live[-1][0]["products"]
        assert product["live_since"] is None and product["unknown"] == (change != {})
        assert books.state == ("ok" if change == {} else "attention")
    write_record(key_for("deploy-one"), {"ran_at": iso(now - timedelta(minutes=15)), "cadence_minutes": 10})
    assert issue_ledger.measure(settings, "issue-ledger", "console", "bucket", False, world.now)[0].state == "attention"
    write_record(key_for("deploy-one"), {"ran_at": iso(now), "cadence_minutes": 10})
    books = issue_ledger.measure(settings, "issue-ledger", "console", "bucket", False, world.now)[0]
    assert books.state == "ok" and world.live[-1][0]["products"][0]["unknown"]


def test_the_share_of_a_day_counts_what_was_left_out(world: World, ledger: Ledger) -> None:
    mine, other = (world.add("a", number, pull=True) for number in (1, 2))
    third = world.add("b", 1, pull=True)
    mine["user"] = {"login": "app/some-bot"}
    old = world.add("old", 1, pull=True)
    old["user"] = {"login": "app/some-bot"}
    titled = world.add("a", 4, pull=True)
    titled.update(title="skip me please", user={"login": "app/some-bot"})
    for pull in (mine, other, third, old, titled):
        world.close(pull, merged=True)
    ledger.run(settings=with_share())
    queries = [urllib.parse.unquote(path.partition("?q=")[2].partition("&")[0])
               for path in world.asked if path.startswith("/search/issues?") and path.endswith("&per_page=1")]
    span = "2026-12-01T00:00:00Z..2026-12-01T23:59:59Z"
    base = f'org:example is:pr merged:{span} -repo:example/old NOT "skip me" in:title'
    assert base in queries
    assert f"{base} author:app/some-bot" in queries
    rows = world.shares[-1]
    assert len(rows) == 14
    assert (rows[0], rows[-1]["day"]) == ({"day": "2026-12-01", "merged": 3, "author": 1}, "2026-11-18")


def test_a_day_when_the_clocks_change_has_its_own_length(world: World, ledger: Ledger) -> None:
    world.now = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
    ledger.run(settings=with_share(zone="America/Los_Angeles", left_out_repos=[], left_out_titles=[]))
    queries = [urllib.parse.unquote(path.partition("?q=")[2].partition("&")[0])
               for path in world.asked if path.startswith("/search/issues?") and path.endswith("&per_page=1")]
    assert world.shares[-1][0]["day"] == "2026-11-01"
    assert any("merged:2026-11-01T07:00:00Z..2026-11-02T07:59:59Z" in query for query in queries)


def test_an_incomplete_count_is_no_count(world: World, ledger: Ledger) -> None:
    world.incomplete_counts = True
    with pytest.raises(TypeError):
        ledger.run(settings=with_share())
    assert world.shares == []


def test_a_ledger_without_a_share_asks_nothing_more(world: World, ledger: Ledger) -> None:
    world.asked.clear()
    ledger.run()
    assert not any("author" in urllib.parse.unquote(path) for path in world.asked)
    assert not any("/search/issues?" in path and "merged" in path and path.endswith("&per_page=1") for path in world.asked)
    assert world.shares == []


def test_a_ledger_without_reviews_reads_and_measures_nothing_more(world: World) -> None:
    world.request("a", 1)
    measured = issue_ledger.measure(SETTINGS, "issue-ledger", "console", "bucket", False, world.now)
    assert {one.key for one in measured} == set(issue_ledger.EXPECTED)
    assert not world.reviews
    assert not any("labels=" in path or "/pulls/" in path or "/activity?" in path for path in world.asked)


@pytest.mark.parametrize("invalid", [{"hours": 0}, {"hours": -1}, {"hours": float("inf")}, {"hours": True},
                                      {"hours": "3"}, {"hours": None}, {"key": ""}, {"label": "old"}, {"other": 1}])
def test_invalid_review_settings_do_not_silently_disable_the_alarm(invalid: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        issue_ledger.Reviews.model_validate({"key": REVIEW_KEY, "hours": 3, **invalid})
    with pytest.raises(ValidationError):
        issue_ledger.Reviews.model_validate({"key": REVIEW_KEY})


def review(item: str, taken: datetime, **fields: object) -> dict[str, object]:
    return {"table": "issue", "item": item, "stage": "reviewing", "taken": iso(taken), **fields}


def write_reviews(now: datetime, *rows: dict[str, object]) -> None:
    write_record(REVIEW_KEY, {"ran_at": iso(now), "rows": rows})


@mock_aws
def test_reviews_are_shown_on_only_one_of_the_items_they_name(world: World) -> None:
    track = world.add("plans", 1, body=GOAL)
    world.label(track, "track:work")
    first, second, unrelated = (world.add("a", number) for number in range(1, 4))
    track["sub_issues_summary"]["total"] = 3
    world.children["plans", 1] = [first, second, unrelated]
    world.label(unrelated, REVIEW_LABEL)
    older = world.request("a", 4, body="Closes #1\nTracker: #2")
    world.now += timedelta(hours=1)
    world.request("a", 5, body="Closes #1")
    world.request("b", 1)
    world.now = T0 + timedelta(hours=3)
    write_reviews(world.now, review("example/b#1", T0 + timedelta(hours=1)),
                  review("example/a#4", T0, commit="1" * 40), review("example/a#5", T0 + timedelta(hours=1)))

    counted = {one.key: one for one in issue_ledger.measure(with_reviews(), "issue-ledger", "console", "bucket", False, world.now)}
    assert (counted["open_reviews"].value, counted["oldest_review_hours"].state, counted["oldest_review_hours"].value) == (3, "ok", 3)
    assert [row["pull"] for row in world.reviews[-1]] == ["example/a#4", "example/a#5", "example/b#1"]
    assert world.reviews[-1][0] == {"table": "review", "pull": "example/a#4", "title": older["title"],
                                    "url": older["html_url"], "commit": "1" * 40, "asked": T0.isoformat(),
                                    "hours": 3.0, "items": ["a#1", "a#2"]}
    assert world.reviews[-1][-1]["items"] == []
    assert [(row["item"], row["review_since"], row["review_url"]) for row in world.plans[-1] if row["table"] == "item"] == [
        ("a#1", T0.isoformat(), older["html_url"]), ("a#2", T0.isoformat(), older["html_url"]), ("a#3", None, None)]
    assert not any("labels=" in path or "/pulls/" in path or "/activity?" in path for path in world.asked)


@mock_aws
def test_an_ended_review_with_its_label_still_on_is_not_counted_as_waiting(world: World) -> None:
    world.request("a", 1)
    world.now += timedelta(hours=24)
    write_reviews(world.now, review("example/a#1", T0, ended=iso(T0 + timedelta(hours=1))))
    measured = issue_ledger.measure(with_reviews(), "issue-ledger", "console", "bucket", False, world.now)
    assert world.reviews[-1] == []
    assert [one.value for one in measured if one.key in issue_ledger.REVIEW_KEYS] == [0, 0]


@mock_aws
def test_seven_hours_reviewing_counts_from_taken_even_without_a_label(world: World) -> None:
    world.now += timedelta(hours=7)
    ran_at = world.now - timedelta(minutes=30)
    write_reviews(ran_at, review("example/a#1", T0, ended=None),
                  review("example/a#2", T0 - timedelta(hours=1), stage="drafting"), {"table": "summary"})
    measured = issue_ledger.measure(with_reviews(), "issue-ledger", "console", "bucket", False, world.now)
    counted = {one.key: one for one in measured}
    assert counted["open_reviews"].value == 1
    assert counted["oldest_review_hours"].observed_at == ran_at
    assert (counted["oldest_review_hours"].value, counted["oldest_review_hours"].state) == (7, "attention")


@mock_aws
def test_a_wait_just_over_the_limit_is_rounded_away_or_the_alarm_hides_late_pulls(world: World) -> None:
    world.now += timedelta(hours=3)
    write_reviews(world.now, *(review(f"example/a#{number}", T0 - timedelta(seconds=number))
                               for number in range(1, issue_ledger.NAMED + 3)))
    measured = issue_ledger.measure(with_reviews(), "issue-ledger", "console", "bucket", False, world.now)
    oldest = next(one for one in measured if one.key == "oldest_review_hours")
    names = ", ".join(f"example/a#{number}" for number in range(issue_ledger.NAMED + 2, 2, -1))
    assert (oldest.state, oldest.value, oldest.detail) == ("attention", 3, f"waited more than 3 hours for a review: {names} and 2 more")


@pytest.mark.parametrize("record", [
    {"ran_at": iso(T0), "rows": None},
    {"ran_at": iso(T0), "rows": [review("example/a#1", T0 + timedelta(hours=1))]},
    {"ran_at": iso(T0), "rows": [review("example/a#1", T0), None]},
    {"ran_at": iso(T0 - timedelta(hours=2)), "rows": []},
    {"ran_at": iso(T0), "rows": [review("example/a#1", T0), {"table": "issue"}]},
    {"ran_at": iso(T0), "rows": [review("example/a#1", T0, ended="bad")]},
    {"ran_at": iso(T0), "rows": [review("example/a#1", T0, ended=iso(T0 - timedelta(hours=1)))]},
    {"ran_at": iso(T0), "rows": [review("example/a#1", T0, stage="reviewing ")]},
    {"ran_at": iso(T0), "rows": [review("example/a#1", T0, commit="secret text")]},
    {"ran_at": iso(T0), "rows": [review("bad", T0)]},
    {"ran_at": iso(T0), "rows": [review("example/a#1", T0) | {"taken": None}]},
])
@mock_aws
def test_a_failed_review_read_replaces_good_rows_or_advances_the_ledger(
    world: World, monkeypatch: pytest.MonkeyPatch, record: object,
) -> None:
    write_record(REVIEW_KEY, record)
    def unwritable(*_args: object, **_kwargs: object) -> None:
        pytest.fail("a failed review read must not connect to Postgres or publish rows")
    monkeypatch.setattr(psycopg2, "connect", unwritable)
    monkeypatch.setattr(issue_ledger, "store_rows", unwritable)
    monkeypatch.setenv("DATABASE_URL", "unused")
    with pytest.raises(ValueError):
        issue_ledger.measure(with_reviews(), "issue-ledger", "console", "bucket", True, world.now)


@mock_aws
def test_retry_after_a_partial_review_record_loses_or_duplicates_a_wait(world: World) -> None:
    waiting = review("example/a#1", T0)
    write_reviews(world.now, waiting, {"table": "issue"})
    with pytest.raises(ValueError):
        issue_ledger.measure(with_reviews(), "issue-ledger", "console", "bucket", False, world.now)
    assert not world.reviews
    write_reviews(world.now, waiting)
    for _ in range(2):
        measured = issue_ledger.measure(with_reviews(), "issue-ledger", "console", "bucket", False, world.now)
        assert next(one.value for one in measured if one.key == "open_reviews") == 1
    assert len(world.reviews[0]) == 1
    assert world.reviews[0] == world.reviews[1]


@pytest.mark.parametrize("enabled, broken", [(False, False), (True, False), (True, True)])
@mock_aws
def test_the_ledger_verdict_omits_review_measurements_or_exposes_record_errors(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], enabled: bool, broken: bool,
) -> None:
    world.now = datetime.now(timezone.utc) - timedelta(hours=4)
    world.request("a", 1)
    if broken:
        write_record(REVIEW_KEY, b"secret text")
    elif enabled:
        write_reviews(datetime.now(timezone.utc), review("example/a#1", world.now))
    settings = with_reviews() if enabled else SETTINGS
    monkeypatch.setattr(issue_ledger, "load_private", lambda _: settings.model_dump())
    assert issue_ledger.main(["--config", "ledger.yml", "--bucket", "bucket", "--cadence-minutes", "60", "--grace-minutes", "5"]) == 1
    output = capsys.readouterr().out
    envelope, _ = json.JSONDecoder().raw_decode(output[output.index("{\n"):])
    assert envelope["status"] == ("error" if broken else "attention" if enabled else "ok")
    assert "secret text" not in output
    if broken:
        assert envelope["findings"][0]["key"] == "check-failed"
        assert not world.reviews
    elif enabled:
        assert envelope["findings"][0]["key"] == "oldest_review_hours"
        assert "example/a#1" in envelope["findings"][0]["detail"]


@mock_aws
def test_an_untouched_review_disappears_on_the_next_run_or_duplicates_ledger_moves(world: World, ledger: Ledger) -> None:
    world.request("a", 1)
    settings = with_reviews()
    write_reviews(world.now, review("example/a#1", world.now))
    ledger.run(settings=settings)
    moves = ledger.ask("SELECT * FROM nousergon.issue_move")
    asked = list(world.reviews[-1])
    write_reviews(world.now, review("example/a#1", T0))
    world.now += timedelta(hours=1)
    ledger.run(hours=0, settings=settings)
    assert len(asked) == 1
    assert [{**row, "hours": row["hours"] + 1} for row in asked] == world.reviews[-1]
    ledger.run(hours=0, settings=settings)
    assert world.reviews[-1] == world.reviews[-2]
    assert ledger.ask("SELECT * FROM nousergon.issue_move") == moves


@mock_aws
def test_reviews_change_the_ledger_for_stale_claims_quiet_issues_or_waiting_comments(
    world: World, ledger: Ledger, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    def passes(settings: issue_ledger.Settings) -> list[list[tuple[Any, ...]]]:
        world.now = T0
        for repo, number in (("a", 1), ("a", 2), ("a", 3), ("a", 4), ("b", 1), ("b", 2)):
            world.add(repo, number)
        world.label(world.items["b", 1], "started")
        world.label(world.items["b", 2], "started")
        stale = world.request("a", 5, body="Closes #1")
        world.request("a", 6, body="Closes #2")["user"] = {"login": "helper"}
        world.request("a", 7, body="Closes #3")["user"] = {"login": "helper"}
        world.request("b", 3, body="Closes #1")
        world.request("old", 1, body="Closes example/a#4")
        world.request("past", 1, body="Closes example/a#4")
        def moves() -> list[tuple[Any, ...]]:
            return ledger.ask("SELECT to_jsonb(m) - 'run_id' FROM nousergon.issue_move m ORDER BY item, seq")
        record = {"rows": [{"table": "issue", "item": f"example/a#{number}", "taken": iso(T0), "ended": None}
                           for number in range(1, 5)]}
        write_record("claims.json", {**record, "ran_at": iso(T0)})
        write_reviews(world.now, review("example/a#5", T0), review("example/b#3", T0))
        ledger.run(hours=0.5, settings=settings)
        first = moves()
        world.say(world.items["b", 2], "Waiting for: the vendor")
        write_reviews(world.now + timedelta(hours=25), review("example/a#5", T0), review("example/b#3", T0))
        ledger.run(hours=25, settings=settings)
        quiet = moves()
        world.close(stale)
        write_reviews(world.now, review("example/b#3", T0))
        ledger.run(settings=settings)
        return [first, quiet, moves()]

    settings = with_records(("worker", "claims.json"))
    baseline = passes(settings)
    with closing(psycopg2.connect(ledger.url)) as conn, conn, conn.cursor() as cursor:
        cursor.execute("DROP SCHEMA console CASCADE; DROP SCHEMA nousergon CASCADE")
    world.items.clear()
    world.events.clear()
    assert passes(with_reviews(settings)) == baseline
    assert [row["pull"] for row in world.reviews[-2]] == ["example/a#5", "example/b#3"]
    assert [row["pull"] for row in world.reviews[-1]] == ["example/b#3"]


def test_a_finished_item_of_the_plan_waits_for_proof_that_it_has(world: World, ledger: Ledger) -> None:
    ledger.run()
    world.now += timedelta(hours=1)
    older, merged = (world.add("a", number, body="Tracker: none", pull=True) for number in (1, 3))
    unmerged = world.add("a", 2, body="Tracker: none", pull=True)
    for pull in (older, merged):
        world.close(pull, merged=True)
    track = world.add("plans", 9, body=GOAL)
    world.label(track, "track:console")
    world.add("plans", 10)
    world.now += timedelta(minutes=10)
    items = {name: world.add("plans", number) for number, name in enumerate(
        ("proven", "landed", "open", "mentioned", "asked", "dropped", "unwanted", "other"), 11)}
    for name, item in items.items():
        item["parent_issue_url"] = f"https://api.github.com/repos/example/plans/issues/{10 if name == 'other' else 9}"
    items["asked"]["labels"] = [{"name": "asked"}]
    world.label(items["dropped"], "started")
    world.now += timedelta(minutes=10)
    for item in items.values():
        world.close(item)
    for name in ("dropped", "unwanted"):
        items[name]["state_reason"] = "not_planned"
    evidence, wrong = merged["html_url"], older["html_url"]
    world.say(items["proven"], f"It took a while.\n\n- **Proof:** {evidence}, which replaces {wrong}")
    world.say(items["landed"], f"Landed by Praxis: {evidence} merged into main.")
    world.say(items["open"], f"**Proof:** {unmerged['html_url']}")
    world.say(items["mentioned"], f"Proof: none yet, {evidence} covers only half.")
    world.say(items["dropped"], f"Dropped: replaced.\nProof: {evidence}")
    world.say(items["other"], f"Proof: {evidence}")
    ledger.run()
    found = {
        "a#1": ("done", None, wrong), "a#2": ("in progress", None, unmerged["html_url"]), "a#3": ("done", None, evidence),
        "plans#11": ("done", None, evidence), "plans#12": ("done", None, evidence), "plans#13": ("waiting", "proof", None),
        "plans#14": ("waiting", "proof", None), "plans#15": ("waiting", "proof", None),
        "plans#16": ("dropped", None, f"{items['dropped']['html_url']}#said")}
    # Not there: what nobody started and then dropped, and what belongs to no track.
    assert ledger.items() == found
    # The close starts an item only when nothing else did, whatever the age of its proof.
    closed, made = datetime(2026, 12, 1, 14, 20, tzinfo=timezone.utc), datetime(2026, 12, 1, 14, 10, tzinfo=timezone.utc)
    assert dict(ledger.ask("SELECT number, at FROM nousergon.issue_move WHERE number IN (11, 15) AND seq = 1")) == {
        11: closed, 15: made}
    # Later talk, or a track without its label, changes nothing; a proof may come later; a reopened item needs a new one.
    track["labels"] = []
    world.say(items["proven"], f"{wrong} broke this for an hour, see https://runs.example/9.")
    world.say(items["mentioned"], f"Proof: {evidence}")
    items["landed"].update(state="open", closed_at=None, closed_by=None)
    world.event(items["landed"], "reopened")
    assert ledger.run()["books"].state == "ok"
    assert [ledger.items()[f"plans#{number}"] for number in (11, 12, 14)] == [
        ("done", None, evidence), ("waiting", "a new owner", None), ("done", None, evidence)]
    # Its start and its end, and nothing since.
    assert ledger.ask("SELECT count(*) FROM nousergon.issue_move WHERE number = 11") == [(2,)]


@mock_aws
def test_a_record_claim_holds_an_issue_without_a_label_or_pull_request(
    world: World, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    issue = world.add("a", 1)
    write_record("claims.json", {"ran_at": iso(world.now + timedelta(minutes=30)), "rows": [
        {"table": "issue", "item": "example/a#1:example/target", "stage": "drafting", "taken": iso(world.now),
         "ended": None}]})
    first = ledger.run(settings=with_records(("shipru", "claims.json")))
    assert (first["books"].state, first["in_progress"].value) == ("ok", 1)
    assert ledger.items() == {"a#1": ("in progress", None, None)}
    assert ledger.ask("SELECT owner FROM console.issue_item WHERE number = 1") == [("shipru",)]
    assert ledger.ask("SELECT started_at FROM console.issue_item WHERE number = 1") == [(world.now - timedelta(hours=1),)]
    assert issue["labels"] == []


@mock_aws
def test_a_record_claim_taken_and_ended_between_runs_still_enters_the_ledger(
    world: World, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    world.add("a", 1)
    write_record("claims.json", {"ran_at": iso(world.now), "rows": []})
    ledger.run(settings=with_records(("shipru", "claims.json")))
    taken, ended = world.now + timedelta(minutes=20), world.now + timedelta(minutes=40)
    write_record("claims.json", {"ran_at": iso(ended), "rows": [
        {"table": "issue", "item": "example/a#1", "stage": "drafting", "taken": iso(taken), "ended": iso(ended)}]})
    second = ledger.run(settings=with_records(("shipru", "claims.json")))
    assert second["books"].state == "ok"
    assert ledger.items() == {"a#1": ("waiting", "a new owner", None)}
    assert ledger.ask("SELECT started_at FROM console.issue_item WHERE number = 1") == [(taken,)]
    assert ledger.ask("SELECT owner FROM console.issue_item WHERE number = 1") == [(None,)]


@mock_aws
def test_an_ended_record_claim_never_makes_an_issue_done(
    world: World, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    issue = world.add("a", 1)
    write_record("claims.json", {"ran_at": iso(world.now), "rows": [
        {"table": "issue", "item": "example/a#1", "stage": "drafting", "taken": iso(world.now),
         "ended": iso(world.now + timedelta(minutes=10))}]})
    ledger.run(settings=with_records(("shipru", "claims.json")))
    assert ledger.items()["a#1"] == ("waiting", "a new owner", None)
    pull = world.add("a", 2, body="Closes #1", pull=True)
    world.close(pull, merged=True)
    world.close(issue)
    write_record("claims.json", {"ran_at": iso(world.now), "rows": [
        {"table": "issue", "item": "example/a#1", "stage": "drafting", "taken": iso(world.now),
         "ended": iso(world.now + timedelta(minutes=10))}]})
    ledger.run(settings=with_records(("shipru", "claims.json")))
    assert ledger.items() == {"a#1": ("done", None, pull["html_url"])}


@mock_aws
def test_an_unreadable_claim_record_keeps_its_issue_and_still_records_other_work(
    world: World, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    world.add("a", 1)
    other = world.add("b", 1)
    write_record("claims.json", {"ran_at": iso(world.now), "rows": [
        {"table": "issue", "item": "example/a#1", "stage": "drafting", "taken": iso(world.now), "ended": None}]})
    settings = with_records(("shipru", "claims.json"))
    ledger.run(settings=settings)
    write_record("claims.json", b"not json")
    world.label(other, "started")
    second = ledger.run(settings=settings)
    assert second["books"].state == "attention"
    assert second["books"].detail is not None and "shipru" in second["books"].detail
    assert second["books"].detail is not None and "claims.json" in second["books"].detail
    assert ledger.items() == {"a#1": ("in progress", None, None), "b#1": ("in progress", None, None)}
    assert ledger.ask("SELECT owner FROM console.issue_item WHERE number = 1 ORDER BY repo") == [("shipru",), ("bob",)]


@mock_aws
def test_a_stale_claim_record_keeps_its_issue_and_still_records_other_work(
    world: World, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    world.add("a", 1)
    other = world.add("b", 1)
    write_record("claims.json", {"ran_at": iso(world.now), "rows": [
        {"table": "issue", "item": "example/a#1", "stage": "drafting", "taken": iso(world.now), "ended": None}]})
    settings = with_records(("shipru", "claims.json"))
    ledger.run(settings=settings)
    write_record("claims.json", {"ran_at": iso(world.now - timedelta(hours=2)), "rows": [
        {"table": "issue", "item": "example/a#1", "stage": "drafting", "taken": iso(world.now), "ended": None}]})
    world.label(other, "started")
    second = ledger.run(settings=settings)
    assert second["books"].state == "attention"
    assert second["books"].detail is not None and "shipru" in second["books"].detail
    assert second["books"].detail is not None and "claims.json" in second["books"].detail
    assert ledger.items() == {"a#1": ("in progress", None, None), "b#1": ("in progress", None, None)}
    assert ledger.ask("SELECT owner FROM console.issue_item WHERE number = 1 ORDER BY repo") == [("shipru",), ("bob",)]


@mock_aws
def test_a_stale_record_does_not_move_its_issue_to_an_older_waiting_comment(
    world: World, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    issue = world.add("a", 1)
    world.label(issue, "started")
    world.label(issue, "started", on=False)
    world.now += timedelta(minutes=10)
    world.say(issue, "Waiting for: the vendor")
    world.now += timedelta(minutes=10)
    taken = world.now
    write_record("claims.json", {"ran_at": iso(taken + timedelta(minutes=30)), "rows": [
        {"table": "issue", "item": "example/a#1", "taken": iso(taken), "ended": None}]})
    settings = with_records(("shipru", "claims.json"))
    ledger.run(settings=settings)
    assert ledger.items() == {"a#1": ("in progress", None, None)}
    write_record("claims.json", {"ran_at": iso(world.now - timedelta(hours=2)), "rows": [
        {"table": "issue", "item": "example/a#1", "taken": iso(taken), "ended": None}]})
    second = ledger.run(settings=settings)
    assert second["books"].state == "attention"
    assert ledger.items() == {"a#1": ("in progress", None, None)}
    assert ledger.ask("SELECT owner FROM console.issue_item WHERE number = 1") == [("shipru",)]


@mock_aws
def test_an_ended_record_claim_is_not_the_holder_of_a_labeled_issue(
    world: World, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    issue = world.add("a", 1)
    world.label(issue, "started")
    taken, ended = world.now + timedelta(minutes=10), world.now + timedelta(minutes=20)
    write_record("claims.json", {"ran_at": iso(world.now + timedelta(minutes=30)), "rows": [
        {"table": "issue", "item": "example/a#1", "taken": iso(taken), "ended": iso(ended)}]})
    first = ledger.run(settings=with_records(("shipru", "claims.json")))
    assert first["books"].state == "ok"
    assert ledger.items() == {"a#1": ("in progress", None, None)}
    assert ledger.ask("SELECT owner FROM console.issue_item WHERE number = 1") == [("bob",)]


@mock_aws
def test_a_failed_claim_record_is_named_even_when_other_problems_fill_the_books_detail(
    world: World, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    write_record("claims.json", b"not json")
    monkeypatch.setattr(issue_ledger, "disagreements", lambda *_: [f"disagreement {n}" for n in range(12)])
    second = ledger.run(settings=with_records(("shipru", "claims.json")))
    assert second["books"].state == "attention"
    assert second["books"].detail is not None and "shipru" in second["books"].detail
    assert second["books"].detail is not None and "claims.json" in second["books"].detail


@mock_aws
def test_an_ended_record_claim_reads_a_finished_issue_or_an_old_row_again(
    world: World, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    done, dropped = world.add("a", 1), world.add("a", 2)
    world.add("a", 4)
    pull = world.add("a", 3, body="Closes #1", pull=True)
    settings = with_records(("shipru", "claims.json"))
    write_record("claims.json", {"ran_at": iso(world.now), "rows": []})
    ledger.run(settings=settings)
    world.now += timedelta(minutes=10)
    world.label(done, "started")
    world.close(pull, merged=True)
    world.close(done)
    world.label(dropped, "started")
    world.say(dropped, "Not needed any more.")
    world.close(dropped, reason="not_planned")
    ended = world.now + timedelta(minutes=30)
    write_record("claims.json", {"ran_at": iso(ended), "rows": [
        {"table": "issue", "item": "example/a#1", "taken": iso(world.now), "ended": iso(ended)},
        {"table": "issue", "item": "example/a#2", "taken": iso(world.now), "ended": iso(ended)},
        {"table": "issue", "item": "example/a#4", "taken": iso(world.now - timedelta(hours=1)),
         "ended": iso(world.now - timedelta(minutes=30))}]})
    second = ledger.run(settings=settings)
    assert second["books"].state == "ok"
    assert {name: row[0] for name, row in ledger.items().items()} == {"a#1": "done", "a#2": "dropped"}
    # The finished issues are done and dropped, and a new ended row is not a claim; an old ended row is not either.
    write_record("claims.json", {"ran_at": iso(world.now + timedelta(minutes=30)), "rows": [
        {"table": "issue", "item": "example/a#1", "taken": iso(world.now), "ended": iso(world.now + timedelta(minutes=30))},
        {"table": "issue", "item": "example/a#2", "taken": iso(world.now), "ended": iso(world.now + timedelta(minutes=30))},
        {"table": "issue", "item": "example/a#4", "taken": iso(world.now - timedelta(hours=1)),
         "ended": iso(world.now - timedelta(minutes=30))}]})
    world.asked.clear()
    third = ledger.run(settings=settings)
    assert third["books"].state == "ok"
    assert {name: row[0] for name, row in ledger.items().items()} == {"a#1": "done", "a#2": "dropped"}
    assert not [path for path in world.asked if re.search(r"/a/issues/[124](?:/|$)", path)]


@mock_aws
def test_an_ignored_authors_pull_request_unfreezes_a_failed_record_claim(
    world: World, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    world.add("a", 1)
    write_record("claims.json", {"ran_at": iso(world.now + timedelta(minutes=30)), "rows": [
        {"table": "issue", "item": "example/a#1", "taken": iso(world.now), "ended": None}]})
    settings = with_records(("shipru", "claims.json"))
    ledger.run(settings=settings)
    pull = world.add("a", 2, body="Closes #1", pull=True)
    pull["user"] = {"login": "helper"}
    write_record("claims.json", b"not json")
    second = ledger.run(settings=settings)
    assert second["books"].state == "attention"
    assert ledger.items() == {"a#1": ("in progress", None, None)}
    assert ledger.ask("SELECT owner FROM console.issue_item WHERE number = 1") == [("shipru",)]


def test_an_issue_put_on_the_weeks_plan_after_it_starts_is_added_one_not_planned_stays_expected_and_one_under_a_sub_goal_counts_for_its_track() -> None:
    week = {"title": "Week 2026-12-28", "created_at": iso(T0), "description": "The plan.\r\nstarts: 2026-12-01T13:00:00Z\r\n"}
    # A start without its zone is not a time to compare with: the plan starts when it was made.
    old = {"title": "Week 2026-12-21", "created_at": iso(T0 - timedelta(days=7)),
           "description": "starts: 2026-12-21T09:00:00+01:99\nstarts:\n2026-12-01T00:00:00Z"}
    other = {"title": "Something else", "created_at": iso(T0 + timedelta(days=1)), "description": ""}

    def issue(repo: str, number: int, milestone: dict[str, Any], *, state: str = "open", reason: str | None = None,
              parent: str | None = "plans/issues/9") -> dict[str, Any]:
        return {"node_id": f"I_{repo}{number}", "number": number, "title": f"{repo} {number}", "milestone": milestone,
                "state": state, "state_reason": reason, "repository_url": f"https://api.github.com/repos/example/{repo}",
                "body": "", "user": {"login": "ann"}, "author_association": "MEMBER",
                "html_url": f"https://github.com/example/{repo}/issues/{number}", "labels": [], "created_at": iso(T0),
                "updated_at": iso(T0), "closed_at": iso(T0) if state == "closed" else None, "closed_by": None,
                "assignees": [], "sub_issues_summary": {"total": 0, "completed": 0},
                "parent_issue_url": f"https://api.github.com/repos/example/{parent}" if parent else None}

    put = lambda title, hours: {"event": "milestoned", "created_at": iso(T0 + timedelta(hours=hours)), "milestone": {"title": title}}  # noqa: E731
    members = {
        "Week 2026-12-28": [issue("a", 1, week, state="closed", reason="completed"),
                            issue("b", 2, week, state="closed", reason="not_planned"),
                            issue("a", 3, week, parent="a/issues/7"),
                            issue("a", 4, {"title": "Week 2026-12-28x"}),
                            issue("a", 6, week, parent="plans/issues/8"),
                            issue("a", 7, week, state="closed", parent="a/issues/70"),
                            # The search gives a#1 again on a later page: still one row.
                            issue("a", 1, week, state="closed", reason="completed")],
        "Week 2026-12-21": [issue("a", 5, old)]}
    timelines = {"a#1": [put("Week 2026-12-28", 0)], "b#2": [put("Week 2026-12-28", 0)],
                 # Put on before the start, taken off and put on again after it: added.
                 "a#3": [put("Week 2026-12-28", 0), put("Week 2026-12-28", 5)], "a#5": [],
                 "a#6": [put("Week 2026-12-28", 0)], "a#7": [put("Week 2026-12-28", 0)]}
    # plans#8 is a sub-goal under the track plans#9.
    ancestors = {9: issue("plans", 9, {}, parent=None) | {"labels": [{"name": "track:x"}], "body": GOAL},
                 8: issue("plans", 8, {}, parent="plans/issues/9"),
                 # A sub-goal in another repository, under the track.
                 70: issue("a", 70, {}, parent="plans/issues/9")}

    class Stub:
        def pages(self, path: str) -> Iterator[dict[str, Any]]:
            if path.startswith("/repos/example/plans/milestones"):
                yield from (week, old, other)
            elif found := re.search(r"milestone%3A%22([^%]+(?:%20[^%]+)*)%22", path):
                yield from members[urllib.parse.unquote(found[1])]
            elif found := re.search(r"/repos/example/(\w+)/issues/(\d+)/timeline", path):
                yield from timelines[f"{found[1]}#{found[2]}"]

        def one(self, key: issue_ledger.Key) -> issue_ledger.Thing | None:
            found = ancestors.get(key.number)  # a#7 is not shown: the walk ends there
            return issue_ledger.thing(found) if found else None

    settings = SETTINGS.model_copy(update={"cycle_prefix": "Week "})
    with issue_ledger.ThreadPoolExecutor(2) as pool:
        rows = issue_ledger.cycle(Stub(), settings, pool)  # type: ignore[arg-type]
    seen = {row["item"]: (row["milestone"], row["track"], row["state"], row["added"]) for row in rows}
    assert len(rows) == len(seen)
    assert seen == {"a#1": ("Week 2026-12-28", "plans#9", "finished", False),
                    "b#2": ("Week 2026-12-28", "plans#9", "not planned", False),
                    "a#3": ("Week 2026-12-28", None, "open", True),
                    "a#6": ("Week 2026-12-28", "plans#9", "open", False),
                    # Closed with no reason given: not completed, so it stays expected and unfinished.
                    "a#7": ("Week 2026-12-28", "plans#9", "not planned", False),
                    "a#5": ("Week 2026-12-21", "plans#9", "open", False)}
    assert rows[0]["starts"] == "2026-12-01T13:00:00+00:00"
    assert rows[-1]["starts"] == old["created_at"].replace("Z", "+00:00")


def test_a_plan_whose_title_github_search_cannot_quote_fails_the_run_rather_than_showing_it_empty() -> None:
    class Stub:
        def pages(self, path: str) -> Iterator[dict[str, Any]]:
            yield {"title": 'Week "Launch"', "created_at": iso(T0), "description": ""}

    settings = SETTINGS.model_copy(update={"cycle_prefix": "Week "})
    with issue_ledger.ThreadPoolExecutor(1) as pool, pytest.raises(ValueError, match="double quote"):
        issue_ledger.cycle(Stub(), settings, pool)  # type: ignore[arg-type]


def test_a_search_cut_at_githubs_thousand_results_fails_the_run_rather_than_counting_part_of_it() -> None:
    # The first page counts 1,001; a match vanishes before the last page, which counts 1,000.
    def read(path: str) -> tuple[object, str]:
        number = int(path.rpartition("/")[2]) if path.startswith("https") else 1
        items = [{"node_id": f"{number} {one}"} for one in range(100)]
        page = {"total_count": 1001 if number == 1 else 1000, "incomplete_results": False, "items": items}
        return page, f'<https://x/{number + 1}>; rel="next"' if number < 10 else ""

    with pytest.raises(ValueError, match="1000 different results of its 1001"):
        list(issue_ledger.GitHub("t", read=read).pages("/search/issues?q=x"))


@pytest.mark.parametrize("description", [
    "starts: 2026-12-21T09:00:00", "starts: 2026-12-21T09:00:00+01:99", "starts:\n2026-12-01T00:00:00Z",
    "starts: 2026-02-30T09:00:00Z", "starts: soon",
    # A digit that is not ASCII, past the six fraction digits fromisoformat reads.
    "starts: 2026-12-28T17:00:00.123456\uff17Z"])
def test_a_plan_start_that_is_not_an_exact_rfc3339_time_falls_back_to_when_the_plan_was_made(description: str) -> None:
    assert issue_ledger._starts(description) is None  # noqa: SLF001


def test_a_plan_start_in_lower_case_is_read_as_rfc3339_allows() -> None:
    assert issue_ledger._starts("starts: 2026-12-21t09:00:00z") == datetime(2026, 12, 21, 9, tzinfo=timezone.utc)  # noqa: SLF001


def test_a_plan_start_is_read_in_any_line_ending() -> None:
    assert issue_ledger._starts("The plan.\r\nStarts: 2026-12-28T17:00:00Z\r\n") == datetime(  # noqa: SLF001
        2026, 12, 28, 17, tzinfo=timezone.utc)


SPRINTS = SETTINGS.model_copy(update={"cycle_prefix": "Sprint "})


def milestone(world: World, number: int = 1, start: datetime = T0) -> dict[str, Any]:
    week = {"title": f"Sprint {number}", "created_at": iso(start - timedelta(days=2)),
            "description": f"starts: {iso(start)}", "due_on": iso(start + timedelta(days=6))}
    world.milestones.append(week)
    return week


def put(world: World, item: dict[str, Any], week: dict[str, Any] | None) -> None:
    if item["milestone"]:
        world.event(item, "demilestoned", milestone=item["milestone"])
    item["milestone"] = week
    if week:
        world.event(item, "milestoned", milestone=week)


def sprint_issue(world: World, number: int, body: str) -> dict[str, Any]:
    text = world.add("plans", number, body=body)
    text["title"] = "Sprint 1: this week"
    world.label(text, "sprint")
    return text


def snapshots(world: World, previous: dict[str, Any] | None = None) -> dict[str, Any]:
    github = issue_ledger.GitHub("t")
    weeks = issue_ledger._read_weeks(github, SPRINTS)
    with issue_ledger.ThreadPoolExecutor(2) as pool:
        tracks = issue_ledger.read_tracks(github, SPRINTS, world.now, pool)
        score = issue_ledger.cycle(github, SPRINTS, pool, weeks)
    rows = issue_ledger.sprints(github, SPRINTS, weeks, score, (track for track, _ in tracks), previous or {}, world.now, [])
    return {**(previous or {}), **{str(row["week"]): issue_ledger._with_counts(row) for row in rows}}


def test_focus_changes_rewrite_a_started_week_or_freeze_a_draft(world: World) -> None:
    start = T0 + timedelta(hours=2)
    week = milestone(world, start=start)
    first, second = (world.add("plans", i, body=GOAL) for i in (1, 2))
    for track in first, second:
        world.label(track, "track:x")
    world.label(first, "focus")
    item = world.add("a", 1)
    put(world, item, week)
    draft = snapshots(world)
    row = draft["Sprint 1"]
    assert row["title"] is row["retro"] is row["tracks"][0]["by_sunday"] is None
    assert row["tracks"][0]["track"] == "plans#1"
    sprint_issue(world, 3, "## Tracks\n- plans#2: it runs alone")
    world.label(first, "focus", on=False)
    world.label(second, "focus")
    world.now += timedelta(hours=1)
    revised = snapshots(world, draft)
    track, = revised["Sprint 1"]["tracks"]
    assert (track["track"], track["by_sunday"], track["goal"]) == ("plans#2", "it runs alone", "It works.")
    put(world, item, None)
    world.now = start + timedelta(hours=1)
    world.label(second, "focus", on=False)
    world.label(first, "focus")
    fixed = snapshots(world, revised)["Sprint 1"]
    assert fixed["tracks"] == [track] and fixed["items"] == []


def test_an_issue_off_the_sprint_stays_lost_until_restored_or_moved_later(world: World, ledger: Ledger) -> None:
    week, later = milestone(world), milestone(world, 2, T0 + timedelta(days=7))
    item = world.add("a", 1)
    put(world, item, week)
    ledger.run(settings=SPRINTS)
    put(world, item, None)
    for _ in range(2):
        lost = ledger.run(settings=SPRINTS)["lost"]
        assert (lost.state, lost.value, lost.detail) == ("attention", 1, "a#1 left Sprint 1")
    put(world, item, week)
    restored = ledger.run(settings=SPRINTS)["lost"]
    assert (restored.state, restored.value) == ("ok", 0)
    put(world, item, later)
    assert ledger.run(settings=SPRINTS)["lost"].value == 0


def test_an_issue_that_gets_the_ad_hoc_label_looks_lost_or_counts_twice(world: World) -> None:
    week = milestone(world)
    item = world.add("a", 1)
    put(world, item, week)
    original = snapshots(world)
    world.label(item, "ad-hoc")
    row = snapshots(world, original)["Sprint 1"]
    assert [one["state"] for one in row["items"]] == ["open"] and row["ad_hoc"] == []
    world.close(item)
    counts = snapshots(world, original)["Sprint 1"]["counts"]
    assert (counts["left"], counts["finished"], counts["ad_hoc"]) == (0, 1, 0)


def test_planned_work_vanishes_when_its_old_ad_hoc_label_comes_back(world: World) -> None:
    week = milestone(world)
    item = world.add("a", 1)
    world.label(item, "ad-hoc")
    put(world, item, week)
    world.label(item, "ad-hoc", on=False)
    original = snapshots(world)
    world.label(item, "ad-hoc")
    row = snapshots(world, original)["Sprint 1"]
    assert [(one["item"], one["state"]) for one in row["items"]] == [("a#1", "open")] and row["ad_hoc"] == []


def test_work_put_back_after_the_start_counts_as_expected_from_the_start(world: World) -> None:
    week = milestone(world)
    item = world.add("a", 1)
    put(world, item, week)
    original = snapshots(world)
    world.now += timedelta(hours=1)
    put(world, item, None)
    put(world, item, week)
    world.label(item, "ad-hoc")
    counts = snapshots(world, original)["Sprint 1"]["counts"]
    assert (counts["planned"], counts["added"]) == (0, 1)


def test_an_issue_that_left_the_plan_and_came_back_as_ad_hoc_work_looks_lost(world: World) -> None:
    week = milestone(world)
    item = world.add("a", 1)
    put(world, item, week)
    original = snapshots(world)
    put(world, item, None)
    world.label(item, "ad-hoc")
    put(world, item, week)
    row = snapshots(world, original)["Sprint 1"]
    assert row["items"] == [] and [one["item"] for one in row["ad_hoc"]] == ["a#1"]


def test_an_issue_taken_off_before_the_start_looks_lost_after_the_sprint_was_renamed(world: World) -> None:
    start = T0 + timedelta(hours=2)
    week = milestone(world, start=start)
    off, stays = world.add("a", 1), world.add("a", 2)
    for item in off, stays:
        put(world, item, week | {"title": "Plan of the week"})
        item["milestone"] = week
    draft = snapshots(world)
    put(world, off, None)
    world.say(stays, "Not done: waits for a key")
    world.now = start + timedelta(hours=1)
    row = snapshots(world, draft)["Sprint 1"]
    assert [(one["item"], one["why"]) for one in row["items"]] == [("a#2", "waits for a key")]


def test_a_lost_issue_still_warns_after_the_due_date_or_sprint_closure(world: World) -> None:
    item = world.add("a", 1)
    put(world, item, milestone(world))
    original = snapshots(world)
    put(world, item, None)
    left = snapshots(world, original)
    github = issue_ledger.GitHub("t")
    due = T0 + timedelta(days=6)
    assert issue_ledger.lost(github, SPRINTS, left.values(), [], due).value == 1
    tomorrow = due + timedelta(days=1)
    assert issue_ledger.lost(github, SPRINTS, left.values(), [], tomorrow).value == 0
    world.close(sprint_issue(world, 1, ""))
    closed = snapshots(world, left)
    assert issue_ledger.lost(github, SPRINTS, closed.values(), [], due).value == 0


def test_removed_priorities_are_lost_but_reworded_or_dropped_ones_still_count(world: World) -> None:
    milestone(world)
    three = GOAL + "\n## Priorities\n- [ ] first\n- [x] second\n- [ ] third"
    five = three + "\n- [ ] fourth\n- [ ] fifth"
    track = world.add("plans", 1, body=five)
    world.label(track, "track:x")
    world.label(track, "focus")
    original = snapshots(world)

    def check(body: str) -> Measurement:
        track["body"] = body
        return issue_ledger.lost(issue_ledger.GitHub("t"), SPRINTS, original.values(), [issue_ledger.thing(track)], world.now)

    lost = check(three)
    assert (lost.state, lost.value) == ("attention", 2)
    assert lost.detail == "plans#1 has 2 priorities fewer than when the sprint began"
    assert check(five.replace("first", "new wording")).value == 0
    assert check(three + "\n- [x] fourth (dropped: late)\n- [x] fifth (dropped: late)").value == 0
    assert check(five + "\n- [ ] sixth").value == 0
    assert check(GOAL).value == 5
    world.close(track)
    assert check(GOAL).value == 0


def test_a_track_missing_from_the_plan_is_mistaken_for_a_closed_track(world: World) -> None:
    milestone(world)
    track = world.add("plans", 1, body=GOAL + "\n## Priorities\n- [ ] first")
    world.label(track, "track:x")
    world.label(track, "focus")
    original = snapshots(world)
    github = issue_ledger.GitHub("t")
    track["body"] = ""
    assert issue_ledger.lost(github, SPRINTS, original.values(), [], world.now).value == 1
    world.close(track)
    assert issue_ledger.lost(github, SPRINTS, original.values(), [], world.now).value == 0
    del world.items["plans", 1]
    with pytest.raises(ValueError, match="cannot locate a track"):
        issue_ledger.lost(github, SPRINTS, original.values(), [], world.now)


def test_moved_issues_lose_their_reason_or_count_twice_on_a_retry(world: World) -> None:
    week, later = milestone(world), milestone(world, 2, T0 + timedelta(days=7))
    done, moved, dropped, added = (world.add("a", i) for i in range(1, 5))
    world.label(done, "ad-hoc")
    world.say(dropped, "Dropped: from a previous week")
    for item in done, moved, dropped:
        put(world, item, week)
    world.label(done, "ad-hoc", on=False)
    world.close(done)
    world.say(done, "Dropped: outsider", trust="NONE")
    world.say(dropped, "Dropped: the vendor has no such data")
    world.close(dropped, reason="not_planned")
    original = snapshots(world)
    world.now += timedelta(hours=1)
    put(world, added, week)
    world.say(added, "Not done: old\nNot done: waited two days for the review")
    world.say(moved, "Moved: waits for Friday's data")
    put(world, moved, later)
    changed = snapshots(world, original)
    assert snapshots(world, changed) == changed
    assert changed["Sprint 2"]["items"][0]["state"] == "open"
    assert changed["Sprint 2"]["items"][0]["why"] is None
    row = changed["Sprint 1"]
    items = {one["item"]: one for one in row["items"]}
    assert items["a#1"]["was_ad_hoc"] and items["a#1"]["why"] is None
    assert items["a#2"]["why"] == "waits for Friday's data"
    assert items["a#3"]["why"] == "the vendor has no such data"
    assert items["a#4"]["why"] == "waited two days for the review"
    assert row["counts"] == {"planned": 3, "added": 1, "finished": 1, "not_planned": 1, "moved": 1, "left": 0,
                             "open": 1, "ad_hoc": 0, "ad_hoc_finished": 0}
    put(world, moved, None)
    left = snapshots(world, changed)
    assert left["Sprint 1"]["counts"]["left"] == 1
    put(world, moved, week)
    assert snapshots(world, left)["Sprint 1"]["counts"]["open"] == 2


def test_ad_hoc_work_flatters_the_score_or_a_bad_group_edits_part_of_the_list(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    week, later = milestone(world), milestone(world, 2, T0 + timedelta(days=7))
    for i, plan in enumerate((week, week, week, later, None), 1):
        item = world.add("a", i)
        world.label(item, "ad-hoc")
        put(world, item, plan)
    world.close(world.items["a", 1])
    item["created_at"] = iso(T0 - timedelta(days=9))
    sprint_issue(world, 1, """## Ad hoc
- a#1, example/a#2: rightly ad hoc: the vendor changed its answer
- a#3: belonged to plans#1: its key ran out on a known day
- a#5: belonged to no track: unassigned
- a#1, a#4: belonged to plans#2: rejected
invalid
## Retro
Look again.
## Note
One more.""")
    measured = issue_ledger.measure(SPRINTS, "issue-ledger", "console", "bucket", False, world.now)
    assert "lost" not in {one.key for one in measured}
    assert world.cycles == [[]]
    future, running = world.sprints[0]
    assert [one["item"] for one in future["ad_hoc"]] == ["a#4"]
    first, second, third, waiting = running["ad_hoc"]
    assert running["items"] == [] and running["counts"]["ad_hoc"] == 3 and running["counts"]["ad_hoc_finished"] == 1
    assert first["begun"] and first["state"] == "finished"
    assert first["verdict"] == second["verdict"] == "ad hoc"
    assert first["why"] == second["why"] == "the vendor changed its answer"
    assert (third["verdict"], third["track"], third["why"]) == ("planned", "plans#1", "its key ran out on a known day")
    assert not waiting["begun"] and waiting["opened"] == "2026-11-22"
    assert waiting["track"] is None and waiting["verdict"] == "planned"
    assert running["retro"] == "Look again." and running["note"] == "One more."
    log = json.loads(capsys.readouterr().out)
    assert len(log["rejected_ad_hoc"]) == 2


def test_two_sprint_issues_silently_replace_each_other(world: World) -> None:
    milestone(world)
    for number in (1, 2):
        sprint_issue(world, number, "")
    with pytest.raises(ValueError, match="two sprint issues"):
        issue_ledger.measure(SPRINTS, "issue-ledger", "console", "bucket", False, world.now)
    assert not world.sprints and not world.plans


def test_json_returned_as_text_breaks_sprint_counts_and_frozen_tracks(
    world: World, ledger: Ledger, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from psycopg2.extras import register_default_json, register_default_jsonb

    connect = psycopg2.connect

    def text_connection(*args: Any, **kwargs: Any) -> Any:
        conn = connect(*args, **kwargs)
        register_default_json(conn, loads=str)
        register_default_jsonb(conn, loads=str)
        return conn

    monkeypatch.setattr(psycopg2, "connect", text_connection)
    put(world, world.add("a", 1), milestone(world))
    track = world.add("plans", 1, body=GOAL)
    world.label(track, "track:x")
    world.label(track, "focus")
    ledger.run(settings=SPRINTS)
    world.label(track, "focus", on=False)
    ledger.run(settings=SPRINTS)
    first, second = world.sprints
    assert first == second
    assert second[0]["counts"]["open"] == 1
    assert second[0]["tracks"][0]["track"] == "plans#1"


def test_a_closed_sprint_is_rewritten_by_later_work_or_deleted(world: World, ledger: Ledger) -> None:
    week = milestone(world)
    item = world.add("a", 1)
    put(world, item, week)
    text = sprint_issue(world, 1, "")
    ledger.run(settings=SPRINTS)
    with pytest.raises(psycopg2.errors.RaiseException):
        ledger.ask("DELETE FROM nousergon.sprint")
    text["body"] = "## Retro\nKeep this."
    world.close(text)
    ledger.run(settings=SPRINTS)
    rows = ledger.ask("SELECT retro, closed_at, run_id FROM nousergon.sprint")
    assert len(rows) == 1 and rows[0][:2] == ("Keep this.", world.now - timedelta(hours=1))
    world.close(item)
    ledger.run(settings=SPRINTS)
    assert ledger.ask("SELECT retro, closed_at, run_id FROM nousergon.sprint") == rows
    assert ledger.ask("SELECT week, item, state FROM console.sprint_item") == [("Sprint 1", "a#1", "open")]
    assert world.sprints[-1] == world.sprints[-2] and "run_id" not in world.sprints[-1][0]
    with pytest.raises(psycopg2.errors.RaiseException):
        ledger.ask("UPDATE nousergon.sprint SET retro = NULL")


def test_a_closed_week_loses_its_retro_and_non_focus_track_when_github_changes(world: World) -> None:
    week = milestone(world)
    track = world.add("plans", 1, body=GOAL + "\n## Priorities\n- [ ] task")
    world.label(track, "track:example")
    item = world.add("a", 1)
    item["parent_issue_url"] = "https://api.github.com/repos/example/plans/issues/1"
    put(world, item, week)
    text = sprint_issue(world, 2, "## Retro\nFirst week.")
    world.close(text)
    closed = snapshots(world)
    row = closed["Sprint 1"]
    assert row["closed_at"] == iso(world.now) and row["retro"] == "First week."
    parent, = row["tracks"]
    assert not parent["focus"] and parent["priorities"] == [{"text": "task", "state": "open"}]
    world.close(item)
    assert snapshots(world, closed) == closed


def test_a_partial_sprint_issue_freezes_a_week_without_its_retro(world: World) -> None:
    milestone(world)
    text = sprint_issue(world, 1, "## Retro\nKeep this.")
    world.close(text)
    del text["body"]
    with pytest.raises(KeyError):
        snapshots(world)


def test_an_unknown_state_disappears_from_sprint_totals() -> None:
    with pytest.raises(ValueError, match="sprint item state"):
        issue_ledger._with_counts({"items": [{"state": "unknown", "added": False}], "ad_hoc": []})
