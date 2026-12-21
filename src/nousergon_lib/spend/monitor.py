"""Read every line, grade it, alert on a change, and write the document.

``python -m nousergon_lib.spend.monitor --config FILE`` runs once; a timer repeats it. Exit status
is 1 when the document was not written or an alert was not delivered. A line that cannot be read is
not a failed run: its row says ``error`` and it has its own alert.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from uuid import uuid4

from krepis import alerts
from krepis.agent_slot.secret_files import ssm_secret
from krepis.aws_region import resolve_region

from nousergon_lib.spend.grade import grade
from nousergon_lib.spend.meters import Secret, read
from nousergon_lib.spend.models import Document, MeteredSource, Row, SpendConfig
from nousergon_lib.spend.publish import DocumentStore
from nousergon_lib.yaml_strict import safe_load_unique

OVER = "spend-over"
UNKNOWN = "spend-meter-unknown"
ACTIONS = {
    OVER: "stop or slow the line's callers, or raise its budget in the spend config",
    UNKNOWN: "fix the line's API key or meter; until then its spend is unknown",
}
IMPACT = {
    OVER: "the month's budget for these lines is spent or will be",
    UNKNOWN: "nothing can say whether these lines are over budget, so work metered by them stops",
}


def _log(step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": "spend-monitor", "step": step, "run_id": run_id, **fields}), flush=True)


def conditions(config: SpendConfig, rows: Iterable[Row], already_open: Iterable[str], now: datetime) -> set[str]:
    """Every alert condition true now, as ``<class>:<line>[:<verdict>]``. An unreadable line keeps
    its open spend-over condition: not knowing is not a recovery."""
    grace = {s.line: timedelta(hours=s.page_after_hours) for s in config.sources if isinstance(s, MeteredSource)}
    found: set[str] = set()
    for row in rows:
        if row.verdict in ("over now", "going over"):
            found.add(f"{OVER}:{row.key}:{row.verdict}")
        if row.unknown_since is not None:
            found.update(key for key in already_open if key.startswith(f"{OVER}:{row.key}:"))
            if now - row.unknown_since >= grace[row.key]:
                found.add(f"{UNKNOWN}:{row.key}")
    return found


def _describe(row: Row) -> str:
    if row.unknown_since is not None:
        return f"{row.label}: no reading since {row.unknown_since:%Y-%m-%d %H:%M} UTC ({row.error})"
    projected = "" if row.projected_month_end_usd is None else f", forecast ${row.projected_month_end_usd:,.2f}"
    return f"{row.label}: {row.verdict}, ${row.mtd_cost_usd:,.2f} of ${row.budget_usd:,.2f}{projected}"


def send_alerts(rows: Sequence[Row], already_open: Sequence[str], current: set[str], run_id: str) -> list[str]:
    """Page once per class when a line joins it, naming every line in it; clear when it empties.
    Returns the conditions now open. A failed send leaves its class as it was, so the next run retries."""
    still_open: list[str] = []
    for kind in (OVER, UNKNOWN):
        before = {key for key in already_open if key.startswith(f"{kind}:")}
        after = {key for key in current if key.startswith(f"{kind}:")}
        lines = {key.split(":")[1] for key in after}
        try:
            if after - before:
                alerts.publish(
                    f"{kind}: " + "; ".join(_describe(row) for row in rows if row.key in lines),
                    severity="error",
                    source="spend-monitor",
                    identity_key=kind,
                    impact=IMPACT[kind],
                    auto_fix="none; the monitor reads again next run",
                    action=ACTIONS[kind],
                )
                _log("alert", run_id, condition=kind, lines=sorted(lines))
            elif before and not after:
                alerts.publish_clear(f"{kind}: no line is affected", identity_key=kind, source="spend-monitor")
                _log("clear", run_id, condition=kind)
            still_open += sorted(after)
        except Exception as exc:  # noqa: BLE001 - an undelivered alert must not stop the document
            _log("alert_failed", run_id, condition=kind, error=type(exc).__name__)
            still_open += sorted(before)
    return still_open


def run(config: SpendConfig, store: DocumentStore, now: datetime, run_id: str, secret: Secret) -> int:
    """One pass. ``now`` is taken before any read, so ``as_of`` never claims a newer figure."""
    previous = store.previous(now)
    old_rows = {row.key: row for row in previous.providers} if previous else {}
    already_open = previous.open_alerts if previous else []
    rows = [grade(source, read(source, now, secret), old_rows.get(source.line), now) for source in config.sources]
    for row in rows:
        _log("line", run_id, line=row.key, status=row.status, verdict=row.verdict,
             mtd_cost_usd=row.mtd_cost_usd, error=row.error)
    current = conditions(config, rows, already_open, now)
    open_alerts: list[str] = []
    if config.mode == "live":
        open_alerts = send_alerts(rows, already_open, current, run_id)
    elif current:
        _log("would_alert", run_id, conditions=sorted(current))
    store.save(Document(period=now.strftime("%Y-%m"), as_of=now, mode=config.mode, run_id=run_id,
                        providers=rows, open_alerts=open_alerts))
    delivered = config.mode == "shadow" or set(open_alerts) == current
    _log("document", run_id, mode=config.mode, lines=len(rows), alerts_delivered=delivered)
    return int(not delivered)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.spend.monitor", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    config = SpendConfig.model_validate(safe_load_unique(args.config.read_text(encoding="utf-8")))
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())
    # Not ``krepis.secrets.get_secret``: it prepends a fixed path and falls back to the environment.
    secret = partial(ssm_secret, region=resolve_region())
    return run(config, DocumentStore(config.document), datetime.now(timezone.utc), run_id, secret)


if __name__ == "__main__":
    sys.exit(main())
