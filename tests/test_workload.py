"""What waits at GitHub, with GitHub REST replies and a bucket in moto."""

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
CONFIG = {"check_id": "workload", "bucket": BUCKET, "cadence_minutes": 1440, "grace_minutes": 60, "owner": "acme",
          "label": "judge me", "reviewer": "judge[bot]"}
WAIT, UNMERGED = workload.FIGURES
NOW = datetime.now(UTC).replace(microsecond=0)


def ago(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def vote(state: str, hours: float, sha: str = NEW) -> dict[str, Any]:
    return {"user": {"login": "judge[bot]"}, "state": state, "commit_id": sha, "submitted_at": ago(hours)}


class Clock(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> Any:
        return NOW


class World:
    """Pull requests of acme/w, all pushed and labelled ``hours`` ago."""

    def __init__(self, config: Path) -> None:
        self.config = config
        self.replies: dict[str, Any] = {"/users/acme": {"type": "Organization"}}
        self.found: dict[str, list[int]] = {WAIT: [], UNMERGED: []}
        self.cut: str | None = None
        self.moves: set[str] = set()

    def pull(self, number: int, hours: float, *votes: dict[str, Any], note: float | None = None,
             who: str = "builder[bot]", **more: Any) -> None:
        for found in self.found.values():
            found.append(number)
        home = {"full_name": "acme/w"}
        path = f"/repos/acme/w/pulls/{number}"
        self.replies[path] = {"state": "open", "draft": False, "labels": [{"name": "judge me"}], "base": {"repo": home},
                              "head": {"ref": f"topic-{number}", "sha": NEW, "repo": home}} | more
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
            kind = WAIT if 'label:"judge me"' in query["q"][0] else UNMERGED
            if kind == UNMERGED:
                assert query["q"][0] == "org:acme is:pr is:open draft:false -author:app/dependabot"
            hits = [{"repository_url": "https://api.github.com/repos/acme/w", "number": number} for number in self.found[kind]]
            return {"items": hits, "total_count": len(hits), "incomplete_results": self.cut == kind}, ""
        name = query["ref"][0] if url.path.endswith("/activity") else url.path
        if name not in self.replies:
            raise urllib.error.HTTPError(path, 403, "secret text", Message(), None)
        reply = self.replies[name]
        if name in self.moves:
            self.replies[name] = reply | {"head": reply["head"] | {"sha": OLD}}
        return reply, ""

    def run(self) -> tuple[dict[str, float], dict[str, str]]:
        """The figures of the published record, and its findings."""
        _ = workload.main(["--config", str(self.config), "--publish"])
        body = boto3.client("s3").get_object(Bucket=BUCKET, Key="ops/checks/workload/latest.json")["Body"].read()
        assert b"secret text" not in body
        record = json.loads(body)
        self.summary: str = record["summary"]
        row = record.get("rows", [{}])[0]
        return {key: row[key] for key in (WAIT, UNMERGED) if key in row}, {one["key"]: one["detail"] for one in record["findings"]}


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
        monkeypatch.setattr(workload, "datetime", Clock)
        yield made


def test_a_request_that_was_answered_or_ended_counts_as_waiting(world: World) -> None:
    world.pull(1, 30, vote("APPROVED", 29))
    world.pull(2, 20, vote("CHANGES_REQUESTED", 19))
    world.pull(3, 30, vote("CHANGES_REQUESTED", 40, OLD), note=29)
    world.pull(4, 6, note=8)  # said before it was asked again
    assert world.run() == ({WAIT: 6, UNMERGED: 0}, {})
    world.pull(5, 7, vote("APPROVED", 9, OLD), note=6, who="somebody")
    assert world.run() == ({WAIT: 7, UNMERGED: 0}, {WAIT: "2 wait for a review, longest w#5 7 h, w#4 6 h"})


def test_an_approval_that_is_young_or_of_an_older_commit_counts_as_finished(world: World) -> None:
    world.pull(1, 99, vote("APPROVED", 60, OLD))
    world.pull(2, 99, vote("APPROVED", 48))
    world.pull(3, 99, vote("APPROVED", 60), vote("CHANGES_REQUESTED", 55))
    world.pull(4, 99, vote("APPROVED", 60), draft=True)
    world.pull(5, 99, vote("APPROVED", 60), state="closed")
    world.pull(6, 99, vote("APPROVED", 49), vote("COMMENTED", 1))
    world.found[WAIT] = []
    assert world.run() == ({WAIT: 0, UNMERGED: 1}, {})
    assert "1 approved over 48 h ago and not merged, oldest w#6 49 h" in world.summary
    for number in range(7, 26):
        world.pull(number, 99, vote("APPROVED", 50))
    world.found[WAIT] = []
    assert world.run() == ({WAIT: 0, UNMERGED: 20}, {})
    world.pull(26, 99, vote("APPROVED", 50))
    assert list(world.run()[1]) == [UNMERGED]


@pytest.mark.parametrize(("harm", "lost"), [
    (lambda world: setattr(world, "cut", WAIT), {WAIT}),
    (lambda world: setattr(world, "cut", UNMERGED), {UNMERGED}),
    (lambda world: world.replies.pop("/users/acme"), {WAIT, UNMERGED}),
    (lambda world: world.replies.pop("/repos/acme/w/issues/1/comments"), {WAIT}),
    (lambda world: world.pull(2, -0.01), {WAIT}),
    (lambda world: world.pull(2, 1, note=-0.01), {WAIT}),
    (lambda world: world.pull(2, 99, vote("APPROVED", -0.01)), {WAIT, UNMERGED}),
    (lambda world: world.pull(2, -0.01, vote("APPROVED", 1)), {WAIT}),
    (lambda world: world.pull(2, 99, vote("APPROVED", 60) | {"submitted_at": None}), {WAIT, UNMERGED}),
    (lambda world: (world.pull(2, 99, vote("APPROVED", 60)), world.found[WAIT].pop(),
                    world.moves.add("/repos/acme/w/pulls/2")), {UNMERGED}),
])
def test_what_cannot_be_read_is_zero_or_takes_the_other_figure_with_it(world: World, harm: Any, lost: set[str]) -> None:
    world.pull(1, 1)
    harm(world)
    figures, findings = world.run()
    assert set(figures) == {WAIT, UNMERGED} - lost
    assert findings == dict.fromkeys(lost, "GitHub could not be read completely")


def test_without_a_token_the_figures_are_zero(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", " ")
    figures, findings = world.run()
    assert (figures, set(findings)) == ({}, {WAIT, UNMERGED})


def test_a_dry_run_writes_something(world: World) -> None:
    assert workload.main(["--config", str(world.config)]) == 1
    assert "Contents" not in boto3.client("s3").list_objects_v2(Bucket=BUCKET)
    _ = world.run()
    assert boto3.client("s3").list_objects_v2(Bucket=BUCKET)["KeyCount"] == 1
