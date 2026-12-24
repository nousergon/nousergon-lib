"""Shared test fixtures for ``nousergon_lib``.

``publish`` (``alerts.py``) gained a ``PYTEST_CURRENT_TEST`` guard that
short-circuits real SNS / Telegram fan-out from inside any test process
(the cross-repo chokepoint, L4566). This lib's OWN alert tests, however,
deliberately exercise the real fan-out logic against mocked boto3 /
Telegram transports — so they must opt back in via the
``ALPHA_ENGINE_ALLOW_TEST_ALERTS`` escape hatch. Enable it for the whole
lib suite here; the one test that verifies the guard itself unsets it.
"""
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _allow_real_alert_fanout_under_mocked_transports(monkeypatch):
    monkeypatch.setenv("ALPHA_ENGINE_ALLOW_TEST_ALERTS", "1")
    yield


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A throwaway local Postgres: the write rule is SQL, so only a real server can test it."""
    found = sorted(Path("/usr/lib/postgresql").glob("*/bin/pg_ctl")) or [Path(shutil.which("pg_ctl") or "")]
    if not found[-1].is_file():
        assert not os.environ.get("CI"), "CI must run the Postgres tests"
        pytest.skip("no local Postgres")
    root = tmp_path_factory.mktemp("pg")
    ctl = [str(found[-1]), "-D", str(root / "data"), "-w", "-s"]
    subprocess.run([*ctl, "initdb", "-o", "-A trust -U test"], check=True)
    subprocess.run([*ctl, "-l", str(root / "log"), "-o", f"-k {root} -c listen_addresses=''", "start"], check=True)
    yield f"host={root} user=test dbname=postgres"
    subprocess.run([*ctl, "-m", "immediate", "stop"], check=True)
