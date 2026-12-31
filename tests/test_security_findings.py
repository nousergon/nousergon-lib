"""Each test is named for the wrong answer it prevents. All names are invented."""

from __future__ import annotations

from datetime import timedelta

from nousergon_lib import security_findings as sf
from nousergon_lib.run_check import derive
from tests.test_security_findings_sources import (
    CLEAN_GITHUB,
    CONFIG,
    NOW,
    PATCHED,
    Ecr,
    Ssm,
    by_key,
    complete,
    github,
    named,
)


def test_every_page_of_alerts_counts_and_one_family_is_one_finding_line() -> None:
    dep = lambda name, sev: {"repository": {"full_name": "org/app"},  # noqa: E731
                             "dependency": {"package": {"ecosystem": "pip", "name": name}},
                             "security_advisory": {"severity": sev}}
    get = github({"dependabot": [[dep("django", "high")], [dep("django", "medium")]],
                  "code-scanning": [[{"repository": {"full_name": "org/app"}, "rule": {"id": "py/x", "severity": "error"}}]],
                  "secret-scanning": [[{"repository": {"full_name": "org/app"}, "secret_type": "example_key"}]]})
    measured = by_key(sf.measure(CONFIG, NOW, get, Ecr({"app": complete()}), Ssm(PATCHED)))
    assert measured["dependabot"].state == "attention" and measured["dependabot"].value == 2
    assert "org/app pip/django (1 high, 1 medium)" in measured["dependabot"].detail
    assert "org/app example_key (1 critical)" in measured["secret_scanning"].detail
    assert measured["images"].state == "ok" and measured["patch"].state == "ok"


def test_an_archived_repository_does_not_keep_the_check_red_forever() -> None:
    dep = lambda repo: {"repository": {"full_name": repo},  # noqa: E731
                        "dependency": {"package": {"ecosystem": "pip", "name": "pyarrow"}},
                        "security_advisory": {"severity": "high"}}
    get = github({"/repos?": [[{"full_name": "org/old", "archived": True}, {"full_name": "org/app", "archived": False}]],
                  "dependabot": [[dep("org/old")]], "code-scanning": [[]], "secret-scanning": [[]]})
    measured = by_key(sf.measure(CONFIG, NOW, get, Ecr({"app": complete()}), Ssm(PATCHED)))
    assert measured["dependabot"].state == "ok" and measured["dependabot"].value == 0
    get = github({"/repos?": [[{"full_name": "org/old", "archived": True}]],
                  "dependabot": [[dep("org/old"), dep("org/app")]], "code-scanning": [[]], "secret-scanning": [[]]})
    measured = by_key(sf.measure(CONFIG, NOW, get, Ecr({"app": complete()}), Ssm(PATCHED)))
    assert measured["dependabot"].value == 1 and "org/app" in measured["dependabot"].detail


def test_an_unreadable_source_is_unknown_never_a_clean_ok() -> None:
    def refused(_: str) -> tuple[object, str]:
        raise named("HTTPError")

    measured = by_key(sf.measure(CONFIG, NOW, refused, Ecr({}), Ssm(named("AccessDeniedException"))))
    assert {k: m.state for k, m in measured.items()} == dict.fromkeys(sf.KEYS, "unknown")
    status, _, findings = derive(list(measured.values()), sf.KEYS, NOW, NOW)
    assert status == "error" and all("condition" not in f for f in findings)


def test_an_image_without_a_finished_scan_even_one_in_progress_is_reported_and_a_refused_rescan_within_a_day_is_not() -> None:
    ecr = Ecr({"app": complete(HIGH=2), "worker": {"imageScanStatus": {"status": "FAILED"}},
               "fresh": named("ScanNotFoundException"), "busy": {"imageScanStatus": {"status": "IN_PROGRESS"}}},
              start=named("LimitExceededException"))
    images = by_key(sf.measure(CONFIG, NOW, CLEAN_GITHUB, ecr, Ssm(PATCHED)))["images"]
    assert images.state == "attention"
    assert "app (2 high)" in images.detail and "worker (1 not scanned)" in images.detail
    assert "fresh (1 not scanned)" in images.detail and "busy (1 not scanned)" in images.detail
    assert ecr.started == ["app", "worker", "fresh", "busy"]


def test_a_rescan_that_fails_for_another_reason_makes_images_unknown() -> None:
    ecr = Ecr({"app": complete()}, start=named("AccessDeniedException"))
    images = by_key(sf.measure(CONFIG, NOW, CLEAN_GITHUB, ecr, Ssm(PATCHED)))["images"]
    assert images.state == "unknown" and "scan not started" in images.detail


def test_a_finding_pages_and_each_source_is_routed_apart_through_its_condition() -> None:
    patch = Ssm([{**PATCHED[0], "MissingCount": 3, "FailedCount": 1}])
    measured = sf.measure(CONFIG, NOW, CLEAN_GITHUB, Ecr({"app": complete()}), patch)
    status, _, findings = derive(measured, sf.KEYS, NOW, NOW)
    assert status == "attention"
    assert findings == [{"key": "patch", "detail": "1 with open missing or failed patches: i-0 (1 failed, 3 missing)",
                         "condition": "security_patch"}]
    assert all(item.pages for item in measured)


def test_a_host_without_a_current_clean_patch_scan_is_not_scanned_and_old_findings_still_count() -> None:
    config = CONFIG.model_copy(update={"hosts": ["i-0", "i-old", "i-known", "i-none"]})
    old = NOW - timedelta(days=8)
    ssm = Ssm([PATCHED[0], {**PATCHED[0], "InstanceId": "i-old", "OperationEndTime": old},
               {**PATCHED[0], "InstanceId": "i-known", "MissingCount": 2, "OperationEndTime": old}])
    patch = by_key(sf.measure(config, NOW, CLEAN_GITHUB, Ecr({"app": complete()}), ssm))["patch"]
    assert patch.state == "attention" and "i-0" not in patch.detail
    assert "i-old (1 not scanned)" in patch.detail and "i-none (1 not scanned)" in patch.detail
    assert "i-known (2 missing)" in patch.detail


def test_a_clean_image_scan_older_than_the_cadence_is_not_scanned_but_its_findings_still_count() -> None:
    old = NOW - timedelta(days=30)
    stale = lambda **c: {**complete(**c), "imageScanFindings": {"findingSeverityCounts": c, "imageScanCompletedAt": old}}  # noqa: E731
    ecr = Ecr({"clean": stale(), "known": stale(HIGH=1)})
    images = by_key(sf.measure(CONFIG, NOW, CLEAN_GITHUB, ecr, Ssm(PATCHED)))["images"]
    assert "clean (1 not scanned)" in images.detail and "known (1 high)" in images.detail
    assert ecr.started == ["clean", "known"]
