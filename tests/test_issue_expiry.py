"""Each test names the production failure it prevents."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from nousergon_lib import issue_expiry
from nousergon_lib.run_check import Measurement
from tests.test_issue_ledger import SETTINGS as LEDGER
from tests.test_issue_ledger import T0, World, iso

SETTINGS = issue_expiry.Settings(
    days=14, new_days=1, new_since=date(2026, 12, 10), kept_labels=frozenset({"decision"}), kept_repositories=frozenset({"b"}),
    queues={"a": frozenset({"ready"})}, label="not-now", most=2)


def repositories(*extra: str, archived: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    return [{"full_name": f"example/{name}", "name": name, "archived": name in archived}
            for name in ("a", "b", "plans", *extra)]


class Run:
    def __init__(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world = world
        self.written: list[tuple[str, str]] = []
        self.rows: list[dict[str, Any]] = []
        monkeypatch.setenv("GITHUB_TOKEN", "read")
        monkeypatch.setattr(issue_expiry, "org_repos", lambda _org, _token: repositories())
        monkeypatch.setattr(issue_expiry, "store_rows", lambda _id, rows, **_: setattr(self, "rows", rows))

    def write(self, repo: str, method: str, path: str, body: Mapping[str, object]) -> object:
        self.written.append((method, path))
        found = re.search(r"/repos/example/(\w+)/issues/(\d+)", path)
        assert found
        item = self.world.items[found[1], int(found[2])]
        if path.endswith("/comments"):
            self.world.say(item, str(body["body"]), who="helper")
        elif path.endswith("/labels"):
            self.world.label(item, "not-now")
        else:
            assert body == {"state": "closed", "state_reason": "not_planned"}
            self.world.close(item, reason="not_planned")
        return None

    def __call__(self, days: float, *, publish: bool = True) -> dict[str, Measurement]:
        self.world.now = T0 + timedelta(days=days)
        return {one.key: one for one in issue_expiry.measure(
            SETTINGS, LEDGER, "issue-expiry", "bucket", publish, self.world.now, self.write)}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    world = World()
    monkeypatch.setattr(issue_expiry.issue_ledger, "api_json", world.api)
    monkeypatch.setattr(issue_expiry.issue_ledger, "safe_urlopen", world.urlopen)
    world.label(world.add("plans", 99), "track:other")
    under(world.add("a", 99), "plans", 99)
    return world


@pytest.fixture
def run(world: World, monkeypatch: pytest.MonkeyPatch) -> Run:
    return Run(world, monkeypatch)


def is_open(world: World, repo: str = "a") -> list[int]:
    return [number for (name, number), item in world.items.items() if name == repo and item["state"] == "open" and number != 99]


def under(item: dict[str, Any], repo: str, number: int) -> None:
    item["parent_issue_url"] = f"https://api.github.com/repos/example/{repo}/issues/{number}"


def test_an_issue_that_somebody_will_finish_is_closed(world: World, run: Run) -> None:
    track = world.add("plans", 1)
    world.label(track, "track:console")
    items = {name: world.add("a", number) for number, name in enumerate(
        ("orphan", "item", "deeper", "assigned", "decision", "queued", "pulled", "waits", "due", "parent", "child", "outside"), 1)}
    track["sub_issues_summary"]["total"] = 1
    under(items["item"], "plans", 1)
    under(items["deeper"], "a", 2)
    items["assigned"]["assignees"] = [{"login": "ann"}]
    items["decision"]["labels"] = [{"name": "decision"}]
    items["queued"]["labels"] = [{"name": "ready"}]
    _ = world.add("a", 20, body="Closes #7", pull=True)
    world.say(items["waits"], "Waiting for: the vendor until 2026-12-15")
    items["due"]["milestone"] = {"title": "Next", "due_on": "2026-12-17T08:00:00Z"}
    under(items["child"], "a", 10)
    items["child"]["assignees"] = [{"login": "ann"}]
    items["outside"].update(author_association="NONE", performed_via_github_app={"slug": "agent"})
    _ = world.add("b", 1)
    assert run(13)["expired"].value == 0
    assert {row["number"]: row["closes_on"] for row in run.rows} == {1: "2026-12-15", 12: None}
    assert run(14, publish=False)["expired"].value == 0
    assert run.written == []
    found = run(14)
    assert (found["expired"].value, found["open"].value, found["closed"].value, found["without_home"].value) == (1, 15, 1, 1)
    assert is_open(world) == [2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 20]
    # The dates have passed: the promise of a date holds only until then.
    _ = run(16)
    assert is_open(world) == [2, 3, 4, 5, 6, 7, 9, 10, 11, 12, 20]
    _ = run(17)
    assert (is_open(world), is_open(world, "b")) == ([2, 3, 4, 5, 6, 7, 10, 11, 12, 20], [1])


def test_every_planned_issue_closes_after_a_track_lost_its_label(world: World, run: Run) -> None:
    track, item, below = world.add("plans", 1), world.add("a", 1), world.add("a", 2)
    track["sub_issues_summary"]["total"] = 1
    under(item, "plans", 1)
    under(below, "a", 1)
    _ = run(20)
    assert (is_open(world), is_open(world, "plans")) == ([1, 2], [1])


def test_every_planned_issue_closes_when_github_no_longer_shows_the_parents(world: World, run: Run) -> None:
    for number in (1, 99):
        world.items.pop(("a", number), None)
        _ = world.add("a", number)
    with pytest.raises(ValueError, match="no open issue belongs to a track"):
        _ = run(20)
    assert is_open(world) == [1]


def test_an_agents_new_issue_waits_two_weeks_without_a_home(world: World, run: Run) -> None:
    world.now = T0 + timedelta(days=10)
    typed, filed, robot = (world.add("a", number) for number in (1, 2, 3))
    filed["performed_via_github_app"] = {"slug": "agent"}
    robot["user"] = {"login": "robot[bot]", "type": "Bot"}
    robot["author_association"] = "NONE"
    _ = run(11)
    assert is_open(world) == [1]
    # Brought back without a home, it has one more day, and then goes with a new comment.
    filed.update(state="open", closed_at=None)
    world.event(filed, "reopened")
    _ = run(11.4)
    assert is_open(world) == [1, 2]
    _ = run(12)
    assert (is_open(world), typed["state"]) == ([1], "open")
    assert sum(path.endswith("/2/comments") for _, path in run.written) == 2


def test_an_old_issue_that_was_brought_back_has_one_day(world: World, run: Run) -> None:
    item = world.add("a", 1)
    item["performed_via_github_app"] = {"slug": "agent"}
    world.now = T0 + timedelta(days=12)
    world.event(item, "reopened")
    _ = run(25.9)
    assert is_open(world) == [1]
    _ = run(26)
    assert is_open(world) == []


def test_one_run_closes_everything_after_a_wrong_setting(world: World, run: Run) -> None:
    for number in (1, 2, 3):
        _ = world.add("a", number)
    found = run(15)["expired"]
    assert (found.state, found.value, is_open(world)) == ("attention", 2, [3])
    assert "more are due" in found.detail
    found = run(15.1)["expired"]
    assert (found.state, found.value, is_open(world)) == ("ok", 1, [])
    assert "more are due" not in found.detail


def test_an_issue_that_someone_just_took_is_closed(world: World, run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    item = world.add("a", 1)
    lists = issue_expiry.homes

    def take(*args: Any) -> Any:
        world.now += timedelta(minutes=1)
        item["updated_at"] = iso(world.now)
        return lists(*args)

    monkeypatch.setattr(issue_expiry, "homes", take)
    # The lists hold a copy from before the change.
    monkeypatch.setattr(issue_expiry.issue_ledger, "api_json", lambda *args: (
        [dict(one) for one in world.api(*args)[0]] if "timeline" not in args[1] else world.api(*args)[0], world.api(*args)[1]))
    assert (run(15)["expired"].value, is_open(world)) == (0, [1])


def test_an_issue_closes_hours_after_it_was_opened_because_midnight_passed(world: World, run: Run) -> None:
    world.now = T0 + timedelta(days=10, hours=11, minutes=30)
    world.add("a", 1)["performed_via_github_app"] = {"slug": "agent"}
    _ = run(11)
    assert is_open(world) == [1]
    _ = run(11.5)
    assert is_open(world) == []


def test_the_parent_of_an_issue_that_waits_is_closed(world: World, run: Run) -> None:
    _, child = world.add("a", 1), world.add("a", 2)
    under(child, "a", 1)
    world.say(child, "Waiting for: the vendor until 2026-12-20")
    _ = run(15)
    assert is_open(world) == [1, 2]


def test_a_value_of_a_private_file_reaches_the_log(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "wrong.yaml").write_text("days: private-value\n")
    with pytest.raises(SystemExit):
        _ = issue_expiry.main(["--config", str(tmp_path / "wrong.yaml"), "--ledger", str(tmp_path / "none.yaml"),
                               "--bucket", "b", "--cadence-minutes", "1", "--grace-minutes", "1"])
    said = capsys.readouterr().err
    assert ("days: int_parsing" in said, "private-value" in said) == (True, False)


def test_an_issue_named_by_an_open_pull_request_in_its_history_stays_open(world: World, run: Run) -> None:
    _ = world.add("a", 1)
    # The pull only mentions the issue, so the issue lists do not name it; its history does.
    _ = world.add("a", 2, body="Refs #1", pull=True)
    found = run(15)
    assert (is_open(world), found["expired"].value) == ([1, 2], 0)


def test_an_issue_closed_after_the_lists_were_read_is_not_touched(
        world: World, run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    item = world.add("a", 1)
    lists = issue_expiry.homes

    def close_after_read(*args: Any) -> Any:
        # Closed without changing updated_at, so only its state says it was touched.
        item["state"] = "closed"
        item["closed_at"] = iso(world.now)
        return lists(*args)

    monkeypatch.setattr(issue_expiry, "homes", close_after_read)
    found = run(15)
    assert (found["expired"].value, run.written, item["state"]) == (0, [], "closed")


def test_an_issue_in_an_archived_repository_is_not_read(
        world: World, run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    item = world.add("archived", 1)
    monkeypatch.setattr(issue_expiry, "org_repos",
                        lambda _org, _token: repositories("archived", archived=("archived",)))
    found = run(15)
    assert (item["state"], found["expired"].value) == ("open", 0)
    assert not any("/repos/example/archived/" in path for path in world.asked)


def test_an_issue_in_a_left_out_repository_is_not_read(
        world: World, run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    item = world.add("old", 1)
    monkeypatch.setattr(issue_expiry, "org_repos", lambda _org, _token: repositories("old"))
    found = run(15)
    assert (item["state"], found["expired"].value) == ("open", 0)
    assert not any("/repos/example/old/" in path for path in world.asked)
