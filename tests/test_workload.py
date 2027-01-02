"""The day's workload figures, with GitHub REST replies and a bucket in moto."""

from __future__ import annotations

import json
import urllib.error
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
from moto import mock_aws

from nousergon_lib import workload
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV

BUCKET = "example-bucket"
OLD, NEW = "a" * 40, "b" * 40
NOW = datetime.now(UTC)
CONFIG = {"check_id": "workload", "bucket": BUCKET, "cadence_minutes": 1440, "grace_minutes": 60, "owner": "acme",
          "label": "judge me", "reviewer": "judge[bot]", "reader_sources": {"asks": "asks", "red": "health"}}
WAIT, ASKS, UNMERGED, RED = workload.EXPECTED


def ago(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def vote(state: str, hours: float, sha: str = NEW) -> dict[str, Any]:
    return {"user": {"login": "judge[bot]"}, "state": state, "commit_id": sha, "submitted_at": ago(hours)}


class World:
    """Pull requests of acme/w, all pushed and labelled ``hours`` ago, and the records of the other checks."""

    def __init__(self, config: Path) -> None:
        self.config = config
        self.replies: dict[str, Any] = {"/users/acme": {"type": "Organization"}}
        self.found: dict[str, list[int]] = {"label": [], "created": []}
        self.cut: str | None = None
        self.ask()
        self.grade()
        self.day(1)

    def put(self, name: str, **document: object) -> None:
        body = json.dumps({"generated_utc": NOW.isoformat(), **document}).encode()
        boto3.client("s3").put_object(Bucket=BUCKET, Key=f"ops/checks/{name}.json", Body=body)

    def ask(self, *rows: dict[str, Any], status: str = "ok", hours: float = 0) -> None:
        self.put("asks/latest", status=status, ran_at=NOW.isoformat())
        self.put("asks/rows", rows=rows, generated_utc=(NOW - timedelta(hours=hours)).isoformat())

    def day(self, back: int, red: tuple[str, ...] | None = (), made: int | None = None, **figures: float) -> None:
        name = (NOW - timedelta(days=back)).strftime("%A").lower()
        self.put(f"workload/{name}", generated_utc=(NOW - timedelta(days=back if made is None else made)).isoformat(),
                 rows=[{"figures": figures, "red": red}])

    def grade(self, *red: str, status: str = "attention", hours: float = 0) -> None:
        self.put("health/latest", status=status, ran_at=NOW.isoformat())
        self.put("health/rows", generated_utc=(NOW - timedelta(hours=hours)).isoformat(),
                 rows=[{"origin": name, "state": "attention", "detail": ""} for name in red]
                 + [{"origin": "w/fine.yml", "state": "ok", "detail": ""}])

    def pull(self, number: int, hours: float, *votes: dict[str, Any], note: float | None = None,
             who: str = "builder[bot]") -> None:
        self.found["label"].append(number)
        self.found["created"].append(number)
        home = {"full_name": "acme/w"}
        path = f"/repos/acme/w/pulls/{number}"
        self.replies[path] = {"state": "open", "draft": False, "labels": [{"name": "judge me"}], "base": {"repo": home},
                              "head": {"ref": f"topic-{number}", "sha": NEW, "repo": home}}
        self.replies[f"{path}/reviews"] = list(votes)
        self.replies[f"refs/heads/topic-{number}"] = [{"after": NEW, "timestamp": ago(hours)}]
        self.replies[f"/repos/acme/w/issues/{number}/events"] = [
            {"event": "labeled", "label": {"name": "judge me"}, "created_at": ago(hours)}]
        self.replies[f"/repos/acme/w/issues/{number}/comments"] = [] if note is None else [{
            "user": {"login": who}, "body": f"{workload.NO_REVIEW}\n\nWhy.", "created_at": ago(note), "updated_at": ago(note),
            "performed_via_github_app": None}]

    def api(self, method: str, path: str, token: str) -> tuple[object, str]:
        assert (method, token) == ("GET", "t")
        url = urlsplit(path)
        query = parse_qs(url.query)
        if url.path == "/search/issues":
            kind = "label" if "label:" in query["q"][0] else "created"
            if kind == "created":
                assert query["q"][0].startswith("org:acme is:pr is:open draft:false -author:app/dependabot created:<=")
            hits = [{"repository_url": "https://api.github.com/repos/acme/w", "number": number} for number in self.found[kind]]
            return {"items": hits, "total_count": len(hits), "incomplete_results": self.cut == kind}, ""
        name = query["ref"][0] if url.path.endswith("/activity") else url.path
        if name not in self.replies:
            raise urllib.error.HTTPError(path, 403, "secret text", Message(), None)
        return self.replies[name], ""

    def run(self) -> tuple[dict[str, float], dict[str, str]]:
        """The figures of the published record, and its findings."""
        _ = workload.main(["--config", str(self.config), "--publish"])
        body = boto3.client("s3").get_object(Bucket=BUCKET, Key="ops/checks/workload/latest.json")["Body"].read()
        assert b"secret text" not in body
        record = json.loads(body)
        self.summary: str = record["summary"]
        row = record.get("rows", [{}])[0]
        return {key: row[key] for key in workload.EXPECTED if key in row}, {one["key"]: one["detail"] for one in record["findings"]}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[World]:
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    config = tmp_path / "workload.yaml"
    config.write_text(json.dumps(CONFIG))
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket=BUCKET)
        made = World(config)
        monkeypatch.setattr(workload, "api_json", made.api)
        yield made


def test_a_pull_request_that_the_reviewer_approved_counts_as_waiting(world: World) -> None:
    world.pull(1, 30, vote("APPROVED", 29))
    world.pull(2, 20, vote("APPROVED", 19))
    assert world.run() == ({WAIT: 0, ASKS: 0, UNMERGED: 0, RED: 0}, {})
    world.pull(3, 7, vote("APPROVED", 9, OLD))
    figures, findings = world.run()
    assert figures[WAIT] == pytest.approx(7, abs=0.1)
    assert findings == {WAIT: "1 wait for a review, longest w#3 7 h"}


def test_a_pull_request_that_gets_no_more_reviews_counts_or_anybody_can_take_one_off(world: World) -> None:
    world.pull(1, 30, vote("CHANGES_REQUESTED", 40, OLD), note=29)
    assert world.run()[0][WAIT] == 0
    world.pull(2, 3, note=4)  # said before the label was set again
    world.pull(3, 2, note=1, who="somebody")
    figures, findings = world.run()
    assert figures[WAIT] == pytest.approx(3, abs=0.1)
    assert findings == {}
    assert "2 wait for a review, longest w#2 3 h, w#3 2 h" in world.summary


def test_what_is_done_or_comes_later_waits_for_the_owner(world: World) -> None:
    ask: dict[str, Any] = {"item": "w#1", "since": ago(47), "starts": None, "done": None}
    world.ask(ask, {**ask, "item": "w#2", "since": None}, {**ask, "done": ago(1), "since": ago(99)},
                                 {**ask, "starts": ago(-5), "since": ago(99)})
    figures, findings = world.run()
    assert (figures[ASKS], findings) == (2, {})
    world.ask({**ask, "since": ago(49)})
    assert world.run()[1] == {ASKS: "1 wait for the owner, oldest w#1 2 days"}
    world.ask(*[ask] * 6)
    assert world.run()[1] == {ASKS: "6 wait for the owner, oldest w#1 47 h"}


def test_an_approval_of_an_older_version_or_of_today_counts_as_finished(world: World) -> None:
    world.pull(1, 99, vote("APPROVED", 60, OLD))
    world.pull(2, 99, vote("APPROVED", 47))
    world.pull(3, 99, vote("APPROVED", 60), vote("CHANGES_REQUESTED", 55))
    world.pull(4, 99, vote("APPROVED", 72))
    world.found["label"] = []
    figures, findings = world.run()
    assert (figures[UNMERGED], findings) == (1, {})
    assert "1 approved over 2 days ago and not merged, oldest w#4 3 days" in world.summary
    for number in range(5, 25):
        world.pull(number, 99, vote("APPROVED", 50))
    world.found["label"] = []
    assert list(world.run()[1]) == [UNMERGED]


def test_a_file_that_turned_red_today_or_recovered_counts_as_red_for_a_second_day(world: World) -> None:
    world.day(1, ("w/a.yml", "w/gone.yml"))
    world.grade("w/a.yml", "w/b.yml")
    for _ in range(2):  # a second run of the day changes nothing
        figures, findings = world.run()
        assert (figures[RED], findings) == (1, {RED: "1 of 2 red files were red yesterday: w/a.yml"})
    world.grade("w/b.yml")
    assert world.run()[0][RED] == 0


def test_a_later_run_of_the_day_loses_what_an_earlier_one_read(world: World) -> None:
    world.grade("w/a.yml")
    world.pull(1, 2)
    _ = world.run()
    world.grade(status="error")
    world.cut = "label"
    _ = world.run()
    body = boto3.client("s3").get_object(Bucket=BUCKET, Key=f"ops/checks/workload/{NOW:%A}.json".lower())["Body"].read()
    (row,) = json.loads(body)["rows"]
    assert row["red"] == ["w/a.yml"]
    assert row["figures"] == {WAIT: pytest.approx(2, abs=0.1), ASKS: 0, UNMERGED: 0, RED: 0}


def test_yesterdays_figure_is_lost_by_a_second_run_or_is_that_of_last_week(world: World) -> None:
    world.day(1, owner_asks=4)
    for _ in range(2):
        _ = world.run()
        assert "owner_asks: 0 wait for the owner; yesterday: 4;" in world.summary
        assert world.summary.count("yesterday: ") == 1
    world.day(1, made=8, owner_asks=4)
    figures, findings = world.run()
    assert "yesterday: " not in world.summary
    assert (RED in figures, set(findings)) == (False, {RED})


@pytest.mark.parametrize(("harm", "lost"), [
    (lambda world: setattr(world, "cut", "label"), {WAIT}),
    (lambda world: setattr(world, "cut", "created"), {UNMERGED}),
    (lambda world: world.replies.pop("/users/acme"), {WAIT, UNMERGED}),
    (lambda world: world.replies.pop("/repos/acme/w/pulls/1/reviews"), {WAIT, UNMERGED}),
    (lambda world: world.put("asks/rows", rows=None), {ASKS}),
    (lambda world: world.ask(status="error"), {ASKS}),
    (lambda world: world.ask(hours=1), {ASKS}),
    (lambda world: world.grade(status="error"), {RED}),
    (lambda world: world.grade(hours=1), {RED}),
    (lambda world: world.day(1, None), {RED}),
    (lambda world: world.day(1, "broken"), {RED}),
])
def test_a_figure_that_cannot_be_read_is_zero_or_takes_the_others_with_it(world: World, harm: Any, lost: set[str]) -> None:
    world.pull(1, 1)
    harm(world)
    figures, findings = world.run()
    assert set(figures) == set(workload.EXPECTED) - lost
    assert set(findings) == lost


def test_without_a_token_the_figures_from_github_are_zero(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", " ")
    figures, findings = world.run()
    assert (set(figures), set(findings)) == ({ASKS, RED}, {WAIT, UNMERGED})
