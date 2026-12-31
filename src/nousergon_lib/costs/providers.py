"""Collect provider expenses for the cost ledger, without reading AWS costs.

``EXPENSE_COLLECTOR_SETTINGS`` is a JSON object matching :class:`Settings`. The
SSM parameters named there hold the live API credentials. The configured HTTPS
origins are for billing and balance APIs, not routed inference endpoints. ``handler`` normally
writes the current UTC month's document and a dated copy. An event with
``mode: reconcile`` and a closed ``period`` (YYYY-MM) writes a refreshed report
under ``reconciliation/`` only, using that month's stored prepaid observations.
Prepaid deltas and priced Neon usage are estimates, not final bills.

The prepaid meter counts visible decreases only. A top-up masked by spending
between readings cannot be separated from that spending by a balance API.
Schedule one writer for the prefix. S3 conditional puts refuse superseded
writes; they are not a transaction across keys. Alert delivery uses the shared
check record, then marks the edge as reported. If marking fails after publish,
the next run can report that edge again rather than lose it.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from functools import partial
from typing import Annotated, Literal, cast
from urllib.parse import quote, urlencode

import boto3  # pyright: ignore[reportMissingTypeStubs]
import requests
from botocore.exceptions import ClientError  # pyright: ignore[reportMissingTypeStubs]
from krepis.agent_slot.secret_files import ssm_secret
from krepis.aws_region import resolve_region
from krepis.http_retry import request_with_retry
from krepis.strict_config import json_document
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    TypeAdapter,
    model_validator,
)
from typing_extensions import Self

from nousergon_lib import rehearsal
from nousergon_lib.actions_billing import UsageItem, daily_usage
from nousergon_lib.costs import neon
from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.github_http import api_json
from nousergon_lib.required_env import required_env
from nousergon_lib.run_check import ATTENTION_EXIT, Measurement, run_check
from nousergon_lib.spend.store import S3Client
from nousergon_lib.spend.values import code, iso_time

CHECK_ID = "expense-collector"
SETTINGS_ENV = "EXPENSE_COLLECTOR_SETTINGS"
Provider = Literal["anthropic_api", "openrouter", "deepseek", "neon", "github_org", "github_user"]
Prepaid = Literal["openrouter", "deepseek"]
PREPAID: tuple[Prepaid, ...] = ("openrouter", "deepseek")
LABELS: dict[Provider, str] = {
    "anthropic_api": "Anthropic API",
    "openrouter": "OpenRouter",
    "deepseek": "DeepSeek",
    "neon": "Neon",
    "github_org": "GitHub organization",
    "github_user": "GitHub user",
}
Doc = dict[str, object]
Secret = Callable[[str], str]
Name = Annotated[str, StringConstraints(min_length=1, pattern=r"^\S+$")]
Parameter = Annotated[str, StringConstraints(pattern=r"^(/[A-Za-z0-9_.-]+)+$")]
Money = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Finite = Annotated[float, Field(allow_inf_nan=False)]
Period = Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")]


def _origin(value: HttpUrl) -> HttpUrl:
    if (value.scheme != "https" or value.path != "/" or value.username is not None or value.password is not None
            or value.query is not None or value.fragment is not None):
        raise ValueError("expected an HTTPS origin")
    return value


Origin = Annotated[HttpUrl, AfterValidator(_origin)]


class _Settings(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class ApiSettings(_Settings):
    parameter: Parameter
    origin: Origin


class BalanceSettings(ApiSettings):
    floor_usd: Finite
    warn_days: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None


class NeonSettings(_Settings):
    parameter: Parameter
    org_id: Name
    compute_usd_per_cu_hour: Money
    transfer_usd_per_gb: Money
    storage_usd_per_gb_month: Money


class GitHubSettings(_Settings):
    parameter: Parameter
    account: Name


class FixedExpense(_Settings):
    key: Name
    label: Annotated[str, Field(min_length=1)]
    monthly_usd: Money


class Settings(_Settings):
    bucket: Name
    prefix: Name
    checks_bucket: Name
    cadence_minutes: Annotated[int, Field(gt=0)]
    grace_minutes: Annotated[int, Field(gt=0)]
    budgets: dict[Provider, Money]
    anthropic: ApiSettings
    openrouter: BalanceSettings
    deepseek: BalanceSettings
    neon: NeonSettings
    github_org: GitHubSettings
    github_user: GitHubSettings
    fixed: list[FixedExpense]

    @model_validator(mode="after")
    def _covers_rows(self) -> Self:
        keys = {row.key for row in self.fixed}
        if keys & (LABELS.keys() | {"aws"}) or len(keys) != len(self.fixed) or self.budgets.keys() != LABELS.keys():
            raise ValueError("provider budgets must cover the provider rows; fixed rows need their own keys")
        if not self.prefix.strip("/") or self.prefix.startswith("/"):
            raise ValueError("the prefix must name a path below the bucket root")
        return self


class _Event(_Settings):
    mode: Literal["collect", "reconcile"] = "collect"
    period: Period | None = None

    @model_validator(mode="after")
    def _reconcile_needs_a_month(self) -> Self:
        if (self.mode == "reconcile") != (self.period is not None):
            raise ValueError("only reconciliation takes a period")
        return self


@dataclass(frozen=True)
class Month:
    start: datetime
    end: datetime
    as_of: datetime

    @property
    def period(self) -> str:
        return self.start.strftime("%Y-%m")

    @property
    def elapsed(self) -> float:
        return (self.as_of - self.start) / (self.end - self.start)

    @property
    def elapsed_days(self) -> float:
        return (self.as_of - self.start) / timedelta(days=1)


def month_window(now: datetime, period: str | None = None) -> Month:
    """The UTC month to date, or a completed month for reconciliation."""
    start, end = neon.billing_month(now)
    if period is None:
        return Month(start, end, now.astimezone(timezone.utc))
    previous = datetime.combine(date.fromisoformat(f"{period}-01"), time(), timezone.utc)
    if previous >= start:
        raise ValueError("reconciliation needs a closed month")
    start, end = neon.billing_month(previous)
    return Month(start, end, end)


def pace(cost: float, budget: float, month: Month) -> tuple[float | None, str]:
    projected = cost / month.elapsed if month.elapsed else None
    if projected is None:
        return None, "unknown"
    return projected, "over" if projected > budget else "under"


@dataclass(frozen=True)
class Expense:
    cost: float
    detail: Doc = field(default_factory=dict)
    balance: float | None = None


@dataclass(frozen=True)
class Balance:
    usd: float
    detail: Doc


class _Answer(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)


class _AnthropicCost(_Answer):
    amount: str  # decimal US cents as text
    currency: Literal["USD"]


class _AnthropicBucket(_Answer):
    starting_at: AwareDatetime
    ending_at: AwareDatetime
    results: list[_AnthropicCost]


class _AnthropicPage(_Answer):
    data: list[_AnthropicBucket]
    has_more: bool
    next_page: str | None


class _OpenRouterCredits(_Answer):
    total_credits: Money
    total_usage: Money


class _OpenRouterAnswer(_Answer):
    data: _OpenRouterCredits


class _DeepSeekBalance(_Answer):
    currency: str
    total_balance: str


class _DeepSeekAnswer(_Answer):
    is_available: bool
    balance_infos: list[_DeepSeekBalance]


def _get(url: str, headers: Mapping[str, str], params: Mapping[str, str] | None = None) -> bytes:
    with requests.Session() as session:
        session.headers.update(headers)
        response = request_with_retry(url, params=params, session=session, label=CHECK_ID)
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("expected a complete HTTP response")
        return response.content


def _amount(text: str) -> float:
    amount = float(text)
    if not math.isfinite(amount):
        raise ValueError("not a finite amount")
    return amount


def collect_anthropic(origin: HttpUrl, token: str, month: Month) -> Expense:
    """Anthropic Admin Cost Report, in UTC day buckets and US cents."""
    end = datetime.combine(month.as_of.date(), time(), timezone.utc)
    if end < month.as_of:
        end += timedelta(days=1)
    params = {"starting_at": month.start.isoformat(), "ending_at": end.isoformat()}
    headers = {"x-api-key": token, "anthropic-version": "2023-06-01"}
    seen: set[str] = set()
    amounts: list[float] = []
    next_day = month.start
    while True:
        page = _AnthropicPage.model_validate_json(
            _get(f"{origin}v1/organizations/cost_report", headers, params)
        )
        if not page.data:
            raise ValueError("the cost report returned an empty page")
        for bucket in page.data:
            if bucket.starting_at != next_day or bucket.ending_at != next_day + timedelta(days=1):
                raise ValueError("the cost report has a missing or unexpected day")
            next_day = bucket.ending_at
            amounts.extend(_amount(item.amount) for item in bucket.results)
        if not page.has_more:
            if next_day != end:
                raise ValueError("the cost report did not cover the month to date")
            return Expense(math.fsum(amounts) / 100)
        if not page.next_page or page.next_page in seen or next_day >= end:
            raise ValueError("the cost report did not advance to a new page")
        seen.add(page.next_page)
        params["page"] = page.next_page


def collect_openrouter(origin: HttpUrl, token: str) -> Balance:
    """OpenRouter management-key credit totals; the caller meters the resulting balance."""
    result = _OpenRouterAnswer.model_validate_json(
        _get(f"{origin}api/v1/credits", {"Authorization": f"Bearer {token}"})
    ).data
    balance = result.total_credits - result.total_usage
    return Balance(balance, {"credits_remaining_usd": balance, "lifetime_usage_usd": result.total_usage})


def collect_deepseek(origin: HttpUrl, token: str) -> Balance:
    """DeepSeek's USD balance; require one USD reading and never convert other balances."""
    result = _DeepSeekAnswer.model_validate_json(
        _get(f"{origin}user/balance", {"Authorization": f"Bearer {token}"})
    )
    [info] = (info for info in result.balance_infos if info.currency == "USD")
    balance = _amount(info.total_balance)
    if not result.is_available and balance > 0:
        raise ValueError("balance and availability disagree")
    return Balance(balance, {"balance": balance, "currency": info.currency})


class _GitHubItem(UsageItem):
    net_usd: Finite = Field(alias="netAmount")


class _GitHubReport(_Answer):
    usageItems: Annotated[list[_GitHubItem], Field(min_length=1)]


class _GitHubRepo(_Answer):
    visibility: Literal["public", "private", "internal"]


def collect_github(token: str, month: Month, *, account: str, organization: bool) -> Expense:
    """Net billed USD by product and Actions minutes by current repository visibility."""
    encoded = quote(account, safe="")
    kind = "organizations" if organization else "users"
    path = f"/{kind}/{encoded}/settings/billing/usage"
    query = urlencode({"year": month.start.year, "month": month.start.month})
    raw, link = api_json("GET", f"{path}?{query}", token)
    if link:
        raise ValueError("the billing report has more pages than were read")
    items = _GitHubReport.model_validate(raw).usageItems
    products: dict[str, float] = {}
    for item in items:
        if not month.start.date() <= item.day < month.end.date() or item.day > month.as_of.date():
            raise ValueError("the billing report has a line outside the window")
        product = item.product.strip().casefold()
        products[product] = products.get(product, 0) + item.net_usd
    minutes: dict[str, int] = {}
    for usage in daily_usage(items, account).values():
        if usage.unusable:
            raise ValueError("the billing report has an unreadable line")
        for (repo, _sku), used in usage.minutes.items():
            minutes[repo] = minutes.get(repo, 0) + used
    public_minutes = 0
    for repo, used in minutes.items():
        name = quote(repo, safe="")
        metadata, _ = api_json("GET", f"/repos/{encoded}/{name}", token)
        if _GitHubRepo.model_validate(metadata).visibility == "public":
            public_minutes += used
    total_minutes = sum(minutes.values())
    return Expense(math.fsum(products.values()), {
        "billed_usd_by_product": dict(products),
        "gha_by_repo": dict(minutes),
        "gha_private_minutes": total_minutes - public_minutes,
        "gha_public_minutes": public_minutes,
        "total_actions_minutes_incl_public_free": total_minutes,
    })


def _stored_time(value: object) -> object:
    return iso_time(value, assume_utc=False) if isinstance(value, str) else value


class Baseline(_Settings):
    balance: Finite
    at: Annotated[AwareDatetime, BeforeValidator(_stored_time)]
    spent_usd: Money
    last_balance: Finite

    def advance(self, balance: float) -> Baseline:
        """Add only what fell since the last reading; never recalculate from the opening balance."""
        return Baseline(
            balance=self.balance, at=self.at,
            spent_usd=self.spent_usd + max(0, self.last_balance - balance), last_balance=balance,
        )


_BASELINES = TypeAdapter(dict[Prepaid, Baseline])
_ALERT_STATE = TypeAdapter(dict[Prepaid, bool])
_SOURCES: dict[Provider, str] = {
    "anthropic_api": "admin_api", "openrouter": "credits_diff", "deepseek": "balance_diff",
    "neon": "consumption_history_v2", "github_org": "billing_api", "github_user": "billing_api",
}


@dataclass(frozen=True)
class _Row:
    key: str
    label: str
    budget: float
    source: str
    status: Literal["ok", "unknown", "fixed", "error"]
    cost: float | None = None
    projected: float | None = None
    pace: str = "unknown"
    balance: float | None = None
    days_to_zero: float | None = None
    detail: Doc = field(default_factory=dict)
    note: str = ""
    error: str | None = None

    def document(self) -> Doc:
        return {
            "key": self.key, "label": self.label, "status": self.status, "mtd_cost_usd": self.cost,
            "projected_month_end_usd": self.projected, "budget_usd": self.budget, "pace": self.pace,
            "quota": None, "funded_balance_usd": self.balance, "days_to_zero": self.days_to_zero,
            "source": self.source, "detail": self.detail, "note": self.note, "error": self.error,
        }


def fixed_rows(settings: Settings) -> list[_Row]:
    return [
        _Row(row.key, row.label, row.monthly_usd, "budgets_config", "fixed",
             row.monthly_usd, row.monthly_usd, "fixed")
        for row in settings.fixed
    ]


def _neon(settings: NeonSettings, month: Month, secret: Secret) -> Expense:
    detail = neon.billing_cost(
        neon.Api(secret(settings.parameter)), settings.org_id, month.as_of,
        compute_usd_per_cu_hour=settings.compute_usd_per_cu_hour, transfer_usd_per_gb=settings.transfer_usd_per_gb,
        storage_usd_per_gb_month=settings.storage_usd_per_gb_month, start=month.start,
    )
    return Expense(cast(float, detail["total_cost_usd"]), detail)


def _prepaid(key: Prepaid, settings: BalanceSettings, month: Month,
             baselines: dict[Prepaid, Baseline], secret: Secret, *, reconcile: bool) -> Expense:
    before = baselines.get(key)
    if reconcile:
        if before is None:
            raise ValueError("no prepaid observations for the closed month")
        return Expense(before.spent_usd, balance=before.last_balance)
    reader = collect_openrouter if key == "openrouter" else collect_deepseek
    found = reader(settings.origin, secret(settings.parameter))
    after = before.advance(found.usd) if before else Baseline(
        balance=found.usd, at=month.as_of, spent_usd=0, last_balance=found.usd,
    )
    baselines[key] = after
    return Expense(after.spent_usd, found.detail, found.usd)


def _row(key: Provider, budget: float, month: Month, read: Callable[[], Expense]) -> _Row:
    label, source = LABELS[key], _SOURCES[key]
    try:
        result = read()
        projected, grade = pace(result.cost, budget, month)
        if not math.isfinite(result.cost) or (projected is not None and not math.isfinite(projected)):
            raise ValueError("the expense or projection is not finite")
        days = None
        if result.balance is not None and result.cost > 0 and month.elapsed_days:
            days = max(result.balance, 0) * month.elapsed_days / result.cost
            if not math.isfinite(days):
                raise ValueError("days to depletion is not finite")
    except Exception as exc:  # noqa: BLE001 - one failed provider must not hide the others
        return _Row(key, label, budget, source, "unknown", error=f"the reading failed: {failure_location(exc)}")
    return _Row(
        key, label, budget, source, "ok", result.cost, projected, grade, result.balance, days, result.detail,
        "spent since the month's first reading, top-ups left out" if key in PREPAID else "",
    )


def _collect(settings: Settings, month: Month, baselines: dict[Prepaid, Baseline], secret: Secret,
             *, reconcile: bool) -> dict[str, _Row]:
    reads: dict[Provider, Callable[[], Expense]] = {
        "anthropic_api": lambda: collect_anthropic(settings.anthropic.origin, secret(settings.anthropic.parameter), month),
        "openrouter": partial(_prepaid, "openrouter", settings.openrouter, month, baselines, secret, reconcile=reconcile),
        "deepseek": partial(_prepaid, "deepseek", settings.deepseek, month, baselines, secret, reconcile=reconcile),
        "neon": partial(_neon, settings.neon, month, secret),
        "github_org": lambda: collect_github(secret(settings.github_org.parameter), month,
                                             account=settings.github_org.account, organization=True),
        "github_user": lambda: collect_github(secret(settings.github_user.parameter), month,
                                              account=settings.github_user.account, organization=False),
    }
    rows = {key: _row(key, settings.budgets[key], month, reads[key]) for key in LABELS}
    return {**rows, **{row.key: row for row in fixed_rows(settings)}}


def _document(month: Month, rows: Mapping[str, _Row]) -> Doc:
    known = [row for row in rows.values() if row.status in ("ok", "fixed")]
    return {
        "schema_version": 1, "period": month.period, "as_of": month.as_of.isoformat(),
        "month_start": month.start.date().isoformat(), "month_elapsed_frac": month.elapsed,
        "providers": [row.document() for row in rows.values()],
        "totals": {
            "mtd_usd": math.fsum(row.cost for row in known if row.cost is not None),
            "projected_usd": math.fsum(row.projected for row in known if row.projected is not None),
            "budget_usd": math.fsum(row.budget for row in known),
            "incomplete": len(known) != len(rows),
        },
        "warnings": [],
    }


def _reconciliation(month: Month, rows: Mapping[str, _Row], now: datetime) -> Doc:
    # The ledger's month-close review reads a mapping, not the current document's row list.
    estimates = {*PREPAID, "neon"}
    return {
        "schema_version": 1, "period": month.period, "as_of": now.isoformat(),
        "providers": {
            key: {
                "status": "unknown" if key in estimates else "ok" if row.status == "fixed" else row.status,
                "actual_final": None if key in estimates else row.cost,
                "estimate_usd": row.cost if key in estimates else None,
                "note": "usage estimate, not a final bill" if key in estimates else "",
                "error": row.error,
            }
            for key, row in rows.items()
        },
    }


@dataclass(frozen=True)
class _Store:
    client: S3Client
    bucket: str
    prefix: str

    def key(self, path: str) -> str:
        return rehearsal.namespaced_key(f"{self.prefix.rstrip('/')}/{path}", rehearsal.rehearsal_token())

    def read(self, path: str) -> tuple[bytes | None, str | None]:
        try:
            found = self.client.get_object(Bucket=self.bucket, Key=self.key(path))
        except ClientError as exc:
            if code(exc) == "NoSuchKey":
                return None, None
            raise
        if not found["ETag"]:
            raise ValueError("S3 returned no version for the stored record")
        return found["Body"].read(), found["ETag"]

    def put(self, path: str, body: bytes, tag: str | None) -> None:
        condition = {"IfMatch": tag} if tag is not None else {"IfNoneMatch": "*"}
        self.client.put_object(Bucket=self.bucket, Key=self.key(path), Body=body,
                               ContentType="application/json", **condition)

    def document_version(self, path: str, now: datetime) -> str | None:
        raw, tag = self.read(path)
        if raw is not None and _Written.model_validate(json_document(raw.decode())).as_of > now:
            raise ValueError("a newer report is already stored")
        return tag


class _Written(BaseModel):
    as_of: AwareDatetime


class _StoredRow(BaseModel):
    key: str
    status: str


class _Monthly(_Written):
    period: Period
    providers: list[_StoredRow]


def _monthly_version(store: _Store, path: str, month: Month, baselines: Mapping[Prepaid, Baseline]) -> str | None:
    raw, version = store.read(path)
    if raw is not None:
        previous = _Monthly.model_validate(json_document(raw.decode()))
        if previous.period != month.period or previous.as_of > month.as_of:
            raise ValueError("the monthly report is newer or belongs to another month")
        measured = {row.key for row in previous.providers if row.status == "ok"}
        if (measured & set(PREPAID)) - baselines.keys():
            raise ValueError("a previously measured provider has no stored baseline")
    return version


def _json(value: object) -> bytes:
    return json.dumps(value, indent=2, allow_nan=False).encode()


def _baseline(store: _Store, path: str, month: Month) -> tuple[dict[Prepaid, Baseline], str | None]:
    raw, tag = store.read(path)
    state = _BASELINES.validate_python(json_document(raw.decode())) if raw is not None else {}
    if any(not month.start <= row.at <= month.as_of for row in state.values()):
        raise ValueError("the baseline is outside the window")
    return state, tag


def _balance_checks(settings: Settings, rows: Mapping[str, _Row], pending: dict[Prepaid, bool],
                    now: datetime) -> list[Measurement]:
    measurements: list[Measurement] = []
    complete = all(rows[key].balance is not None for key in PREPAID)
    for key in PREPAID:
        row = rows[key]
        spec = getattr(settings, key)
        state: Literal["ok", "attention", "unknown"]
        if row.balance is None:
            state, detail = "unknown", row.error or "the balance could not be measured"
        elif not complete:
            state, detail = "unknown", "the balance check could not measure every prepaid provider"
        else:
            depleted = row.balance <= spec.floor_usd or (
                spec.warn_days is not None and row.days_to_zero is not None and row.days_to_zero <= spec.warn_days
            )
            if depleted and not pending.get(key, False):
                state, detail = "attention", f"Top up {row.label} before callers run out of credits"
            else:
                state, detail = "ok", "no new balance depletion"
            pending[key] = depleted
        measurements.append(Measurement(
            key=key, state=state, detail=detail, observed_at=now, final_at=now,
            max_age=timedelta(minutes=settings.cadence_minutes),
            condition="balance_depletion" if state == "attention" else None,
        ))
    return measurements


def _run(settings: Settings, month: Month, now: datetime, *, reconcile: bool) -> int:
    mark_reported: Callable[[], None] | None = None

    def measure() -> list[Measurement]:
        nonlocal mark_reported
        store = _Store(cast(S3Client, boto3.client("s3")), settings.bucket, settings.prefix)  # pyright: ignore[reportUnknownMemberType]
        secret = partial(ssm_secret, region=resolve_region())
        baseline_path = f"baselines/{month.period}.json"
        baselines, tag = _baseline(store, baseline_path, month)
        before = baselines.copy()
        if reconcile:
            latest = f"reconciliation/{month.period}.json"
            paths = {latest: store.document_version(latest, now)}
        else:
            latest = "latest.json"
            monthly = f"monthly/{month.period}.json"
            snapshot = f"snapshots/{now.date().isoformat()}/{now.time().isoformat()}.json"
            paths = {
                snapshot: store.document_version(snapshot, now),
                monthly: _monthly_version(store, monthly, month, baselines),
                latest: store.document_version(latest, now),
            }
        alert_path = f"alert_state/{CHECK_ID}.json"
        alert, alert_version = store.read(alert_path) if not reconcile else (None, None)
        stored = _ALERT_STATE.validate_python(json_document(alert.decode())) if alert is not None else {}
        rows = _collect(settings, month, baselines, secret, reconcile=reconcile)
        body = _json(_reconciliation(month, rows, now) if reconcile else _document(month, rows))
        for key in PREPAID:
            if rows[key].status == "unknown":
                if key in before:
                    baselines[key] = before[key]
                else:
                    baselines.pop(key, None)
        if baselines != before:
            store.put(baseline_path, _json(_BASELINES.dump_python(baselines, mode="json")), tag)
        for path, version in paths.items():
            store.put(path, body, version)
        if reconcile:
            return []
        pending = stored.copy()
        measurements = _balance_checks(settings, rows, pending, now)
        if pending != stored:
            mark_reported = partial(store.put, alert_path, _json(pending), alert_version)
        return measurements

    if reconcile:
        measure()
        return 0

    def published() -> None:
        if mark_reported is not None:
            mark_reported()

    return run_check(
        CHECK_ID, measure, label="Provider balances", expected=PREPAID, bucket=settings.checks_bucket,
        cadence_minutes=settings.cadence_minutes, grace_minutes=settings.grace_minutes,
        publish=True, on_published=published,
    )


def handler(event: Mapping[str, object] | None, context: object) -> Doc:  # noqa: ARG001 - Lambda contract
    """Publish the ledger document and balance check, or fail the invocation without raw exception text."""
    try:
        settings = Settings.model_validate(json_document(required_env(SETTINGS_ENV)))
        # Scheduled events can include service metadata unrelated to the requested mode.
        request = _Event.model_validate({key: event[key] for key in ("mode", "period") if event and key in event})
        now = datetime.now(timezone.utc)
        month = month_window(now, request.period)
        status = _run(settings, month, now, reconcile=request.mode == "reconcile")
    except Exception as exc:  # noqa: BLE001 - the Lambda runtime logs uncaught exception text
        raise RuntimeError(f"provider collection failed: {failure_location(exc)}") from None
    if status not in (0, ATTENTION_EXIT):
        raise RuntimeError(f"provider collection failed; see the {CHECK_ID} check")
    return {"period": month.period, "mode": request.mode}
