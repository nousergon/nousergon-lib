"""Local-lmdb integration tests for ``open_preliminary_lib``.

Unlike ``tests/test_arcticdb.py`` (stub-based, no real arcticdb needed),
these exercise a REAL ArcticDB instance backed by a local ``lmdb://`` file
URI (no S3/AWS credentials, no network) — this is the closest thing to a
production round-trip we can validate from a sandbox with no path to the
live ``example-research-bucket`` bucket. ``pytest.importorskip("arcticdb")``
keeps this file a no-op skip (not a failure) on any environment that
doesn't have the ``[arcticdb]`` extra installed, matching the rest of the
suite's precedent for arcticdb-optional tests (see
``nousergon-data/tests/test_prune_delisted_tickers.py``'s
``_real_arctic`` helper, the direct precedent this file follows).
"""

from __future__ import annotations

import pytest

adb = pytest.importorskip("arcticdb")
pd = pytest.importorskip("pandas")

from nousergon_lib import arcticdb as ae_arctic  # noqa: E402


def _local_arctic(tmp_path):
    return adb.Arctic(f"lmdb://{tmp_path}")


def _ohlcv(n=3, start="2026-07-01"):
    idx = pd.date_range(start, periods=n, freq="B", name="date")
    return pd.DataFrame(
        {
            "Open": [100.0 + i for i in range(n)],
            "High": [101.0 + i for i in range(n)],
            "Low": [99.0 + i for i in range(n)],
            "Close": [100.5 + i for i in range(n)],
            "Volume": [1_000_000] * n,
        },
        index=idx,
    )


# ── open_preliminary_lib: physical separation ───────────────────────────────


def test_open_preliminary_lib_is_a_distinct_library_from_universe(tmp_path, monkeypatch):
    """The preliminary library must be a structurally separate ArcticDB
    library from ``universe`` — writing a symbol into one must not make it
    visible from the other. This is the physical-separation guarantee the
    issue asks for ('not just convention')."""
    arctic = _local_arctic(tmp_path)
    monkeypatch.setattr(ae_arctic, "open_arctic", lambda bucket, region=None: arctic)

    prelim_lib = ae_arctic.open_preliminary_lib("any-bucket", create_if_missing=True)
    universe_lib = ae_arctic.open_universe_lib("any-bucket", create_if_missing=True)

    assert prelim_lib.name != universe_lib.name
    assert ae_arctic.PRELIMINARY_LIB != ae_arctic.UNIVERSE_LIB

    prelim_lib.write("AAPL", _ohlcv())
    assert prelim_lib.has_symbol("AAPL")
    assert not universe_lib.has_symbol("AAPL"), (
        "a symbol written to the preliminary library must not leak into "
        "the settled universe library — physical separation, not a flag"
    )


# ── write_correction: versioned correction records ──────────────────────────


# ── bitemporal column constants ──────────────────────────────────────────────


def test_the_stored_bitemporal_column_names_do_not_change():
    """Stored tables and other repositories read these names."""
    assert ae_arctic.SETTLED_COL == "settled"
    assert ae_arctic.AS_OF_COL == "as_of"
    assert ae_arctic.SOURCE_TIER_COL == "source_tier"
    assert ae_arctic.VALID_DATE_COL == "valid_date"
    assert ae_arctic.KNOWLEDGE_TIME_COL == "knowledge_time"


def test_preliminary_lib_name_is_distinct_and_not_in_universe_or_macro():
    assert ae_arctic.PRELIMINARY_LIB not in (ae_arctic.UNIVERSE_LIB, ae_arctic.MACRO_LIB)
