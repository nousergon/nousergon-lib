"""The spend monitor's config, one line's reading, and the published document."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, Union

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from typing_extensions import Self

Usd = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Budget = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Mode = Literal["shadow", "live"]
#: Only a line read in this run is ``ok``. ``fixed`` is a configured price, ``error`` a failed read
#: and ``unmetered`` a line no API measures: a reader must treat all three as unknown spend.
Status = Literal["ok", "fixed", "error", "unmetered"]


class SpendError(RuntimeError):
    """A failure whose message is safe to log and publish: it holds no input, credential or response."""


def safe_reason(exc: BaseException) -> str:
    """Why something failed, without the input that caused it: a library's message can quote a rejected
    config value, a header or a response body, so only positions, field paths and error types are given."""
    if isinstance(exc, SpendError):
        return str(exc)
    if isinstance(exc, ValidationError):
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
        return "; ".join(f"{'.'.join(map(str, error['loc'])) or 'document'}: {error['type']}" for error in errors)
    if isinstance(exc, yaml.MarkedYAMLError) and exc.problem_mark is not None:
        return f"{type(exc).__name__} at line {exc.problem_mark.line + 1}, column {exc.problem_mark.column + 1}"
    return type(exc).__name__


class _Config(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class _Line(_Config):
    #: The document's row key. It never contains ":", which separates the parts of an alert condition.
    line: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]*$")]
    label: str | None = None


class MeteredSource(_Line):
    """A line a vendor API measures."""

    budget_usd: Budget
    #: The reading is unknown at once; the page waits this long, so a vendor blip pages nobody.
    page_after_hours: Annotated[float, Field(ge=0, le=72)]


class DeepInfraSource(MeteredSource):
    meter: Literal["deepinfra"]
    #: Full name of the SSM parameter that holds the API key. The key needs the billing:read scope.
    secret: Annotated[str, Field(pattern=r"^(/[A-Za-z0-9_.-]+)+$")]


class FixedSource(_Line):
    """A flat monthly price: shown, never measured."""

    meter: Literal["fixed"]
    monthly_usd: Budget

    @property
    def budget_usd(self) -> float:
        return self.monthly_usd


class NoneSource(_Line):
    """A line no API measures: shown so it is not forgotten, never healthy."""

    meter: Literal["none"]
    why: Annotated[str, Field(min_length=1)]
    budget_usd: Budget | None = None


Source = Annotated[Union[DeepInfraSource, FixedSource, NoneSource], Field(discriminator="meter")]


class SpendConfig(_Config):
    #: ``shadow`` writes the document and never pages. ``live`` also pages.
    mode: Mode
    #: Live writes ``<document>YYYY-MM.json``, shadow ``<document>shadow/YYYY-MM.json``.
    document: Annotated[str, Field(pattern=r"^s3://[^/]+/(?:[^/]+/)+$")]
    #: Bucket of the fleet check envelopes (``nousergon_lib.fleet_check_result``).
    checks_bucket: Annotated[str, Field(min_length=1)]
    #: How often the caller really runs this; an envelope older than that is stale.
    cadence_minutes: Annotated[int, Field(gt=0)]
    sources: Annotated[list[Source], Field(min_length=1)]

    @model_validator(mode="after")
    def _one_row_per_line(self) -> Self:
        lines = [source.line for source in self.sources]
        if repeated := sorted({line for line in lines if lines.count(line) > 1}):
            raise ValueError(f"lines are configured twice: {', '.join(repeated)}")
        return self


class Reading(BaseModel):
    """One line's month-to-date billed dollars (FOCUS ``BilledCost``), or why there is no figure."""

    model_config = ConfigDict(strict=True, frozen=True)

    status: Status
    BilledCost: Usd | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def _a_cost_or_a_reason(self) -> Self:
        measured = self.status in ("ok", "fixed")
        if measured != (self.BilledCost is not None) or measured == bool(self.reason):
            raise ValueError("a reading holds either a cost or the reason there is none")
        return self


class Row(BaseModel):
    """One line in the document, in the field names the fleet's cost rollup readers already use."""

    key: str
    label: str
    status: Status
    mtd_cost_usd: Usd | None
    budget_usd: float | None
    projected_month_end_usd: float | None
    verdict: str
    error: str | None = None
    note: str | None = None
    #: The first run of the current streak of failed reads.
    unknown_since: datetime | None = None


class Document(BaseModel):
    #: UTC calendar month, ``YYYY-MM``.
    period: str
    #: When this run started reading.
    as_of: datetime
    mode: Mode
    run_id: str
    providers: list[Row]
