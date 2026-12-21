"""One function per meter: read a line's month-to-date dollars, or say why it cannot be read."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Annotated

import requests
from krepis.http_retry import request_with_retry
from pydantic import BaseModel, Field
from typing_extensions import assert_never

from nousergon_lib.spend.models import (
    DeepInfraSource,
    FixedSource,
    NoneSource,
    Reading,
    Source,
    SpendError,
    safe_reason,
)

DEEPINFRA_USAGE_URL = "https://api.deepinfra.com/payment/usage"

#: Reads a secret by name.
Secret = Callable[[str], str]


class _DeepInfraMonth(BaseModel):
    period: str
    #: Integer cents.
    total_cost: Annotated[int, Field(strict=True, ge=0)]


class _DeepInfraUsage(BaseModel):
    months: list[_DeepInfraMonth]


def deepinfra(source: DeepInfraSource, now: datetime, secret: Secret) -> Reading:
    """The month's billed total. A month DeepInfra does not list is unknown, not zero."""
    period = now.strftime("%Y.%m")
    with requests.Session() as session:
        session.headers["Authorization"] = f"Bearer {secret(source.secret)}"
        response = request_with_retry(DEEPINFRA_USAGE_URL, params={"from": period}, session=session, label="deepinfra")
    if response.status_code in (401, 403):
        raise SpendError(f"HTTP {response.status_code}: the key is refused or lacks the billing:read scope")
    if response.status_code != 200:
        raise SpendError(f"HTTP {response.status_code}")
    usage = _DeepInfraUsage.model_validate_json(response.content)
    totals = [month.total_cost for month in usage.months if month.period == period]
    if len(totals) != 1:
        raise SpendError(f"the usage response lists {period} {len(totals)} times")
    return Reading(status="ok", BilledCost=totals[0] / 100)


def read(source: Source, now: datetime, secret: Secret) -> Reading:
    """Read one line. Any failure is that line's ``error`` reading, so it never hides another line."""
    try:
        if isinstance(source, DeepInfraSource):
            return deepinfra(source, now, secret)
        if isinstance(source, FixedSource):
            return Reading(status="fixed", BilledCost=source.monthly_usd)
        if isinstance(source, NoneSource):  # pyright: ignore[reportUnnecessaryIsInstance]  # makes a new meter a type error
            return Reading(status="unmetered", reason=source.why)
        assert_never(source)
    except Exception as exc:  # noqa: BLE001 - every failure is the same answer: no figure
        return Reading(status="error", reason=f"read failed: {safe_reason(exc)}")
