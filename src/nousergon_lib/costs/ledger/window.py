"""The hourly Postgres write window: the first five minutes of each UTC hour.

Writers to the shared router database batch their rows and write them only inside this window, so
the serverless database wakes once an hour instead of on every run. Ported unchanged from the ops
``router_write_window`` module, which every writer to that database uses.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

WRITE_INTERVAL_SECONDS = 3600
WRITE_PHASE_SECONDS = 0
WRITE_WINDOW_SECONDS = 5 * 60


def write_window(now: datetime) -> datetime | None:
    """The window's start while ``now`` is inside it, else ``None``. ``now`` must be aware."""
    if now.tzinfo is None:
        raise ValueError("write_window needs an aware time")
    utc = now.astimezone(timezone.utc)
    elapsed = (utc.timestamp() - WRITE_PHASE_SECONDS) % WRITE_INTERVAL_SECONDS
    return utc - timedelta(seconds=elapsed) if elapsed < WRITE_WINDOW_SECONDS else None
