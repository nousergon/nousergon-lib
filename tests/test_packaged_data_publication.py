"""Packaged data files carry no cloud account id or account-scoped ARN.

nousergon-lib is a public PyPI package. A data file under the package ships in
every wheel, so an account id in one is published (operating core rule 10). The
environment registry shipped that way until it moved to the operator's private
configuration; this test is the alarm that would have caught it. Code files are
held by scripts/hardcoded_env_refs.py; this covers the data files it does not.
"""

from __future__ import annotations

import re
from pathlib import Path

import nousergon_lib

PACKAGE = Path(nousergon_lib.__file__).resolve().parent

PATTERNS = {
    "cloud account id": re.compile(r"(?<![\d.])\d{12}(?![\d.])"),
    "account-scoped ARN": re.compile(r"arn:aws[a-z-]*:[a-z0-9-]*:[a-z0-9-]*:\d{12}:"),
}

#: Shrink-only: data files that still carry one, each to move to private config.
#: The test fails when a listed file comes clean, so the entry is removed with the fix.
KNOWN = frozenset({"transparency_inventory.yaml"})


def _data_files() -> list[Path]:
    return [
        p
        for p in PACKAGE.rglob("*")
        if p.is_file() and p.suffix not in {".py", ".pyc", ".pyi"} and "__pycache__" not in p.parts
    ]


def _findings(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return []
    return [name for name, rx in PATTERNS.items() if rx.search(text)]


def test_packaged_data_publishes_no_account_id_or_arn() -> None:
    found = {str(p.relative_to(PACKAGE)): f for p in _data_files() if (f := _findings(p))}
    new = {path: f for path, f in found.items() if path not in KNOWN}
    assert not new, f"packaged data files publish private deployment facts (read them from config): {new}"
    assert KNOWN <= set(found), f"remove fixed entries from KNOWN: {sorted(KNOWN - set(found))}"
