"""The spend monitor's config and its published document."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from typing_extensions import Self

Usd = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class SpendError(RuntimeError):
    """A failure whose message is safe to publish: it holds no input, credential or response text."""


class _Model(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class DeepInfraSource(_Model):
    """A spend line metered by DeepInfra's billing API."""

    meter: Literal["deepinfra"]
    #: The document's row key, and ``line:<line>`` in the check.
    line: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]*$")]
    label: Annotated[str, Field(min_length=1)]
    budget_usd: Positive
    #: Percentages of the budget. Each is reported once a month, when month-to-date spend passes it.
    alert_at_percent: Annotated[list[Positive], Field(min_length=1)]
    #: While a line cannot be read, its last good reading stands for this long. Then it is unknown.
    max_unread_hours: Annotated[float, Field(gt=0, le=72)]
    #: Full name of the SSM parameter that holds the API key. The key needs the billing:read scope.
    secret: Annotated[str, Field(pattern=r"^(/[A-Za-z0-9_.-]+)+$")]


class SpendConfig(_Model):
    #: The fleet check this publishes, and the owner of ``document``: a document of another check is refused.
    check_id: Annotated[str, Field(min_length=1)]
    #: Bucket of the fleet check records.
    checks_bucket: Annotated[str, Field(min_length=1)]
    #: How often the caller runs this, and how much later its record may still count as current.
    cadence_minutes: Annotated[int, Field(gt=0)]
    grace_minutes: Annotated[int, Field(gt=0)]
    #: Each run writes ``<document>YYYY-MM.json``.
    document: Annotated[str, Field(pattern=r"^s3://[^/]+/(?:[^/]+/)+$")]
    sources: Annotated[list[DeepInfraSource], Field(min_length=1)]

    @model_validator(mode="after")
    def _each_line_once(self) -> Self:
        if len({source.line for source in self.sources}) != len(self.sources):
            raise ValueError("a line is configured twice")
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


class PlanConfig(_Model):
    """One plan usage record and its fleet check, separate from dollar spend."""

    check_id: Annotated[str, Field(min_length=1)]
    checks_bucket: Annotated[str, Field(min_length=1)]
    cadence_minutes: Annotated[int, Field(gt=0)]
    grace_minutes: Annotated[int, Field(gt=0)]
    record: Annotated[str, Field(pattern=r"^s3://[^/]+/.+\.json$")]
    source: Annotated[CodexPlanSource | ClaudePlanSource | ClaudeOAuthSource, Field(discriminator="meter")]


class LastRead(_Model):
    """A good reading: month-to-date dollars, and the budget they were compared with."""

    at: AwareDatetime
    mtd_cost_usd: Usd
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


class Document(_Model):
    #: UTC calendar month, ``YYYY-MM``.
    period: str
    #: When the run that wrote this started.
    as_of: AwareDatetime
    check_id: str
    run_id: str
    providers: list[Row]
