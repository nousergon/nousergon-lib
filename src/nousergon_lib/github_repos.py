"""Organisation-wide GitHub reads that cannot silently drop a repository.

:func:`org_repos` and :func:`list_org_repos_archived_flags` page
``GET /orgs/{org}/repos`` live, so a new repository is covered the moment it exists,
with no hand-kept list.

The two listings take an injectable transport (``rest_fn``) so a caller's own patched
transport reaches the whole call. REST goes through
:func:`nousergon_lib.github_http.safe_urlopen`. Stdlib + ``krepis`` only.
"""

from __future__ import annotations

import json
import urllib.request
from collections.abc import Iterator, Mapping
from typing import Protocol, TypedDict, cast

from typing_extensions import NotRequired

from nousergon_lib.github_http import GITHUB_API, safe_urlopen


class RestGet(Protocol):
    """A REST GET returning decoded JSON: ``fn(path, token=...)``."""

    def __call__(self, path: str, *, token: str) -> object: ...


class _OrgRepo(TypedDict):
    full_name: str
    archived: NotRequired[bool]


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
