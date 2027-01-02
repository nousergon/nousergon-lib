"""release_follow: the GitHub release safeguards, each proven by a test that fails when it is removed."""

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from nousergon_lib.release_follow import Failed, Follower, Function, Json, Settings, moved_release_line, run

OLD, NEW = b"old-lock", b"new-lock"
CONFIG = ("product/config.yaml",)
OPENER = Function(name="opener", region="here")
TEMPLATE = "https://github.com/example/product/releases/download/product-v{version}/{asset}"
HEAD = "h" * 40
NOW = datetime(2026, 12, 23, 6, tzinfo=timezone.utc)
THIS = "chore(example): follow release 1.0.1"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def github_release(tag: str, published_at: str, *, digest: str | None = None, draft: bool = False,
                   prerelease: bool = False) -> Json:
    asset: Json = {"name": "host.lock"}
    if digest is not None:
        asset["digest"] = digest
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease,
            "published_at": published_at, "assets": [asset]}


class FakeGitHub:
    """A GitHub that answers release pages, one pull request and the git data API, recording every write."""

    def __init__(self, pages: dict[int, list[Json]] | None = None, *, pulls: tuple[Json, ...] = (),
                 pull: Json | None = None, commits: dict[str, str] | None = None, verified: bool = True,
                 authored: str = "github-actions[bot]", committer: str = "web-flow",
                 computing: int = 0) -> None:
        self.pages = pages if pages is not None else {}
        self.pulls, self.pull, self.commits = list(pulls), pull or {}, commits or {}
        self.verified, self.authored, self.committer, self.computing = verified, authored, committer, computing
        self.gets: list[str] = []
        self.written: list[tuple[str, Json]] = []

    def get(self, path: str) -> object:
        self.gets.append(path)
        if path.startswith("/repos/example/product/releases"):
            page = int(path.rsplit("page=", 1)[1])
            return self.pages.get(page, [])
        name = path.removeprefix("/repos/example/config/")
        if name.startswith("pulls?"):
            return list(self.pulls)
        if name.startswith("pulls/"):
            self.computing -= 1
            return self.pull if self.computing < 0 else {
                **self.pull, "mergeable": None, "mergeable_state": "unknown"}
        if name.startswith("git/matching-refs/"):
            return [{"ref": f"refs/heads/{name.rsplit('/', 1)[1]}"}] if self.pulls else []
        if name.startswith("git/commits/"):
            return {"message": self.commits.get(name[-40:], "base"), "tree": {"sha": "t" * 40}}
        if name.startswith("commits/"):
            return {"author": {"login": self.authored}, "committer": {"login": self.committer},
                    "commit": {"verification": {"verified": self.verified}}}
        raise AssertionError(path)

    def post(self, path: str, body: Json) -> object:
        self.written.append((path.removeprefix("/repos/example/config/"), body))
        return {"sha": "c" * 40}

    patch = post

    def release_pages(self) -> list[int]:
        return [int(path.rsplit("page=", 1)[1]) for path in self.gets if "/product/releases" in path]


def make_follower(tmp_path: Path, github: FakeGitHub, asked: list[object], *, merge: tuple[str, ...] = (),
                  now: datetime = NOW, max_behind_hours: float = 24.0, dry_run: bool = False,
                  fetch: bytes = NEW, pinned_version: str = "1.0.0", pinned_lock: bytes = OLD) -> Follower:
    config = tmp_path / "product" / "config.yaml"
    config.parent.mkdir(parents=True)
    release = json.dumps({"version": pinned_version, "lock_sha256": sha(pinned_lock), "staged": False},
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
    settings = Settings(agent_pr_function=OPENER, follow=CONFIG, merge=merge,
                        max_behind_hours=max_behind_hours)
    return Follower(settings, tmp_path, "example/config", "b" * 40, github, fetch=lambda url: fetch,
                    open_pull=lambda branch, title, body: asked.append(title) or True,
                    merge_pull=lambda pull, head: asked.append((pull, head)) or True,
                    sleep=lambda seconds: None, now=now, dry_run=dry_run)


def outcome(tmp_path: Path, github: FakeGitHub, capsys: pytest.CaptureFixture[str], **kwargs: Any
            ) -> tuple[Json, list[object]]:
    asked: list[object] = []
    status = run(make_follower(tmp_path, github, asked, **kwargs), "test")
    line = json.loads(capsys.readouterr().out)
    assert status == (line["outcome"] == "failed")
    return line, asked


def proposal_github(state: str, *, verified: bool = True, mergeable: bool | None = True,
                    opened: str = "05:01", pages: dict[int, list[Json]] | None = None,
                    computing: int = 0) -> FakeGitHub:
    pull: Json = {"number": 5, "state": "open", "merged_at": None, "head": {"sha": HEAD}}
    full = {**pull, "commits": 1, "created_at": f"2026-12-23T{opened}:00Z",
            "mergeable": mergeable, "mergeable_state": state}
    return FakeGitHub(pages, pulls=(pull,), pull=full, commits={HEAD: THIS}, verified=verified,
                      computing=computing)


# ── newest_github ────────────────────────────────────────────────────────────


def test_newest_github_skips_a_draft_a_prerelease_another_package_and_a_non_numeric_version(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pages = {1: [
        github_release("product-v9.0.0", "2026-12-23T05:00:00Z", digest=f"sha256:{sha(NEW)}", draft=True),
        github_release("product-v8.0.0", "2026-12-23T05:00:00Z", digest=f"sha256:{sha(NEW)}", prerelease=True),
        github_release("other-v7.0.0", "2026-12-23T05:00:00Z", digest=f"sha256:{sha(NEW)}"),
        github_release("product-v6.0.0-beta", "2026-12-23T05:00:00Z", digest=f"sha256:{sha(NEW)}"),
        github_release("product-v1.0.1", "2026-12-23T05:00:00Z", digest=f"sha256:{sha(NEW)}"),
        github_release("product-v1.0.0", "2026-12-01T00:00:00Z"),
    ]}
    line, _ = outcome(tmp_path, FakeGitHub(pages), capsys)
    assert (line["outcome"], line["pinned"], line["newest"]) == ("opened", "1.0.0", "1.0.1")


def test_a_lock_whose_sha256_differs_from_github_digest_is_refused(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pages = {1: [
        github_release("product-v1.0.1", "2026-12-23T05:00:00Z", digest=f"sha256:{sha(b'other-lock')}"),
        github_release("product-v1.0.0", "2026-12-01T00:00:00Z"),
    ]}
    github = FakeGitHub(pages)
    line, asked = outcome(tmp_path, github, capsys)
    assert (line["outcome"], line["reason"]) == ("failed", "lock_differs_from_github_digest")
    assert not asked and not github.written


@pytest.mark.parametrize("digest", [None, f"sha256:{sha(NEW)}"])
def test_a_lock_without_a_digest_or_with_the_right_digest_is_accepted(
        tmp_path: Path, capsys: pytest.CaptureFixture[str], digest: str | None) -> None:
    pages = {1: [
        github_release("product-v1.0.1", "2026-12-23T05:00:00Z", digest=digest),
        github_release("product-v1.0.0", "2026-12-01T00:00:00Z"),
    ]}
    line, _ = outcome(tmp_path, FakeGitHub(pages), capsys)
    assert (line["outcome"], line["newest"]) == ("opened", "1.0.1")


def test_a_pin_only_on_the_second_page_reads_both_pages_and_uses_the_first_newer_release_time(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pages = {
        1: [github_release("product-v1.0.2", "2026-12-23T05:00:00Z", digest=f"sha256:{sha(NEW)}")],
        2: [github_release("product-v1.0.1", "2026-12-20T00:00:00Z", digest=f"sha256:{sha(NEW)}"),
            github_release("product-v1.0.0", "2026-12-01T00:00:00Z")],
    }
    github = FakeGitHub(pages)
    line, _ = outcome(tmp_path, github, capsys)
    assert (line["outcome"], line["reason"], line["newest"], line["behind_hours"]) == (
        "failed", "behind_too_long", "1.0.2", 78.0)
    assert github.release_pages() == [1, 2]


def test_a_pin_on_the_first_page_does_not_read_the_second(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pages = {1: [
        github_release("product-v1.0.1", "2026-12-23T05:00:00Z", digest=f"sha256:{sha(NEW)}"),
        github_release("product-v1.0.0", "2026-12-01T00:00:00Z"),
    ]}
    github = FakeGitHub(pages)
    line, _ = outcome(tmp_path, github, capsys)
    assert line["outcome"] == "opened"
    assert github.release_pages() == [1]


def test_no_published_release_at_all_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    line, _ = outcome(tmp_path, FakeGitHub({}), capsys)
    assert (line["outcome"], line["reason"]) == ("failed", "no_published_release")


# ── the pinned lock ──────────────────────────────────────────────────────────


def test_pinned_version_with_a_lock_other_than_the_pinned_one_is_refused(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pages = {1: [github_release("product-v1.0.0", "2026-12-01T00:00:00Z", digest=f"sha256:{sha(NEW)}")]}
    line, _ = outcome(tmp_path, FakeGitHub(pages), capsys)
    assert (line["outcome"], line["reason"]) == ("failed", "pinned_lock_differs")


def test_pinned_version_with_the_pinned_lock_is_current(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pages = {1: [github_release("product-v1.0.0", "2026-12-01T00:00:00Z", digest=f"sha256:{sha(NEW)}")]}
    line, _ = outcome(tmp_path, FakeGitHub(pages), capsys, pinned_lock=NEW, fetch=NEW)
    assert line["outcome"] == "current"


def test_a_pinned_release_made_a_prerelease_with_only_older_ones_left_is_not_current(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pages = {1: [github_release("product-v1.0.0", "2026-12-02T00:00:00Z", prerelease=True),
                 github_release("product-v0.9.0", "2026-12-01T00:00:00Z", digest=f"sha256:{sha(NEW)}")]}
    github = FakeGitHub(pages)
    line, asked = outcome(tmp_path, github, capsys, fetch=NEW)
    assert (line["outcome"], line["reason"]) == ("failed", "pinned_release_withdrawn")
    assert not asked and not github.written


# ── how long a pin may stay behind ───────────────────────────────────────────


@pytest.mark.parametrize(("published_at", "expected", "hours"), [
    ("2026-12-22T06:00:00Z", "opened", 24.0),  # exactly at the limit
    ("2026-12-22T05:54:00Z", "failed", 24.1),  # just over it
])
def test_a_pin_behind_beyond_the_limit_fails_and_exactly_at_it_does_not(
        tmp_path: Path, capsys: pytest.CaptureFixture[str], published_at: str, expected: str,
        hours: float) -> None:
    pages = {1: [
        github_release("product-v1.0.1", published_at, digest=f"sha256:{sha(NEW)}"),
        github_release("product-v1.0.0", "2026-12-01T00:00:00Z"),
    ]}
    line, _ = outcome(tmp_path, FakeGitHub(pages), capsys)
    assert line["outcome"] == expected
    assert line["behind_hours"] == hours
    if expected == "failed":
        assert line["reason"] == "behind_too_long"


def test_a_proposal_merged_in_this_run_is_not_failed_for_being_behind_too_long(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pages = {1: [
        github_release("product-v1.0.1", "2026-12-20T00:00:00Z", digest=f"sha256:{sha(NEW)}"),
        github_release("product-v1.0.0", "2026-12-01T00:00:00Z"),
    ]}
    github = proposal_github("clean", pages=pages)
    line, asked = outcome(tmp_path, github, capsys, merge=CONFIG)
    assert (line["outcome"], asked) == ("merged", [(5, HEAD)])


# ── dry run ──────────────────────────────────────────────────────────────────


def test_a_dry_run_would_open_and_posts_nothing(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pages = {1: [
        github_release("product-v1.0.1", "2026-12-23T05:00:00Z", digest=f"sha256:{sha(NEW)}"),
        github_release("product-v1.0.0", "2026-12-01T00:00:00Z"),
    ]}
    github = FakeGitHub(pages)
    line, asked = outcome(tmp_path, github, capsys, dry_run=True)
    assert (line["outcome"], asked, github.written) == ("would_open", [], [])


def test_a_dry_run_would_replace_and_posts_nothing(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pages = {1: [
        github_release("product-v1.0.1", "2026-12-23T05:00:00Z", digest=f"sha256:{sha(NEW)}"),
        github_release("product-v1.0.0", "2026-12-01T00:00:00Z"),
    ]}
    github = proposal_github("blocked", opened="01:00", pages=pages)
    line, asked = outcome(tmp_path, github, capsys, dry_run=True, merge=CONFIG)
    assert (line["outcome"], asked, github.written) == ("would_replace", [], [])


def test_a_dry_run_would_merge_and_posts_nothing(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pages = {1: [
        github_release("product-v1.0.1", "2026-12-23T05:00:00Z", digest=f"sha256:{sha(NEW)}"),
        github_release("product-v1.0.0", "2026-12-01T00:00:00Z"),
    ]}
    github = proposal_github("clean", pages=pages)
    line, asked = outcome(tmp_path, github, capsys, dry_run=True, merge=CONFIG)
    assert (line["outcome"], asked, github.written) == ("would_merge", [], [])


# ── moved_release_line ───────────────────────────────────────────────────────


def test_moved_release_line_refuses_a_file_with_two_release_lines() -> None:
    text = ('deploy:\n  release: {"version": "1.0.0"}\n'
            '  release: {"version": "1.0.1"}\n')
    with pytest.raises(Failed) as stop:
        _ = moved_release_line(text, "1.0.2", sha(NEW))
    assert stop.value.reason == "release_line_not_found_once"


def test_moved_release_line_refuses_a_release_line_written_in_another_json_style() -> None:
    text = 'deploy:\n  release: {"version":"1.0.0"}\n'
    with pytest.raises(Failed) as stop:
        _ = moved_release_line(text, "1.0.2", sha(NEW))
    assert stop.value.reason == "release_line_not_canonical_json"


# ── the follower's own commit ────────────────────────────────────────────────


@pytest.mark.parametrize(("state", "merge"), [("clean", CONFIG), ("blocked", ())])
def test_a_commit_github_did_not_verify_is_neither_merged_nor_replaced(
        tmp_path: Path, capsys: pytest.CaptureFixture[str], state: str, merge: tuple[str, ...]) -> None:
    pages = {1: [
        github_release("product-v1.0.1", "2026-12-23T05:00:00Z", digest=f"sha256:{sha(NEW)}"),
        github_release("product-v1.0.0", "2026-12-01T00:00:00Z"),
    ]}
    github = proposal_github(state, verified=False, opened="01:00", pages=pages)
    line, asked = outcome(tmp_path, github, capsys, merge=merge)
    assert (line["outcome"], asked, github.written) == ("pull_open", [], [])
