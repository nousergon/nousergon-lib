"""release_follow: a pin moves only by a pull request, once, and an unreadable release is never `current`."""

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from nousergon_lib import agent_pr_lambda, release_follow
from nousergon_lib.release_follow import Follower, Function, Json, Settings, request_merge, request_open, run

OLD, NEW = b"old-lock", b"new-lock"
CONFIG = ("product/config.yaml",)
OPENER = Function(name="opener", region="here")
TEMPLATE = "https://github.com/example/product/releases/download/v{version}/{asset}"


class FakeGitHub:
    """``pull`` is the open proposal as GitHub states it alone; ``commits`` maps a commit to its first line."""

    def __init__(self, *, assets: tuple[str, ...] = ("host.lock",), pulls: tuple[Json, ...] = (),
                 pull: Json | None = None, commits: dict[str, str] | None = None, committer: str = "web-flow",
                 computing: int = 0, releases: tuple[Json, ...] | None = None) -> None:
        self.assets, self.pulls, self.pull, self.commits = assets, pulls, pull or {}, commits or {}
        self.releases = releases
        self.committer, self.computing = committer, computing
        self.written: list[tuple[str, Json]] = []

    def get(self, path: str) -> object:
        name = path.removeprefix("/repos/example/config/")
        if path.startswith("/repos/example/product/releases"):
            if self.releases is not None:
                return [] if not path.endswith("&page=1") else list(self.releases)
            return [] if not path.endswith("&page=1") else [
                {"tag_name": "v1.0.1", "draft": False, "prerelease": False, "published_at": "2026-12-23T00:00:00Z",
                 "assets": [{"name": name, "digest": f"sha256:{hashlib.sha256(NEW).hexdigest()}"}
                            for name in self.assets]},
                {"tag_name": "v1.0.0", "draft": False, "prerelease": False, "published_at": "2026-12-01T00:00:00Z",
                 "assets": [{"name": "host.lock"}]},
            ]
        if name.startswith("pulls?state=all&"):
            return list(self.pulls)
        if name.startswith("pulls/"):
            self.computing -= 1
            return self.pull if self.computing < 0 else {**self.pull, "mergeable": None, "mergeable_state": "unknown"}
        if name.startswith("git/matching-refs/"):
            return [{"ref": "refs/heads/release-follow/example"}] if self.pulls else []
        if name.startswith("git/commits/"):
            return {"message": self.commits.get(name[-40:], "base"), "tree": {"sha": "t" * 40}}
        if name.startswith("commits/"):
            return {"author": {"login": "github-actions[bot]"}, "committer": {"login": self.committer},
                    "commit": {"verification": {"verified": True}}}
        raise AssertionError(path)

    def post(self, path: str, body: Json) -> object:
        self.written.append((path.removeprefix("/repos/example/config/"), body))
        return {"sha": "c" * 40}

    patch = post


def follower(tmp_path: Path, github: FakeGitHub, asked: list[object], *, merge: tuple[str, ...] = (),
             version: str = "1.0.0", pattern: str | None = None, lock_path: Path | None = None) -> Follower:
    config = tmp_path / "product" / "config.yaml"
    config.parent.mkdir()
    release = json.dumps({"version": version, "lock_sha256": hashlib.sha256(OLD).hexdigest(), "staged": False},
                         separators=(", ", ": "))
    lock_source = f"lock_path: {lock_path}" if lock_path is not None else "lock_asset: host.lock"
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
  {lock_source}
  release_url_template: "{TEMPLATE}"
  metric: {{namespace: Example, region: example-region}}
""")
    settings = Settings(agent_pr_function=OPENER, follow=CONFIG,
                        merge=merge, versions={} if pattern is None else {CONFIG[0]: pattern})
    return Follower(settings, tmp_path, "example/config", "b" * 40, github, fetch=lambda url: NEW,
                    open_pull=lambda branch, title, body: asked.append(title) or True,
                    merge_pull=lambda pull, head: asked.append((pull, head)) or True,
                    sleep=lambda seconds: None, now=datetime(2026, 12, 23, 6, tzinfo=timezone.utc))


THIS, OLDER = "chore(example): follow release 1.0.1", "chore(example): follow release 1.0.0.9"
HEAD = "h" * 40


def proposal(state: str, message: str, *, mergeable: bool | None = True, opened: str = "05:01",
             **more: Any) -> FakeGitHub:
    """GitHub with one open proposal whose commit offers what ``message`` says."""
    pull: Json = {"number": 5, "state": "open", "merged_at": None, "head": {"sha": HEAD}}
    return FakeGitHub(pulls=(pull,), commits={HEAD: message}, **{
        "pull": {**pull, "commits": 1, "created_at": f"2026-12-23T{opened}:00Z", "mergeable": mergeable, "mergeable_state": state}, **more})


def outcome(tmp_path: Path, github: FakeGitHub, capsys: pytest.CaptureFixture[str],
            merge: tuple[str, ...] = (), version: str = "1.0.0") -> tuple[Json, list[object]]:
    asked: list[object] = []
    status = run(follower(tmp_path, github, asked, merge=merge, version=version), "test")
    line = json.loads(capsys.readouterr().out)
    assert status == (line["outcome"] == "failed")
    return line, asked


def test_a_release_without_its_lock_is_a_failure_not_up_to_date(tmp_path: Path, capsys) -> None:
    github = FakeGitHub(assets=("other.lock",))
    line, asked = outcome(tmp_path, github, capsys)
    assert (line["outcome"], line["reason"]) == ("failed", "release_without_lock")
    assert not asked and not github.written


def test_a_newer_release_is_offered_once_and_the_checkout_is_never_edited(tmp_path: Path, capsys) -> None:
    github = FakeGitHub()
    line, asked = outcome(tmp_path, github, capsys)
    assert (line["outcome"], asked) == ("opened", [THIS])
    assert [path for path, _ in github.written] == ["git/trees", "git/commits", "git/refs"]
    assert '"version": "1.0.0"' in (tmp_path / "product" / "config.yaml").read_text()


@pytest.mark.parametrize(("state", "message", "mergeable"), [
    ("clean", OLDER, True),  # green: a newer release does not take away what a person is about to merge
    ("blocked", THIS, True),  # opened less than an hour ago: its checks may still run
    ("unknown", OLDER, None),  # GitHub never says
])
def test_a_standing_proposal_is_neither_doubled_nor_merged_without_the_setting(
        tmp_path: Path, capsys, state: str, message: str, mergeable: bool | None) -> None:
    github = proposal(state, message, mergeable=mergeable)
    line, asked = outcome(tmp_path, github, capsys)
    assert line["outcome"] == "pull_open" and not asked and not github.written


@pytest.mark.parametrize(("state", "message", "mergeable"), [
    ("blocked", OLDER, True), ("dirty", THIS, False),
    ("blocked", THIS, True),  # red, or its checks never started: nothing but a new pull request can start them
])
def test_a_proposal_that_is_not_green_after_an_hour_gives_way_to_a_new_pull_request_whose_checks_run(
        tmp_path: Path, capsys, state: str, message: str, mergeable: bool) -> None:
    github = proposal(state, message, mergeable=mergeable, opened="04:59")
    line, asked = outcome(tmp_path, github, capsys, merge=CONFIG)
    assert (line["outcome"], asked) == ("replaced", [THIS])
    assert github.written[-2:] == [("pulls/5", {"state": "closed", "title": f"replaced by: {THIS}"}),
                                   ("git/refs/heads/release-follow/example", {"sha": "c" * 40, "force": True})]


def test_a_green_proposal_is_merged_at_its_exact_commit_only_where_the_settings_say_so(tmp_path: Path, capsys) -> None:
    github = proposal("clean", OLDER, computing=2)  # the base moved, so GitHub first answers that it does not know
    line, asked = outcome(tmp_path, github, capsys, merge=CONFIG)
    assert (line["outcome"], asked) == ("merged", [(5, HEAD)])
    assert github.written == [("issues/5/labels", {"labels": ["complexity:low"]})]
    with pytest.raises(ValueError, match="follow does not"):
        _ = Settings(agent_pr_function=OPENER, follow=("one.yaml",), merge=("two.yaml",))


@pytest.mark.parametrize("change", ["second commit", "amended"])
@pytest.mark.parametrize("state", ["clean", "blocked"])
def test_what_somebody_else_put_on_the_branch_is_neither_merged_nor_replaced(
        tmp_path: Path, capsys, state: str, change: str) -> None:
    github = proposal(state, THIS, opened="01:00", committer="someone" if change == "amended" else "web-flow")
    if change == "second commit":
        github.pull["commits"] = 2
    line, asked = outcome(tmp_path, github, capsys, merge=CONFIG)
    assert line["outcome"] == "pull_open" and not asked and not github.written


def test_a_refused_merge_fails_the_run(tmp_path: Path, capsys) -> None:
    refusing = follower(tmp_path, proposal("clean", THIS), [], merge=CONFIG)
    refusing.merge_pull = lambda pull, head: False
    assert run(refusing, "test") == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "pull_not_merged"


@pytest.mark.parametrize(("title", "expected"), [(OLDER, "declined"), (f"replaced by: {THIS}", "opened")])
def test_only_a_version_that_a_person_closed_is_declined(tmp_path: Path, capsys, title: str, expected: str) -> None:
    closed: Json = {"number": 6, "state": "closed", "merged_at": None, "title": title, "head": {"sha": "d" * 40}}
    github = FakeGitHub(pulls=(closed,), commits={"d" * 40: THIS})
    line, _ = outcome(tmp_path, github, capsys)
    assert line["outcome"] == expected


def test_a_proposal_is_opened_and_merged_by_the_function_that_the_settings_name(monkeypatch) -> None:
    asked = ["--function", "opener", "--region", "here"]
    calls: list[list[str]] = []
    monkeypatch.setattr(agent_pr_lambda, "main", lambda argv: calls.append(argv) or 0)
    settings = Settings(follow=CONFIG, agent_pr_function=OPENER)
    assert request_open(settings, "example/config")("branch", "Title", "Body") and request_merge(settings, "example/config")(5, HEAD)
    assert calls[0][:-1] == [*asked, "open", "--repo", "config", "--head", "branch", "--title", "Title", "--body-file"]
    assert calls[1] == [*asked, "merge", "--repo", "config", "--pull", "5", "--head", HEAD]


def test_post_releases_order_after_their_base_and_before_the_next_version() -> None:
    assert (release_follow.version_key("0.0.2")
            > release_follow.version_key("0.0.1.post45")
            > release_follow.version_key("0.0.1.post9")
            > release_follow.version_key("0.0.1"))


def test_a_post_release_pin_is_offered_the_newer_post_release(tmp_path: Path, capsys) -> None:
    github = FakeGitHub(releases=(
        {"tag_name": "v0.0.1.post45", "draft": False, "prerelease": False,
         "published_at": "2026-12-23T00:00:00Z",
         "assets": [{"name": "host.lock", "digest": f"sha256:{hashlib.sha256(NEW).hexdigest()}"}]},
        {"tag_name": "v0.0.1.post9", "draft": False, "prerelease": False,
         "published_at": "2026-12-01T00:00:00Z", "assets": [{"name": "host.lock"}]},
    ))
    line, asked = outcome(tmp_path, github, capsys, version="0.0.1.post9")
    assert (line["outcome"], asked) == ("opened", ["chore(example): follow release 0.0.1.post45"])


POST_PIN = "0.0.1.post65"
POST_NEW = "0.0.1.post66"
POST_PATTERN = "0.0.1.post*"
LINE_RELEASES = {
    POST_NEW: "2026-12-23T00:00:00Z",
    "0.1.0": "2026-12-21T00:00:00Z",
    POST_PIN: "2026-12-01T00:00:00Z",
}


def line_follower(tmp_path: Path, asked: list[object], *, pattern: str = POST_PATTERN,
                  pypi: bool = False, with_lock: bool = True) -> tuple[Follower, FakeGitHub]:
    github = FakeGitHub(releases=tuple(
        {"tag_name": f"v{version}", "draft": False, "prerelease": False, "published_at": published,
         "assets": [{"name": "host.lock"}] if version == POST_PIN or (version == POST_NEW and with_lock) else []}
        for version, published in LINE_RELEASES.items()
    ))
    event = follower(tmp_path, github, asked, version=POST_PIN, pattern=pattern,
                     lock_path=Path("product/host.lock") if pypi else None)
    if pypi:
        event.fetch_json = lambda url: {"releases": {
            version: [{"upload_time_iso_8601": published, "yanked": False}]
            for version, published in LINE_RELEASES.items()
        }}
        event.compile_lock = lambda root, path, package, version: NEW
    return event, github


@pytest.mark.parametrize("pypi", [False, True], ids=["github", "pypi"])
def test_a_pattern_leaves_out_the_public_release_line(tmp_path: Path, capsys, pypi: bool) -> None:
    asked: list[object] = []
    event, _ = line_follower(tmp_path, asked, pypi=pypi)
    assert run(event, "test") == 0
    line = json.loads(capsys.readouterr().out)
    assert (line["outcome"], line["newest"], line["behind_hours"]) == ("opened", POST_NEW, 6.0)
    assert asked == [f"chore(example): follow release {POST_NEW}"]


def test_a_matching_release_without_its_lock_still_fails(tmp_path: Path, capsys) -> None:
    asked: list[object] = []
    event, github = line_follower(tmp_path, asked, with_lock=False)
    assert run(event, "test") == 1
    line = json.loads(capsys.readouterr().out)
    assert (line["outcome"], line["reason"]) == ("failed", "release_without_lock")
    assert not asked and not github.written


@pytest.mark.parametrize("pypi", [False, True], ids=["github", "pypi"])
def test_published_releases_outside_the_pattern_are_not_current(tmp_path: Path, capsys, pypi: bool) -> None:
    asked: list[object] = []
    event, github = line_follower(tmp_path, asked, pattern="0.0.2.*", pypi=pypi)
    assert run(event, "test") == 1
    line = json.loads(capsys.readouterr().out)
    assert (line["outcome"], line["reason"]) == ("failed", "no_published_release")
    assert not asked and not github.written


def test_a_pin_made_by_hand_outside_the_pattern_is_not_called_withdrawn(tmp_path: Path, capsys) -> None:
    github = FakeGitHub(releases=({"tag_name": f"v{POST_NEW}", "draft": False, "prerelease": False,
                                   "published_at": LINE_RELEASES[POST_NEW], "assets": [{"name": "host.lock"}]},))
    assert run(follower(tmp_path, github, [], version="0.1.0", pattern=POST_PATTERN), "test") == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "current"


def test_a_pattern_for_a_file_that_is_not_followed_is_refused() -> None:
    with pytest.raises(ValueError, match="versions names a file that follow does not"):
        _ = Settings(agent_pr_function=OPENER, follow=CONFIG, versions={"other.yaml": POST_PATTERN})


def test_a_release_candidate_is_still_refused() -> None:
    with pytest.raises(release_follow.Failed) as refused:
        _ = release_follow.version_key("0.0.1rc1")
    assert refused.value.reason == "version_not_numeric"
