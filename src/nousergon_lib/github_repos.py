"""GitHub repository enumeration and PR and issue searches."""

from __future__ import annotations

import json
import shutil
import subprocess
import urllib.parse
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Protocol, TypedDict, cast

from .github_http import api_json


class _RestGet(Protocol):
    def __call__(self, path: str, *, token: str) -> object: ...


class _ArchiveStatus(TypedDict, total=False):
    archived: bool


class _OrgRepo(_ArchiveStatus):
    full_name: str


def rest(path: str, method: str = "GET", token: str = "") -> object:
    """Fetch one GitHub REST page and return its decoded JSON."""
    payload, _ = api_json(method, path, token)
    return payload


def _org_repos(org: str, token: str, fetch: _RestGet) -> Iterator[_OrgRepo]:
    page = 1
    owner = urllib.parse.quote(org, safe="")
    while True:
        batch = cast(list[_OrgRepo], fetch(f"/orgs/{owner}/repos?per_page=100&page={page}", token=token) or [])
        yield from batch
        if len(batch) < 100:
            return
        page += 1


def list_org_repos(
    token: str,
    *,
    org: str,
    opt_out: frozenset[str] = frozenset(),
    rest_fn: _RestGet | None = None,
) -> list[str]:
    """List every repository's full name in an organization, excluding opt_out."""
    return [repo["full_name"] for repo in _org_repos(org, token, rest_fn or rest) if repo["full_name"] not in opt_out]


def list_org_repos_archived_flags(
    token: str,
    *,
    org: str,
    rest_fn: _RestGet | None = None,
) -> dict[str, bool]:
    """Map repository full names to their archived status across an organization."""
    return {repo["full_name"]: bool(repo.get("archived", False)) for repo in _org_repos(org, token, rest_fn or rest)}


def search_prs_org_wide(
    query_suffix: str,
    token: str,
    *,
    org: str,
    fallback_repos: list[str] | None = None,
    per_repo_fetch: Callable[[str, str], list[dict[str, object]]] | None = None,
    warn_prefix: str = "github_repos",
    rest_fn: _RestGet | None = None,
) -> list[dict[str, object]]:
    """Search open PRs in an organization and tag each result with its repository.

    When REST search fails, enumerate repositories live or use fallback_repos.
    Call per_repo_fetch for each repository and warn if a repository read fails."""
    fetch = rest_fn if rest_fn is not None else rest
    try:
        return search_prs_paginated(
            f"org:{org} is:pr is:open{(' ' + query_suffix) if query_suffix else ''}", token, rest_fn=fetch
        )
    except Exception as exc:  # noqa: BLE001 - fall back on search failure
        print(
            f"::warning::{warn_prefix}: org-wide PR search failed ({exc}); falling back to a per-repo list", flush=True
        )
        repos = fallback_repos if fallback_repos is not None else list_org_repos(token, org=org, rest_fn=fetch)
        out: list[dict[str, object]] = []
        for repo in repos:
            try:
                if per_repo_fetch is None:
                    raise TypeError("per_repo_fetch is required for per-repository fallback")
                for item in per_repo_fetch(repo, token):
                    item["_repo"] = repo
                    out.append(item)
            except Exception as exc2:  # noqa: BLE001 - preserve remaining repository reads
                print(f"::warning::{warn_prefix}: per-repo fetch for {repo} failed ({exc2})", flush=True)
        return out


class _PullSearchPage(TypedDict, total=False):
    items: list[dict[str, object]]


def search_prs_paginated(query: str, token: str, *, rest_fn: _RestGet | None = None) -> list[dict[str, object]]:
    """Paginated GitHub search for ``is:pr`` items matching ``query``,
    tagging each result with ``_repo``. Raises on a search failure — callers
    (``search_prs_org_wide``) decide the fallback."""
    fetch = rest_fn if rest_fn is not None else rest
    items: list[dict[str, object]] = []
    page = 1
    while True:
        batch = cast(
            _PullSearchPage,
            fetch(
                f"/search/issues?q={urllib.parse.quote(query)}&per_page=100&page={page}",
                token=token,
            )
            or {},
        )
        results = batch.get("items", [])
        items.extend(results)
        if len(results) < 100:
            break
        page += 1
    for it in items:
        it["_repo"] = cast(str, it["repository_url"]).split("/repos/", 1)[1]
    return items


_GhJson = Callable[[list[str]], object]


def gh_search_prs_org_wide(
    gh_json_fn: _GhJson,
    search_args: list[str],
    *,
    org: str,
    fallback_repos: list[str] | None = None,
    fallback_token_fn: Callable[[], str] | None = None,
    per_repo_gh_json: Callable[[str], list[dict[str, object]]] | None = None,
    warn_prefix: str = "github_repos",
) -> list[dict[str, object]]:
    """Search open PRs through a caller-supplied GitHub CLI runner.

    On a CLI failure, use fallback_repos or enumerate repositories with a token
    from fallback_token_fn. Tag fallback results with their repository."""
    args = ["search", "prs", "--owner", org, "--state", "open"] + search_args
    try:
        return cast(list[dict[str, object]], gh_json_fn(args))
    except subprocess.CalledProcessError as exc:
        print(
            f"::warning::{warn_prefix}: org-wide `gh search prs` failed ({exc}); falling back to a per-repo list",
            flush=True,
        )
        repos = fallback_repos
        if repos is None:
            if fallback_token_fn is None:
                raise TypeError("fallback_token_fn is required when fallback_repos is omitted") from exc
            repos = list_org_repos(fallback_token_fn(), org=org)
        out_list: list[dict[str, object]] = []
        for repo in repos:
            try:
                if per_repo_gh_json is None:
                    raise TypeError("per_repo_gh_json is required for per-repository fallback")
                for item in per_repo_gh_json(repo):
                    item["_repo"] = repo
                    out_list.append(item)
            except subprocess.CalledProcessError as exc2:
                print(f"::warning::{warn_prefix}: per-repo `gh` fetch for {repo} failed ({exc2})", flush=True)
        return out_list


# Slack for issues opened between the count and payload reads.
_ISSUE_LIMIT_HEADROOM = 200

# Tolerate a few issues closing between the two reads.
_ISSUE_SHORTFALL_RATIO = 0.02
_ISSUE_SHORTFALL_FLOOR = 5


def _gh_json(args: list[str]) -> object:
    """Run the GitHub CLI and decode stdout, raising if the CLI fails."""
    gh_bin = shutil.which("gh")
    if gh_bin is None:
        raise RuntimeError("gh CLI not found on PATH")
    proc = subprocess.run([gh_bin, *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"`gh {' '.join(args[:4])}` failed (exit {proc.returncode}): {(proc.stderr or '').strip() or '(no stderr)'}"
        )
    out = proc.stdout.strip()
    return json.loads(out) if out else []


def open_issue_count(repo: str, *, labels: Sequence[str] = (), gh_json_fn: _GhJson | None = None) -> int:
    """Return the authoritative GraphQL count of open issues, optionally filtered by label."""
    run = gh_json_fn if gh_json_fn is not None else _gh_json
    label_arg = f", labels: {json.dumps(list(labels))}" if labels else ""
    query = (
        "query($owner:String!,$name:String!){"
        "repository(owner:$owner,name:$name){"
        f"issues(states:OPEN{label_arg}){{totalCount}}}}}}"
    )
    owner, _, name = repo.partition("/")
    payload = cast(
        Mapping[str, Mapping[str, Mapping[str, Mapping[str, int]]]],
        run(
            [
                "api",
                "graphql",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
                "-f",
                f"query={query}",
            ]
        ),
    )
    try:
        return int(payload["data"]["repository"]["issues"]["totalCount"])
    except (TypeError, KeyError, IndexError) as exc:
        # Never fall back to 0 — that would make the truncation guard inert
        # precisely when the read it guards is least trustworthy.
        raise RuntimeError(
            f"open_issue_count could not read totalCount for {repo}: {exc}. Response was {payload!r}."
        ) from exc


def open_issues(
    repo: str,
    *,
    fields: str,
    labels: Sequence[str] = (),
    extra_args: Sequence[str] = (),
    gh_json_fn: _GhJson | None = None,
) -> list[dict[str, object]]:
    """Read open issues using a limit derived from the live count.

    Preserve the GitHub CLI field names and raise on a material shortfall."""
    expected = open_issue_count(repo, labels=labels, gh_json_fn=gh_json_fn)

    args = [
        "issue",
        "list",
        "--repo",
        repo,
        "--state",
        "open",
        "--limit",
        str(expected + _ISSUE_LIMIT_HEADROOM),
        "--json",
        fields,
    ]
    for label in labels:
        args += ["--label", label]
    args += list(extra_args)

    run = gh_json_fn if gh_json_fn is not None else _gh_json
    issues = list(cast(list[dict[str, object]], run(args) or []))

    assert_no_issue_truncation(repo, len(issues), expected, labels=labels)
    return issues


def assert_no_issue_truncation(
    repo: str, read: int, expected: int, *, labels: Sequence[str] = (), scope: str = ""
) -> None:
    """RAISE if *read* falls materially short of *expected*.

    Split out so a call site that cannot route its payload read through
    `open_issues` can still hold the same contract, and so the tolerance lives
    in exactly one place.
    """
    allowed = max(_ISSUE_SHORTFALL_FLOOR, expected * _ISSUE_SHORTFALL_RATIO)
    if read < expected - allowed:
        noun = "issues" if scope else "open issues"
        if not scope:
            scope = f" labelled {','.join(labels)}" if labels else ""
        raise RuntimeError(
            f"Truncated read of {repo}: got {read} {noun}{scope} but the "
            f"repo reports {expected}. Refusing to use a partial result."
        )


_SEARCH_STATE_QUALIFIER = {"open": "is:open", "closed": "is:closed", "all": ""}

#: GitHub search returns at most this many results however high total_count is.
#: Above it the race tolerance would accept a capped listing as whole.
SEARCH_RESULT_CEILING = 1000


class _SearchIssue(TypedDict):
    number: int
    state: str


class _SearchPage(TypedDict):
    total_count: int
    incomplete_results: bool
    items: list[_SearchIssue]


def search_issues(
    repo: str, search: str, *, fields: str, state: str = "open", gh_json_fn: _GhJson | None = None
) -> list[dict[str, object]]:
    """Read every matching issue from REST search or raise on a short read.

    Keep the existing field projection and uppercase issue state for callers.
    """
    if state not in _SEARCH_STATE_QUALIFIER:
        raise ValueError(f"state must be one of {sorted(_SEARCH_STATE_QUALIFIER)}, got {state!r}")
    run = gh_json_fn if gh_json_fn is not None else _gh_json
    q = " ".join(part for part in (f"repo:{repo}", "is:issue", _SEARCH_STATE_QUALIFIER[state], search) if part)
    pages = cast(
        list[_SearchPage],
        run(
            [
                "api",
                "search/issues",
                "--method",
                "GET",
                "--paginate",
                "--slurp",
                "-f",
                f"q={q}",
                "-F",
                "per_page=100",
            ]
        ),
    )
    try:
        expected = max(page["total_count"] for page in pages)
        incomplete = any(page["incomplete_results"] for page in pages)
        issues = {issue["number"]: issue for page in pages for issue in page["items"]}
        if type(expected) is not int or expected < 0:
            raise ValueError("total_count must be a non-negative integer")
    except (TypeError, KeyError, ValueError) as exc:
        raise RuntimeError(
            f"search_issues could not read the REST search response for {repo} matching {search!r}: {exc}."
        ) from exc
    if expected > SEARCH_RESULT_CEILING:
        raise RuntimeError(
            f"{repo}: {expected} issues ({state}) match {search!r}, above GitHub "
            f"search's {SEARCH_RESULT_CEILING}-result ceiling, so no listing can "
            "return them all. Narrow the search or partition it."
        )
    if incomplete:
        raise RuntimeError(f"GitHub returned incomplete search results for {repo} matching {search!r}.")
    assert_no_issue_truncation(repo, len(issues), expected, scope=f" ({state}) matching {search!r}")
    selected_fields = fields.split(",")
    projected: list[dict[str, object]] = []
    for issue in issues.values():
        issue_fields: Mapping[str, object] = issue
        projected.append(
            {field: issue["state"].upper() if field == "state" else issue_fields[field] for field in selected_fields}
        )
    return projected
