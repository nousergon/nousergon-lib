"""Regression tests for incomplete or mis-scoped GitHub reads."""

import subprocess

import pytest

from nousergon_lib import github_repos as gre


def _paged_rest(pages):
    calls = []

    def fake(path, method="GET", token=""):
        calls.append(path)
        assert path.startswith("/orgs/example/repos?")
        page = int(path.rsplit("page=", 1)[1])
        return pages[page - 1] if page <= len(pages) else []

    return fake, calls


def test_list_org_repos_paginates_until_short_page():
    page1 = [{"full_name": f"example/repo{i}"} for i in range(100)]
    page2 = [{"full_name": "example/repo100"}]
    fake, calls = _paged_rest([page1, page2])
    repos = gre.list_org_repos("fixture-token", org="example", rest_fn=fake)
    assert len(repos) == 101
    assert len(calls) == 2


def test_list_org_repos_excludes_opt_out():
    page1 = [{"full_name": "example/keep"}, {"full_name": "example/drop"}]
    fake, _ = _paged_rest([page1])
    repos = gre.list_org_repos("fixture-token", org="example", opt_out=frozenset({"example/drop"}), rest_fn=fake)
    assert repos == ["example/keep"]


def test_list_org_repos_archived_flags_paginates_and_reports_status():
    page1 = [
        {"full_name": "example/active-repo", "archived": False},
        {"full_name": "example/archived-repo", "archived": True},
        {"full_name": "example/no-flag"},
    ]
    fake, calls = _paged_rest([page1])
    flags = gre.list_org_repos_archived_flags("fixture-token", org="example", rest_fn=fake)
    assert flags == {"example/active-repo": False, "example/archived-repo": True, "example/no-flag": False}
    assert len(calls) == 1


def test_list_org_repos_raises_on_api_failure():
    def raiser(path, method="GET", token=""):
        raise RuntimeError("rate limited")

    with pytest.raises(RuntimeError):
        gre.list_org_repos("fixture-token", org="example", rest_fn=raiser)


def test_list_org_repos_empty_org_returns_empty_list():
    fake, _ = _paged_rest([[]])
    assert gre.list_org_repos("fixture-token", org="example", rest_fn=fake) == []


def test_paginated_pr_search_keeps_later_pages_and_repo_tags():
    def fake(path, *, token):
        assert path.startswith("/search/issues?q=")
        if path.endswith("&page=1"):
            numbers = range(100)
        else:
            assert path.endswith("&page=2")
            numbers = [100]
        return {
            "items": [
                {"number": number, "repository_url": "https://api.github.com/repos/example/repo"} for number in numbers
            ]
        }

    result = gre.search_prs_paginated("org:example is:pr", "fixture-token", rest_fn=fake)
    assert [(row["number"], row["_repo"]) for row in result] == [(number, "example/repo") for number in range(101)]


def test_search_prs_org_wide_includes_query_suffix_in_search_string():
    seen_paths = []

    def fake(path, method="GET", token=""):
        seen_paths.append(path)
        return {"items": []}

    gre.search_prs_org_wide('label:"needs review"', "fixture-token", org="example", rest_fn=fake)
    assert "org%3Aexample%20is%3Apr%20is%3Aopen%20label%3A%22needs%20review%22" in seen_paths[0]


def test_search_prs_org_wide_falls_back_to_explicit_fallback_repos(capsys):
    def failing_search(path, method="GET", token=""):
        if "/search/issues" in path:
            raise RuntimeError("search down")
        raise AssertionError(f"unexpected call: {path}")

    def per_repo(repo, token):
        return [{"number": 9}] if repo == "example/some-repo" else []

    result = gre.search_prs_org_wide(
        "",
        "fixture-token",
        org="example",
        fallback_repos=["example/some-repo"],
        per_repo_fetch=per_repo,
        rest_fn=failing_search,
    )
    assert [(r["number"], r["_repo"]) for r in result] == [(9, "example/some-repo")]
    assert "falling back" in capsys.readouterr().out


def test_search_prs_org_wide_falls_back_to_live_enum_when_no_fallback_repos_given():
    def fake(path, method="GET", token=""):
        if "/search/issues" in path:
            raise RuntimeError("search down")
        if "/orgs/" in path:
            if path.endswith("&page=1"):
                return [{"full_name": "example/live-repo"}]
            return []
        raise AssertionError(f"unexpected call: {path}")

    def per_repo(repo, token):
        return [{"number": 3}]

    result = gre.search_prs_org_wide("", "fixture-token", org="example", per_repo_fetch=per_repo, rest_fn=fake)
    assert [(r["number"], r["_repo"]) for r in result] == [(3, "example/live-repo")]


def test_search_prs_org_wide_per_repo_failure_is_logged_and_skipped(capsys):
    def failing_search(path, method="GET", token=""):
        raise RuntimeError("search down")

    def per_repo(repo, token):
        if repo == "example/broken":
            raise RuntimeError("boom")
        return [{"number": 1}]

    result = gre.search_prs_org_wide(
        "",
        "fixture-token",
        org="example",
        fallback_repos=["example/broken", "example/ok"],
        per_repo_fetch=per_repo,
        rest_fn=failing_search,
    )
    assert [(r["number"], r["_repo"]) for r in result] == [(1, "example/ok")]
    assert "broken" in capsys.readouterr().out


def test_gh_search_prs_org_wide_per_repo_failure_is_logged_and_skipped(capsys):
    def failing_gh_json(args):
        raise subprocess.CalledProcessError(1, args, stderr="boom")

    def per_repo_gh_json(repo):
        if repo == "example/broken":
            raise subprocess.CalledProcessError(1, ["gh"], stderr="fetch failed")
        return [{"number": 2}]

    result = gre.gh_search_prs_org_wide(
        failing_gh_json,
        [],
        org="example",
        fallback_repos=["example/broken", "example/ok"],
        per_repo_gh_json=per_repo_gh_json,
    )
    assert [(r["number"], r["_repo"]) for r in result] == [(2, "example/ok")]
    assert "broken" in capsys.readouterr().out


def test_cli_fallback_uses_supplied_token_to_list_repositories(monkeypatch):
    def failing_gh_json(args):
        assert args == ["search", "prs", "--owner", "example", "--state", "open"]
        raise subprocess.CalledProcessError(1, args)

    def list_org_repos(token, *, org):
        assert (token, org) == ("fixture-token", "example")
        return ["example/repo"]

    monkeypatch.setattr(gre, "list_org_repos", list_org_repos)
    assert gre.gh_search_prs_org_wide(
        failing_gh_json,
        [],
        org="example",
        fallback_token_fn=lambda: "fixture-token",
        per_repo_gh_json=lambda repo: [{"number": 1}],
    ) == [{"number": 1, "_repo": "example/repo"}]


def _fake_gh(count: int, payload_len: int):
    """`gh` stub over ONE JSON runner, exactly as a caller injects it:
    `api --paginate --slurp` yields *count* numbers, `issue list` yields
    *payload_len* issues. Two independent reads, as live."""
    calls = []

    def run(args):
        calls.append(args)
        if args[:2] == ["api", "graphql"]:
            return {"data": {"repository": {"issues": {"totalCount": count}}}}
        return [{"number": n} for n in range(payload_len)]

    return run, calls


@pytest.mark.parametrize("size", [1729, 1725])
def test_open_issue_read_limit_tracks_the_live_count(size):
    run, calls = _fake_gh(1729, size)
    assert len(gre.open_issues("example/repo", fields="number", gh_json_fn=run)) == size
    args = calls[1]
    assert int(args[args.index("--limit") + 1]) > 1729


def test_open_issue_read_refuses_a_material_shortfall():
    run, _ = _fake_gh(1729, 1000)
    with pytest.raises(RuntimeError, match="Truncated read"):
        gre.open_issues("example/repo", fields="number", gh_json_fn=run)


def test_a_malformed_count_response_raises_instead_of_counting_zero():
    """A zero yardstick makes the guard inert exactly when the read it guards
    is least trustworthy — so it is never substituted."""
    with pytest.raises(RuntimeError, match="could not read totalCount"):
        gre.open_issue_count("example/repo", gh_json_fn=lambda args: {"errors": ["nope"]})


def _fake_search_gh(count: int, payload_len: int, *, incomplete: bool = False):
    calls = []

    def run(args):
        calls.append(args)
        assert args[:2] == ["api", "search/issues"]
        items = [{"number": n, "title": f"t{n}"} for n in range(payload_len)]
        return [
            {"total_count": count, "incomplete_results": incomplete, "items": items[start : start + 100]}
            for start in range(0, max(1, payload_len), 100)
        ]

    return run, calls


@pytest.mark.parametrize(("state", "qualifier"), [("all", ""), ("open", " is:open"), ("closed", " is:closed")])
def test_search_preserves_repo_state_and_type_qualifiers(state, qualifier):
    run, calls = _fake_search_gh(3, 3)
    out = gre.search_issues("example/repo", '"[x]" in:title', fields="number", state=state, gh_json_fn=run)
    assert f'q=repo:example/repo is:issue{qualifier} "[x]" in:title' in calls[0]
    assert out == [{"number": n} for n in range(3)]


def test_a_malformed_search_count_raises_instead_of_counting_zero():
    def run(args):
        return [{"incomplete_results": False, "items": []}]

    with pytest.raises(RuntimeError, match="total_count"):
        gre.search_issues("o/r", "x", fields="number", gh_json_fn=run)


def test_search_rejects_an_unknown_state():
    with pytest.raises(ValueError):
        gre.search_issues("o/r", "x", fields="number", state="merged", gh_json_fn=lambda a: {})


def test_search_refuses_incomplete_results_even_when_counts_match():
    run, _ = _fake_search_gh(3, 3, incomplete=True)
    with pytest.raises(RuntimeError, match="incomplete search results"):
        gre.search_issues("o/r", "x", fields="number", gh_json_fn=run)


@pytest.mark.parametrize("count", [1001, 1015])
def test_search_refuses_a_capped_read_even_within_race_tolerance(count):
    run, _ = _fake_search_gh(count, 1000)
    with pytest.raises(RuntimeError, match="1000-result ceiling"):
        gre.search_issues("o/r", "x", fields="number", gh_json_fn=run)


def test_search_accepts_a_complete_read_at_the_result_ceiling():
    run, _ = _fake_search_gh(1000, 1000)
    assert len(gre.search_issues("example/repo", "x", fields="number", gh_json_fn=run)) == 1000
