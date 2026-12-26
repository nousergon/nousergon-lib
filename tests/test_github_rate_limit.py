"""Tests for the GitHub API rate-limit check."""

import json
import logging

import requests

from nousergon_lib.github_rate_limit import (
    DEFAULT_THRESHOLD_FRACTION,
    build_outcomes,
    evaluate_payload,
    fetch_rate_limit,
    measure,
    outcome_log_record,
)


def test_a_token_below_ten_percent_is_attention():
    """A token at or below 10% of its limit must go red, not stay ok."""
    assert DEFAULT_THRESHOLD_FRACTION == 0.10
    below = {"resources": {"core": {"limit": 100, "remaining": 9}}}
    at = {"resources": {"core": {"limit": 100, "remaining": 10}}}
    above = {"resources": {"core": {"limit": 100, "remaining": 11}}}
    assert evaluate_payload(below)[0].state == "attention"
    assert evaluate_payload(at)[0].state == "attention"
    assert evaluate_payload(above)[0].state == "ok"

    outcomes = build_outcomes(
        ["GH_TOKEN"],
        environ={"GH_TOKEN": "a-token"},
        fetcher=lambda _token: below,
    )
    assert outcomes[0].state == "attention"


def test_an_unreadable_rate_limit_is_unknown_not_ok():
    """A failed read, missing field or missing resources is unknown, never ok."""

    def unreachable(_token):
        raise requests.ConnectionError("the real service cannot be reached")

    failed = build_outcomes(
        ["GH_TOKEN"],
        environ={"GH_TOKEN": "a-token"},
        fetcher=unreachable,
    )
    assert failed[0].state == "unknown"
    assert failed[0].state != "ok"

    missing_field = build_outcomes(
        ["GH_TOKEN"],
        environ={"GH_TOKEN": "a-token"},
        fetcher=lambda _token: {"resources": {"core": {"limit": 5000}}},
    )
    assert missing_field[0].state == "unknown"

    missing_resources = build_outcomes(
        ["GH_TOKEN"],
        environ={"GH_TOKEN": "a-token"},
        fetcher=lambda _token: {},
    )
    assert missing_resources[0].state == "unknown"


def test_the_token_value_never_appears_in_the_record(caplog):
    """A token value must never reach a measurement, log line or error detail."""
    secret = "ghp_REALSECRETVALUE1234567890"
    payload = {"resources": {"core": {"limit": 60, "remaining": 2}}}

    def fetcher(token):
        assert token == secret
        return payload

    with caplog.at_level(logging.INFO, logger="nousergon_lib.github_rate_limit"):
        measurements = list(
            measure(
                ["GH_TOKEN_A"],
                threshold_fraction=DEFAULT_THRESHOLD_FRACTION,
                environ={"GH_TOKEN_A": secret},
                fetcher=fetcher,
                run_id="run-42",
            )
        )

    assert len(measurements) == 1
    assert measurements[0].key == "GH_TOKEN_A"
    assert secret not in repr(measurements[0])
    assert secret not in caplog.text
    assert "GH_TOKEN_A" in caplog.text
    assert "run-42" in caplog.text
    assert "attention" in caplog.text

    record = outcome_log_record("run-42", build_outcomes(
        ["GH_TOKEN_A"],
        environ={"GH_TOKEN_A": secret},
        fetcher=fetcher,
    )[0])
    assert secret not in json.dumps(record, sort_keys=True)
    assert record["run_id"] == "run-42"
    assert record["outcome"] == "attention"


def test_a_failed_fetch_does_not_leak_the_exception_message():
    """Raw exception text must not reach the outcome detail."""
    def broken(_token):
        raise RuntimeError("bearer ghp_REALSECRETVALUE1234567890 was rejected")

    outcomes = build_outcomes(
        ["GH_TOKEN"],
        environ={"GH_TOKEN": "ghp_REALSECRETVALUE1234567890"},
        fetcher=broken,
    )
    assert outcomes[0].state == "unknown"
    assert "ghp_REALSECRETVALUE1234567890" not in outcomes[0].detail
    assert "RuntimeError" in outcomes[0].detail


def test_fetch_uses_the_rate_limit_endpoint_without_logging_the_token():
    """fetch_rate_limit sends the token only in the Authorization header."""
    seen = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"resources": {"core": {"limit": 5000, "remaining": 5000}}}

    class FakeSession:
        def get(self, url, *, headers, timeout):
            seen["url"] = url
            seen["headers"] = headers
            seen["timeout"] = timeout
            return FakeResponse()

    payload = fetch_rate_limit("ghp_REALSECRETVALUE1234567890", session=FakeSession())
    assert seen["url"] == "https://api.github.com/rate_limit"
    assert seen["headers"]["Authorization"] == "Bearer ghp_REALSECRETVALUE1234567890"
    assert payload["resources"]["core"]["remaining"] == 5000
