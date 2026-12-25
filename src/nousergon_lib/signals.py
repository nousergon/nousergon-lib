"""Shared signals.json S3 fallback-chain utilities for the Alpha Engine fleet.

Research (Scanner / SignalsEnvelope) writes signals.json only on Saturdays
during the weekly freshness pipeline.  Weekday consumers that need a recent
snapshot must walk a fallback chain: today's dated key → prior weekdays →
``signals/latest.json``.

Before this module existed, the fallback algorithm was independently
duplicated in three repos (predictor, executor, dashboard), each with
slight variations.  This module consolidates the core patterns into one
place — callers compose the generic building blocks to match their own
API shape.

Usage::

    from nousergon_lib.signals import fallback_research_date_keys

    keys = fallback_research_date_keys("2026-07-23")
    for key in keys:
        ...  # read each key until one holds a payload
"""

from __future__ import annotations

from datetime import date as _date
from datetime import timedelta as _td


def fallback_research_date_keys(
    date_str: str,
    max_weekdays: int = 5,
) -> list[str]:
    """Return S3 keys for signals.json in priority order.

    The order matches the Alpha Engine research pipeline's Saturday-only
    write cadence: today's dated snapshot → the most recent *N* prior
    weekdays' dated snapshots → the rolling ``signals/latest.json``
    pointer.

    Weekends (weekday() >= 5) are skipped because research never writes
    on Saturday or Sunday, so there is never anything to find there.

    Parameters
    ----------
    date_str:
        ISO-format date string (e.g. ``"2026-07-23"``) to start the
        chain from.  Typically the trading day the caller is processing.
    max_weekdays:
        How many prior weekdays to include.  5 (the default) covers
        Monday–Friday of a standard week, so a Monday run sees the prior
        Saturday's snapshot after skipping Saturday+Sunday.

    Returns
    -------
    list[str]
        At least one entry (the ``signals/latest.json`` sentinel is
        always appended).  On a malformed *date_str* an empty prefix is
        returned with just the sentinel, so callers always have
        something to try.
    """
    keys: list[str] = []
    try:
        start = _date.fromisoformat(date_str)
        for days_back in range(max_weekdays + 1):
            candidate = start - _td(days=days_back)
            if candidate.weekday() >= 5:
                continue
            keys.append(f"signals/{candidate.isoformat()}/signals.json")
    except (ValueError, TypeError):
        pass
    keys.append("signals/latest.json")
    return keys
