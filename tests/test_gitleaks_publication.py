"""What the publication rules of the Gitleaks action find, and what they leave alone."""

import re
import tomllib
from pathlib import Path

import pytest

RULES = tomllib.loads(
    (Path(__file__).resolve().parents[1] / ".github/actions/gitleaks/publication.toml").read_text(encoding="utf-8")
)["rules"]


def _found(line: str) -> set[str]:
    """As gitleaks judges it: a match counts unless an allowlist matches its secret."""
    return {
        rule["id"]
        for rule in RULES
        for match in re.finditer(rule["regex"], line)
        if not any(
            re.search(allowed, match[rule.get("secretGroup", 0)])
            for allowlist in rule.get("allowlists", [])
            for allowed in allowlist["regexes"]
        )
    }


@pytest.mark.parametrize(
    ("line", "rule"),
    [
        ("see private-plans-I12", "private-reference"),
        ("https://github.com/nousergon/secret/issues/12", "private-reference"),
        ("arn:aws:iam::" + "71234567" + "8901:role/x", "aws-account-id"),
        ("host = i-" + "0a1b2c3d4e5f60718", "ec2-instance-id"),
    ],
)
def test_a_private_fact_in_a_public_repository_is_found(line: str, rule: str) -> None:
    assert _found(line) == {rule}


@pytest.mark.parametrize(
    "line",
    ["nousergon-lib#12", "nousergon/krepis#12", "example-repo#12", "issue #12", "queue#12",
     "arn:aws:iam::123456789012:role/x", "i-0123456789abcdef0"],
)
def test_a_public_reference_and_a_sample_id_are_not(line: str) -> None:
    assert _found(line) == set()
