"""Read every line, grade it, write the document and publish the run's fleet check record.

``python -m nousergon_lib.spend.monitor --config FILE`` runs once; a timer repeats it. It sends no
message: the record names each line that needs a person, and the checker that reads it does the rest.
Exit status is 1 when the config is refused or the document or the record was not written. A line that
cannot be read is not a failed run.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from uuid import uuid4

from krepis.agent_slot.secret_files import ssm_secret
from krepis.aws_region import resolve_region

from nousergon_lib import fleet_check_result
from nousergon_lib.spend.grade import concern, grade
from nousergon_lib.spend.meters import Secret, read
from nousergon_lib.spend.models import Document, MeteredSource, Row, SpendConfig, SpendError, safe_reason
from nousergon_lib.spend.publish import DocumentStore
from nousergon_lib.yaml_strict import safe_load_unique


def _log(step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": "spend-monitor", "step": step, "run_id": run_id, **fields}), flush=True)


def publish_check(config: SpendConfig, status: str, summary: str, findings: list[dict[str, str]], now: datetime) -> bool:
    """The record the shared checker reads and messages from. Shadow has its own, so it never answers for live."""
    shadow = config.mode == "shadow"
    envelope = fleet_check_result.build(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] -- untyped dict
        check_id="spend-monitor-shadow" if shadow else "spend-monitor",
        label="Spend monitor (shadow)" if shadow else "Spend monitor",
        status=status, summary=summary, findings=findings, cadence_minutes=config.cadence_minutes, now=now)
    return fleet_check_result.emit(envelope, bucket=config.checks_bucket) is not None  # pyright: ignore[reportUnknownMemberType] -- untyped dict


def run(config: SpendConfig, store: DocumentStore, now: datetime, run_id: str, secret: Secret) -> int:
    """One pass. ``now`` is taken before any read, so ``as_of`` never claims a newer figure. A document
    that cannot be read is not written over, and neither failure hides what the lines say."""
    previous: Document | None = None
    failure = ""
    try:
        previous = store.previous(now)
    except Exception as exc:  # noqa: BLE001 - every failure must reach the record
        failure = f"the stored document is refused: {safe_reason(exc)}"
    before = {row.key: row for row in previous.providers} if previous else {}
    rows: list[Row] = []
    findings: list[dict[str, str]] = []
    for source in config.sources:
        row = grade(source, read(source, now, secret), before.get(source.line), now)
        rows.append(row)
        _log("line", run_id, line=row.key, status=row.status, verdict=row.verdict,
             mtd_cost_usd=row.mtd_cost_usd, error=row.error)
        detail = concern(source, row, now) if isinstance(source, MeteredSource) else None
        if detail:
            findings.append({"key": row.key, "detail": detail})
    status = fleet_check_result.STATUS_ATTENTION if findings else fleet_check_result.STATUS_OK
    count = Counter(row.status for row in rows)
    summary = (f"{len(rows)} spend lines: {len(findings)} need attention; {count['ok']} read, {count['error']} unread, "
               f"{count['fixed']} fixed, {count['unmetered']} unmetered")
    if not failure:
        document = Document(period=now.strftime("%Y-%m"), as_of=now, mode=config.mode, run_id=run_id, providers=rows)
        try:
            store.save(document)
            _log("document", run_id, mode=config.mode, lines=len(rows))
        except Exception as exc:  # noqa: BLE001 - every failure must reach the record
            failure = f"the document was not written: {safe_reason(exc)}"
    if failure:
        _log("failed", run_id, error=failure)
        status = fleet_check_result.STATUS_ERROR
        summary = f"{failure}. {summary}"
        findings.append({"key": "document", "detail": f"{failure}. Readers see the last document until it is fixed."})
    published = publish_check(config, status, summary, findings, now)
    _log("check", run_id, status=status, summary=summary, published=published)
    return int(bool(failure) or not published)


def load_config(path: Path) -> SpendConfig:
    try:
        return SpendConfig.model_validate(safe_load_unique(path.read_text(encoding="utf-8")))
    except Exception as exc:  # noqa: BLE001 - any parser or model failure, deep nesting included, is a refusal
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
