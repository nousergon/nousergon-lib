"""Contract test: the v0.66.0 krepis relocation preserves nousergon_lib's
back-compat import surface.

The generic, edge-free primitives moved to the MIT ``krepis`` package. Each
``nousergon_lib.<module>`` is now a re-export shim that rebinds itself to
``krepis.<module>`` via ``sys.modules``, so the *entire* public surface
(private helpers included)
resolves unchanged through the legacy path. This test pins that invariant so
a downstream ``from nousergon_lib.X import ...`` consumer is never silently
broken by the relocation.
"""

import importlib

import pytest

# The modules relocated to krepis in v0.66.0.
RELOCATED = [
    "secrets",
    "trading_calendar",
    "http_retry",
    "ec2_spot",
    "ssm_log_capture",
    "locks",
    "telegram",
    "email_sender",
    "logging",
    "alerts",
    "dates",
    "yfinance_quiet",
]


@pytest.mark.parametrize("mod", RELOCATED)
def test_legacy_path_is_the_krepis_module(mod):
    """``nousergon_lib.<mod>`` resolves to the exact ``krepis.<mod>`` object."""
    legacy = importlib.import_module(f"nousergon_lib.{mod}")
    relocated = importlib.import_module(f"krepis.{mod}")
    assert legacy is relocated, (
        f"nousergon_lib.{mod} must re-export krepis.{mod} (same module object)"
    )


