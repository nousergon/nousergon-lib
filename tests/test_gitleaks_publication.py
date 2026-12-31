"""What the publication rules of the Gitleaks action find, and what they leave alone."""

import itertools
import re
import tomllib
from pathlib import Path

import pytest

CONFIG = tomllib.loads(
    (Path(__file__).resolve().parents[1] / "src/nousergon_lib/publication.toml").read_text(encoding="utf-8")
)
ACCOUNT = "71234567" + "8901"


def _found(line: str) -> set[str]:
    """As gitleaks judges it: a match counts unless an allowlist matches its secret, the first group that took part."""
    return {
        rule["id"]
        for rule in CONFIG["rules"]
        for match in re.finditer(rule["regex"], line)
        if not any(
            re.search(allowed, next(filter(None, match.groups()), match[0]))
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
        ("listens on 172.31" + ".9.14.", "private-address"),
        ("http://10" + ".4.7.21:8080/", "private-address"),
        ("moved from U" + "7654321 today", "account-number"),
        ("U1111111 U" + "7654321", "account-number"),
        ("account: 7654" + "-1111", "account-number"),
        ("account: 7654" + "-0001", "account-number"),
        ("10.0.0.1 10" + ".4.7.21", "private-address"),
        (f"111111111111 {ACCOUNT}", "aws-account-id"),
        ("$" + "474before", "money-amount"),
        ("from $5,000 to $" + "4,741", "money-amount"),
        ('"account_id": "' + '76543210"', "account-number"),
        ("Account number: X" + "76543210", "account-number"),
        ("ib_account=" + "7654-3210", "account-number"),
        ("the interest was $" + "474.19 in May", "money-amount"),
        ("fee: 12" + ",345 SEK", "money-amount-before-its-currency"),
        ("cash,USD " + "1500.25", "money-amount"),
        ("about $" + "474- a month", "money-amount"),
        ("about $50-" + "474- a month", "money-amount"),
        ("about 474" + "- USD a month", "money-amount-before-its-currency"),
        ("about 50-474" + "- USD a month", "money-amount-before-its-currency"),
    ],
)
def test_a_private_fact_in_a_public_repository_is_found(line: str, rule: str) -> None:
    assert _found(line) == {rule}


@pytest.mark.parametrize(
    "line",
    ["nousergon-lib#12", "nousergon/krepis#12", "mnemon-I12", "example-repo#12", "issue #12", "queue#12",
     "some-org/their-repo#12", "https://github.com/some-org/their-repo/pull/12", "arn:aws:iam::123456789012:role/x",
     "210987654321", "987654321098", "111122223333", "444455556666", "777788889999",
     "202612250844", "volume: 134047000000", "00000000-0000-4000-8000-000000000001",
     "0.712345678901", "/runs/1/job/712345678901", "i-0123456789abcdef0",
     "http://10.0.0.5:80", "172.16.0.0/12", "192.0.2.7", "172.32.4.7", "version 3.10.4.7.1", "10.4.7", "10.5", "about 10.4.7.2.1",
     # Invented accounts, and long numbers that are something else
     "U1234567", "account: 12345678", "ACCOUNT=000000000", "memory: 104857600", "CIK 1067983", "accounts for 2027",
     # Invented and small amounts, a company's size, and a variable
     "$5,000", "$100.00 a month", "$50-100", "on 2026-12-28 USD 5,000", "account 2026-12-28", "account 1234-56", "1,000 USD", "$19 a month", "a market value of $250B", "$187.5M", "$3.25bn", "echo $HOME", "run $1abc",
     "$1-$2-$3", "about $50- a month", "about 50- USD a month",
     "width: 640", "SPY closed on 2026-12-24"],
)
def test_a_public_reference_and_a_sample_id_are_not(line: str) -> None:
    assert _found(line) == set()


NUMBERS = {
    "aws-account-id": (["123456789012", "111111111111"], [ACCOUNT]),
    "ec2-instance-id": (["i-0123456789abcdef0"], ["i-" + "0a1b2c3d4e5f60718"]),
    "account-number": (["U1234567", "DU0000001"], ["U" + "7654321", "DU" + "7654321", "account: 1111111" + "-7654", "account 7654" + "-321-0"]),
    "private-address": (["10.0.0.1", "172.16.0.0"], ["10" + ".4.7.21", "192.168" + ".40.7"]),
}


@pytest.mark.parametrize("joint", [" ", "_", ";", "|", ", ", "=", "\t"])
@pytest.mark.parametrize("rule", NUMBERS)
def test_an_allowed_value_never_hides_the_private_one_beside_it(rule: str, joint: str) -> None:
    for sample in NUMBERS[rule][0]:
        for private in NUMBERS[rule][1]:
            assert rule in _found(f"x {sample}{joint}{private}"), (sample, private)
            assert rule in _found(f"x {private}{joint}{sample}"), (private, sample)


def _written(amount: str) -> list[str]:
    return [f"${amount}", f"$ {amount}", *(way for code in ("USD", "SEK") for way in (
        f"{code}{amount}", f"{code} {amount}", f"{amount}{code}", f"{amount} {code}"))]


def test_an_allowed_amount_never_hides_a_private_one_however_both_are_written() -> None:
    private = ["474" + ".19", "100" + ",471.19", "1.234" + ",56", "100" + "-471"]
    for one, other, joint in itertools.product(["5,000", "19.50", "50-100"], private, [" ", "_", ";", ", ", "", "|", "="]):
        for sample, amount in itertools.product(_written(one), _written(other)):
            for line in (sample + joint + amount, amount + joint + sample):
                assert any(rule.startswith("money-amount") for rule in _found(line)), line
