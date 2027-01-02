"""The newest GitHub release that a product may take, and the release line that names it.

:func:`find` answers for a product that names a pattern of versions in place of one version (`host_deploy.Release`).
Its answer is as strict as a version and a checksum that a person wrote down:

* only a release that GitHub holds fixed (``immutable``) is taken, so what was chosen can't be replaced afterwards;
* the lock's checksum is the one that GitHub itself computed (``digest``). Whoever installs it compares the file with it;
* an older release than the running one is never the answer, also when the running one was withdrawn or is of another
  line of versions. Going back is a person's decision: name that version in the release line.

:class:`Failed` says why there is no answer, with a fixed code. Nothing is guessed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import datetime
from fnmatch import fnmatchcase
from typing import Final, NamedTuple, cast

from nousergon_lib.host_release import Refused

#: GitHub lists the first 10,000 releases of a repository and no more, so a longer list has no known newest version.
MAX_RELEASE_PAGES: Final = 100
RELEASE_LINE: Final = re.compile(r"^(?P<lead>[ \t]*release:[ \t]*)(?P<body>\{.*?\})[ \t]*$", re.MULTILINE)
#: PEP 440 post releases only: digits and dots, then optionally `.post` and a number. Other PEP 440 forms
#: (pre-releases, dev releases, local versions) are refused.
VERSION: Final = re.compile(r"(?P<release>[0-9]+(?:\.[0-9]+)*)(?:\.post(?P<post>[0-9]+))?")
DIGEST: Final = re.compile(r"sha256:([0-9a-f]{64})")

Json = dict[str, object]
#: Reads one path of GitHub's REST API.
Get = Callable[[str], object]


class Failed(Refused):
    """There is no answer. ``reason`` is a fixed code, safe to log."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Found(NamedTuple):
    version: str
    lock_sha256: str


def version_key(version: str) -> tuple[tuple[int, ...], int]:
    found = VERSION.fullmatch(version)
    if not found:
        raise Failed("version_not_numeric")
    release = tuple(int(part) for part in re.sub(r"(\.0+)+$", "", found["release"]).split("."))  # PEP 440: 1.2.0 is 1.2
    post = found["post"]
    return release, int(post) if post is not None else -1


def obj(value: object) -> Json:
    if not isinstance(value, dict):
        raise Failed("answer_malformed")
    return cast(Json, value)


def rows(value: object) -> list[Json]:
    if not isinstance(value, list):
        raise Failed("answer_malformed")
    return [obj(row) for row in cast(list[object], value)]


def when(value: object) -> datetime:
    try:
        moment = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        moment = None
    if moment is None or moment.tzinfo is None:
        raise Failed("answer_malformed")
    return moment


def matches_version(version: str, pattern: str | None) -> bool:
    return VERSION.fullmatch(version) is not None and (pattern is None or fnmatchcase(version, pattern))


def github_release_repo(template: str, package: str) -> tuple[str, re.Pattern[str]]:
    """The ``owner/name`` a release URL template downloads from, and its tag as a pattern on the version."""
    filled = template.format(package=package, version="{version}", asset="{asset}")
    found = re.fullmatch(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/releases/download/([^/]*)/\{asset\}",
                         filled)
    if not found or found[2].count("{version}") != 1:
        raise Failed("release_url_template_not_a_github_release")
    before, _, after = found[2].partition("{version}")
    return found[1], re.compile(re.escape(before) + r"(?P<version>.+)" + re.escape(after))


def published(get: Get, template: str, package: str, pattern: str | None) -> dict[str, Json]:
    """Every published release whose version matches, by version. It reads all pages, because GitHub does not list
    releases by version: the newest can stand behind many of an older line."""
    repo, tag = github_release_repo(template, package)
    found: dict[str, Json] = {}
    for page in range(1, MAX_RELEASE_PAGES + 1):
        listed = rows(get(f"/repos/{repo}/releases?per_page=100&page={page}"))
        if not listed:
            break
        for release in listed:
            name, flags = release.get("tag_name"), (release.get("draft"), release.get("prerelease"))
            if not isinstance(name, str) or not all(isinstance(flag, bool) for flag in flags):
                raise Failed("answer_malformed")
            match = tag.fullmatch(name)
            if not any(flags) and match and matches_version(match["version"], pattern):
                found[match["version"]] = release
    else:
        raise Failed("more_releases_than_github_lists")
    if not found:
        raise Failed("no_published_release")
    return found


def asset_of(release: Json, name: str) -> Json:
    for asset in rows(release.get("assets")):
        if asset.get("name") == name:
            return asset
    raise Failed("release_without_lock")


def find(get: Get, template: str, package: str, lock_asset: str, *, pattern: str, before: datetime,
         running: str | None) -> Found:
    """The newest release published up to ``before``, or the running one if that is newer. ``running`` is the version
    that is installed."""

    releases = published(get, template, package, pattern)
    possible = [version for version, release in releases.items() if when(release.get("published_at")) <= before]
    if running is not None and running in releases:
        possible.append(running)
    if not possible:
        raise Failed("no_release_before_this_period")
    version = max(possible, key=version_key)
    if running is not None and version_key(version) < version_key(running):
        raise Failed("only_older_releases_than_the_running_one")
    if releases[version].get("immutable") is not True:
        raise Failed("release_can_be_altered")
    digest = DIGEST.fullmatch(str(asset_of(releases[version], lock_asset).get("digest")))
    if digest is None:
        raise Failed("lock_without_digest")
    return Found(version, digest[1])


def moved_release_line(text: str, version: str, lock_sha256: str) -> str:
    """The file with only its `release:` line's version and lock_sha256 changed. The line must be one JSON object
    written as this writes it, so nothing else on it is reformatted."""
    found = list(RELEASE_LINE.finditer(text))
    if len(found) != 1:
        raise Failed("release_line_not_found_once")
    try:
        release = obj(json.loads(found[0]["body"]))
    except json.JSONDecodeError:
        raise Failed("release_line_not_json") from None
    if json.dumps(release, separators=(", ", ": ")) != found[0]["body"]:
        raise Failed("release_line_not_canonical_json")
    release |= {"version": version, "lock_sha256": lock_sha256}
    line = found[0]["lead"] + json.dumps(release, separators=(", ", ": "))
    return text[: found[0].start()] + line + text[found[0].end():]
