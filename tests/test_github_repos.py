"""Org-wide enumeration and truncation-safe issue reads in ``nousergon_lib.github_repos``.

No network: every test injects ``rest_fn`` or ``gh_json_fn``.
"""

from __future__ import annotations

import io
import json
import subprocess
from collections.abc import Callable

import pytest

from nousergon_lib import github_repos as gr

RestFake = Callable[..., object]


def _paged_rest(pages: list[list[dict[str, object]]]) -> tuple[RestFake, list[str]]:
    calls: list[str] = []

    def fake(path: str, *, token: str) -> object:
        calls.append(path)
        page = int(path.rsplit("page=", 1)[1])
        return pages[page - 1] if page <= len(pages) else []
    return fake, calls


# ── Repository enumeration ───────────────────────────────────────────────────


def test_an_org_past_one_page_is_enumerated_in_full() -> None:
    page1: list[dict[str, object]] = [{"full_name": f"o/repo{i}"} for i in range(100)]
    fake, calls = _paged_rest([page1, [{"full_name": "o/repo100"}]])
    assert len(gr.list_org_repos("o", "tok", rest_fn=fake)) == 101
    assert calls[0].startswith("/orgs/o/repos?")
    assert len(calls) == 2


def test_a_failed_enumeration_raises_instead_of_reading_as_an_empty_org() -> None:
    def raiser(path: str, *, token: str) -> object:
        raise RuntimeError("rate limited")
    with pytest.raises(RuntimeError):
        gr.list_org_repos("o", "tok", rest_fn=raiser)


def test_archived_flags_default_a_missing_field_to_not_archived() -> None:
    fake, _ = _paged_rest([[{"full_name": "o/a", "archived": True}, {"full_name": "o/b"}]])
    assert gr.list_org_repos_archived_flags("o", "tok", rest_fn=fake) == {"o/a": True, "o/b": False}


def test_rest_get_sends_the_bearer_token_and_decodes_json(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []

    class _Resp(io.BytesIO):
        status = 200

    def fake(req: object, **kwargs: object) -> _Resp:
        seen.append(req)
        return _Resp(b'[{"full_name": "o/a"}]')

    monkeypatch.setattr(gr.urllib.request, "urlopen", fake)
    assert gr.rest_get("/orgs/o/repos", token="tok") == [{"full_name": "o/a"}]
    assert seen[0].get_header("Authorization") == "Bearer tok"


# ── Org-wide PR search with a per-repository fallback ────────────────────────


def test_an_org_wide_search_tags_each_pr_with_its_repo_and_carries_the_filter() -> None:
    seen: list[str] = []

    def fake(path: str, *, token: str) -> object:
        seen.append(path)
        return {"items": [{"number": 1, "repository_url": "https://api.github.com/repos/o/a"}]}

    result = gr.search_prs_org_wide("o", 'label:"x"', "tok", rest_fn=fake)
    assert [(r["number"], r["_repo"]) for r in result] == [(1, "o/a")]
    assert "org%3Ao%20is%3Apr%20is%3Aopen%20label%3A%22x%22" in seen[0]


def test_a_failed_search_falls_back_to_the_live_repo_list_and_skips_a_broken_repo(
        capsys: pytest.CaptureFixture[str]) -> None:
    def fake(path: str, *, token: str) -> object:
        if "/search/issues" in path:
            raise RuntimeError("search down")
        return [{"full_name": "o/broken"}, {"full_name": "o/ok"}] if path.endswith("page=1") else []

    def per_repo(repo: str, token: str) -> list[dict[str, object]]:
        if repo == "o/broken":
            raise RuntimeError("boom")
        return [{"number": 3}]

    result = gr.search_prs_org_wide("o", "", "tok", per_repo_fetch=per_repo, rest_fn=fake)
    assert result == [{"number": 3, "_repo": "o/ok"}]
    out = capsys.readouterr().out
    assert "falling back" in out and "o/broken" in out


def test_a_fallback_without_a_per_repo_fetch_warns_rather_than_returning_silently(
        capsys: pytest.CaptureFixture[str]) -> None:
    def fake(path: str, *, token: str) -> object:
        raise RuntimeError("search down")

    assert gr.search_prs_org_wide("o", "", "tok", fallback_repos=["o/a"], rest_fn=fake) == []
    assert "per_repo_fetch is required" in capsys.readouterr().out


def _failing_gh(args: list[str]) -> object:
    raise subprocess.CalledProcessError(1, args, stderr="boom")


def test_a_failed_gh_search_falls_back_per_repo_and_skips_a_broken_repo(
        capsys: pytest.CaptureFixture[str]) -> None:
    def per_repo(repo: str) -> list[dict[str, object]]:
        if repo == "o/broken":
            raise subprocess.CalledProcessError(1, ["gh"])
        return [{"number": 2}]

    result = gr.gh_search_prs_org_wide("o", _failing_gh, [], fallback_repos=["o/broken", "o/ok"],
                                       per_repo_gh_json=per_repo)
    assert result == [{"number": 2, "_repo": "o/ok"}]
    assert "o/broken" in capsys.readouterr().out


def test_a_gh_search_fallback_enumerates_with_the_supplied_token(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, str] = {}

    def fake_list(org: str, token: str, **kwargs: object) -> list[str]:
        captured.update(org=org, token=token)
        return ["o/live"]

    monkeypatch.setattr(gr, "list_org_repos", fake_list)
    result = gr.gh_search_prs_org_wide("o", _failing_gh, [], fallback_token_fn=lambda: "minted",
                                       per_repo_gh_json=lambda repo: [{"number": 1}])
    assert captured == {"org": "o", "token": "minted"}
    assert result == [{"number": 1, "_repo": "o/live"}]


def test_a_gh_search_fallback_with_no_repo_source_raises() -> None:
    with pytest.raises(TypeError, match="fallback_token_fn"):
        gr.gh_search_prs_org_wide("o", _failing_gh, [])


def test_a_gh_search_that_succeeds_is_scoped_to_the_org() -> None:
    seen: list[list[str]] = []

    def run(args: list[str]) -> object:
        seen.append(args)
        return [{"number": 1}]

    assert gr.gh_search_prs_org_wide("o", run, ["--limit", "5"]) == [{"number": 1}]
    assert seen[0] == ["search", "prs", "--owner", "o", "--state", "open", "--limit", "5"]


# ── Open-issue reads that raise on truncation ────────────────────────────────


def _fake_gh(count: int, payload_len: int) -> tuple[Callable[[list[str]], object], list[list[str]]]:
    """One ``gh`` runner serving both the GraphQL count and the ``issue list`` payload."""
    calls: list[list[str]] = []

    def run(args: list[str]) -> object:
        calls.append(args)
        if args[:2] == ["api", "graphql"]:
            return {"data": {"repository": {"issues": {"totalCount": count}}}}
        return [{"number": n} for n in range(payload_len)]
    return run, calls


@pytest.mark.parametrize("read", [1729, 1725])  # whole, and an issue closed between the two reads
def test_a_complete_read_or_a_race_close_is_accepted(read: int) -> None:
    run, calls = _fake_gh(1729, read)
    assert len(gr.open_issues("o/r", fields="number", labels=["bug"], gh_json_fn=run)) == read
    issue_list = calls[1]
    assert issue_list[issue_list.index("--limit") + 1] == str(1729 + 200)
    assert issue_list[-2:] == ["--label", "bug"]


def test_a_read_truncated_below_the_live_count_raises() -> None:
    run, _ = _fake_gh(1729, 1000)
    with pytest.raises(RuntimeError, match="Truncated read of o/r: got 1000 open issues labelled bug"):
        gr.open_issues("o/r", fields="number", labels=["bug"], gh_json_fn=run)


def test_a_malformed_count_raises_instead_of_counting_zero() -> None:
    with pytest.raises(RuntimeError, match="totalCount"):
        gr.open_issue_count("o/r", gh_json_fn=lambda args: {"errors": ["nope"]})


def test_gh_json_raises_on_a_failed_gh_rather_than_returning_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gr.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="not found"):
        gr.gh_json(["api", "x"])
    monkeypatch.setattr(gr.shutil, "which", lambda name: "/usr/bin/gh")
    results = iter([
        subprocess.CompletedProcess(["gh"], 1, "", "HTTP 502"),
        subprocess.CompletedProcess(["gh"], 0, json.dumps({"ok": 1}), ""),
        subprocess.CompletedProcess(["gh"], 0, "", ""),
    ])
    monkeypatch.setattr(gr.subprocess, "run", lambda *a, **k: next(results))
    with pytest.raises(RuntimeError, match="HTTP 502"):
        gr.gh_json(["api", "x"])
    assert gr.gh_json(["api", "x"]) == {"ok": 1}
    assert gr.gh_json(["api", "x"]) == []


# ── Search-filtered issue reads ──────────────────────────────────────────────


def _fake_search(count: int, payload_len: int, *, incomplete: bool = False
                 ) -> tuple[Callable[[list[str]], object], list[list[str]]]:
    calls: list[list[str]] = []

    def run(args: list[str]) -> object:
        calls.append(args)
        items = [{"number": n, "state": "open", "title": f"t{n}"} for n in range(payload_len)]
        return [{"total_count": count, "incomplete_results": incomplete, "items": items[s:s + 100]}
                for s in range(0, max(1, payload_len), 100)]
    return run, calls


@pytest.mark.parametrize(("state", "qualifier"), [("all", ""), ("open", " is:open"), ("closed", " is:closed")])
def test_a_search_is_scoped_to_repo_type_and_state(state: str, qualifier: str) -> None:
    run, calls = _fake_search(3, 3)
    out = gr.search_issues("o/r", '"[x]" in:title', fields="number,state", state=state, gh_json_fn=run)
    assert f'q=repo:o/r is:issue{qualifier} "[x]" in:title' in calls[0]
    assert out == [{"number": n, "state": "OPEN"} for n in range(3)]


@pytest.mark.parametrize(("count", "read", "incomplete", "match"), [
    (1015, 1000, False, "1000-result ceiling"),  # 1000 of 1015 sits inside the race tolerance
    (3, 3, True, "incomplete search results"),
    (300, 100, False, "Truncated read"),
])
def test_a_search_listing_that_cannot_be_whole_raises(count: int, read: int, incomplete: bool, match: str) -> None:
    run, _ = _fake_search(count, read, incomplete=incomplete)
    with pytest.raises(RuntimeError, match=match):
        gr.search_issues("o/r", "x", fields="number", gh_json_fn=run)


def test_a_malformed_search_count_raises_instead_of_counting_zero() -> None:
    with pytest.raises(RuntimeError, match="total_count"):
        gr.search_issues("o/r", "x", fields="number",
                         gh_json_fn=lambda args: [{"incomplete_results": False, "items": []}])


def test_a_search_with_an_unknown_state_is_refused() -> None:
    with pytest.raises(ValueError, match="state must be one of"):
        gr.search_issues("o/r", "x", fields="number", state="merged", gh_json_fn=lambda a: [])
