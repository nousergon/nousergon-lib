"""Each test names the production failure it prevents."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from nousergon_lib import issue_expiry
from nousergon_lib.run_check import Measurement
from tests.test_issue_ledger import SPRINTS as LEDGER
from tests.test_issue_ledger import T0, World, iso, put

SETTINGS = issue_expiry.Settings(
    days=14, kept_labels=frozenset({"decision"}), kept_repositories=frozenset({"b"}),
    queues={"a": frozenset({"ready"})}, label="not-now", most=2)


def repositories(*extra: str, archived: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    return [{"full_name": f"example/{name}", "name": name, "archived": name in archived}
            for name in ("a", "b", "plans", *extra)]


class Run:
    def __init__(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world = world
        self.settings = SETTINGS
        self.written: list[tuple[str, str]] = []
        self.milestones: list[dict[str, Any]] = []
        self.rows: list[dict[str, Any]] = []

        def api(method: str, path: str, token: str) -> tuple[object, str]:
            if path.startswith("/repos/example/a/milestones?"):
                return self.milestones, ""
            return world.api(method, path, token)

        monkeypatch.setattr(issue_expiry.issue_ledger, "api_json", api)
        monkeypatch.setenv("GITHUB_TOKEN", "read")
        monkeypatch.setattr(issue_expiry, "org_repos", lambda _org, _token: repositories())
        monkeypatch.setattr(issue_expiry, "store_rows", lambda _id, rows, **_: setattr(self, "rows", rows))

    def write(self, repo: str, method: str, path: str, body: Mapping[str, object]) -> object:
        self.written.append((method, path))
        if path == "/repos/example/a/milestones":
            assert method == "POST" and all(one["title"] != body["title"] for one in self.milestones)
            self.milestones.append({**body, "number": 42})
            return self.milestones[-1], ""
        found = re.search(r"/repos/example/(\w+)/issues/(\d+)", path)
        assert found
        item = self.world.items[found[1], int(found[2])]
        assert item["state"] == "open"
        if path.endswith("/comments"):
            self.world.say(item, str(body["body"]), who="helper")
        elif path.endswith("/labels"):
            labels = body["labels"]
            assert method == "POST" and isinstance(labels, list) and labels in (["not-now"], ["ad-hoc"])
            self.world.label(item, labels[0])
        elif "milestone" in body:
            assert method == "PATCH"
            put(self.world, item, next(one for one in self.milestones if one["number"] == body["milestone"]))
        else:
            assert body == {"state": "closed", "state_reason": "not_planned"}
            self.world.close(item, reason="not_planned")
        return None

    def __call__(self, days: float, *, publish: bool = True) -> dict[str, Measurement]:
        self.world.now = T0 + timedelta(days=days)
        return {one.key: one for one in issue_expiry.measure(
            self.settings, LEDGER, "issue-expiry", "bucket", publish, self.world.now, self.write)}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    world = World()
    monkeypatch.setattr(issue_expiry.issue_ledger, "safe_urlopen", world.urlopen)
    world.label(world.add("plans", 99, body="## Goal\nIt works."), "track:other")
    return world


@pytest.fixture
def run(world: World, monkeypatch: pytest.MonkeyPatch) -> Run:
    return Run(world, monkeypatch)


def is_open(world: World, repo: str = "a") -> list[int]:
    return [number for (name, number), item in world.items.items() if name == repo and item["state"] == "open" and number != 99]


def under(item: dict[str, Any], repo: str, number: int) -> None:
    item["parent_issue_url"] = f"https://api.github.com/repos/example/{repo}/issues/{number}"


def test_an_issue_that_somebody_will_finish_is_closed(world: World, run: Run) -> None:
    items = {name: world.add("a", number) for number, name in enumerate(
        ("orphan", "assigned", "decision", "queued", "pulled", "waits", "due", "parent", "child", "outside"), 1)}
    items["assigned"]["assignees"] = [{"login": "ann"}]
    items["decision"]["labels"] = [{"name": "decision"}]
    items["queued"]["labels"] = [{"name": "ready"}]
    _ = world.add("a", 20, body="Closes #5", pull=True)
    world.say(items["waits"], "Waiting for: the vendor until 2026-12-15")
    items["due"]["milestone"] = {"title": "Next", "due_on": "2026-12-17T08:00:00Z"}
    under(items["child"], "a", 8)
    items["child"]["assignees"] = [{"login": "ann"}]
    items["outside"].update(author_association="NONE", performed_via_github_app={"slug": "agent"})
    _ = world.add("b", 1)
    assert run(13, publish=False)["expired"].value == 0
    assert {row["number"]: row["closes_on"] for row in run.rows} == {1: "2026-12-15", 10: None}
    assert run(14, publish=False)["expired"].value == 0
    assert run.written == []
    found = run(14)
    assert (found["expired"].value, found["open"].value, found["closed"].value, found["without_home"].value) == (1, 11, 1, 1)
    assert is_open(world) == [2, 3, 4, 5, 6, 7, 8, 9, 10, 20]
    # The dates have passed: the promise of a date holds only until then.
    _ = run(16)
    assert is_open(world) == [2, 3, 4, 5, 7, 8, 9, 10, 20]
    _ = run(17)
    assert (is_open(world), is_open(world, "b")) == ([2, 3, 4, 5, 8, 9, 10, 20], [1])


def test_a_track_or_a_parent_in_its_repository_keeps_unplanned_work_forever(world: World, run: Run) -> None:
    run.settings = SETTINGS.model_copy(update={"days": 1})
    under(world.add("a", 2), "plans", 99)
    sibling = world.add("a", 3)
    under(sibling, "plans", 99)
    world.label(sibling, "ready")
    parent = world.add("plans", 1)
    parent["sub_issues_summary"]["total"] = 1
    under(world.add("a", 4), "plans", 1)
    _ = run(3)
    _ = run(4)
    assert is_open(world) == [3]
    assert parent["state"] == "closed"
    assert world.items["plans", 99]["state"] == "open"


def test_issues_close_when_no_open_track_is_visible(world: World, run: Run) -> None:
    world.close(world.items["plans", 99])
    under(world.add("a", 1), "plans", 99)
    with pytest.raises(ValueError, match="no open issue is a track"):
        _ = run(20)
    assert run.written == []


def test_a_malformed_milestone_leaves_issues_without_a_home(world: World, run: Run) -> None:
    _ = world.add("a", 1)
    world.add("a", 2)["milestone"] = {"title": "Week 1", "due_on": "bad date"}
    with pytest.raises(ValueError, match="invalid dated milestone"):
        _ = run(20)
    assert run.written == []


def test_a_queue_or_family_hides_an_unfinished_week(world: World, run: Run) -> None:
    world.now = T0 + timedelta(days=34)
    item = world.add("a", 3)
    item["milestone"] = {"title": "Week 1", "due_on": "2027-01-04T08:00:00Z"}
    world.label(item, "ready")
    parent = world.add("a", 1)
    parent["assignees"] = [{"login": "ann"}]
    under(item, "a", 1)
    world.say(item, "Dropped: before reopening")
    world.event(item, "reopened")
    world.say(item, "Dropped: from outside", trust="NONE")
    assert run(34, publish=False)["expired"].value == 0
    assert run(35, publish=False)["unexplained"].value == 0
    assert run.written == []
    found = run(35)["unexplained"]
    assert (found.state, found.value, is_open(world)) == ("attention", 1, [1])
    assert "#3" in found.detail
    assert sum(path.endswith("/comments") for _, path in run.written) == 1
    assert world.events[item["node_id"]][-3]["body"].startswith("Dropped: not finished in Week 1.")
    assert run(36)["unexplained"].value == 0


@pytest.mark.parametrize("home", ["assignment", "wait"])
def test_an_ended_week_splits_siblings_that_share_a_home(world: World, run: Run, home: str) -> None:
    world.add("a", 1)["milestone"] = {"title": "Week 1", "due_on": "2027-01-04T08:00:00Z"}
    child = world.add("a", 2)
    under(child, "a", 1)
    under(world.add("a", 3), "a", 1)
    if home == "assignment":
        child["assignees"] = [{"login": "ann"}]
    else:
        world.say(child, "Waiting for: the vendor until 2027-01-10")
    _ = run(35)
    assert is_open(world) == [2, 3]


def test_a_recent_child_delays_the_close_of_an_unfinished_week(world: World, run: Run) -> None:
    world.add("a", 1)["milestone"] = {"title": "Week 1", "due_on": "2027-01-04T08:00:00Z"}
    world.now = T0 + timedelta(days=34)
    under(world.add("a", 2), "a", 1)
    _ = run(35)
    assert is_open(world) == [2]


def test_retry_after_a_comment_loses_the_unexplained_close(world: World, run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    world.add("a", 3)["milestone"] = {"title": "Week 1", "due_on": "2027-01-04T08:00:00Z"}
    write = run.write

    def fail_after_comment(repo: str, method: str, path: str, body: Mapping[str, object]) -> object:
        result = write(repo, method, path, body)
        if path.endswith("/comments"):
            raise TimeoutError
        return result

    with monkeypatch.context() as patch:
        patch.setattr(run, "write", fail_after_comment)
        with pytest.raises(TimeoutError):
            _ = run(35)
    assert run(36)["unexplained"].value == 1
    assert sum(path.endswith("/comments") for _, path in run.written) == 1
    assert run(37)["unexplained"].value == 0


def test_a_leads_reason_is_replaced_or_a_current_commitment_is_closed(world: World, run: Run) -> None:
    world.now = T0 + timedelta(days=34)
    for number in range(4, 9):
        world.add("a", number)["milestone"] = {"title": "Week 1", "due_on": "2027-01-04T08:00:00Z"}
    world.say(world.items["a", 4], "Decision\nDropped: the vendor has no such data")
    _ = world.add("a", 20, body="Refs #5", pull=True)
    world.say(world.items["a", 6], "Waiting for: the vendor until 2027-01-10")
    world.items["a", 7]["milestone"] = {"title": "Week 2", "due_on": "2027-01-11T08:00:00Z"}
    world.items["a", 8]["milestone"]["due_on"] = None
    found = run(35)["unexplained"]
    assert (found.state, found.value, is_open(world)) == ("ok", 0, [5, 6, 7, 8, 20])
    assert not any(path.endswith("/comments") for _, path in run.written)
    world.say(world.items["a", 6], "Waiting for: the vendor until 2027-01-02")
    assert run(36)["unexplained"].value == 1
    assert is_open(world) == [5, 7, 8, 20]
    _ = run(48)
    assert is_open(world) == [5, 20]


def test_old_ad_hoc_work_is_closed_or_lost_in_a_queue(world: World, run: Run) -> None:
    run.settings = SETTINGS.model_copy(update={"unlimited_labels": frozenset({"permanent"})})
    for number in range(9, 14):
        item = world.add("a", number)
        world.label(item, "ad-hoc")
        if number != 11:
            world.label(item, "ready")
    world.label(world.items["a", 10], "permanent")
    world.say(world.items["a", 12], "Waiting for: the vendor until 2027-01-10")
    world.label(world.add("b", 1), "ad-hoc")
    world.label(world.items["plans", 99], "ad-hoc")
    world.now = T0 + timedelta(days=10)
    world.event(world.items["a", 13], "reopened")
    assert run(14)["too_old"].value == 0
    found = run(15)
    old = found["too_old"]
    assert (old.state, old.value, found["without_home"].value) == ("attention", 2, 1)
    assert "#9" in old.detail and "15 days" in old.detail and "Dropped: <why>" in old.detail
    assert sorted((row["number"], row["closes_on"]) for row in run.rows) == [(9, None), (11, None)]
    assert run.written == []


def test_a_bot_issue_is_closed_before_it_gets_the_full_time(world: World, run: Run) -> None:
    robot = world.add("a", 11)
    robot["user"] = {"login": "robot[bot]", "type": "Bot"}
    robot["author_association"] = "NONE"
    assert run(3, publish=False)["expired"].value == 0
    assert run(14)["expired"].value == 1


def test_an_old_issue_that_was_brought_back_has_one_day(world: World, run: Run) -> None:
    item = world.add("a", 1)
    item["performed_via_github_app"] = {"slug": "agent"}
    world.now = T0 + timedelta(days=12)
    world.event(item, "reopened")
    _ = run(25.9, publish=False)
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
    _ = run(24, publish=False)
    assert is_open(world) == [1]
    _ = run(24.5)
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


def test_issue_expiry_acceptance(world: World, run: Run) -> None:
    # Today is 2027-01-05 (35 days after T0 2026-12-01). Week 1 was due on 2027-01-04.
    run.settings = SETTINGS.model_copy(update={"days": 1, "most": 20})
    week1 = {"title": "Week 1", "due_on": "2027-01-04T08:00:00Z"}
    week2 = {"title": "Week 2", "due_on": "2027-01-11T08:00:00Z"}

    # Track #1, sub-issue #2 opened 3 days ago without a milestone: #2 closes, #1 stays open.
    track = world.add("plans", 1)
    world.label(track, "track:other")
    track["body"] = "## Goal\nIt works."
    sub = world.add("a", 2)
    under(sub, "plans", 1)
    sub["created_at"] = iso(T0 + timedelta(days=32))
    sub["updated_at"] = iso(T0 + timedelta(days=32))

    # #3 on Week 1, with queue label and no comment.
    item3 = world.add("a", 3)
    item3["milestone"] = week1
    world.label(item3, "ready")

    # #4 on Week 1 with a member's comment Dropped: <why>.
    item4 = world.add("a", 4)
    item4["milestone"] = week1
    world.say(item4, "Dropped: the vendor has no such data")

    # #5 on Week 1 with an open pull request that names it.
    item5 = world.add("a", 5)
    item5["milestone"] = week1
    _ = world.add("a", 50, body="Closes #5", pull=True)

    # #6 on Week 1 with Waiting for: the vendor until 2027-01-10.
    item6 = world.add("a", 6)
    item6["milestone"] = week1
    world.say(item6, "Waiting for: the vendor until 2027-01-10")

    # #7 on Week 2, due 2027-01-11.
    item7 = world.add("a", 7)
    item7["milestone"] = week2

    # #8 on a milestone without a day.
    item8 = world.add("a", 8)
    item8["milestone"] = {"title": "No date", "due_on": None}

    # On 2027-01-04 nothing below closes because of "Week 1".
    _ = run(34)
    opened = is_open(world)
    assert 1 in is_open(world, "plans")
    assert 3 in opened
    assert 4 in opened
    assert 5 in opened
    assert 6 in opened
    assert 7 in opened

    # Today 2027-01-05.
    found = run(35)
    assert is_open(world, "plans") == [1]
    opened = is_open(world)
    assert 2 not in opened
    assert 3 not in opened
    assert 4 not in opened
    assert 5 in opened
    assert 6 in opened
    assert 7 in opened
    assert 8 not in opened

    comments3 = [ev["body"] for ev in world.events[item3["node_id"]] if ev.get("event") == "commented"]
    assert any(body.startswith("Dropped: not finished in Week 1.") for body in comments3)
    assert found["unexplained"].value == 1
    assert found["unexplained"].state == "attention"

    comments4 = [ev["body"] for ev in world.events[item4["node_id"]] if ev.get("event") == "commented"]
    assert comments4 == ["Dropped: the vendor has no such data"]

    # #6 with until 2027-01-02 closes.
    world.say(item6, "Waiting for: the vendor until 2027-01-02")
    _ = run(36)
    assert 6 not in is_open(world)


def test_issue_expiry_too_old_ad_hoc(world: World, run: Run) -> None:
    # Today is 2027-01-05 in each example, days is 14 for #9 to #11.
    run.settings = SETTINGS.model_copy(update={"days": 14, "most": 20})

    item9 = world.add("a", 9)
    world.label(item9, "ad-hoc")
    world.label(item9, "ready")

    # opened 13 days ago (created day 22, now day 35)
    item9["created_at"] = iso(T0 + timedelta(days=22))
    item9["updated_at"] = iso(T0 + timedelta(days=22))
    found = run(35)
    assert 9 in is_open(world)
    assert found["too_old"].value == 0
    assert found["too_old"].state == "ok"

    # opened 15 days ago
    item9["created_at"] = iso(T0 + timedelta(days=20))
    item9["updated_at"] = iso(T0 + timedelta(days=20))
    found = run(35)
    assert 9 in is_open(world)
    assert found["too_old"].value == 1
    assert found["too_old"].state == "attention"
    assert "#9" in found["too_old"].detail
    assert "15 days" in found["too_old"].detail
    rows9 = [row for row in run.rows if row["number"] == 9]
    assert rows9 and rows9[0]["closes_on"] is None


def test_issue_expiry_too_old_exclusions(world: World, run: Run) -> None:
    # #10 like #9 at 15 days, with a label in unlimited_labels, or with Waiting for until 2027-01-10: too_old is 0.
    run.settings = SETTINGS.model_copy(update={"days": 14, "most": 20, "unlimited_labels": frozenset({"permanent"})})

    item10 = world.add("a", 10)
    world.label(item10, "ad-hoc")
    world.label(item10, "ready")
    item10["created_at"] = iso(T0 + timedelta(days=20))
    item10["updated_at"] = iso(T0 + timedelta(days=20))
    world.label(item10, "permanent")
    found = run(35)
    assert 10 in is_open(world)
    assert found["too_old"].value == 0

    # with Waiting for: the vendor until 2027-01-10
    item11 = world.add("a", 11)
    world.label(item11, "ad-hoc")
    world.label(item11, "ready")
    item11["created_at"] = iso(T0 + timedelta(days=20))
    item11["updated_at"] = iso(T0 + timedelta(days=20))
    world.say(item11, "Waiting for: the vendor until 2027-01-10")
    found = run(35)
    assert 11 in is_open(world)
    assert found["too_old"].value == 0


def test_issue_expiry_bot_gets_full_days(world: World, run: Run) -> None:
    # #11 opened by a bot 3 days ago without any home, and days is 14: it stays open.
    run.settings = SETTINGS.model_copy(update={"days": 14, "most": 20})
    item = world.add("a", 11)
    item["user"] = {"login": "robot[bot]", "type": "Bot"}
    item["author_association"] = "NONE"
    item["created_at"] = iso(T0 + timedelta(days=32))
    item["updated_at"] = iso(T0 + timedelta(days=32))
    found = run(35)
    assert 11 in is_open(world)
    assert found["expired"].value == 0
