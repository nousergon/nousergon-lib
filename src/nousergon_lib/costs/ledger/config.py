"""The cost ledger's settings: where it reads and writes, and every line's budget.

Nothing here has a deployment's value as a default. The bucket, the keys, the schema and every
amount come from the operator's file, so this public package holds no account's figures.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from math import fsum
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from typing_extensions import Self

from nousergon_lib.costs.capability import TemporaryAllocation, effective_budget, load_config
from nousergon_lib.yaml_strict import safe_load_unique

Usd = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Key = Annotated[str, Field(min_length=1, pattern=r"^[^/\s][^\s]*$")]
Prefix = Annotated[str, Field(pattern=r"^(?:[^/\s]+/)+$")]
Ident = Annotated[str, Field(pattern=r"^[a-z_][a-z0-9_]{0,47}$")]
#: A key template naming one day's copy: ``{day}`` is replaced by ``YYYY-MM-DD``.
DayKey = Annotated[str, Field(pattern=r"^[^/\s].*\{day\}.*$")]
#: A YAML date, or its ISO text.
Day = Annotated[date, Field(strict=False)]

#: Inserted after ``prefix`` and appended to each table name while ``shadow`` is true.
SHADOW_PREFIX = "shadow/"
SHADOW_SUFFIX = "_shadow"


class _Model(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class CreditSpec(_Model):
    """A prepaid or promotional credit that pays a line's spend first (``nousergon_lib.costs.Credit``)."""

    amount_usd: Usd
    start: Day
    end: Day | None = None
    #: The balance on the first day of the month, for a credit that began in an earlier month.
    remaining_usd: Usd | None = None

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.end is not None and self.end < self.start:
            raise ValueError("a credit ends before it starts")
        if self.remaining_usd is not None and self.remaining_usd > self.amount_usd:
            raise ValueError("a credit's balance is above its amount")
        return self


class Fixed(_Model):
    """A fee that does not follow usage: a subscription, a commitment. Exactly one amount."""

    monthly_usd: Usd | None = None
    #: A fee billed every day, such as a Savings Plan commitment: the month is this times its days.
    daily_usd: Usd | None = None

    @model_validator(mode="after")
    def _one(self) -> Self:
        if (self.monthly_usd is None) == (self.daily_usd is None):
            raise ValueError("a fixed fee gives exactly one of monthly_usd or daily_usd")
        return self


class LineSpec(_Model):
    """One cost line's budget and how its month-end is forecast."""

    label: Annotated[str, Field(min_length=1)] | None = None
    monthly_budget_usd: Usd | None = None
    #: Another budget until its last day. Only for a line whose budget stands here.
    temporary_allocation: TemporaryAllocation | None = None
    #: Days of the month whose charge is a one-time fee: in the month to date, never in the pace.
    one_off_days: list[Annotated[int, Field(ge=1, le=31)]] = []
    #: A fixed fee: every day is one-off, and the forecast is at least the fee.
    fixed: Fixed | None = None
    #: A lane that no longer spends (or only in bursts): its month to date is its forecast.
    stopped: bool = False
    credits: list[CreditSpec] = []

    @model_validator(mode="after")
    def _temporary_needs_a_standing_budget(self) -> Self:
        if self.temporary_allocation is not None and self.monthly_budget_usd is None:
            raise ValueError("a temporary allocation needs the budget that follows it")
        return self

    def on(self, day: date) -> LineSpec:
        """This line with the budget that applies on ``day``."""
        if self.temporary_allocation is None:
            return self
        budget = effective_budget(self, day)
        return self.model_copy(update={"monthly_budget_usd": budget, "temporary_allocation": None})


class AwsSpec(_Model):
    """The AWS lines, read from the CUR 2.0 export, keyed by the service names the export gives."""

    monthly_budget_usd: Usd | None = None
    #: Where the CUR 2.0 data export writes: ``<prefix>BILLING_PERIOD=YYYY-MM/*.parquet`` in ``bucket``.
    cur_bucket: Key
    cur_prefix: Prefix
    services: dict[str, LineSpec] = {}
    #: The capability check's file (``nousergon_lib.costs.capability``), beside this one. Its ``services``
    #: then hold every AWS budget: ``services`` here says only how a line is forecast, and the total is their sum.
    budgets_file: Annotated[str, Field(pattern=r"^[^/\s]+$")] | None = None

    @model_validator(mode="after")
    def _one_home_for_a_budget(self) -> Self:
        stated = [self.monthly_budget_usd, *(line.monthly_budget_usd for line in self.services.values())]
        if self.budgets_file is not None and any(usd is not None for usd in stated):
            raise ValueError("budgets_file is set, so no AWS budget is stated here")
        return self

    def budgeted(self, budgets: dict[str, float]) -> AwsSpec:
        """These lines with ``budgets``, which names every one of them."""
        if not self.services.keys() <= budgets.keys():
            raise ValueError("an AWS line has no budget in budgets_file")
        services = {
            name: self.services.get(name, LineSpec()).model_copy(update={"monthly_budget_usd": usd})
            for name, usd in budgets.items()
        }
        return self.model_copy(update={"services": services, "monthly_budget_usd": round(fsum(budgets.values()), 2)})


class LiveMeterSpec(_Model):
    """One model's plan-meter record: its S3 key and the model it reads."""

    key: Key
    model: Annotated[str, Field(min_length=1)]


class UsageSpec(_Model):
    """Weekly model-usage readings, from the plan meters' records and an optional backstop on the same page."""

    #: The backstop record and the nightly copies' key template. Both are set, or neither: with neither,
    #: each model's reading comes from its meter record alone.
    backstop_key: Key | None = None
    #: ``{night}`` is replaced by the night's date, ``YYYY-MM-DD``.
    backstop_night_key: Annotated[str, Field(pattern=r"^[^/\s].*\{night\}.*$")] | None = None
    #: Each meter's newer reading replaces that model's backstop copy, or is the model's only reading.
    live_meters: list[LiveMeterSpec] = []
    #: The plan meter's newer reading of one model; a one-entry form of ``live_meters``.
    live_meter_key: Key | None = None
    #: The model the live meter reads; required with ``live_meter_key``.
    live_meter_model: str | None = None
    labels: dict[str, str]
    #: Hours from a weekly reset to the backstop, and the backstop's share.
    pace_hours: Annotated[float, Field(gt=0, le=168)]
    cap_pct: Annotated[float, Field(gt=0, le=100)]
    #: Models whose pace starts when their meter first reaches this share of the week.
    free_pct: dict[str, float] = {}
    timezone: str = "UTC"

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            _ = ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("timezone: unknown zone") from None
        return value

    @model_validator(mode="after")
    def _live_names_its_model(self) -> Self:
        if (self.backstop_key is None) != (self.backstop_night_key is None):
            raise ValueError("backstop_key and backstop_night_key go together")
        if (self.live_meter_key is None) != (self.live_meter_model is None):
            raise ValueError("live_meter_key and live_meter_model go together")
        for meter in self.meters:
            if meter.model not in self.labels:
                raise ValueError(f"a live meter names a model that labels does not: {meter.model}")
        return self

    @model_validator(mode="after")
    def _free_share(self) -> Self:
        if not self.free_pct.keys() <= self.labels.keys():
            raise ValueError("free_pct names a model that labels does not")
        if any(not 0 < pct < self.cap_pct for pct in self.free_pct.values()):
            raise ValueError("free_pct must be above 0 and below cap_pct")
        return self

    @property
    def meters(self) -> list[LiveMeterSpec]:
        """Every meter to read: the legacy pair first, then the list."""
        legacy = (
            [LiveMeterSpec(key=self.live_meter_key, model=self.live_meter_model)]
            if self.live_meter_key is not None and self.live_meter_model is not None
            else []
        )
        return [*legacy, *self.live_meters]


class ReviewSpec(_Model):
    """The monthly budget review, run as the ledger's month close (:mod:`.review`)."""

    #: Required and apart from the ledger's own ``shadow``: ``true`` writes under ``<output_prefix>shadow/``.
    shadow: bool
    #: Where the reports and ``latest.json`` go. Never inside the ledger's prefix, nor it inside this.
    output_prefix: Prefix
    #: The expense collector's month-close bills, ``<prefix>YYYY-MM.json``.
    reconciliation_prefix: Prefix
    #: The first month reviewed, ``YYYY-MM``. Earlier months are skipped: the ledger did not hold them.
    first_month: Annotated[str, Field(pattern=r"^\d{4}-(?:0[1-9]|1[0-2])$")]
    #: The first day of the month on which the month before is reviewed.
    not_before_day: Annotated[int, Field(ge=1, le=28)] = 3


class LedgerConfig(_Model):
    model_config = ConfigDict(hide_input_in_errors=True)

    #: ``true`` writes beside the live ledger: S3 keys under ``<prefix>shadow/`` and ``<table>_shadow`` tables.
    #: Required, so no file reaches the live keys by leaving it out.
    shadow: bool
    bucket: Key
    #: The ledger's own S3 prefix: ``table.json``, ``health.json`` and ``monthly/YYYY-MM.json`` below it.
    prefix: Prefix
    #: Where the other providers' month to date comes from. ``monitor``: the spend monitor's snapshot
    #: (``monitor_key``, dated copies at ``snapshot_key``). ``expenses``: the expense collector's document
    #: (``expenses_key``), turned into the same shape by :mod:`.expenses`. The other pair's keys may stay
    #: in the file, unread, so switching back is one line.
    provider_source: Literal["monitor", "expenses"] = "monitor"
    #: The spend monitor's newest snapshot (other providers' month to date) and its dated copies.
    monitor_key: Key | None = None
    snapshot_key: DayKey | None = None
    #: The expense collector's newest document, and its dated copies of the same shape if it keeps any.
    #: With no dated copies the ledger's own stored days are the providers' only history.
    expenses_key: Key | None = None
    expenses_snapshot_key: DayKey | None = None
    #: ``nousergon_lib.spend`` documents, ``<prefix>YYYY-MM.json``: each row is a metered line.
    spend_document_prefix: Prefix | None = None
    schema_name: Ident
    cost_table: Ident = "cost_line_day"
    usage_table: Ident = "usage_meter_hour"
    #: The console's schema, which its read-only role reads: the ledger keeps its views there.
    console_schema: Ident = "console"
    #: The unfiltered monthly AWS Budget whose actual spend reconciles the AWS lines.
    account_budget: Annotated[str, Field(min_length=1)] | None = None
    #: A role the ledger assumes to read AWS Budgets, when the identity it runs as has no Budgets read.
    #: ``None``: it reads Budgets with its own identity.
    budgets_role_arn: Annotated[str, Field(pattern=r"^arn:aws:iam::\d{12}:role/[\w+=,.@/-]+$")] | None = None
    region: Annotated[str, Field(min_length=1)]
    #: A local JSON file whose ``models`` rows carry ``provider`` and a dated ``uncapped_until``.
    uncapped_windows_file: Annotated[str, Field(pattern=r"^/")] | None = None
    #: The page the alerts link to.
    page_url: Annotated[str, Field(pattern=r"^https://")] | None = None
    #: Page through ``krepis.alerts``. A shadow ledger never pages.
    alerts: bool = False
    aws: AwsSpec
    providers: dict[str, LineSpec] = {}
    usage: UsageSpec | None = None
    #: The monthly budget review. ``None``: no review.
    review: ReviewSpec | None = None

    @model_validator(mode="after")
    def _shadow_is_quiet(self) -> Self:
        if self.shadow and self.alerts:
            raise ValueError("a shadow ledger does not page: set alerts to false")
        return self

    @model_validator(mode="after")
    def _source_keys(self) -> Self:
        if self.provider_source == "monitor" and (self.monitor_key is None or self.snapshot_key is None):
            raise ValueError("provider_source monitor needs monitor_key and snapshot_key")
        if self.provider_source == "expenses" and self.expenses_key is None:
            raise ValueError("provider_source expenses needs expenses_key")
        return self

    @model_validator(mode="after")
    def _review_apart(self) -> Self:
        if self.review is not None:
            mine, ledger = self.review.output_prefix, self.prefix
            if mine.startswith(ledger) or ledger.startswith(mine):
                raise ValueError("the review's prefix overlaps the ledger's")
        return self

    # ------------------------------------------------------------------ where it writes

    @property
    def out_prefix(self) -> str:
        return self.prefix + (SHADOW_PREFIX if self.shadow else "")

    @property
    def table_key(self) -> str:
        return self.out_prefix + "table.json"

    @property
    def health_key(self) -> str:
        return self.out_prefix + "health.json"

    def monthly_key(self, month: date) -> str:
        return f"{self.out_prefix}monthly/{month:%Y-%m}.json"

    def _table(self, name: str) -> str:
        return f"{self.schema_name}.{name}{SHADOW_SUFFIX if self.shadow else ''}"

    @property
    def cost_relation(self) -> str:
        return self._table(self.cost_table)

    @property
    def usage_relation(self) -> str:
        return self._table(self.usage_table)

    @property
    def state_file(self) -> str:
        """The local readback and outbox, apart for a shadow ledger so the two never share one."""
        return "ledger-state-v2.shadow.json" if self.shadow else "ledger-state-v2.json"

    @property
    def cur_cache_file(self) -> str:
        """The CUR aggregate cache. Versioned names: the ops ledger's table-copy.json and cur-copy.json
        may sit in the same state directory and are never read or written here."""
        return "cur-state-v2.shadow.json" if self.shadow else "cur-state-v2.json"

    # ------------------------------------------------------------------ where it reads providers

    @property
    def provider_key(self) -> str:
        """The newest provider document of the configured source."""
        key = self.expenses_key if self.provider_source == "expenses" else self.monitor_key
        if key is None:  # _source_keys refuses this at load
            raise ValueError(f"provider_source {self.provider_source} has no key")
        return key

    def provider_day_key(self, day: date) -> str | None:
        """The source's copy of ``day``, or ``None`` when the source keeps no dated copies."""
        template = self.expenses_snapshot_key if self.provider_source == "expenses" else self.snapshot_key
        return None if template is None else template.format(day=day.isoformat())

    @property
    def provider_source_name(self) -> str:
        """The source as the health line and the page name it."""
        return "the expense document" if self.provider_source == "expenses" else "the spend monitor"

    # ------------------------------------------------------------------ lines

    def line_spec(self, line_id: str, provider: str) -> LineSpec:
        if provider == "aws":
            return self.aws.services.get(line_id.removeprefix("aws:"), LineSpec())
        return self.providers.get(line_id, LineSpec())


def load(path: Path, on: date | None = None) -> LedgerConfig:
    """The settings, with each budget as it stands ``on`` that UTC day (default today)."""
    config = LedgerConfig.model_validate(safe_load_unique(path.read_text(encoding="utf-8")))
    day = on or datetime.now(timezone.utc).date()
    aws = config.aws.model_copy(update={"services": {k: v.on(day) for k, v in config.aws.services.items()}})
    if aws.budgets_file is not None:
        lines = load_config(path.parent / aws.budgets_file).services
        aws = aws.budgeted({name: effective_budget(line, day) for name, line in lines.items()})
    providers = {k: v.on(day) for k, v in config.providers.items()}
    return config.model_copy(update={"aws": aws, "providers": providers})
