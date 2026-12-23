"""release_follow: a pin moves only by a pull request, once, and an unreadable release is never `current`."""

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from nousergon_lib.release_follow import Follower, Json, Settings, run

OLD, NEW = b"old-lock", b"new-lock"
TEMPLATE = "https://github.com/example/product/releases/download/v{version}/{asset}"


class FakeGitHub:
    def __init__(self, *, assets: list[str], pulls: list[Json], head: str | None = None,
                 head_message: str = "", mergeable: bool | None = True, pull: Json | None = None,
                 commits: dict[str, str] | None = None) -> None:
        self.assets, self.pulls, self.head = assets, pulls, head
        self.head_message, self.mergeable, self.pull = head_message, mergeable, pull or {}
        self.commits = commits or {}
        self.posted: list[str] = []

    def get(self, path: str) -> object:
        if path.startswith("/repos/example/product/releases"):
            return [] if "page=1" not in path else [
                {"tag_name": "v1.0.1", "draft": False, "prerelease": False, "published_at": "2026-12-23T00:00:00Z",
                 "assets": [{"name": name, "digest": f"sha256:{hashlib.sha256(NEW).hexdigest()}"}
                            for name in self.assets]},
                {"tag_name": "v1.0.0", "draft": False, "prerelease": False, "published_at": "2026-12-01T00:00:00Z",
                 "assets": [{"name": "host.lock"}]},
            ]
        if "/pulls?" in path:
            return self.pulls
        if "/git/matching-refs/" in path:
            return [] if self.head is None else [{"ref": "refs/heads/release-follow/example",
                                                  "object": {"sha": self.head}}]
        if self.head is not None and path.endswith(f"/git/commits/{self.head}"):
            return {"message": self.head_message, "tree": {"sha": "h" * 40}}
        if (sha := path.rsplit("/", 1)[-1]) in self.commits:
            return {"message": self.commits[sha]}
        if "/git/commits/" in path:
            return {"tree": {"sha": "t" * 40}}
        if "/pulls/" in path:
            return {"mergeable": self.mergeable, **self.pull}
        raise AssertionError(path)

    def post(self, path: str, body: Json) -> object:
        self.posted.append(path)
        return {"sha": "c" * 40}

    def patch(self, path: str, body: Json) -> object:
        self.posted.append(f"PATCH {path} {json.dumps(body, sort_keys=True)}")
        return {}


BODIES: list[str] = []


def follower(tmp_path: Path, github: FakeGitHub, opened: list[str]) -> Follower:
    config = tmp_path / "product" / "config.yaml"
    config.parent.mkdir()
    release = json.dumps({"version": "1.0.0", "lock_sha256": hashlib.sha256(OLD).hexdigest(), "staged": False},
                         separators=(", ", ": "))
    _ = config.write_text(f"""deploy:
  product: example
  user: root
  group: root
  home: /
  root: /opt/example
  python: /usr/bin/python3
  release: {release}
  source: {{repository: example/config, config: product/config.yaml}}
  package: product
  lock_asset: host.lock
  release_url_template: "{TEMPLATE}"
  metric: {{namespace: Example, region: example-region}}
""")
    settings = Settings(agent_pr_workflow="example/config/agent-pr.yml", follow=("product/config.yaml",))
    return Follower(settings, tmp_path, "example/config", "b" * 40, github, fetch=lambda url: NEW,
                    open_pull=lambda branch, title, body: opened.append(branch) or BODIES.append(body) or True,
                    now=datetime(2026, 12, 23, 6, tzinfo=timezone.utc))


def test_a_release_without_its_lock_is_a_failure_not_up_to_date(tmp_path: Path, capsys) -> None:
    opened: list[str] = []
    github = FakeGitHub(assets=["other.lock"], pulls=[])
    assert run(follower(tmp_path, github, opened), "test") == 1
    line = json.loads(capsys.readouterr().out)
    assert (line["outcome"], line["reason"]) == ("failed", "release_without_lock")
    assert not opened and not github.posted


def test_a_pin_pull_request_already_open_is_not_opened_twice(tmp_path: Path, capsys) -> None:
    opened: list[str] = []
    github = FakeGitHub(assets=["host.lock"], pulls=[])
    assert run(follower(tmp_path, github, opened), "test") == 0
    assert opened == ["release-follow/example"]
    assert github.posted == ["/repos/example/config/git/trees", "/repos/example/config/git/commits",
                             "/repos/example/config/git/refs"]
    tree = (tmp_path / "product" / "config.yaml").read_text()
    assert '"version": "1.0.0"' in tree  # the checkout is never edited; the commit carries the change

    title = "chore(example): follow release 1.0.1"
    github.pulls, github.posted = [{"number": 5, "state": "open", "merged_at": None, "title": title}], []
    github.head, github.head_message, github.pull = "h" * 40, title, {"title": title, "body": BODIES[-1]}
    (again := tmp_path / "again").mkdir()
    assert run(follower(again, github, opened), "test") == 0
    assert opened == ["release-follow/example"] and not github.posted
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["outcome"] == "pull_open"


def test_a_newer_release_moves_the_open_proposal_its_words_are_repaired_and_a_decline_holds(
        tmp_path: Path, capsys) -> None:
    opened: list[str] = []
    stale = "chore(example): follow release 1.0.0.9"
    old: Json = {"number": 5, "state": "open", "merged_at": None, "title": stale}
    github = FakeGitHub(assets=["host.lock"], pulls=[old], head="h" * 40, head_message=stale)
    assert run(follower(tmp_path, github, opened), "test") == 0
    assert not opened  # no second proposal for the same pin
    assert github.posted[:2] == ["/repos/example/config/git/trees", "/repos/example/config/git/commits"]
    assert github.posted[2] == 'PATCH /repos/example/config/git/refs/heads/release-follow/example {"force": true, "sha": "' + "c" * 40 + '"}'
    assert github.posted[3].startswith('PATCH /repos/example/config/pulls/5 {"body": ')
    assert '"title": "chore(example): follow release 1.0.1"' in github.posted[3]
    assert json.loads(capsys.readouterr().out)["outcome"] == "updated"

    # The branch moved but the retitle failed: the next run repairs the words and touches nothing else.
    github.posted, github.head_message, github.pull = [], "chore(example): follow release 1.0.1", {"title": stale}
    (repair := tmp_path / "repair").mkdir()
    assert run(follower(repair, github, opened), "test") == 0
    assert len(github.posted) == 1 and github.posted[0].startswith("PATCH /repos/example/config/pulls/5 ")
    assert json.loads(capsys.readouterr().out)["outcome"] == "updated"

    # Closed unmerged under a stale title: the decline is read from its head commit, so 1.0.1 stays declined.
    declined: Json = {"number": 6, "state": "closed", "merged_at": None, "title": stale, "head": {"sha": "d" * 40}}
    github.pulls, github.posted, github.head = [declined], [], None
    github.commits = {"d" * 40: "chore(example): follow release 1.0.1"}
    (again := tmp_path / "again").mkdir()
    assert run(follower(again, github, opened), "test") == 0
    assert not opened and not github.posted
    assert json.loads(capsys.readouterr().out)["outcome"] == "declined"
