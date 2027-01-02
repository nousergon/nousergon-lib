"""What `newest_release.find` answers from GitHub's list of releases, and when it gives no answer."""

from datetime import datetime, timezone
from typing import Any

import pytest

from nousergon_lib import newest_release
from nousergon_lib.host_release import GITHUB_RELEASE_URL_TEMPLATE

NOON = datetime(2030, 3, 1, 12, tzinfo=timezone.utc)
LOCK = "a" * 64


def release(version: str, hour: int = 1, **changes: object) -> dict[str, Any]:
    return {"tag_name": f"v{version}", "published_at": f"2030-03-01T{hour:02}:00:00Z", "draft": False, "prerelease": False,
            "immutable": True, "assets": [{"name": "host.lock", "digest": f"sha256:{LOCK}"}], **changes}


def find(listed: list[dict[str, Any]], *, pattern: str = "1.*", running: str | None = None, page: int = 100) -> str:
    """The version found, or the reason why there is none."""
    def get(path: str) -> object:
        assert path.startswith("/repos/nousergon/example/releases?")
        number = int(path.rpartition("page=")[2])
        return listed[(number - 1) * page:number * page]

    try:
        found = newest_release.find(get, GITHUB_RELEASE_URL_TEMPLATE, "example", "host.lock", pattern=pattern, before=NOON,
                                    running=running)
    except newest_release.Failed as failure:
        return failure.reason
    assert found.lock_sha256 == LOCK
    return found.version


@pytest.mark.parametrize("changes", [
    {"immutable": False}, {"immutable": None}, {"assets": [{"name": "host.lock", "digest": None}]},
    {"assets": [{"name": "host.lock"}]}, {"assets": [{"name": "other.lock", "digest": f"sha256:{LOCK}"}]},
], ids=["not fixed", "not said", "no digest", "digest missing", "no lock"])
def test_a_release_that_could_be_another_one_tomorrow_is_taken_or_passed_over_in_silence(changes: dict[str, object]) -> None:
    assert find([release("1.2", **changes), release("1.1")]) in {
        "release_can_be_altered", "lock_without_digest", "release_without_lock"}


@pytest.mark.parametrize(("listed", "running", "found"), [
    ([release("1.9"), release("1.10"), release("2.0")], None, "1.10"),  # not the newest by name, nor another line
    ([release("1.3", 13), release("1.2", 12), release("1.1")], "1.1", "1.2"),  # 1.3 is for the next period
    ([release("1.3", 13), release("1.2", 12)], "1.3", "1.3"),  # a person fixed it, then left the choice to the host
    ([release("1.2"), release("1.1")], "1.3", "only_older_releases_than_the_running_one"),  # withdrawn
    ([release("2.0"), release("1.2")], "2.0", "only_older_releases_than_the_running_one"),  # the pattern changed
    ([release("1.4"), release("1.2")], "1.3", "1.4"),  # withdrawn, and replaced
    ([release("1.1", 13)], None, "no_release_before_this_period"),
    ([release("1.1", draft=True), release("1.1", prerelease=True), release("1.1rc1")], None, "no_published_release"),
    ([], "1.1", "no_published_release"),
])
def test_the_host_goes_back_or_runs_ahead_by_itself(listed: list[dict[str, Any]], running: str | None, found: str) -> None:
    assert find(listed, running=running) == found
    if running:
        assert find(listed, running=running, page=1) == found  # the running release is on a later page
