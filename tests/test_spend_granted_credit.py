"""The router's cumulative spend export and the one condition that pages for a grant."""

from __future__ import annotations

import gzip
import json
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from nousergon_lib.spend import monitor
from nousergon_lib.spend.balance import read_granted_credit, state_granted_credit
from nousergon_lib.spend.models import Document, GrantedCreditSource, SpendConfig, SpendError
from nousergon_lib.spend.store import DocumentStore
from tests import test_spend
from tests.test_spend import CONFIG, HOUR, NOW, World

world = test_spend.world

GRANT = GrantedCreditSource(
    meter="granted_credit", line="chat", label="Chat credit", amount_usd=100.0, granted_at=NOW - 5 * timedelta(days=1),
    provider_match="example/", router_export="s3://example-bucket/router/",
)
KEY = "router/router-spend-20311214T150000Z.json.gz"


def call(amount: float, at: datetime = NOW) -> dict[str, object]:
    return {"status": "success", "model_served": "route/example/chat", "spend_usd": amount, "started_at": at.isoformat()}


def export(*records: object, at: datetime = NOW, **fields: object) -> bytes:
    return gzip.compress(json.dumps({"exported_at": at.isoformat(), "spend_records": records, **fields}).encode())


def read(body: bytes, source: GrantedCreditSource = GRANT):
    row = read_granted_credit(source, NOW, lambda _: [(KEY, NOW)], lambda _: body)
    return row, state_granted_credit(source, row, NOW)


def test_only_successful_provider_calls_since_the_grant_count_and_only_recent_spend_sets_the_pace():
    row, check = read(export(
        call(30), call(20, GRANT.granted_at), call(40, GRANT.granted_at - HOUR), call(0),
        {"status": "failure"}, {"status": "success", "model_served": None},
        {**call(99), "model_served": "other/chat"},
    ))
    assert (row.granted_usd, row.spent_usd, row.left_usd, row.used_percent) == (100, 50, 50, 50)
    assert check.state == "ok" and not check.pages and "5.0 days" in check.detail


def test_empty_history_leaves_the_whole_grant():
    row, check = read(export())
    assert (row.spent_usd, row.left_usd, check.state, check.pages) == (0, 100, "ok", False)


@pytest.mark.parametrize(("grant", "spent"), [(100, 100), (100, 100.5), (15.01, 16.01)])
def test_exhaustion_through_exactly_one_dollar_over_never_pages(grant: float, spent: float):
    row, check = read(export(call(spent)), GRANT.model_copy(update={"amount_usd": grant}))
    assert row.left_usd == 0 and check.state == "ok" and not check.pages
    assert "used up; the model is passed over" in check.detail


def test_only_unexpired_card_charges_above_a_dollar_page():
    body = export(call(102))
    _, check = read(body)
    assert check.state == "attention" and check.pages and "$2.00 beyond the credit, charged to the card" in check.detail
    _, expired = read(body, GRANT.model_copy(update={"expires_at": NOW - HOUR}))
    assert expired.state == "ok" and not expired.pages and "expired" in expired.detail


def test_small_charges_are_not_rounded_out_of_the_pace_or_the_overage():
    row, check = read(export(call(101, GRANT.granted_at), call(0.0000004)))
    assert row.pace_usd_per_day > 0 and check.pages and "nothing spent" not in check.detail


@pytest.mark.parametrize("field", ["status", "model_served", "spend_usd", "started_at"])
def test_a_missing_call_field_cannot_hide_a_card_charge(field: str):
    record = call(102)
    del record[field]
    assert read(export(record))[1].state == "unknown"


@pytest.mark.parametrize("record", [
    None, [], {**call(102), "status": "private"}, {**call(102), "model_served": 1},
    call(-1), call(True), call("private"), call(float("inf")), call(102, NOW + HOUR),
    {**call(102), "started_at": "private"}, {**call(102), "started_at": "2031-12-14T15:00:00+00:60"},
])
def test_a_bad_record_beside_a_good_one_cannot_publish_a_partial_total(record: object):
    row, check = read(export(call(10), record))
    assert row.spent_usd is None and check.state == "unknown" and "private" not in check.detail


@pytest.mark.parametrize("body", [
    b"private", gzip.compress(b"{}"), export(call(102), at=NOW - HOUR), export(at=NOW - 49 * HOUR), export(at=NOW + timedelta(seconds=1)),
    gzip.compress(gzip.decompress(export(call(102)))[:-1] + b',"spend_records":[]}'),
    gzip.compress(gzip.decompress(export(call(102))).replace(b'"spend_usd": 102', b'"spend_usd":102,"spend_usd":0')),
])
def test_stale_future_unreadable_or_duplicate_fields_never_report_healthy_credit(body: bytes):
    row, check = read(body)
    assert row.exported_at is None and check.state == "unknown" and "private" not in check.detail


def test_fresh_export_before_a_new_grant_is_unknown():
    source = GRANT.model_copy(update={"granted_at": NOW - HOUR})
    row, check = read(export(at=NOW - 2 * HOUR), source)
    assert check.state == "unknown" and row.spent_usd is None


def test_newest_publication_covering_the_grant_wins_over_partial_and_lexically_later_exports():
    old = KEY.replace("150000", "150001")
    partial = "router/router-spend-partial.json.gz"
    objects = [(old, NOW - 2 * HOUR), (KEY, NOW - HOUR), (partial, NOW)]
    files = {
        old: export(at=NOW - 2 * HOUR),
        KEY: export(call(102, NOW - HOUR), at=NOW - HOUR),
        partial: export(coverage_start=(NOW - HOUR).isoformat()),
    }
    row = read_granted_credit(GRANT, NOW, lambda _: objects, lambda uri: files[uri.removeprefix("s3://example-bucket/")])
    assert row.spent_usd == 102 and row.exported_at == NOW - HOUR


def test_exports_published_in_the_same_second_are_ordered_by_export_time():
    old = KEY.replace("150000", "140000")
    files = {old: export(at=NOW - HOUR), KEY: export(call(102))}
    row = read_granted_credit(
        GRANT, NOW, lambda _: [(old, NOW), (KEY, NOW)], lambda uri: files[uri.removeprefix("s3://example-bucket/")]
    )
    assert row.spent_usd == 102


def test_new_calls_cannot_mask_the_loss_of_earlier_charges():
    before, _ = read(export(call(50, NOW - HOUR), at=NOW - HOUR))
    row = read_granted_credit(GRANT, NOW, lambda _: [(KEY, NOW)], lambda _: export(call(60)), before)
    assert row.status == "error" and row.spent_usd == 50


def test_unreadable_stale_or_incomplete_export_keeps_last_good_figures_on_disk(world: World):
    world.config = SpendConfig.model_validate({**CONFIG, "balances": [GRANT]})
    world.bill(NOW)

    def run(body: bytes):
        world.s3.put_object(Bucket="example-bucket", Key=KEY, Body=body)
        store = DocumentStore(world.config, world.s3)
        measured, _ = monitor.measure(world.config, store, NOW, "run", lambda name: f"value-of-{name}", publish=True)
        return Document.model_validate_json(world.raw()).balances[0], next(m for m in measured if m.key == "balance:chat")

    good, check = run(export(call(102)))
    assert check.pages
    for bad in (b"private", export(at=NOW - 49 * HOUR), export(at=GRANT.granted_at - HOUR), export()):
        row, check = run(bad)
        assert check.state == "unknown" and row.status == "error" and row.error
        assert row.model_copy(update={"status": "ok", "error": None}) == good
    assert run(export(call(102)))[0] == good


def test_truncated_listing_without_a_token_cannot_pass_off_an_old_export_as_newest(world: World):
    page = {"Contents": [{"Key": KEY, "LastModified": NOW}], "IsTruncated": True}
    with patch.object(world.s3, "list_objects_v2", return_value=page), pytest.raises(SpendError):
        DocumentStore(world.config, world.s3).list_objects(GRANT.router_export)
