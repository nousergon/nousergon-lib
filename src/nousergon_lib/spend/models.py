"""The spend monitor's config, one line's reading, and the published document."""

from __future__ import annotations

from typing import Annotated, Literal, Union

import yaml
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic_core import PydanticCustomError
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
        found: list[str] = []
        for error in exc.errors(include_url=False, include_context=False, include_input=False):
            # An unknown key is input too, and it ends the path: only its parent is named.
            path = error["loc"][:-1] if error["type"] in ("extra_forbidden", "invalid_key") else error["loc"]
            found.append(f"{'.'.join(map(str, path)) or 'top level'}: {error['type']}")
        return "; ".join(found)
    if isinstance(exc, yaml.MarkedYAMLError) and exc.problem_mark is not None:
        return f"{type(exc).__name__} at line {exc.problem_mark.line + 1}, column {exc.problem_mark.column + 1}"
    return type(exc).__name__


class _Config(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class _Line(_Config):
    #: The document's row key and the finding's key.
    line: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]*$")]
    label: str | None = None


class MeteredSource(_Line):
    """A line a vendor API measures."""

    budget_usd: Budget
    #: A failed read is unknown spend at once. It is a finding only when the last good reading is older
    #: than this, so a vendor blip calls nobody.
    max_unread_hours: Annotated[float, Field(ge=0, le=72)]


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
    #: ``shadow`` does the same work as ``live`` under its own document prefix and check id.
    mode: Mode
    #: Live writes ``<document>YYYY-MM.json``, shadow ``<document>shadow/YYYY-MM.json``.
    document: Annotated[str, Field(pattern=r"^s3://[^/]+/(?:[^/]+/)+$")]
    #: Bucket of the fleet check envelopes (``nousergon_lib.fleet_check_result``).
    checks_bucket: Annotated[str, Field(min_length=1)]
    #: How often the caller really runs this; an envelope older than that is stale.
    cadence_minutes: Annotated[int, Field(gt=0)]
    sources: Annotated[list[Source], Field(min_length=1)]

    @model_validator(mode="after")
    def _one_row_per_line_and_something_to_measure(self) -> Self:
        if len({source.line for source in self.sources}) != len(self.sources):
            raise PydanticCustomError("line_configured_twice", "a line is configured twice")
        if not any(isinstance(source, MeteredSource) for source in self.sources):
            # Every run would look healthy having measured nothing.
            raise PydanticCustomError("no_metered_line", "no line has a meter")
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


class LastRead(BaseModel):
    """A line's last good reading. A failed read keeps it; nothing else crosses from run to run."""

    at: AwareDatetime
    mtd_cost_usd: Usd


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
    #: Not current spend: ``mtd_cost_usd`` is, and it is null when this run could not read the line.
    last_read: LastRead | None = None


class Document(BaseModel):
    #: UTC calendar month, ``YYYY-MM``.
    period: str
    #: When this run started reading.
    as_of: AwareDatetime
    mode: Mode
    run_id: str
    providers: list[Row]
