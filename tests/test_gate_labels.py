"""Contract tests for the gate label grammar."""

from __future__ import annotations

from datetime import date

import pytest

from nousergon_lib.gates import labels as gl


@pytest.mark.parametrize(
    "label, family, qualifier",
    [
        ("gate:weekly-sf:2037-07-25", "gate:weekly-sf", "2037-07-25"),
        ("gate:preopen-sf:2037-07-28", "gate:preopen-sf", "2037-07-28"),
        ("gate:postclose-sf:2037-07-28", "gate:postclose-sf", "2037-07-28"),
        ("gate:date:2037-08-01", "gate:date", "2037-08-01"),
        ("gate:milestone:release-1", "gate:milestone", "release-1"),
        ("gate:weekly-sf", "gate:weekly-sf", None),
        ("gate:dependency", "gate:dependency", None),
        ("gate:decision", "gate:decision", None),
        # non-gate labels round-trip untouched so callers can pass mixed sets
        ("source:groom", "source:groom", None),
        ("gate-due", "gate-due", None),
        ("canary:replay", "canary:replay", None),
    ],
)
def test_parse_gate_label(label, family, qualifier):
    assert gl.parse_gate_label(label) == (family, qualifier)


def test_gate_due_is_not_a_gate_label():
    assert not gl.is_gate_label("gate-due")
    assert gl.gate_families({"gate-due"}) == set()


def test_trailing_colon_is_not_a_qualifier():
    assert gl.parse_gate_label("gate:weekly-sf:") == ("gate:weekly-sf:", None)


@pytest.mark.parametrize(
    "label, expected",
    [
        ("gate:weekly-sf:2037-07-25", date(2037, 7, 25)),
        ("gate:weekly-sf", None),
        ("gate:milestone:release-1", None),
        ("gate:weekly-sf:2037-13-99", None),  # not a real calendar date
        ("gate:weekly-sf:37-07-25", None),  # wrong shape
    ],
)
def test_gate_date(label, expected):
    assert gl.gate_date(label) == expected


@pytest.mark.parametrize(
    "today, expected",
    [
        (date(2037, 7, 27), date(2037, 8, 1)),  # Monday    -> that Saturday
        (date(2037, 7, 24), date(2037, 7, 25)),  # Friday    -> tomorrow
        (date(2037, 7, 25), date(2037, 8, 1)),  # Saturday  -> NEXT Saturday
        (date(2037, 7, 26), date(2037, 8, 1)),  # Sunday    -> that Saturday
    ],
)
def test_next_saturday(today, expected):
    assert gl.next_saturday(today) == expected


@pytest.mark.parametrize(
    "today, expected",
    [
        (date(2037, 7, 27), date(2037, 7, 27)),  # Monday   -> same day
        (date(2037, 7, 24), date(2037, 7, 27)),  # Friday   -> Monday
        (date(2037, 7, 25), date(2037, 7, 27)),  # Saturday -> Monday
        (date(2037, 7, 26), date(2037, 7, 27)),  # Sunday   -> Monday
    ],
)
def test_next_trading_day(today, expected):
    assert gl.next_trading_day(today) == expected


def test_sf_gate_label_emits_date_bound_form():
    assert gl.sf_gate_label("gate:weekly-sf", date(2037, 7, 27)) == "gate:weekly-sf:2037-08-01"
    assert gl.sf_gate_label("gate:preopen-sf", date(2037, 7, 24)) == "gate:preopen-sf:2037-07-27"


def test_sf_gate_label_rejects_non_sf_family():
    with pytest.raises(ValueError):
        gl.sf_gate_label("gate:dependency")


def test_family_matching_ignores_qualifiers_and_filters_mixed_labels():
    qualified = "gate:weekly-sf:2037-07-25"
    mixed = [qualified, "gate:weekly-sf", "gate:dependency", "gate-due", "source:groom"]
    assert gl.gate_family(qualified) == "gate:weekly-sf"
    assert gl.match_family(qualified, gl.SF_GATE_FAMILIES)
    assert not gl.match_family("gate:dependency", gl.SF_GATE_FAMILIES)
    assert gl.gate_families(mixed) == {"gate:weekly-sf", "gate:dependency"}


def test_qualifier_keeps_additional_colons():
    assert gl.gate_qualifier("gate:milestone:release:1") == "release:1"


def test_next_trading_day_keeps_weekday_holiday():
    assert gl.next_trading_day(date(2030, 1, 1)) == date(2030, 1, 1)
