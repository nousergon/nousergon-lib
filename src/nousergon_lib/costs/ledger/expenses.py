"""The expense collector's document, in the shape the ledger reads from the spend monitor.

The spend monitor copied its provider rows from this document, so the ledger can read it directly:
:func:`provider_snapshot` gives the mapping :func:`.cur.read_current`, :func:`.lines.providers_through`,
:func:`.lines.provider_backfill` and :func:`.trust.reconcile` already take, and nothing downstream changes.

=====================================  ======================================
the monitor's field                    the expense document's field
=====================================  ======================================
``checked_at``                         ``as_of``
``expenses_as_of``                     ``as_of``
``providers[].key``                    ``providers[].key``
``providers[].label``                  ``providers[].label``
``providers[].mtd_usd``                ``providers[].mtd_cost_usd``, when ``status`` is known
``providers[].projected_usd``          ``providers[].projected_month_end_usd``, likewise
``providers[].budget_usd``             ``providers[].budget_usd`` (never read: budgets come from config)
=====================================  ======================================

A row the collector could not read (``status`` ``error``, ``not_configured`` or anything else not
``ok`` or ``fixed``), or one with no cost, keeps its key with an unknown month to date, never zero: the
line is then a gap the page and the health line name. ``fixed`` is a flat fee read from the budgets
file, a known figure, as the collector's own totals count it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast

from nousergon_lib.costs.ledger.lines import num, ts

#: The row states whose cost is a reading: the collector's own ``ok_rows``.
KNOWN = frozenset({"ok", "fixed"})


def provider_row(raw: Mapping[str, object]) -> dict[str, object] | None:
    """One provider row in the monitor's shape, or ``None`` for a row with no key."""
    key = raw.get("key")
    if not isinstance(key, str) or not key:
        return None
    status = raw.get("status")
    mtd = num(raw.get("mtd_cost_usd"))
    known = isinstance(status, str) and status in KNOWN and mtd is not None
    label = raw.get("label")
    return {
        "key": key,
        "label": label if isinstance(label, str) and label else key,
        "mtd_usd": mtd if known else None,
        "projected_usd": num(raw.get("projected_month_end_usd")) if known else None,
        "budget_usd": num(raw.get("budget_usd")),
        "status": status if isinstance(status, str) else None,
    }


def provider_snapshot(document: Mapping[str, object] | None) -> dict[str, object] | None:
    """The expense document as a monitor snapshot, or ``None`` when it is missing or has no provider list.

    ``None`` is what an unreadable monitor gives: the run names the providers as a missing source.
    """
    if document is None:
        return None
    raw_rows = document.get("providers")
    if not isinstance(raw_rows, list):
        return None
    rows = [
        row
        for raw in cast(list[object], raw_rows)
        if isinstance(raw, Mapping) and (row := provider_row(cast(Mapping[str, object], raw))) is not None
    ]
    as_of = document.get("as_of")
    stamp = as_of if isinstance(as_of, str) and ts(as_of) is not None else None
    return {"checked_at": stamp, "expenses_as_of": stamp, "providers": rows}
