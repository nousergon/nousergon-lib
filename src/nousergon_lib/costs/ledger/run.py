"""One run of the cost ledger: read, fold into the local view, flush in the write window, publish.

``python -m nousergon_lib.costs.ledger --config FILE --publish`` runs once; a timer repeats it.
Without ``--publish`` it reads its sources and prints the lines and the trust checks, and writes
nothing anywhere. The config is :class:`.config.LedgerConfig`; the ``[costs-ledger]`` extra is needed.
The write window is the first five minutes of each UTC hour. The steps, in order, and what is true if the run dies after each:

1. Read the sources (CUR export, the spend monitor's snapshot or the expense document, spend documents,
   usage records).
   Nothing has changed anywhere.
2. Fold the readings into the local readback and outbox, claim the write window, and save the
   state file by rename. Dying here leaves the old or the new file whole; the next run re-reads
   every source and derives the same rows again.
3. Inside the window's first run only: flush the outbox in one transaction, then save the readback.
   A failed or ambiguous commit keeps the outbox; the next window replays it, and the upserts let
   only a later reading win, so a replay is harmless.
4. Publish ``table.json`` and ``health.json`` from the local view, changes waiting for the next
   window included. Dying between the two leaves a newer table beside an older health line.
5. Queue the health line; inside the window's first run, write the page's rows, the queued health
   lines and any changed console view in one transaction, on the flush's connection
   (:func:`.store.write_console`). A failure keeps the health lines queued for the next window.
6. Page (never while ``shadow``): each trust condition, and once per line per month a line over its
   budget (the pairs paged ride in the state file). Publish a closed month once per export revision. With a
   ``review``, review each closed month after its record (:mod:`.review`).

While ``shadow`` is true every S3 key is under ``<prefix>shadow/`` and both tables carry the
``_shadow`` suffix; a key outside the ledger's own prefix is refused before any request.
"""

from __future__ import annotations

import argparse
import fcntl
import importlib
import json
import os
import sys
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import cast

from nousergon_lib.costs.ledger import config as cfg
from nousergon_lib.costs.ledger import review
from nousergon_lib.costs.ledger.cur import (
    CurExport,
    S3Client,
    publish_closed_period,
    read_current,
    read_json,
    read_json_strict,
    read_local_json,
)
from nousergon_lib.costs.ledger.expenses import provider_snapshot
from nousergon_lib.costs.ledger.lines import (
    Line,
    aws_backfill,
    aws_export_through,
    backfill_rows,
    lines_from,
    num,
    provider_backfill,
    providers_through,
    reading_rows,
    spend_document_lines,
    trend_line,
    ts,
    uncapped_windows,
)
from nousergon_lib.costs.ledger.page import artifact, is_stale, page_rows
from nousergon_lib.costs.ledger.store import (
    COLUMNS,
    DAY,
    LABEL,
    LINE,
    MONTH_FIELDS,
    MTD,
    PROVIDER,
    Connection,
    LedgerState,
    RowKey,
    Statements,
    Values,
    buffer,
    flush,
    month_end_lines,
    write_console,
)
from nousergon_lib.costs.ledger.trust import (
    AlertsModule,
    BudgetsClient,
    Check,
    MetricsClient,
    Reference,
    grade_sum,
    health,
    read_aws_reference,
    reconcile,
    send_alerts,
    send_budget_alerts,
    track,
)
from nousergon_lib.costs.ledger.usage import (
    Reading,
    collect_usage,
    meter_reading,
    readings_from,
    usage_rows,
    with_live,
)
from nousergon_lib.costs.ledger.window import write_window

UTC = timezone.utc


class OutsidePrefix(ValueError):
    """A write aimed outside the ledger's own prefix: refused before any request."""


@dataclass
class Ledger:
    """The run's settings and its connections. Tests give fakes; :func:`main` gives the real ones."""

    config: cfg.LedgerConfig
    s3: S3Client
    state_dir: Path
    connect: Callable[[], Connection]
    cloudwatch: MetricsClient | None = None
    budgets: BudgetsClient | None = None
    account_id: str | None = None
    alerts: AlertsModule | None = None
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    #: The step the run is on, so a failure names it (and only it, with the exception's type).
    step: str = "start"

    def read(self, key: str) -> Mapping[str, object] | None:
        return read_json(self.s3, self.config.bucket, key)

    def providers(self) -> Mapping[str, object] | None:
        """The other providers' newest document, in the spend monitor's shape whichever source is set."""
        return self._provider_document(self.config.provider_key)

    def provider_day(self, day: date) -> Mapping[str, object] | None:
        """The source's copy of ``day``, in the same shape; ``None`` when it keeps no dated copies."""
        key = self.config.provider_day_key(day)
        return None if key is None else self._provider_document(key)

    def _provider_document(self, key: str) -> Mapping[str, object] | None:
        document = self.read(key)
        return provider_snapshot(document) if self.config.provider_source == "expenses" else document

    def read_strict(self, key: str) -> Mapping[str, object] | None:
        if not key.startswith(self.config.out_prefix):
            raise OutsidePrefix("refused a strict read outside the ledger's prefix")
        return read_json_strict(self.s3, self.config.bucket, key)

    def put(self, key: str, body: Mapping[str, object]) -> None:
        if not key.startswith(self.config.out_prefix):
            raise OutsidePrefix("refused a write outside the ledger's prefix")
        _ = self.s3.put_object(
            Bucket=self.config.bucket,
            Key=key,
            Body=json.dumps(body, default=str).encode("utf-8"),
            ContentType="application/json",
        )

    @property
    def statements(self) -> Statements:
        c = self.config
        return Statements(
            c.schema_name, c.cost_relation, c.usage_relation, c.console_schema, "shadow" if c.shadow else "live"
        )


def collect_month(
    state: LedgerState,
    ledger: Ledger,
    doc: Mapping[str, object],
    now: datetime,
    monitor: Mapping[str, object] | None,
    spend_document: Mapping[str, object] | None,
) -> None:
    """Fold this run's lines into the readback and queue every change in the outbox."""
    config = ledger.config
    read_at = ts(doc.get("checked_at")) or now
    day = read_at.astimezone(UTC).date()
    # The reading's month: read_current gives the document the month of the time it stamps as checked_at.
    period = day.strftime("%Y-%m")
    if state.period and state.period != period and state.month:
        # The month closed: keep its lines as they stood, budgets included, for its closed record.
        state.closed[state.period] = month_end_lines(state.month, credited_lines(config))
        state.closed = {p: state.closed[p] for p in sorted(state.closed)[-2:]}
    pending: dict[RowKey, Values] = {(r[2], r[1]): r for r in state.costs}
    stored: dict[RowKey, Values] = {(r[LINE], r[DAY]): r for r in state.month} if state.period == period else {}
    keys = ("line_id", "day")
    _ = buffer(stored, pending, [r for r in state.costs if r[0] == period], COLUMNS, MONTH_FIELDS, keys)
    raw = lines_from(doc, day, config.providers, providers_through(doc, monitor))
    gone = gone_lines(list(stored.values()), doc, raw)
    raw += gone
    seen = {ln.line_id for ln in raw}
    metered = [
        (ln, at) for ln, at in spend_document_lines(spend_document, period, config.providers) if ln.line_id not in seen
    ]
    # Fill earlier days first, so a line's forecast already has its history on the ledger's first run.
    # A filled day never replaces a stored one; a provider's snapshot is read only for a day a line lacks.
    held = {(str(r[LINE]), cast(date, r[DAY])) for r in stored.values()}
    # Each export names every service, so an AWS line that a stored day lacks had nothing that day: its cost
    # may stand there under the name it had then. Any other day is filled whole, with a gone line at $0.
    aws_days = {cast(date, r[DAY]) for r in stored.values() if r[PROVIDER] == "aws"}
    held |= {(ln.line_id, d) for ln in raw if ln.provider == "aws" for d in aws_days}
    providers = [ln for ln in raw if ln.provider != "aws"]
    snapshots: dict[date, Mapping[str, float]] = {}
    filled = aws_backfill(doc) | {ln.line_id: [] for ln in gone}
    d = day.replace(day=1)
    while d < day:
        for ln in gone:
            filled[ln.line_id].append((d, 0.0))
        if any((ln.line_id, d) not in held for ln in providers):
            snap = ledger.provider_day(d)
            if snap is not None:
                snapshots[d] = provider_backfill(snap)
        d += timedelta(days=1)
    every = [*raw, *(ln for ln, _ in metered)]
    _ = buffer(
        stored,
        pending,
        backfill_rows(every, period, filled, snapshots, held, day, now),
        COLUMNS,
        MONTH_FIELDS,
        keys,
    )
    trends: dict[str, dict[date, float | None]] = {}
    for r in stored.values():
        mtd = r[MTD]
        trends.setdefault(str(r[LINE]), {})[cast(date, r[DAY])] = float(cast(float, mtd)) if mtd is not None else None

    def forecast(ln: Line, on: date) -> Line:
        if ln.provider == "aws":
            return ln
        return trend_line(ln, trends.get(ln.line_id, {}), on, config.line_spec(ln.line_id, ln.provider))

    _ = buffer(
        stored,
        pending,
        reading_rows([forecast(ln, day) for ln in raw], period, day, read_at, now),
        COLUMNS,
        MONTH_FIELDS,
        keys,
        synthetic_read_at=True,
    )
    for ln, at in metered:
        on = at.astimezone(UTC).date()
        _ = buffer(stored, pending, reading_rows([forecast(ln, on)], period, on, at, now), COLUMNS, MONTH_FIELDS, keys)
    state.period, state.month, state.costs = period, list(stored.values()), list(pending.values())


def gone_lines(stored: Sequence[Values], doc: Mapping[str, object], named: Sequence[Line]) -> list[Line]:
    """Each AWS line that the month has stored and its billing document doesn't name, at $0.

    The export holds the whole month so far, so it has such a line's cost under another name now. A
    document without totals is a missing source and says nothing about any line. It names every service
    with a budget, so a gone line has none."""
    totals = doc.get("totals")
    if not isinstance(totals, Mapping):
        return []
    days = num(cast(Mapping[str, object], totals).get("complete_days"))
    seen = {ln.line_id for ln in named}
    labels = {str(r[LINE]): str(r[LABEL]) for r in stored if r[PROVIDER] == "aws" and r[LINE] not in seen}
    return [
        Line(
            line_id,
            "aws",
            label,
            None,
            0.0,
            0.0,
            None if days is None else int(days),
            aws_export_through(doc),
            0.0,
            0.0,
        )
        for line_id, label in sorted(labels.items())
    ]


def usage_readings(ledger: Ledger) -> list[Reading]:
    """Every model's reading: the backstop's copy, each meter's newer one replacing it, or -- with no
    backstop -- the meter's reading alone. A meter that gives none adds no row, never a zero."""
    spec = ledger.config.usage
    if spec is None:
        return []
    if spec.backstop_key is None:
        readings: list[Reading] = []
        for meter in spec.live_meters:
            reading = meter_reading(ledger.read(meter.key), meter.model, spec, ledger.clock())
            if reading is not None and not any(r.model == meter.model for r in readings):
                readings.append(reading)
        return readings
    record = ledger.read(spec.backstop_key)
    readings = readings_from(record, spec.labels) if record is not None else []
    for meter in spec.live_meters:
        readings = with_live(readings, ledger.read(meter.key), meter.model, ledger.clock())
    return readings


@contextmanager
def exclusive(path: Path) -> Generator[bool]:
    """One run at a time per state directory. Yields false when another run holds it."""
    with open(path, "a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def credited_lines(config: cfg.LedgerConfig) -> dict[str, cfg.LineSpec]:
    return {k: v for k, v in config.providers.items() if v.credits} | {
        f"aws:{k}": v for k, v in config.aws.services.items() if v.credits
    }


def closed_months(now: datetime) -> list[date]:
    previous = (now.date().replace(day=1) - timedelta(days=1)).replace(day=1)
    return [previous, (previous - timedelta(days=1)).replace(day=1)]


def run(ledger: Ledger) -> dict[str, object]:
    """One publishing run. Returns the run's summary; ``errors`` non-empty fails the run."""
    config = ledger.config
    now = ledger.clock()
    ledger.step = "read previous health"
    previous = ledger.read_strict(config.health_key)
    ledger.step = "read sources"
    monitor = ledger.providers()
    export = CurExport(config.aws.cur_bucket, config.aws.cur_prefix)
    doc = read_current(ledger.s3, export, config.aws, now, monitor, ledger.state_dir / config.cur_cache_file)
    period = str(doc["billing_period"])
    spend_document = (
        ledger.read(f"{config.spend_document_prefix}{period}.json") if config.spend_document_prefix else None
    )
    checks, provider_note, ref = trust_checks(ledger, doc, monitor, now)
    path = ledger.state_dir / config.state_file
    ledger.step = "load state"
    state = LedgerState.load(path)
    ledger.step = "collect"
    collect_month(state, ledger, doc, now, monitor, spend_document)
    if config.usage is not None:
        collect_usage(state, ledger.read, now, usage_readings(ledger), config.usage)
    window = write_window(now)
    first = window is not None and (state.window is None or state.window < window)
    if first:
        state.window = window
    # Save the outbox and claim the window before connecting: a crash or a failed commit is replayed
    # in the next window, and the tables' keys make a replay of an ambiguous commit harmless.
    state.note_pending(now)
    ledger.step = "save state"
    state.save(path)
    errors: list[str] = []
    with ExitStack() as held:
        conn: Connection | None = None
        postgres = "buffered" if state.costs or state.usage else "unchanged"
        # The window's first run connects even with an empty outbox: it still writes the console's rows.
        if first and write_window(ledger.clock()) == window:
            ledger.step = "flush"
            try:
                conn = ledger.connect()
                _ = held.callback(conn.close)
                if state.costs or state.usage:
                    flush(conn, ledger.statements, state)
                    state.save(path)
                    postgres = "written"
            except Exception as exc:  # noqa: BLE001 - publish and alert from the local view; the run fails
                errors.append(f"flush: {type(exc).__name__}")
                postgres = "failed"
        summary, rows = _publish(ledger, state, doc, checks, provider_note, ref, previous, export, now, errors)
        console = "buffered"
        # Still inside the window: the steps before can take minutes, and rows are written only in it.
        if conn is not None and write_window(ledger.clock()) == window:
            ledger.step = "console"
            try:
                _ = write_console(conn, ledger.statements, rows, state, tables_ready=postgres == "written")
                console = "written"
            except Exception as exc:  # noqa: BLE001 - the health lines stay queued; the run fails
                errors.append(f"console: {type(exc).__name__}")
                console = "failed"
        state.save(path)
    return {**summary, "postgres": postgres, "console": console}


def _publish(
    ledger: Ledger,
    state: LedgerState,
    doc: Mapping[str, object],
    checks: list[Check],
    provider_note: str,
    ref: Reference,
    previous: Mapping[str, object] | None,
    export: CurExport,
    now: datetime,
    errors: list[str],
) -> tuple[dict[str, object], list[dict[str, object]]]:
    """Steps 4 to 6 but the console write: the page, the health line, alerts and closed months.
    Returns the run's summary, whose ``errors`` is ``errors``, and the page's rows."""
    config = ledger.config
    ledger.step = "publish table"
    windows_file = config.uncapped_windows_file
    uncapped = uncapped_windows(read_local_json(Path(windows_file)) if windows_file else None, now)
    missing = missing_sources(doc, state.period, config.provider_source_name)
    rows = page_rows(
        state.month,
        state.period,
        uncapped,
        now.astimezone(UTC).date(),
        credited_lines(config),
        missing,
        aws_through=aws_export_through(doc),
    )
    checks = [*checks, *grade_sum(rows, doc)]
    usage = usage_rows(state.weeks, now, config.usage) if config.usage is not None else []
    source = f"local ledger view of {config.cost_relation}, {config.usage_relation}"
    ledger.put(config.table_key, artifact(rows, usage, doc, now, source))
    aws = next((c for c in checks if c.check_id == "aws"), None)
    ledger.step = "publish health"
    h = health(
        rows,
        checks,
        provider_note,
        doc,
        now,
        track(previous, aws, ref.at, ts(doc.get("checked_at")), now),
        state.pending_since,
        missing,
    )
    # Deliver before publishing the health line, which records any clear that was not delivered: the
    # next run reads it back and sends that clear again, so a failed clear is never lost.
    sent: list[str] = []
    budget_sent: list[str] = []
    ledger.step = "alerts"
    if config.alerts and not config.shadow and ledger.alerts is not None:
        delivery = send_alerts(h, previous, ledger.alerts, config.page_url)
        sent = delivery.sent
        h["pending_clears"] = delivery.pending_clears
        errors.extend(f"alerts: {e}" for e in delivery.errors)
        # One page per line per month: only a delivered page is recorded, so a failed one is sent next run.
        budget = send_budget_alerts(rows, state.period, set(state.budget_paged), ledger.alerts, config.page_url)
        budget_sent = budget.sent
        state.budget_paged = [p for p in state.budget_paged if p[1] >= state.period] + [
            (line_id, state.period) for line_id in budget.sent
        ]
        errors.extend(f"budget alerts: {e}" for e in budget.errors)
    ledger.step = "publish health"
    ledger.put(config.health_key, h)
    state.note_health(h)
    closed: list[str] = []
    reviewed: list[str] = []
    ledger.step = "closed months"
    for month in closed_months(now):
        try:
            lines = state.closed.get(f"{month:%Y-%m}")
            key = config.monthly_key(month)
            if publish_closed_period(ledger.s3, export, ledger.read, ledger.put, key, month, lines):
                closed.append(f"{month:%Y-%m}")
        except Exception as exc:  # noqa: BLE001 - one closed month must not hide the other
            errors.append(f"closed {month:%Y-%m}: {type(exc).__name__}")
        if config.review is not None:
            try:
                if outcome := review.close(ledger.s3, export, config, month, now):
                    reviewed.append(f"{month:%Y-%m} {outcome}")
            except Exception as exc:  # noqa: BLE001 - the stored report stays; the run fails
                errors.append(f"review {month:%Y-%m}: {type(exc).__name__}")
    return {
        "shadow": config.shadow,
        "rows": len(rows),
        "over": [str(r["service"]) for r in rows if r["status"] in ("over now", "going over")],
        "usage": len(usage),
        "health": h["status"],
        "conditions": h["conditions"],
        "alerts": sent,
        "budget_alerts": budget_sent,
        "closed": closed,
        "reviewed": reviewed,
        "errors": errors,
        "published": [f"s3://{config.bucket}/{config.table_key}", f"s3://{config.bucket}/{config.health_key}"],
    }, rows


def missing_sources(doc: Mapping[str, object], period: str, source: str = "the spend monitor") -> list[tuple[str, str]]:
    """The month's required sources that gave nothing: (scope, name). ``aws`` makes the AWS subtotal and
    the total unknown; ``providers`` makes the total unknown."""
    missing: list[tuple[str, str]] = []
    if "totals" not in doc:
        missing.append(("aws", f"the AWS CUR export for {period}"))
    if "providers" not in doc:
        missing.append(("providers", f"{source}'s provider snapshot for {period}"))
    return missing


def trust_checks(
    ledger: Ledger, doc: Mapping[str, object], monitor: Mapping[str, object] | None, now: datetime
) -> tuple[list[Check], str, Reference]:
    read = ts(doc.get("checked_at")) or now
    period = str(doc.get("billing_period") or read.astimezone(UTC).strftime("%Y-%m"))
    ref = read_aws_reference(
        ledger.cloudwatch, ledger.budgets, ledger.account_id, ledger.config.account_budget, read, period, now
    )
    checks, note = reconcile(doc, monitor, ref, now, ledger.config.providers, ledger.config.provider_source_name)
    return checks, note, ref


def _client(name: str, region: str) -> object | None:
    try:
        return cast(object, importlib.import_module("boto3").client(name, region_name=region))
    except Exception:  # noqa: BLE001 - a missing client is a stated gap in the reconciliation
        return None


def _budgets_client(role_arn: str | None) -> object | None:
    """The Budgets client, through ``role_arn`` when one is set. A failed assume is a stated gap, as a missing client is."""
    if role_arn is None:
        return _client("budgets", "us-east-1")
    try:
        boto3 = importlib.import_module("boto3")
        creds = cast(
            "dict[str, dict[str, str]]",
            boto3.client("sts").assume_role(RoleArn=role_arn, RoleSessionName="cost-ledger"),
        )["Credentials"]
        return cast(
            object,
            boto3.client(
                "budgets",
                region_name="us-east-1",
                aws_access_key_id=creds["AccessKeyId"],
                aws_secret_access_key=creds["SecretAccessKey"],
                aws_session_token=creds["SessionToken"],
            ),
        )
    except Exception:  # noqa: BLE001 - a missing client is a stated gap in the reconciliation
        return None


def database_connection(config: cfg.LedgerConfig) -> Connection:
    """The database named by ``DATABASE_URL``, with short statement and lock timeouts."""
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    psycopg2 = importlib.import_module("psycopg2")
    return cast(
        Connection,
        psycopg2.connect(
            url,
            application_name="cost_ledger_shadow" if config.shadow else "cost_ledger",
            connect_timeout=10,
            options=f"-c search_path={config.schema_name},public -c statement_timeout=30s -c lock_timeout=5s",
        ),
    )


def _account(region: str) -> str | None:
    sts = _client("sts", region)
    try:
        ident = cast(Mapping[str, object], sts.get_caller_identity()) if sts is not None else None  # pyright: ignore[reportAttributeAccessIssue,reportUnknownMemberType]
    except Exception:  # noqa: BLE001
        return None
    return str(ident.get("Account")) if ident is not None else None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m nousergon_lib.costs.ledger",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--publish", action="store_true", help="write the tables and the page; only the unit does")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="the readback and outbox; default $STATE_DIRECTORY, which systemd sets",
    )
    args = parser.parse_args(argv)
    where = ["config"]
    try:
        return _main(args, where)
    except Exception as exc:  # noqa: BLE001 - name the step and the type only: a message can hold a value or a host
        print(json.dumps({"step": where[-1], "error": type(exc).__name__}))
        return 1


def _main(args: argparse.Namespace, where: list[str]) -> int:
    """``where`` ends with the step main is on; a run adds the step it failed in."""
    config = cfg.load(cast(Path, args.config))
    where.append("clients")
    s3 = cast(S3Client, _client("s3", config.region))
    ledger = Ledger(
        config,
        s3,
        Path("."),
        lambda: database_connection(config),
        cast("MetricsClient | None", _client("cloudwatch", config.region)),
        cast("BudgetsClient | None", _budgets_client(config.budgets_role_arn)),
        _account(config.region),
    )
    if not cast(bool, args.publish):
        where.append("dry run")
        now = ledger.clock()
        monitor = ledger.providers()
        doc = read_current(s3, CurExport(config.aws.cur_bucket, config.aws.cur_prefix), config.aws, now, monitor, None)
        today = now.date()
        for ln in lines_from(doc, today, config.providers, providers_through(doc, monitor)):
            print(json.dumps({**ln.__dict__, "stale": is_stale(ln.data_through, today)}, default=str))
        checks, note, _ = trust_checks(ledger, doc, monitor, now)
        print(json.dumps({"checks": [c.row() for c in checks], "providers": note, "shadow": config.shadow}))
        return 0
    named = cast("Path | None", args.state_dir) or os.environ.get("STATE_DIRECTORY")
    state_dir = Path(named) if named else None
    if state_dir is None or not state_dir.is_dir():
        print(json.dumps({"error": "no state directory: give --state-dir or run under StateDirectory="}))
        return 2
    ledger.state_dir = state_dir
    if config.alerts:
        ledger.alerts = cast(AlertsModule, importlib.import_module("krepis.alerts"))
    with exclusive(state_dir / f"{config.state_file}.lock") as mine:
        if not mine:
            print(json.dumps({"skipped": "another run holds the state directory"}))
            return 0
        where.append("run")
        try:
            summary = run(ledger)
        except Exception:
            where.append(f"run: {ledger.step}")
            raise
    print(json.dumps(summary, default=str))
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
