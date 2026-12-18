"""Contract tests for the console ruling recogniser."""

from __future__ import annotations

import pytest

from nousergon_lib.gates import console_ruling as cr

RULING = "**Operator decision 2037-07-28: gate ruled OFF** — it can never clear."


@pytest.mark.parametrize(
    "body",
    [
        RULING,
        "**Operator decision 2037-07-17 (via triage session): close**",
        "**operator DECISION 2037-07-17: case-insensitive**",
        "Context first.\n\n" + RULING,
    ],
)
def test_a_console_ruling_is_recognised(body):
    assert cr.is_console_ruling_body(body)


def test_a_quoted_ruling_is_not_a_ruling_so_echoes_cannot_nest():
    echo = "Ruling violation: the gate was re-applied over\n> " + RULING
    assert not cr.is_console_ruling_body(echo)
    assert not cr.is_console_ruling_body("   > " + RULING)


@pytest.mark.parametrize(
    "body",
    [
        "",
        "no ruling here at all",
        # prose naming the phrase is not a ruling: the match needs the bold form and a date
        "an Operator decision 2037-07-28: in prose",
        "**Operator decision pending: later**",
        # bounded to one line: a colon on the next line does not complete a match
        "**Operator decision 2037-07-28 with no colon\nthen: something",
    ],
)
def test_prose_mentioning_a_ruling_is_not_a_ruling(body):
    assert not cr.is_console_ruling_body(body)


def test_a_none_body_reads_as_no_ruling_instead_of_raising():
    assert not cr.is_console_ruling_body(None)  # pyright: ignore[reportArgumentType]


def test_gate_retired_is_a_marker_not_a_gate():
    assert not cr.GATE_RETIRED_LABEL.startswith("gate:")
    assert cr.GATE_RETIRED_MARKER.startswith("<!--")
    assert cr.RULING_OVERRIDE_MARKER.startswith("<!--")
