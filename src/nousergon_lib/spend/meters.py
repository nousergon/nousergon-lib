"""Read a line's month-to-date dollars, or a prepaid account's balance."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Annotated, cast

import requests
from krepis.http_retry import request_with_retry
from pydantic import BaseModel, ConfigDict, Field, HttpUrl

from nousergon_lib.costs.providers import collect_deepseek
from nousergon_lib.spend.models import (
    DeepInfraBalanceSource,
    DeepInfraSource,
    DeepSeekBalanceSource,
    PublishedBalanceSource,
    SpendError,
)

DEEPINFRA_USAGE_URL = "https://api.deepinfra.com/payment/usage"
DEEPINFRA_CHECKLIST_URL = "https://api.deepinfra.com/payment/checklist"
DEEPSEEK_ORIGIN = HttpUrl("https://api.deepseek.com/")

#: A time ends in Z or a valid offset: hours 00-23, minutes 00-59.
_OFFSET = re.compile(r"(?:Z|[+-](?:[01]\d|2[0-3]):?[0-5]\d)$")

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


def deepinfra_balance(source: DeepInfraBalanceSource, secret: Secret) -> tuple[float, bool]:
    """Dollars ready to spend, and whether DeepInfra has suspended the account. The usage since the latest
    invoice is taken off the credit, because DeepInfra takes it only when it invoices."""
    answer = _DeepInfraChecklist.model_validate_json(_get(DEEPINFRA_CHECKLIST_URL, secret(source.secret)))
    return round(-answer.stripe_balance - answer.recent, 4), answer.suspended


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


def published_balance(source: PublishedBalanceSource, fetch: Callable[[str], bytes]) -> tuple[float, datetime]:
    """The dollars left and when the publisher read them. Anything else than a number and a time with its
    offset is an error, never zero, and the message names only the field."""
    try:
        found: object = json.loads(fetch(source.document))
    except json.JSONDecodeError as exc:
        raise SpendError("the published balance is not JSON") from exc
    if not isinstance(found, dict):
        raise SpendError("the published balance is not a JSON object")
    fields = cast("dict[str, object]", found)
    usd = fields.get(source.usd_field)
    try:
        dollars = float(usd) if isinstance(usd, (int, float)) and not isinstance(usd, bool) else math.nan
    except OverflowError:  # an integer past the float range
        dollars = math.nan
    if not math.isfinite(dollars):
        raise SpendError(f"{source.usd_field} is not a number")
    at = fields.get(source.at_field)
    # fromisoformat folds an offset such as +00:60 into +01:00, so the offset's form is checked first.
    try:
        when = datetime.fromisoformat(at) if isinstance(at, str) and _OFFSET.search(at) else None
    except ValueError:
        when = None
    if when is None or when.tzinfo is None:
        raise SpendError(f"{source.at_field} is not a time with its offset")
    return dollars, when.astimezone(timezone.utc)
