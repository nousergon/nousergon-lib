"""Contract tests for the legacy gating-comment Ask classifier."""

from __future__ import annotations

import pytest

from nousergon_lib.gates import gate_comment_ask_contract as legacy
from nousergon_lib.gates.gate_comment_ask_contract import AskStatus

COMPLETE_ASK = "**Ask:** Ship option A or B?\n**Options:** A) do the robust thing (recommended) B) do the cheap thing"
NO_RECOMMENDED_ASK = "**Ask:** Ship option A or B?\n**Options:** A) do the robust thing B) do the cheap thing"
ASK_NO_OPTIONS = "**Ask:** Ship option A or B?\nno options block follows."
PLAIN_COMMENT = "just a status update, nothing decision-shaped here"


@pytest.mark.parametrize(
    "comments, status",
    [
        ([COMPLETE_ASK], AskStatus.COMPLETE),
        ([NO_RECOMMENDED_ASK], AskStatus.NO_RECOMMENDED),
        ([ASK_NO_OPTIONS], AskStatus.NO_OPTIONS),
        ([PLAIN_COMMENT], AskStatus.NO_ASK),
        ([], AskStatus.NO_ASK),
    ],
)
def test_classify_ask_block(comments, status):
    assert legacy.classify_ask_block(comments) == status


def test_the_newest_ask_wins_so_a_fixed_ask_clears_an_older_incomplete_one():
    assert legacy.classify_ask_block([NO_RECOMMENDED_ASK, COMPLETE_ASK, PLAIN_COMMENT]) == (AskStatus.COMPLETE)
    assert legacy.classify_ask_block([COMPLETE_ASK, NO_RECOMMENDED_ASK]) == (AskStatus.NO_RECOMMENDED)


def test_an_ask_older_than_the_comment_tail_is_not_read():
    comments = [COMPLETE_ASK, *([PLAIN_COMMENT] * 10)]
    assert legacy.classify_ask_block(comments) == AskStatus.NO_ASK
    assert legacy.classify_ask_block(comments[1:] + [COMPLETE_ASK]) == AskStatus.COMPLETE


def test_recommended_outside_the_options_block_does_not_count():
    body = "**Ask:** pick (recommended)\n**Options:** A) one B) two\n**Note:** (recommended)"
    assert legacy.classify_ask_block([body]) == AskStatus.NO_RECOMMENDED


def test_a_none_comment_body_is_skipped_instead_of_raising():
    assert legacy.newest_ask_comment([None, COMPLETE_ASK, None]) == COMPLETE_ASK  # pyright: ignore[reportArgumentType]


def test_status_renders_as_its_bare_value_on_every_supported_python():
    assert str(AskStatus.NO_OPTIONS) == "no_options"
    assert f"{AskStatus.COMPLETE}" == "complete"
    assert AskStatus.NO_ASK == "no_ask"
