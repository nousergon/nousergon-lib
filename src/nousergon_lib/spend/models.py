"""The spend monitor's config and its published document."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal, cast

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)
from typing_extensions import Self

from nousergon_lib.check_settings import CheckSettings

Usd = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class SpendError(RuntimeError):
    """A failure whose message is safe to publish: it holds no input, credential or response text."""


class _Model(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


Line = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]*$")]
ParameterName = Annotated[str, Field(pattern=r"^(/[A-Za-z0-9_.-]+)+$")]


class DeepInfraSource(_Model):
    """A spend line metered by DeepInfra's billing API."""

    meter: Literal["deepinfra"]
    #: The document's row key, and ``line:<line>`` in the check.
    line: Line
    label: Annotated[str, Field(min_length=1)]
    budget_usd: Positive
    #: Percentages of the budget. Each is reported once a month, when month-to-date spend passes it.
    alert_at_percent: Annotated[list[Positive], Field(min_length=1)]
    #: Attention at or above this many dollars spent since the day's start (UTC).
    daily_alert_usd: Positive | None = None
    #: While a line cannot be read, its last good reading stands for this long. Then it is unknown.
    max_unread_hours: Annotated[float, Field(gt=0, le=72)]
    #: Full name of the SSM parameter that holds the API key. The key needs the billing:read scope.
    secret: ParameterName


class _Balance(_Model):
    """A prepaid credit: what is left, and how long it lasts at the burn. ``balance:<line>`` in the check."""

    line: Line
    label: Annotated[str, Field(min_length=1)]
    #: Attention when what is left lasts fewer days than this at the burn. Whole days, as expiry is a date.
    warn_days: Annotated[int, Field(ge=0)]
    #: Attention when what is left is at or under this, whatever the burn.
    floor_usd: Usd
    #: Through this day (UTC) the line does not page, because a person keeps the credit empty on purpose. It
    #: still shows its state and says why; from the next day it pages again with no config change.
    quiet_until: Annotated[date | None, Field(strict=False)] = None
    #: Why it is quiet. Required with ``quiet_until``.
    quiet_why: Annotated[str, Field(min_length=1)] | None = None

    @model_validator(mode="after")
    def _quiet_says_why(self) -> Self:
        if (self.quiet_until is None) != (self.quiet_why is None):
            raise ValueError("quiet_until and quiet_why go together")
        return self


class _MeasuredBalance(_Balance):
    """A balance read each run, whose burn is the fall of the stored readings since the last top-up, so a
    top-up does not count as negative spend."""

    #: The burn is measured over this many days of stored readings.
    burn_days: Annotated[float, Field(gt=0, le=14)]
    #: Until the readings since the last top-up span this many hours the burn is not known, and only the floor
    #: and a suspension count. At most half of ``burn_days``, so a missed or late run cannot keep the burn
    #: unknown. A burn still unknown after ``burn_days`` makes the line unknown, unless the floor or a
    #: suspension makes it attention.
    min_burn_hours: Annotated[float, Field(gt=0)]
    max_unread_hours: Annotated[float, Field(gt=0, le=72)]

    @model_validator(mode="after")
    def _readings_outlast_the_unread_window(self) -> Self:
        # Readings older than burn_days are dropped, so a shorter window would make an unread balance unknown
        # before max_unread_hours.
        if self.burn_days * 24 < self.max_unread_hours:
            raise ValueError("burn_days must cover max_unread_hours")
        if self.min_burn_hours > self.burn_days * 12:
            raise ValueError("min_burn_hours must be at most half of burn_days")
        return self


class DeepInfraBalanceSource(_MeasuredBalance):
    """A prepaid DeepInfra account, read from its billing checklist."""

    meter: Literal["deepinfra_balance"]
    secret: ParameterName


class DeepSeekBalanceSource(_MeasuredBalance):
    """A prepaid account read from DeepSeek's own API."""

    meter: Literal["deepseek_balance"]
    secret: ParameterName


JsonField = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


class PublishedBalanceSource(_MeasuredBalance):
    """A prepaid credit whose balance another job publishes as a JSON object in S3, such as the server's own
    ledger of a provider credit no key we hold can read. A reading is the document's dollars at its own time,
    so a publisher that stops leaves the last reading to age into unknown after ``max_unread_hours``."""

    meter: Literal["published_balance"]
    document: Annotated[str, Field(pattern=r"^s3://[^/]+/.+\.json$")]
    #: Top-level field with the dollars left: a number.
    usd_field: JsonField = "available_usd"
    #: Top-level field with when the publisher read it: an ISO 8601 time with its offset.
    at_field: JsonField = "generated_at"


class RecordedBalanceSource(_Balance):
    """A prepaid credit no API key we hold can read, recorded by a person: the balance on the provider's page,
    when it was read, and the burn they expect. What is left now is estimated from those. A record older
    than ``max_record_days`` gives ``attention``. One more than an hour in the future gives ``unknown``."""

    meter: Literal["recorded_balance"]
    balance_usd: Usd
    #: With its offset. A string or a YAML timestamp.
    recorded_at: Annotated[AwareDatetime, Field(strict=False)]
    burn_usd_per_day: Usd
    max_record_days: Annotated[float, Field(gt=0, le=31)]
    #: The day the credit expires, if it does. Attention from ``warn_days`` days before it, that day included.
    expires_on: Annotated[date | None, Field(strict=False)] = None


MeasuredBalanceSource = DeepInfraBalanceSource | DeepSeekBalanceSource | PublishedBalanceSource
BalanceSource = Annotated[MeasuredBalanceSource | RecordedBalanceSource, Field(discriminator="meter")]


class SpendConfig(_Model, CheckSettings):
    #: Bucket of the fleet check records.
    checks_bucket: Annotated[str, Field(min_length=1)]
    #: Each run writes ``<document>YYYY-MM.json``.
    document: Annotated[str, Field(pattern=r"^s3://[^/]+/(?:[^/]+/)+$")]
    sources: Annotated[list[DeepInfraSource], Field(min_length=1)]
    #: Prepaid credits that stop every caller when they run out.
    balances: list[BalanceSource] = []

    @model_validator(mode="after")
    def _each_line_once(self) -> Self:
        if len({source.line for source in self.sources}) != len(self.sources):
            raise ValueError("a line is configured twice")
        if len({balance.line for balance in self.balances}) != len(self.balances):
            raise ValueError("a balance is configured twice")
        return self


class CodexPlanSource(_Model):
    """Read a plan usage window through the Codex app-server, without a model call."""

    meter: Literal["codex_plan"]
    codex_bin: Annotated[str, Field(pattern=r"^/")]
    codex_home: Annotated[str, Field(pattern=r"^/")]
    window_minutes: Annotated[int, Field(gt=0)]
    timeout_seconds: Annotated[float, Field(gt=0, le=60)]


class ClaudePlanSource(_Model):
    """Read a Claude plan usage window from a measured snapshot file, without a model call or login."""

    meter: Literal["claude_plan"]
    #: S3 URI (``s3://bucket/key.json``) or absolute local file path to the measured snapshot JSON.
    measured: Annotated[str, Field(pattern=r"^(?:s3://[^/]+/.+|/.+)$")]
    window_minutes: Annotated[int, Field(gt=0)]
    max_age_minutes: Annotated[int, Field(gt=0)]


class ClaudeOAuthSource(_Model):
    """Read a Claude plan's usage windows with a file-backed sign-in, without a model call.

    The source refreshes the sign-in when its access token nears expiry. The refresh token rotates on
    every refresh, so give one host's sign-in to exactly one home; see :mod:`nousergon_lib.spend.claude_oauth`.
    """

    meter: Literal["claude_oauth"]
    #: The sign-in's home. The credential file is ``<home>/.claude/.credentials.json``; its lock, refresh
    #: backoff and login-age files sit beside it. Only the account that runs the check should read it.
    home: Annotated[str, Field(pattern=r"^/")]
    #: The OAuth client id the sign-in was made with. The refresh sends it; it is an identifier, not a secret.
    client_id: Annotated[str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")]
    #: Length of the window published as ``weekly``.
    window_minutes: Annotated[int, Field(gt=0)]
    #: At this sign-in age the ``login`` measurement asks for a new sign-in.
    login_warn_days: Annotated[float, Field(gt=0, le=365, allow_inf_nan=False)]
    #: Bound on each HTTP request, and on the wait for the sign-in lock.
    timeout_seconds: Annotated[float, Field(gt=0, le=60, allow_inf_nan=False)]
    #: When a person last signed in (``claude auth login``), set by that person after signing in. The
    #: credential file carries nothing that tells a new sign-in from a refresh, since both rotate the refresh
    #: token, so the sign-in age only ever restarts from this field. Once set and not in the future it is the
    #: sign-in date, whatever the sidecar says; until it is set, the oldest known age stands.
    login_reset_at: AwareDatetime | None = None


class PlanConfig(_Model, CheckSettings):
    """One plan usage record and its fleet check, separate from dollar spend."""

    checks_bucket: Annotated[str, Field(min_length=1)]
    record: Annotated[str, Field(pattern=r"^s3://[^/]+/.+\.json$")]
    source: Annotated[CodexPlanSource | ClaudePlanSource | ClaudeOAuthSource, Field(discriminator="meter")]


class SpendReading(_Model):
    """A good reading of month-to-date dollars at a point in time."""

    at: AwareDatetime
    mtd_cost_usd: Usd


class LastRead(SpendReading):
    """The newest good reading, and the budget it was compared with."""

    budget_usd: Positive

    @property
    def percent(self) -> float:
        return round(self.mtd_cost_usd / self.budget_usd * 100, 6)


class Row(_Model):
    """One line, in the field names the fleet's cost rollup readers already use."""

    key: str
    label: str
    #: ``ok`` only when this run read the line. Then ``mtd_cost_usd`` holds the figure, else it is null.
    status: Literal["ok", "error"]
    mtd_cost_usd: Usd | None
    budget_usd: Positive
    error: str | None
    #: The newest good reading, which is this run's when ``status`` is ``ok``. Otherwise not current spend.
    last_read: LastRead | None
    #: The share of the budget up to which passed thresholds are in a published record this month.
    reported_percent: Usd
    #: Recent good readings, kept only for a line with a daily warning.
    readings: list[SpendReading] = []

    @model_serializer(mode="wrap")
    def _serialize(self, serialize: SerializerFunctionWrapHandler) -> dict[str, object]:
        row = cast("dict[str, object]", serialize(self))
        if not self.readings:
            row.pop("readings", None)
        return row


class BalanceReading(_Model):
    at: AwareDatetime
    #: Dollars ready to spend. Negative when the account owes.
    usd: Annotated[float, Field(allow_inf_nan=False)]
    suspended: bool


class BalanceRow(_Model):
    """One API-read prepaid balance and the good readings its burn is measured from, oldest first."""

    key: str
    label: str
    status: Literal["ok", "error"]
    error: str | None
    readings: list[BalanceReading]
    #: Since when the burn could not be measured from the readings; ``None`` while it can.
    burn_unknown_since: AwareDatetime | None = None


class Document(_Model):
    #: UTC calendar month, ``YYYY-MM``.
    period: str
    #: When the run that wrote this started.
    as_of: AwareDatetime
    check_id: str
    run_id: str
    providers: list[Row]
    balances: list[BalanceRow] = []
