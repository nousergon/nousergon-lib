"""Read a line's month-to-date dollars."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Annotated

import requests
from krepis.http_retry import request_with_retry
from pydantic import BaseModel, ConfigDict, Field

from nousergon_lib.spend.models import DeepInfraSource, SpendError

DEEPINFRA_USAGE_URL = "https://api.deepinfra.com/payment/usage"

#: Reads a secret by its full parameter name.
Secret = Callable[[str], str]


class _Answer(BaseModel):
    model_config = ConfigDict(strict=True)


class _DeepInfraMonth(_Answer):
    period: str
    #: Cents.
    total_cost: Annotated[int, Field(ge=0)]


class _DeepInfraUsage(_Answer):
    months: list[_DeepInfraMonth]


def deepinfra(source: DeepInfraSource, now: datetime, secret: Secret) -> float:
    """The UTC month's billed dollars so far. A month DeepInfra does not list is an error, not zero."""
    period = now.strftime("%Y.%m")
    with requests.Session() as session:
        session.headers["Authorization"] = f"Bearer {secret(source.secret)}"
        response = request_with_retry(DEEPINFRA_USAGE_URL, params={"from": period}, session=session, label="deepinfra")
    if response.status_code != 200:
        hint = ": the key is refused or lacks the billing:read scope" if response.status_code in (401, 403) else ""
        raise SpendError(f"HTTP {response.status_code}{hint}")
    totals = [month.total_cost for month in _DeepInfraUsage.model_validate_json(response.content).months
              if month.period == period]
    if len(totals) != 1:
        raise SpendError(f"the answer lists {period} {len(totals)} times")
    return totals[0] / 100
