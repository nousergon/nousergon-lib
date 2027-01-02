"""Read a line's month-to-date dollars, or a prepaid account's balance."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Annotated

import requests
from krepis.http_retry import request_with_retry
from pydantic import BaseModel, ConfigDict, Field, HttpUrl

from nousergon_lib.costs.providers import collect_deepseek
from nousergon_lib.spend.models import (
    DeepInfraBalanceSource,
    DeepInfraSource,
    DeepSeekBalanceSource,
    SpendError,
)

DEEPINFRA_USAGE_URL = "https://api.deepinfra.com/payment/usage"
DEEPINFRA_CHECKLIST_URL = "https://api.deepinfra.com/payment/checklist"
DEEPSEEK_ORIGIN = HttpUrl("https://api.deepseek.com/")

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


class _DeepInfraChecklist(_Answer):
    #: Dollars, unlike the usage above. Negative is money ready to spend, positive is money owed.
    stripe_balance: float
    #: Dollars used since the latest invoice, not yet taken from ``stripe_balance``.
    recent: float
    suspended: bool


def _get(url: str, key: str, params: dict[str, str] | None = None) -> bytes:
    with requests.Session() as session:
        session.headers["Authorization"] = f"Bearer {key}"
        response = request_with_retry(url, params=params, session=session, label="deepinfra")
    if response.status_code != 200:
        hint = ": the key is refused or lacks the billing:read scope" if response.status_code in (401, 403) else ""
        raise SpendError(f"HTTP {response.status_code}{hint}")
    return response.content


def deepinfra_balance(source: DeepInfraBalanceSource, secret: Secret) -> tuple[float, bool, float]:
    """Dollars left after unbilled usage, suspension status and the unbilled usage itself."""
    answer = _DeepInfraChecklist.model_validate_json(_get(DEEPINFRA_CHECKLIST_URL, secret(source.secret)))
    return round(-answer.stripe_balance - answer.recent, 4), answer.suspended, answer.recent


def deepseek_balance(source: DeepSeekBalanceSource, secret: Secret) -> tuple[float, bool]:
    """DeepSeek's USD balance. The collector refuses an unavailable account with credit left."""
    return collect_deepseek(DEEPSEEK_ORIGIN, secret(source.secret)).usd, False


def deepinfra(source: DeepInfraSource, now: datetime, secret: Secret) -> float:
    """The UTC month's billed dollars so far. A month DeepInfra does not list is an error, not zero."""
    period = now.strftime("%Y.%m")
    content = _get(DEEPINFRA_USAGE_URL, secret(source.secret), {"from": period})
    totals = [
        month.total_cost for month in _DeepInfraUsage.model_validate_json(content).months if month.period == period
    ]
    if len(totals) != 1:
        raise SpendError(f"the answer lists {period} {len(totals)} times")
    return totals[0] / 100
