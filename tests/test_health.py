"""
Unit tests for ``nousergon_lib.health`` — the consolidated module-health
enrichment writer: one copy in place of the per-module versions.

Two contracts are pinned:

1. :func:`derive_status` — a full TRUTH TABLE over
   ``(error, required-missing, non-required-missing, warnings)``, including
   the structural invariant that a run with an absent *required* deliverable
   can NEVER be ``"ok"`` (it is ``"failed"``), regardless of warnings.

2. :func:`write_health` — the JSON stored in the in-memory S3 client
   matches the returned payload, including the derived status.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from nousergon_lib.health import (
    DEFAULT_HEALTH_BUCKET,
    HEALTH_KEYS,
    STATUSES,
    Deliverable,
    build_health_payload,
    derive_status,
    health_key,
    missing_required,
    verify_fresh_s3,
    write_health,
)

# ── Fake S3 ──────────────────────────────────────────────────────────────────


class _FakeS3:
    """In-memory S3 double for writes and artifact verification."""

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], bytes] = {}
        self.put_calls: list[dict] = []
        self.last_modified: dict[tuple[str, str], datetime] = {}

    def put_object(self, *, Bucket, Key, Body, ContentType=None):
        self.put_calls.append(
            {"Bucket": Bucket, "Key": Key, "ContentType": ContentType}
        )
        self.store[(Bucket, Key)] = Body

    def head_object(self, *, Bucket, Key):
        if (Bucket, Key) not in self.store:
            raise _NotFoundError(Bucket, Key)
        return {"LastModified": self.last_modified.get((Bucket, Key))}


class _NotFoundError(Exception):
    """Minimal ClientError-shaped double: a `.response["Error"]["Code"]`."""

    def __init__(self, bucket: str, key: str) -> None:
        super().__init__(f"no such key s3://{bucket}/{key}")
        self.response = {"Error": {"Code": "404"}}


# ── Deliverable helpers ──────────────────────────────────────────────────────


def _req(produced: bool) -> Deliverable:
    return Deliverable(name="req", required=True, produced=produced)


def _opt(produced: bool) -> Deliverable:
    return Deliverable(name="opt", required=False, produced=produced)


# ── derive_status TRUTH TABLE ────────────────────────────────────────────────
#
# Columns: deliverables, error, warnings → expected status.
# Precedence under test: error > required-missing > (warnings | opt-missing) > ok.

_TRUTH_TABLE = [
    # id,                          deliverables,               error,   warnings,      expected
    ("all-good-ok",                [_req(True), _opt(True)],   None,    [],            "ok"),
    # An empty population asserts no work, so it is never "ok" — otherwise
    # every "all produced" clause over it is vacuous.
    ("empty-deliverables-degraded", [],                        None,    [],            "degraded"),
    ("warnings-only-degraded",     [_req(True)],               None,    ["w"],         "degraded"),
    ("opt-missing-degraded",       [_req(True), _opt(False)],  None,    [],            "degraded"),
    ("opt-missing+warn-degraded",  [_req(True), _opt(False)],  None,    ["w"],         "degraded"),
    ("required-missing-failed",    [_req(False)],              None,    [],            "failed"),
    # INVARIANT: required-missing can NEVER be "ok" even with zero warnings.
    ("required-missing-no-warn",   [_req(False), _opt(True)],  None,    [],            "failed"),
    # INVARIANT: required-missing outranks warnings → still failed, never degraded.
    ("required-missing+warn",      [_req(False)],              None,    ["w"],         "failed"),
    ("error-failed",               [_req(True)],               "boom",  [],            "failed"),
    # error outranks a clean deliverable set.
    ("error-outranks-ok",          [_req(True), _opt(True)],   "boom",  [],            "failed"),
    # error AND required-missing → still failed (both point the same way).
    ("error+required-missing",     [_req(False)],              "boom",  ["w"],         "failed"),
]


@pytest.mark.parametrize(
    "deliverables,error,warnings,expected",
    [row[1:] for row in _TRUTH_TABLE],
    ids=[row[0] for row in _TRUTH_TABLE],
)
def test_derive_status_truth_table(deliverables, error, warnings, expected):
    assert derive_status(deliverables, error=error, warnings=warnings) == expected


def test_ok_is_structurally_impossible_with_missing_required():
    """The load-bearing invariant, asserted directly: no combination of
    warnings can lift a required-missing run to "ok"."""
    deliverables = [_req(False), _opt(True)]
    for warnings in ([], ["w"], ["a", "b"]):
        for error in (None, "e"):
            assert (
                derive_status(deliverables, error=error, warnings=warnings) != "ok"
            )


def test_missing_required_identifies_blockers():
    dels = [_req(False), _opt(False), Deliverable(name="ok", produced=True)]
    blockers = missing_required(dels)
    assert [b.name for b in blockers] == ["req"]


def test_statuses_ordering_worst_first():
    # Consumers rely on STATUSES being worst → best for worst-case reduction.
    assert STATUSES == ("failed", "degraded", "ok")


# ── Payload shape ────────────────────────────────────────────────────────────

_LEGACY_KEYS = {
    "module",
    "status",
    "last_success",
    "run_date",
    "duration_seconds",
    "summary",
    "warnings",
    "error",
}


def test_payload_has_legacy_keys_plus_deliverables():
    payload = build_health_payload(
        module_name="predictor",
        deliverables=[_req(True)],
        run_date="2026-07-05",
        duration_seconds=12.34,
    )
    assert _LEGACY_KEYS.issubset(payload.keys())
    assert "deliverables" in payload
    # exactly the legacy keys + deliverables, nothing extra
    assert set(payload.keys()) == _LEGACY_KEYS | {"deliverables"}
    assert payload["duration_seconds"] == 12.3  # rounded to 1dp like the copies
    assert payload["deliverables"] == [
        {"name": "req", "required": True, "produced": True, "detail": "", "artifact_key": None}
    ]


def test_last_success_nulled_on_failed():
    ok = build_health_payload("m", [_req(True)], "2026-07-05", 1.0)
    assert ok["status"] == "ok"
    assert ok["last_success"] is not None

    failed = build_health_payload("m", [_req(False)], "2026-07-05", 1.0)
    assert failed["status"] == "failed"
    assert failed["last_success"] is None


# ── HEALTH_KEYS registry ─────────────────────────────────────────────────────


def test_health_keys_cover_the_five_modules():
    assert set(HEALTH_KEYS) >= {
        "data",
        "research",
        "predictor",
        "backtester",
        "executor",
    }
    # Registry-aligned primary keys (live producers, not stale shorthands)
    assert HEALTH_KEYS["data"] == "health/daily_data.json"
    assert HEALTH_KEYS["predictor"] == "health/predictor_inference.json"
    assert HEALTH_KEYS["research"] == "health/research.json"


def test_health_key_falls_back_for_unknown_module():
    assert health_key("executor") == "health/executor.json"
    assert health_key("some_new_module") == "health/some_new_module.json"


# ── write → read round-trip ──────────────────────────────────────────────────


def test_write_read_round_trip():
    s3 = _FakeS3()
    deliverables = [
        Deliverable(name="signals.json", required=True, produced=True, detail="512 rows"),
        Deliverable(name="debug_dump", required=False, produced=False, detail="skipped"),
    ]
    written = write_health(
        module_name="predictor_inference",
        deliverables=deliverables,
        run_date="2026-07-05",
        duration_seconds=8.0,
        summary={"rows": 512},
        warnings=["slow fetch"],
        s3_client=s3,
    )

    # non-required missing + warnings, no required missing → degraded
    assert written["status"] == "degraded"

    # landed at the canonical key in the default bucket
    assert s3.put_calls == [
        {
            "Bucket": DEFAULT_HEALTH_BUCKET,
            "Key": "health/predictor_inference.json",
            "ContentType": "application/json",
        }
    ]

    raw = json.loads(s3.store[(DEFAULT_HEALTH_BUCKET, "health/predictor_inference.json")])
    assert raw == written
    assert raw["module"] == "predictor_inference"
    assert raw["summary"] == {"rows": 512}
    assert len(raw["deliverables"]) == 2


def test_write_derives_failed_and_nulls_last_success_on_missing_required():
    s3 = _FakeS3()
    written = write_health(
        module_name="research",
        deliverables=[Deliverable(name="factors", required=True, produced=False)],
        run_date="2026-07-05",
        duration_seconds=3.0,
        s3_client=s3,
    )
    assert written["status"] == "failed"
    assert written["last_success"] is None
    raw = json.loads(s3.store[(DEFAULT_HEALTH_BUCKET, health_key("research"))])
    assert raw["status"] == "failed"


def test_write_never_raises_on_s3_failure():
    class _Boom:
        def put_object(self, **_):
            raise RuntimeError("s3 down")

    # enrichment must not take down the run: returns payload, swallows error
    payload = write_health(
        module_name="executor",
        deliverables=[_req(True)],
        run_date="2026-07-05",
        duration_seconds=1.0,
        s3_client=_Boom(),
    )
    assert payload["status"] == "ok"


# ── verify_fresh_s3 ─────────────────────────────────────────────────────────


def test_verify_fresh_s3_noop_when_no_artifact_key():
    d = Deliverable(name="req", required=True, produced=True)
    s3 = _FakeS3()
    assert verify_fresh_s3(d, s3_client=s3) is d


def test_verify_fresh_s3_noop_when_not_produced():
    d = Deliverable(name="req", required=True, produced=False, artifact_key="k.json")
    s3 = _FakeS3()
    assert verify_fresh_s3(d, s3_client=s3) is d


def test_verify_fresh_s3_downgrades_on_confirmed_absence():
    d = Deliverable(name="req", required=True, produced=True, artifact_key="predictor/predictions/2026-07-20.json")
    s3 = _FakeS3()  # key never written
    result = verify_fresh_s3(d, s3_client=s3)
    assert result.produced is False
    assert "absent" in result.detail


def test_verify_fresh_s3_downgrades_on_stale_artifact():
    key = "predictor/predictions/2026-07-20.json"
    d = Deliverable(name="req", required=True, produced=True, artifact_key=key)
    s3 = _FakeS3()
    s3.store[(DEFAULT_HEALTH_BUCKET, key)] = b"{}"
    old = datetime(2026, 6, 1, tzinfo=timezone.utc)
    s3.last_modified[(DEFAULT_HEALTH_BUCKET, key)] = old
    since = datetime(2026, 7, 20, tzinfo=timezone.utc)

    result = verify_fresh_s3(d, s3_client=s3, since=since)
    assert result.produced is False
    assert "stale" in result.detail


def test_verify_fresh_s3_confirms_when_fresh():
    key = "predictor/predictions/2026-07-20.json"
    d = Deliverable(name="req", required=True, produced=True, artifact_key=key)
    s3 = _FakeS3()
    s3.store[(DEFAULT_HEALTH_BUCKET, key)] = b"{}"
    since = datetime(2026, 7, 20, tzinfo=timezone.utc)
    s3.last_modified[(DEFAULT_HEALTH_BUCKET, key)] = since + timedelta(minutes=5)

    result = verify_fresh_s3(d, s3_client=s3, since=since)
    assert result.produced is True
    assert "S3-verified" in result.detail


def test_verify_fresh_s3_leaves_claim_on_transient_error():
    class _Flaky:
        def head_object(self, **_):
            raise RuntimeError("throttled")

    d = Deliverable(name="req", required=True, produced=True, artifact_key="k.json")
    result = verify_fresh_s3(d, s3_client=_Flaky())
    assert result is d  # unchanged: don't guess on incomplete information


# ── write_health artifact verification integration ──────────────────────────


def test_write_health_downgrades_false_produced_claim():
    key = "predictor/predictions/2026-07-20.json"
    s3 = _FakeS3()  # artifact never actually written
    written = write_health(
        module_name="predictor",
        deliverables=[
            Deliverable(name="predictions", required=True, produced=True, artifact_key=key),
        ],
        run_date="2026-07-20",
        duration_seconds=60.0,
        s3_client=s3,
    )
    assert written["status"] == "failed"
    assert written["deliverables"][0]["produced"] is False


def test_write_health_confirms_true_produced_claim_when_artifact_fresh():
    key = "predictor/predictions/2026-07-20.json"
    s3 = _FakeS3()
    s3.store[(DEFAULT_HEALTH_BUCKET, key)] = b"{}"
    s3.last_modified[(DEFAULT_HEALTH_BUCKET, key)] = datetime.now(timezone.utc)
    written = write_health(
        module_name="predictor",
        deliverables=[
            Deliverable(name="predictions", required=True, produced=True, artifact_key=key),
        ],
        run_date="2026-07-20",
        duration_seconds=60.0,
        s3_client=s3,
    )
    assert written["status"] == "ok"
    assert written["deliverables"][0]["produced"] is True


def test_write_health_untouched_for_deliverables_without_artifact_key():
    """Legacy call sites (no artifact_key) see zero behavior change."""
    s3 = _FakeS3()
    written = write_health(
        module_name="predictor",
        deliverables=[_req(True)],
        run_date="2026-07-20",
        duration_seconds=1.0,
        s3_client=s3,
    )
    assert written["status"] == "ok"
    assert written["deliverables"][0]["produced"] is True
