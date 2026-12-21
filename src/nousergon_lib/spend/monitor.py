"""Read every line, grade it, write the document, page, and publish the run's fleet check envelope.

``python -m nousergon_lib.spend.monitor --config FILE`` runs once; a timer repeats it. Exit status is
1 when the document was not written, a page was not delivered or the envelope was not published. A
line that cannot be read is not a failed run: its row and the envelope say ``error`` and it has its
own page.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from uuid import uuid4

import yaml
from krepis import alerts
from krepis.agent_slot.secret_files import ssm_secret
from krepis.aws_region import resolve_region

from nousergon_lib import fleet_check_result
from nousergon_lib.spend.grade import grade
from nousergon_lib.spend.meters import Secret, read
from nousergon_lib.spend.models import Document, MeteredSource, Row, SpendConfig, SpendError, safe_reason
from nousergon_lib.spend.publish import DocumentStore
from nousergon_lib.yaml_strict import safe_load_unique

OVER = ("over now", "going over")


def _log(step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": "spend-monitor", "step": step, "run_id": run_id, **fields}), flush=True)


def _describe(row: Row) -> str:
    if row.unknown_since is not None:
        return f"{row.label}: no reading since {row.unknown_since:%Y-%m-%d %H:%M} UTC ({row.error})"
    projected = "" if row.projected_month_end_usd is None else f", forecast ${row.projected_month_end_usd:,.2f}"
    return f"{row.label}: {row.verdict}, ${row.mtd_cost_usd:,.2f} of ${row.budget_usd:,.2f}{projected}"


def observe(config: SpendConfig, store: DocumentStore, now: datetime, run_id: str, secret: Secret) -> list[Row]:
    """Read and grade every line and write the document. ``as_of`` is taken before any read."""
    previous = store.previous(now)
    before = {row.key: row for row in previous.providers} if previous else {}
    rows = [grade(source, read(source, now, secret), before.get(source.line), now) for source in config.sources]
    for row in rows:
        _log("line", run_id, line=row.key, status=row.status, verdict=row.verdict,
             mtd_cost_usd=row.mtd_cost_usd, error=row.error)
    store.save(Document(period=now.strftime("%Y-%m"), as_of=now, mode=config.mode, run_id=run_id, providers=rows))
    _log("document", run_id, mode=config.mode, lines=len(rows))
    return rows


def _page(message: str, condition: str, impact: str, action: str) -> bool:
    """Page once per condition; False when it was already paged. The alert channel's own dedup marker is the only record of what was
    paged; it is written after delivery, so an undelivered page is sent again by the next run."""
    sent = alerts.publish(message, severity="error", source="spend-monitor", dedup_key=f"spend-monitor:{condition}",
                          dedup_window_min=None, chat_cooldown="key", impact=impact,
                          auto_fix="none; the monitor reads again next run", action=action)
    if not sent.any_ok:  # publish raises only when the intake event failed too
        raise SpendError("no alert channel accepted the page")
    return not sent.dedup_skipped


def page(config: SpendConfig, rows: Sequence[Row], now: datetime, run_id: str) -> list[str]:
    """Page a line over budget once a month per verdict, and an unreadable one once per outage, after
    its grace. Returns the lines whose page was not delivered. Shadow only logs what it would page."""
    grace = {s.line: timedelta(hours=s.page_after_hours) for s in config.sources if isinstance(s, MeteredSource)}
    undelivered: list[str] = []
    for row in rows:
        if row.verdict in OVER:
            condition = f"spend-over:{row.key}:{row.verdict}:{now:%Y-%m}"
            impact = "the month's budget for this line is spent or will be"
            action = "stop or slow the line's callers, or raise its budget in the spend config"
        elif row.unknown_since is not None and now - row.unknown_since >= grace[row.key]:
            condition = f"spend-meter-unknown:{row.key}:{row.unknown_since.isoformat()}"
            impact = "nothing can say whether this line is over budget, so work metered by it stops"
            action = "fix the line's API key or meter; until then its spend is unknown"
        else:
            continue
        if config.mode == "shadow":
            _log("would_page", run_id, condition=condition)
            continue
        try:
            new = _page(_describe(row), condition, impact, action)
            _log("page", run_id, condition=condition, new=new)
        except Exception as exc:  # noqa: BLE001 - one undelivered page must not stop the others
            _log("page_failed", run_id, condition=condition, error=safe_reason(exc))
            undelivered.append(row.key)
    return undelivered


def publish_check(config: SpendConfig, status: str, summary: str, findings: list[dict[str, str]], now: datetime) -> bool:
    """The envelope the shared freshness check reads. Shadow has its own, so it never answers for live."""
    shadow = config.mode == "shadow"
    envelope = fleet_check_result.build(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] -- untyped dict
        check_id="spend-monitor-shadow" if shadow else "spend-monitor",
        label="Spend monitor (shadow)" if shadow else "Spend monitor",
        status=status, summary=summary, findings=findings, cadence_minutes=config.cadence_minutes, now=now)
    return fleet_check_result.emit(envelope, bucket=config.checks_bucket) is not None  # pyright: ignore[reportUnknownMemberType] -- untyped dict


def run(config: SpendConfig, store: DocumentStore, now: datetime, run_id: str, secret: Secret) -> int:
    """One pass. Its outcome, a failure included, is in the envelope."""
    try:
        rows = observe(config, store, now, run_id, secret)
    except Exception as exc:  # noqa: BLE001 - every failure must reach the envelope
        reason = safe_reason(exc)
        _log("failed", run_id, error=reason)
        publish_check(config, fleet_check_result.STATUS_ERROR, f"No spend document was written: {reason}", [], now)
        return 1
    undelivered = page(config, rows, now, run_id)
    unread = [row for row in rows if row.status == "error"]
    over = [row for row in rows if row.verdict in OVER]
    findings = [{"key": row.key, "detail": _describe(row)} for row in unread + over]
    findings += [{"key": f"{line}:page", "detail": "its page was not delivered"} for line in undelivered]
    status = fleet_check_result.STATUS_ATTENTION if over else fleet_check_result.STATUS_OK
    if unread or undelivered:
        status = fleet_check_result.STATUS_ERROR
    unmetered = sum(row.status == "unmetered" for row in rows)
    summary = f"{len(rows)} spend lines: {len(over)} over or going over, {len(unread)} unread, {unmetered} unmetered"
    published = publish_check(config, status, summary, findings, now)
    _log("check", run_id, status=status, summary=summary, published=published)
    return int(bool(undelivered) or not published)


def load_config(path: Path) -> SpendConfig:
    try:
        return SpendConfig.model_validate(safe_load_unique(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise SpendError(f"the config is refused: {safe_reason(exc)}") from None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.spend.monitor", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())
    try:
        config = load_config(args.config)
    except SpendError as exc:
        _log("failed", run_id, error=str(exc))
        return 1
    # Not ``krepis.secrets.get_secret``: it prepends a fixed path and falls back to the environment.
    secret = partial(ssm_secret, region=resolve_region())
    return run(config, DocumentStore(config), datetime.now(timezone.utc), run_id, secret)


if __name__ == "__main__":
    sys.exit(main())
