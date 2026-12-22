"""Read each configured line's month-to-date spend, keep it in one document, and run it as one check.

``python -m nousergon_lib.spend.monitor --config FILE --publish`` runs once; a timer repeats it. Without
``--publish`` it reads and prints, and writes nothing. :mod:`nousergon_lib.run_check` derives the verdict,
publishes the record and sets the exit status. This module states:

* ``line:NAME``, each configured line. ``attention`` in the run where the month's spend passed one of
  the line's thresholds, compared with the last good reading stored this month, or zero if there is
  none. The next run is ``ok``: ``ok`` means "nothing new to act on", and the detail always gives the
  share of the budget spent. ``unknown`` when the stored document is unreadable, because then nothing
  can say what is new, and when the line was never read. A line that cannot be read now is stated from
  its last good reading, with that reading's own time, so ``run_check`` makes it unknown once that is
  older than ``max_unread_hours``.
* ``document``. ``unknown`` when it could not be read or written. The figures are in the lines anyway.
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
from typing import Literal
from uuid import uuid4

import yaml
from krepis.agent_slot.secret_files import ssm_secret
from krepis.aws_region import resolve_region
from pydantic import ValidationError

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.spend.meters import Secret, deepinfra
from nousergon_lib.spend.models import DeepInfraSource, Document, LastRead, Row, SpendConfig, SpendError
from nousergon_lib.spend.store import DocumentStore
from nousergon_lib.yaml_strict import safe_load_unique

#: A run that takes longer than this has not shown that its document is current.
MAX_AGE = timedelta(hours=1)


def _log(config: SpendConfig, step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": config.check_id, "step": step, "run_id": run_id, **fields}), flush=True)


def _reason(exc: Exception) -> str:
    return str(exc) if isinstance(exc, SpendError) else failure_location(exc)


def passed(thresholds: Sequence[float], before: LastRead | None, current: LastRead) -> list[float]:
    """The thresholds between the last good reading of the same UTC month, or zero, and this one."""
    same_month = before is not None and (before.at.year, before.at.month) == (current.at.year, current.at.month)
    start = before.percent if before is not None and same_month else 0.0
    return [percent for percent in sorted(thresholds) if start < percent <= current.percent]


def state_line(source: DeepInfraSource, before: LastRead | None, row: Row, now: datetime, *, comparable: bool
               ) -> Measurement:
    """What one line says. ``comparable`` is false when what was stored before could not be read."""
    last = row.last_read
    state: Literal["ok", "attention", "unknown"] = "ok"
    if last is None:
        state, detail = "unknown", f"no good reading ({row.error}). Fix the line's API key or meter"
    else:
        detail = f"${last.mtd_cost_usd:,.2f} of ${last.budget_usd:,.2f}, {last.percent:.0f}% of the month's budget"
        if row.status == "error":
            detail = f"not read ({row.error}); at {last.at:%Y-%m-%d %H:%M} UTC it was {detail}"
        elif not comparable:
            state, detail = "unknown", f"{detail}; the last reading is unreadable, so this cannot say what is new"
        elif crossed := passed(source.alert_at_percent, before, last):
            state = "attention"
            detail += (f". It passed {', '.join(f'{percent:g}%' for percent in crossed)}: "
                       "slow or stop its callers, or raise its budget")
    at = last.at if last else now
    return Measurement(key=f"line:{source.line}", state=state, detail=f"{source.label}: {detail}", observed_at=at,
                       max_age=timedelta(hours=source.max_unread_hours), final_at=at)


def measure(
    config: SpendConfig, store: DocumentStore, now: datetime, run_id: str, secret: Secret, *, publish: bool
) -> list[Measurement]:
    """Read every line, write the document, then state each line and the document. ``now`` is taken
    before any read, so no figure is given a newer time than it has."""
    stored: Document | None = None
    unread = unwritten = ""
    try:
        stored = store.load(now)
    except Exception as exc:  # noqa: BLE001 - stated below, beside what the lines say
        unread = f"the stored document could not be read. It is left as it is until someone repairs or deletes it: {_reason(exc)}"
    before = {row.key: row.last_read for row in stored.providers} if stored else {}
    rows: list[Row] = []
    for source in config.sources:
        cost, error, last = None, None, before.get(source.line)
        try:
            cost = deepinfra(source, now, secret)
            last = LastRead(at=now, mtd_cost_usd=cost, budget_usd=source.budget_usd)
        except Exception as exc:  # noqa: BLE001 - one unreadable line must not hide another
            error = _reason(exc)
        rows.append(Row(key=source.line, label=source.label, status="error" if error else "ok", mtd_cost_usd=cost,
                        budget_usd=source.budget_usd, error=error, last_read=last))
        _log(config, "read", run_id, line=source.line, mtd_cost_usd=cost, error=error)
    if publish and not unread:
        try:
            store.save(Document(period=now.strftime("%Y-%m"), as_of=now, check_id=config.check_id, run_id=run_id,
                                providers=rows))
            _log(config, "store", run_id, lines=len(rows))
        except Exception as exc:  # noqa: BLE001 - stated below, beside what the lines say
            unwritten = f"the document may not have been written: {_reason(exc)}"
    problem = unread or unwritten
    detail = problem or ("written" if publish else "readable; a dry run does not write it")
    lines = [state_line(source, before.get(source.line), row, now, comparable=not unread)
             for source, row in zip(config.sources, rows, strict=True)]
    return [*lines, Measurement(key="document", state="unknown" if problem else "ok", detail=detail, observed_at=now,
                                max_age=MAX_AGE, final_at=now)]


def _refusal(exc: Exception) -> str:
    """Where a config is wrong: names this package declares, and positions. Never a value or an unknown key."""
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{'.'.join(map(str, error['loc'][:-1] if error['type'] == 'extra_forbidden' else error['loc']))}: "
            f"{error['type']}" for error in exc.errors(include_url=False, include_context=False, include_input=False))
    if isinstance(exc, yaml.MarkedYAMLError) and exc.problem_mark is not None:
        return f"{type(exc).__name__} at line {exc.problem_mark.line + 1}"
    return failure_location(exc)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.spend.monitor", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--publish", action="store_true", help="write the document and the check; only the unit does")
    args = parser.parse_args(argv)
    publish: bool = args.publish
    try:
        config = SpendConfig.model_validate(safe_load_unique(args.config.read_text(encoding="utf-8")))
    except Exception as exc:  # noqa: BLE001 - a library's own message can quote the rejected value
        print(json.dumps({"step": "config", "error": _refusal(exc)}), flush=True)
        return 1
    now = datetime.now(timezone.utc)
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())

    def measured() -> list[Measurement]:
        # Not ``krepis.secrets.get_secret``: it prepends a fixed path and falls back to the environment.
        secret = partial(ssm_secret, region=resolve_region())
        return measure(config, DocumentStore(config), now, run_id, secret, publish=publish)

    return run_check(
        config.check_id, measured, label="Spend",
        expected=(*(f"line:{source.line}" for source in config.sources), "document"), bucket=config.checks_bucket,
        cadence_minutes=config.cadence_minutes, grace_minutes=config.grace_minutes, publish=publish,
    )


if __name__ == "__main__":
    sys.exit(main())
