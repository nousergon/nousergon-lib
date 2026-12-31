"""Each test is named for the wrong answer it prevents. All names are invented."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, cast

import pytest

from nousergon_lib import security_findings as sf

NOW = datetime(2027, 1, 4, 12, tzinfo=timezone.utc)
CONFIG = sf.Config(check_id="security-findings", bucket="example-bucket", cadence_minutes=10080,
                   grace_minutes=360, organization="example-org", region="us-east-1", hosts=["i-0"])


def github(pages: dict[str, list[list[dict[str, Any]]]]) -> sf.Get:
    """Answers each listed path page by page, with a Link to the next page."""

    listed = {"/repos?": [[]], **pages}

    def get(path: str) -> tuple[object, str]:
        base, _, rest = path.partition("#")
        lists = next(v for k, v in listed.items() if k in base)
        index = int(rest or 0)
        link = f'<https://api.github.com{base}#{index + 1}>; rel="next"' if index + 1 < len(lists) else ""
        return lists[index], link

    return get


class Error(Exception):
    pass


def named(name: str) -> Exception:
    return type(name, (Error,), {})("refused")


class Paginator:
    def __init__(self, pages: Any) -> None:
        self._pages = pages

    def paginate(self, **kwargs: object) -> list[dict[str, Any]]:
        if callable(self._pages):
            return self._pages(kwargs)
        return self._pages


class Ecr:
    def __init__(self, scans: dict[str, Any], images: dict[str, list[dict[str, Any]]] | None = None,
                 repositories: list[str] | None = None, start: Exception | None = None) -> None:
        self.scans = scans
        self.images = images or {}
        self.repositories = list(scans) if repositories is None else repositories
        self.start = start
        self.started: list[str] = []

    def _images(self, name: str) -> list[dict[str, Any]]:
        if name in self.images:
            return self.images[name]
        return [{"imageDigest": "sha256:old", "imagePushedAt": NOW - timedelta(days=9)},
                {"imageDigest": "sha256:new", "imagePushedAt": NOW - timedelta(days=1)}]

    def get_paginator(self, name: str) -> Paginator:
        if name == "describe_repositories":
            return Paginator([{"repositories": [{"repositoryName": n} for n in self.repositories]}])
        return Paginator(lambda kw: [{"imageDetails": self._images(cast("str", kw["repositoryName"]))}])

    def describe_image_scan_findings(self, repositoryName: str, imageId: dict[str, str]) -> dict[str, Any]:  # noqa: N803
        assert imageId == {"imageDigest": "sha256:new"}
        scan = self.scans[repositoryName]
        if isinstance(scan, Exception):
            raise scan
        return scan

    def start_image_scan(self, repositoryName: str, imageId: dict[str, str]) -> None:  # noqa: N803, ARG002
        self.started.append(repositoryName)
        if self.start:
            raise self.start


class RaisingEcr:
    def get_paginator(self, _: str) -> Paginator:
        raise named("AccessDeniedException")

    def describe_image_scan_findings(self, **_: object) -> dict[str, Any]:
        raise AssertionError

    def start_image_scan(self, **_: object) -> None:
        raise AssertionError


class Ssm:
    def __init__(self, items: list[dict[str, Any]] | Exception) -> None:
        self.items = items

    def get_paginator(self, _: str) -> Paginator:
        if isinstance(self.items, Exception):
            raise self.items
        return Paginator([{"InstancePatchStates": self.items}])


PATCHED = [{"InstanceId": "i-0", "MissingCount": 0, "FailedCount": 0, "OperationEndTime": NOW - timedelta(days=1)}]
CLEAN_GITHUB = github({"dependabot": [[]], "code-scanning": [[]], "secret-scanning": [[]]})


def complete(**counts: int) -> dict[str, Any]:
    return {"imageScanStatus": {"status": "COMPLETE"},
            "imageScanFindings": {"findingSeverityCounts": counts, "imageScanCompletedAt": NOW - timedelta(days=1)}}


def by_key(measured: list[Any]) -> dict[str, Any]:
    return {m.key: m for m in measured}


def test_an_unexpected_error_reading_one_image_leaves_the_others_counted_and_starts_no_rescan_of_it() -> None:
    ecr = Ecr({"bad": named("InternalServerError"), "good": complete(HIGH=1)})
    images = by_key(sf.measure(CONFIG, NOW, CLEAN_GITHUB, ecr, Ssm(PATCHED)))["images"]
    assert images.state == "unknown"
    assert "bad" in images.detail and "good (1 high)" in images.detail
    assert "refused" not in images.detail
    assert ecr.started == ["good"]


def test_findings_of_a_scan_still_in_progress_are_not_counted() -> None:
    busy = {"imageScanStatus": {"status": "IN_PROGRESS"},
            "imageScanFindings": {"findingSeverityCounts": {"HIGH": 5},
                                  "imageScanCompletedAt": NOW - timedelta(days=1)}}
    images = by_key(sf.measure(CONFIG, NOW, CLEAN_GITHUB, Ecr({"busy": busy}), Ssm(PATCHED)))["images"]
    assert "busy (1 not scanned)" in images.detail
    assert "high" not in images.detail


def test_a_repository_without_images_is_skipped_and_a_zero_count_is_not_a_finding() -> None:
    ecr = Ecr({"empty": named("NotCalled"), "zero": complete(HIGH=0, LOW=2)},
              images={"empty": []}, repositories=["empty", "zero"])
    images = by_key(sf.measure(CONFIG, NOW, CLEAN_GITHUB, ecr, Ssm(PATCHED)))["images"]
    assert "empty" not in images.detail
    assert "zero (2 low)" in images.detail
    assert "high" not in images.detail
    assert ecr.started == ["zero"]


def test_a_page_of_alerts_that_is_not_a_list_makes_the_three_github_sources_unknown() -> None:
    def not_a_list(_: str) -> tuple[object, str]:
        return {"message": "not a list"}, ""

    measured = by_key(sf.measure(CONFIG, NOW, not_a_list, Ecr({}), Ssm(PATCHED)))
    assert {key: measured[key].state for key in ("dependabot", "code_scanning", "secret_scanning")} == {
        "dependabot": "unknown", "code_scanning": "unknown", "secret_scanning": "unknown"}


def test_a_code_scanning_alert_counts_under_its_security_severity_else_its_rule_severity() -> None:
    alerts = [
        {"repository": {"full_name": "org/app"},
         "rule": {"id": "rule/sec", "security_severity_level": "critical", "severity": "error"}},
        {"repository": {"full_name": "org/app"}, "rule": {"id": "rule/plain", "severity": "warning"}},
    ]
    get = github({"dependabot": [[]], "code-scanning": [alerts], "secret-scanning": [[]]})
    detail = by_key(sf.measure(CONFIG, NOW, get, Ecr({"app": complete()}), Ssm(PATCHED)))["code_scanning"].detail
    assert "org/app rule/sec (1 critical)" in detail
    assert "org/app rule/plain (1 warning)" in detail


def test_a_detail_with_no_findings_says_so_and_names_only_the_families_beyond_the_limit() -> None:
    clean = by_key(sf.measure(CONFIG, NOW, CLEAN_GITHUB, Ecr({"app": complete()}), Ssm(PATCHED)))
    assert clean["dependabot"].detail == "no open findings"
    assert clean["images"].detail == "no open image findings"

    def dependabot_detail(count: int) -> str:
        alerts = [{"repository": {"full_name": "org/app"},
                   "dependency": {"package": {"ecosystem": "pip", "name": f"pkg{i}"}},
                   "security_advisory": {"severity": "high"}} for i in range(count)]
        get = github({"dependabot": [alerts], "code-scanning": [[]], "secret-scanning": [[]]})
        return by_key(sf.measure(CONFIG, NOW, get, Ecr({"app": complete()}), Ssm(PATCHED)))["dependabot"].detail

    assert "and 1 more" in dependabot_detail(sf.NAMED + 1)
    assert "more" not in dependabot_detail(sf.NAMED)


def test_a_source_that_raises_is_unknown_and_hides_the_exception_message() -> None:
    def refused(_: str) -> tuple[object, str]:
        raise named("HTTPError")

    measured = by_key(sf.measure(CONFIG, NOW, refused, RaisingEcr(), Ssm(named("AccessDeniedException"))))
    assert {key: measured[key].state for key in sf.KEYS} == dict.fromkeys(sf.KEYS, "unknown")
    assert all("refused" not in measured[key].detail for key in sf.KEYS)


def test_an_unknown_argument_to_main_ends_with_status_two() -> None:
    with pytest.raises(SystemExit) as caught:
        sf.main(["--config", "missing.yaml", "--bogus"])
    assert caught.value.code == 2
