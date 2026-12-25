"""What the publication rules of the Gitleaks action find, and what they leave alone."""

import re
import tomllib
from pathlib import Path

import pytest

CONFIG = tomllib.loads(
    (Path(__file__).resolve().parents[1] / ".github/actions/gitleaks/publication.toml").read_text(encoding="utf-8")
)
ACCOUNT = "71234567" + "8901"


def _found(line: str) -> set[str]:
    """As gitleaks judges it: a match counts unless an allowlist matches its secret."""
    return {
        rule["id"]
        for rule in CONFIG["rules"]
        for match in re.finditer(rule["regex"], line)
        if not any(
            re.search(allowed, match[rule.get("secretGroup", 0)])
            for allowlist in [*rule.get("allowlists", []),
                              *(one for one in CONFIG["allowlists"] if rule["id"] in one["targetRules"])]
            for allowed in allowlist["regexes"]
        )
    }


@pytest.mark.parametrize(
    ("line", "rule"),
    [
        ("see private-plans#12", "private-reference"),  # gitleaks:allow, invented
        ("https://github.com/nousergon/secret/issues/12", "private-reference"),  # gitleaks:allow, invented
        ("api.github.com/repos/nousergon/secret/pulls/12", "private-reference"),  # gitleaks:allow, invented
        ("see private-plans-I12", "private-tracker-reference"),  # gitleaks:allow, invented
        ("(secret-PR12)", "private-tracker-reference"),  # gitleaks:allow, invented
        (f"arn:aws:iam::{ACCOUNT}:role/x", "aws-account-id"),
        (f'"AWS": "{ACCOUNT}"', "aws-account-id"),
        (f"https://{ACCOUNT}.signin.aws.amazon.com", "aws-account-id"),
        (f"docker pull {ACCOUNT}.dkr.ecr.us-east-1.amazonaws.com/x", "aws-account-id"),
        (f"s3://logs-{ACCOUNT}/x", "aws-account-id"),
        ("host = i-" + "0a1b2c3d4e5f60718", "ec2-instance-id"),
    ],
)
def test_a_private_fact_in_a_public_repository_is_found(line: str, rule: str) -> None:
    assert _found(line) == {rule}


@pytest.mark.parametrize(
    "line",
    ["nousergon-lib#12", "nousergon/krepis#12", "mnemon-I12", "example-repo#12", "issue #12", "queue#12",
     "some-org/their-repo#12", "https://github.com/some-org/their-repo/pull/12", "arn:aws:iam::123456789012:role/x",
     "202612250844", "volume: 134047000000", "00000000-0000-4000-8000-000000000001",
     "0.712345678901", "/runs/1/job/712345678901", "i-0123456789abcdef0"],
)
def test_a_public_reference_and_a_sample_id_are_not(line: str) -> None:
    assert _found(line) == set()
