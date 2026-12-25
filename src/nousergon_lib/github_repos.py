"""Organisation-wide GitHub reads that cannot silently drop a repository or an issue.

Three families, all taking the organisation or repository as an argument:

* **Repository enumeration** — :func:`org_repos`, :func:`list_org_repos` and
  :func:`list_org_repos_archived_flags` page ``GET /orgs/{org}/repos`` live, so a
  new repository is covered the moment it exists, with no hand-kept list.
* **Org-wide open-PR search with a per-repository fallback** —
  :func:`search_prs_org_wide` (REST) and :func:`gh_search_prs_org_wide` (``gh``
  CLI) search the whole organisation and, if the search fails, loop over the
  repositories instead. Every item is tagged ``_repo`` (``owner/name``).
* **Issue reads that raise on truncation** — ``gh issue list --limit N`` returns
  at most N and does not say it stopped. :func:`open_issues` sizes ``--limit`` from
  an uncapped GraphQL ``totalCount`` (:func:`open_issue_count`) and raises if the
  read comes back short; :func:`search_issues` does the same against the REST
  search ``total_count`` and refuses results past GitHub's 1000-result ceiling.

Every function takes an injectable transport (``rest_fn`` or ``gh_json_fn``) so a
caller's own patched transport reaches the whole call. REST goes through
:func:`nousergon_lib.github_http.safe_urlopen`. Stdlib + ``krepis`` only.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Protocol, TypedDict, cast

from typing_extensions import NotRequired

from nousergon_lib.github_http import GITHUB_API, safe_urlopen


class RestGet(Protocol):
    """A REST GET returning decoded JSON: ``fn(path, token=...)``."""

    def __call__(self, path: str, *, token: str) -> object: ...


GhJson = Callable[[list[str]], object]
"""Runs ``gh <args>`` and returns its stdout decoded as JSON, raising on failure."""


class _OrgRepo(TypedDict):
    full_name: str
    archived: NotRequired[bool]


class _SearchItemsPage(TypedDict):
    items: NotRequired[list[dict[str, object]]]


def rest_get(path: str, *, token: str) -> object:
    """GET ``GITHUB_API + path`` with a bearer token; return decoded JSON or ``None``."""
    req = urllib.request.Request(  # noqa: S310 - https base; safe_urlopen checks the scheme
        f"{GITHUB_API}{path}", method="GET",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    with safe_urlopen(req) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else None


def _org_repos(org: str, token: str, rest_fn: RestGet | None, *, kind: str = "orgs") -> Iterator[_OrgRepo]:
    fetch = rest_fn if rest_fn is not None else rest_get
    page = 1
    while True:
        batch = cast(list[_OrgRepo], fetch(f"/{kind}/{org}/repos?per_page=100&page={page}", token=token) or [])
        yield from batch
        if len(batch) < 100:
            return
        page += 1


def org_repos(org: str, token: str, *, rest_fn: RestGet | None = None) -> list[Mapping[str, object]]:
    """Every repository in ``org`` as GitHub describes it, paged live. Raises on API failure."""
    return [cast(Mapping[str, object], found) for found in _org_repos(org, token, rest_fn)]


def list_org_repos(org: str, token: str, *, rest_fn: RestGet | None = None) -> list[str]:
    """Every repository in ``org`` as ``owner/name``, paged live. Raises on API failure.

    Raising matters: an empty list returned for a failed read would read as "the
    organisation has no repositories".
    """
    return [r["full_name"] for r in _org_repos(org, token, rest_fn)]


def list_org_repos_archived_flags(org: str, token: str, *,
                                  rest_fn: RestGet | None = None) -> dict[str, bool]:
    """``{owner/name: archived}`` for every repository in ``org``. Raises on API failure."""
    return {r["full_name"]: bool(r.get("archived", False)) for r in _org_repos(org, token, rest_fn)}


def list_owner_repos_archived_flags(owner: str, token: str, *, rest_fn: RestGet | None = None) -> dict[str, bool]:
    """As :func:`list_org_repos_archived_flags`, for an organization or a personal account: GitHub lists each at a path of
    its own, and only the organization's holds private repositories. Raises on API failure."""
    fetch = rest_fn if rest_fn is not None else rest_get
    account = fetch(f"/users/{owner}", token=token)
    personal = isinstance(account, dict) and cast("dict[str, object]", account).get("type") == "User"
    return {r["full_name"]: bool(r.get("archived", False))
            for r in _org_repos(owner, token, rest_fn, kind="users" if personal else "orgs")}


def search_issues_paginated(query: str, token: str, *,
                            rest_fn: RestGet | None = None) -> list[dict[str, object]]:
    """Every ``/search/issues`` result for ``query``, each tagged ``_repo``. Raises on failure."""
    fetch = rest_fn if rest_fn is not None else rest_get
    items: list[dict[str, object]] = []
    page = 1
    while True:
        batch = cast(_SearchItemsPage, fetch(
            f"/search/issues?q={urllib.parse.quote(query)}&per_page=100&page={page}", token=token) or {})
        results = batch.get("items", [])
        items.extend(results)
        if len(results) < 100:
            break
        page += 1
    for it in items:
        it["_repo"] = cast(str, it["repository_url"]).split("/repos/", 1)[1]
    return items


def _warn(prefix: str, message: str) -> None:
    # A GitHub Actions annotation on stdout: the fallback must be visible on the run page.
    print(f"::warning::{prefix}: {message}", flush=True)


def search_prs_org_wide(org: str, query_suffix: str, token: str, *,
                        fallback_repos: Sequence[str] | None = None,
                        per_repo_fetch: Callable[[str, str], list[dict[str, object]]] | None = None,
                        warn_prefix: str = "github_repos",
                        rest_fn: RestGet | None = None) -> list[dict[str, object]]:
    """Open PRs across ``org`` matching ``query_suffix``, with a per-repository fallback.

    Runs ``org:{org} is:pr is:open {query_suffix}`` through REST search. If the
    search raises, it warns and calls ``per_repo_fetch(repo, token)`` for each of
    ``fallback_repos`` (default: a live :func:`list_org_repos`), tagging each item
    ``_repo``. A repository whose fetch raises is warned about and skipped.
    """
    query = f"org:{org} is:pr is:open" + (f" {query_suffix}" if query_suffix else "")
    try:
        return search_issues_paginated(query, token, rest_fn=rest_fn)
    except Exception as exc:  # noqa: BLE001 - any search failure takes the fallback
        _warn(warn_prefix, f"org-wide PR search failed ({exc}); falling back to a per-repo list")
    repos = fallback_repos if fallback_repos is not None else list_org_repos(org, token, rest_fn=rest_fn)
    out: list[dict[str, object]] = []
    for repo in repos:
        try:
            if per_repo_fetch is None:
                raise TypeError("per_repo_fetch is required for the per-repository fallback")
            for item in per_repo_fetch(repo, token):
                item["_repo"] = repo
                out.append(item)
        except Exception as exc:  # noqa: BLE001 - one repository must not abort the rest
            _warn(warn_prefix, f"per-repo fetch for {repo} failed ({exc})")
    return out


def gh_search_prs_org_wide(org: str, gh_json_fn: GhJson, search_args: Sequence[str], *,
                           fallback_repos: Sequence[str] | None = None,
                           fallback_token_fn: Callable[[], str] | None = None,
                           per_repo_gh_json: Callable[[str], list[dict[str, object]]] | None = None,
                           warn_prefix: str = "github_repos") -> list[dict[str, object]]:
    """``gh search prs --owner {org} --state open *search_args``, with a per-repository fallback.

    On ``CalledProcessError`` it warns and calls ``per_repo_gh_json(repo)`` for each
    of ``fallback_repos``, or, when those are not given, for a live
    :func:`list_org_repos` using ``fallback_token_fn()``. Each item is tagged
    ``_repo``; a repository whose ``gh`` call fails is warned about and skipped.
    """
    args = ["search", "prs", "--owner", org, "--state", "open", *search_args]
    try:
        return cast(list[dict[str, object]], gh_json_fn(args))
    except subprocess.CalledProcessError as exc:
        _warn(warn_prefix, f"org-wide `gh search prs` failed ({exc}); falling back to a per-repo list")
    repos = fallback_repos
    if repos is None:
        if fallback_token_fn is None:
            raise TypeError("fallback_repos or fallback_token_fn is required for the per-repository fallback")
        repos = list_org_repos(org, fallback_token_fn())
    out: list[dict[str, object]] = []
    for repo in repos:
        try:
            if per_repo_gh_json is None:
                raise TypeError("per_repo_gh_json is required for the per-repository fallback")
            for item in per_repo_gh_json(repo):
                item["_repo"] = repo
                out.append(item)
        except subprocess.CalledProcessError as exc:
            _warn(warn_prefix, f"per-repo `gh` fetch for {repo} failed ({exc})")
    return out


# ── Issue reads that raise on truncation ─────────────────────────────────────

#: Slack above the live count when sizing ``--limit``, for issues opened between reads.
_ISSUE_LIMIT_HEADROOM = 200

#: A read may fall this far below the count without raising, because the count and
#: the payload are two reads and an issue can close in between. The floor stops a
#: small repository flapping on a single close.
_ISSUE_SHORTFALL_RATIO = 0.02
_ISSUE_SHORTFALL_FLOOR = 5

#: GitHub search returns at most this many results, whatever ``total_count`` says.
SEARCH_RESULT_CEILING = 1000

_SEARCH_STATE_QUALIFIER = {"open": "is:open", "closed": "is:closed", "all": ""}


class _SearchIssue(TypedDict):
    number: int
    state: str


class _SearchPage(TypedDict):
    total_count: int
    incomplete_results: bool
    items: list[_SearchIssue]


def gh_json(args: list[str]) -> object:
    """Run ``gh <args>`` and decode stdout as JSON; raise ``RuntimeError`` on a non-zero exit.

    Not fail-soft: an empty list for a failed read would read as "nothing found".
    """
    gh_bin = shutil.which("gh")
    if gh_bin is None:
        raise RuntimeError("gh CLI not found on PATH")
    proc = subprocess.run([gh_bin, *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"`gh {' '.join(args[:4])}` failed (exit {proc.returncode}): "
            f"{(proc.stderr or '').strip() or '(no stderr)'}")
    out = proc.stdout.strip()
    return json.loads(out) if out else []


def open_issue_count(repo: str, *, labels: Sequence[str] = (), gh_json_fn: GhJson | None = None) -> int:
    """Count of open issues in ``repo`` (``owner/name``) from one GraphQL ``totalCount``.

    ``totalCount`` is server-computed with no page or limit, and the GraphQL
    ``issues`` connection excludes pull requests (REST ``/issues`` does not). A
    response without the count raises; it is never read as zero.
    """
    run = gh_json_fn if gh_json_fn is not None else gh_json
    label_arg = f", labels: {json.dumps(list(labels))}" if labels else ""
    query = ("query($owner:String!,$name:String!){"
             "repository(owner:$owner,name:$name){"
             f"issues(states:OPEN{label_arg}){{totalCount}}}}}}")
    owner, _, name = repo.partition("/")
    payload = cast(Mapping[str, Mapping[str, Mapping[str, Mapping[str, int]]]], run([
        "api", "graphql", "-f", f"owner={owner}", "-f", f"name={name}", "-f", f"query={query}",
    ]))
    try:
        return int(payload["data"]["repository"]["issues"]["totalCount"])
    except (TypeError, KeyError, IndexError) as exc:
        raise RuntimeError(
            f"open_issue_count could not read totalCount for {repo}: {exc}. Response was {payload!r}."
        ) from exc


def open_issues(repo: str, *, fields: str, labels: Sequence[str] = (), extra_args: Sequence[str] = (),
                gh_json_fn: GhJson | None = None) -> list[dict[str, object]]:
    """Every open issue in ``repo`` (optionally label-filtered), or raise on a short read.

    ``fields`` is the ``gh issue list --json`` field list. ``--limit`` is the live
    :func:`open_issue_count` plus headroom, and the result is checked against that
    count by :func:`assert_no_issue_truncation`. Zero open issues is a valid result.
    """
    expected = open_issue_count(repo, labels=labels, gh_json_fn=gh_json_fn)
    args = ["issue", "list", "--repo", repo, "--state", "open",
            "--limit", str(expected + _ISSUE_LIMIT_HEADROOM), "--json", fields]
    for label in labels:
        args += ["--label", label]
    args += list(extra_args)
    run = gh_json_fn if gh_json_fn is not None else gh_json
    issues = list(cast(list[dict[str, object]], run(args) or []))
    assert_no_issue_truncation(repo, len(issues), expected, labels=labels)
    return issues


def assert_no_issue_truncation(repo: str, read: int, expected: int, *,
                               labels: Sequence[str] = (), scope: str = "") -> None:
    """Raise ``RuntimeError`` if ``read`` falls short of ``expected`` beyond the race tolerance."""
    allowed = max(_ISSUE_SHORTFALL_FLOOR, expected * _ISSUE_SHORTFALL_RATIO)
    if read < expected - allowed:
        noun = "issues" if scope else "open issues"
        if not scope:
            scope = f" labelled {','.join(labels)}" if labels else ""
        raise RuntimeError(
            f"Truncated read of {repo}: got {read} {noun}{scope} but the repo reports "
            f"{expected}. An issue that was not read is indistinguishable from one that "
            "does not exist; refusing to return a subset as the whole.")


def search_issues(repo: str, search: str, *, fields: str, state: str = "open",
                  gh_json_fn: GhJson | None = None) -> list[dict[str, object]]:
    """Every issue in ``repo`` matching ``search`` via REST search, or raise on a short read.

    ``state`` is ``open``, ``closed`` or ``all``. Each result is projected to the
    comma-separated ``fields``; ``state`` is upper-cased to match ``gh issue list``.
    Raises when ``total_count`` is past :data:`SEARCH_RESULT_CEILING`, when GitHub
    flags ``incomplete_results``, or when the listing is short of the count.
    """
    if state not in _SEARCH_STATE_QUALIFIER:
        raise ValueError(f"state must be one of {sorted(_SEARCH_STATE_QUALIFIER)}, got {state!r}")
    run = gh_json_fn if gh_json_fn is not None else gh_json
    q = " ".join(part for part in (f"repo:{repo}", "is:issue", _SEARCH_STATE_QUALIFIER[state], search) if part)
    pages = cast(list[_SearchPage], run([
        "api", "search/issues", "--method", "GET", "--paginate", "--slurp",
        "-f", f"q={q}", "-F", "per_page=100",
    ]))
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
            f"{repo}: {expected} issues ({state}) match {search!r}, above GitHub search's "
            f"{SEARCH_RESULT_CEILING}-result ceiling, so no listing can return them all. "
            "Narrow the search or partition it.")
    if incomplete:
        raise RuntimeError(f"GitHub returned incomplete search results for {repo} matching {search!r}.")
    assert_no_issue_truncation(repo, len(issues), expected, scope=f" ({state}) matching {search!r}")
    selected_fields = fields.split(",")
    projected: list[dict[str, object]] = []
    for issue in issues.values():
        issue_fields: Mapping[str, object] = issue
        projected.append({
            field: issue["state"].upper() if field == "state" else issue_fields[field]
            for field in selected_fields
        })
    return projected
