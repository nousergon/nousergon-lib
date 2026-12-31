"""Grade every Neon project's billing-period usage and its compute controls, read-only, as one check.

Run with ``--config FILE [--publish]``; a timer repeats it. :mod:`nousergon_lib.run_check` derives the
verdict, publishes ``ops/checks/<check_id>/latest.json`` and sets the exit status. Without ``--publish``
nothing is written. This module never calls a Neon write API.

Projects are discovered from the organisation's listing, so a new project is covered when it is made.
The check states, for each project the config declares (``<id>`` is the Neon project id):

* ``<id>:compute``, ``<id>:transfer``, ``<id>:storage``: the period's usage against the project's line.
  ``attention`` at ``alert_at_percent`` of the line or more. Compute (CU-hours) and public transfer come
  from consumption history v2, Neon's billing source, for the project's latest billing period. When v2
  has no figure, compute comes from the project's counter: v2 names no metric for a project that nobody used.
  Transfer then uses the project's counter only as an upper bound, because it includes private transfer:
  ``ok`` while the bound is under the alert level, ``unknown`` once it is not. A period begun before this
  month is ``unknown``.
  Storage is the period's billed GB-months from v2 (root, child, restore history and snapshots); without a
  v2 figure, the project's ``synthetic_storage_size``. A storage of 0 is ``unknown``: Neon reports 0 where it
  does not measure it. Compute's line is the lower of the line and a hard quota, which stops the project.
* ``<id>:awake``, for a project with ``awake_max_percent``: the share of wall time the project's
  compute was awake, from ``active_time_seconds`` between two daily snapshots taken
  ``cadence_minutes`` apart (plus or minus ``grace_minutes``). ``attention`` when each of the last
  ``awake_days`` daily shares is above the percent, unless the config names a ``known_awake`` cause whose
  end date has not passed. Across a billing-period start the counters restart,
  so the hours before the reset are unread and that day's share is a range; the range decides only when
  all of it is on one side of the percent. ``unknown`` when a missing day could change the
  answer, and always when today's reading is frozen: ``active_time_seconds``, ``compute_time_seconds`` and
  ``data_transfer_bytes`` all equal to the day before's, in the same period, although an endpoint was
  ``active`` at the day before's check. A frozen counter would read as 0% awake. Flat counters with no
  endpoint active then are an idle day, and its share is 0%. The snapshot marks that project ``reading_freshness.level: STALE_READING``, and the
  ``snapshot`` key is ``attention`` when every declared project is frozen.
* ``<id>:quota``: the live ``settings.quota.compute_time_seconds`` against the declared one. A project
  declared ``limits: alert_only`` must have no quota; 0 and absent both mean none.
* ``<id>:max_cu``: every endpoint's ``autoscaling_limit_max_cu`` against the declared value.

And once: ``projects`` (``attention`` for a project in the organisation that the config does not
declare), ``plan`` (the organisation's plan against the declared one) and ``snapshot``. A project whose
``consumption_period_start`` is not a time with a zone has every key ``unknown``. The awake alarm needs
``cadence_minutes: 1440``.

The snapshot is the day's reading, written with ``--publish`` to ``snapshot_key`` with ``{day}`` set to
the UTC date and again with ``{day}`` set to ``latest``. Its shape follows the earlier daily usage monitor's,
so readers of that one keep working: ``checked_at``, ``plan``, ``level`` and, per project id, ``name``,
``consumption_period_start``, ``consumption_period_end``, ``axes.<axis>.{used, unit, quota, level}``,
``endpoints``, ``raw`` (the project's counters), ``reading_freshness`` and the v2 figures. An axis
without a reading is left out of ``axes``. The awake share is read back from it.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Annotated, Literal, Protocol, cast
from uuid import uuid4

import requests
from krepis.http_retry import request_with_retry
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator
from typing_extensions import Self

from nousergon_lib.check_settings import CheckSettings
from nousergon_lib.config_refusal import config_refusal
from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.workflow_health import MAX_ACCEPTED
from nousergon_lib.yaml_strict import safe_load_unique

API_BASE = "https://console.neon.tech/api/v2"
#: A run that takes longer than this has not shown that its readings are current.
MAX_AGE = timedelta(hours=1)
#: The largest page Neon's project listing gives; a full page is refused rather than cut.
PAGE_LIMIT = 400
#: Consumption history v2's page size for projects.
V2_PAGE_LIMIT = 100
V2_METRICS = {"compute": "compute_unit_seconds", "transfer": "public_network_transfer_bytes"}
#: The billed storage of a period, in byte-months: their sum is what Neon charges for storage
#: (https://neon.com/docs/guides/consumption-metrics). ``synthetic_storage_size`` reads 0 on the Launch plan.
STORAGE_METRICS = (
    "root_branch_bytes_month",
    "child_branch_bytes_month",
    "instant_restore_bytes_month",
    "snapshot_storage_bytes_month",
)
BYTES_PER_GB = 1e9
SECONDS_PER_HOUR = 3600.0
#: The awake share compares one day's snapshot with the next, so it needs a daily cadence.
MINUTES_PER_DAY = 1440
#: The counters that must all stand still, from one daily snapshot to the next, for a reading to count as frozen.
FROZEN_COUNTERS = ("active_time_seconds", "compute_time_seconds", "data_transfer_bytes")
SCHEMA_VERSION = 5
AXES = ("compute", "transfer", "storage")
UNITS = {"compute": "CU-h", "transfer": "GB", "storage": "GB"}
#: The snapshot's ``level`` names, quietest first, as the earlier monitor wrote them.
LEVELS = ("OK", "UNCONFIGURED", "ALERT", "CRITICAL")

State = Literal["ok", "attention", "unknown"]
Percent = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class NeonError(RuntimeError):
    """A failure whose message is safe to publish: it holds no response text, key or value from config."""


class _Model(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class KnownCause(_Model):
    """A known cause that keeps a project awake for now. It ends by itself after ``until``."""

    until: date
    #: What the cause is, shown in the awake key's detail.
    why: Annotated[str, Field(min_length=1)]
    #: The compute line while the cause lasts, so that use above it is still a finding.
    compute_cu_hours: Positive

    @field_validator("until")
    @classmethod
    def _within_reach(cls, value: date) -> date:
        if value > datetime.now(timezone.utc).date() + MAX_ACCEPTED:
            raise ValueError("the end date is too far ahead")
        return value


class ProjectSpec(_Model):
    """One declared project: its lines and the compute controls it must carry."""

    #: Shown in details beside the id.
    label: Annotated[str, Field(min_length=1)]
    #: The period's lines. Reaching ``alert_at_percent`` of one is a finding.
    compute_cu_hours: Positive
    transfer_gb: Positive
    storage_gb: Positive
    #: ``hard_quota``: the live compute quota must equal ``quota_compute_time_seconds``. ``alert_only``: no quota.
    limits: Literal["hard_quota", "alert_only"]
    quota_compute_time_seconds: Annotated[int, Field(gt=0)] | None = None
    #: Every endpoint's ``autoscaling_limit_max_cu`` must equal this.
    max_cu: Positive
    #: The awake alarm; without it the project has no ``awake`` key.
    awake_max_percent: Annotated[float, Field(gt=0, lt=100)] | None = None
    #: Until its date, being awake is no finding and compute has the line named there.
    known_awake: KnownCause | None = None

    @model_validator(mode="after")
    def _quota_matches_limits(self) -> Self:
        if (self.limits == "hard_quota") != (self.quota_compute_time_seconds is not None):
            raise ValueError("hard_quota needs quota_compute_time_seconds, and alert_only must not set it")
        return self

    def known(self, now: datetime) -> KnownCause | None:
        """The known cause, while its date has not passed."""
        cause = self.known_awake
        return cause if cause and now.astimezone(timezone.utc).date() <= cause.until else None


class NeonConfig(_Model, CheckSettings):
    checks_bucket: Annotated[str, Field(min_length=1)]
    #: Full name of the SSM SecureString that holds the Neon API key (an organisation key, read-only use).
    secret: Annotated[str, Field(pattern=r"^(/[A-Za-z0-9_.-]+)+$")]
    org_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$")]
    #: The plan the organisation should be on, as Neon names it (``free_v2``, ``launch``, ...).
    plan: Annotated[str, Field(min_length=1)]
    alert_at_percent: Percent
    #: Consecutive daily awake shares that must all be above a project's ``awake_max_percent``.
    awake_days: Annotated[int, Field(ge=1, le=7)]
    snapshot_bucket: Annotated[str, Field(min_length=1)]
    #: An S3 key holding ``{day}`` once; it is written for the UTC date and for ``latest``.
    snapshot_key: Annotated[str, Field(pattern=r"^[^/\s][^\s{}]*\{day\}[^\s{}]*$")]
    projects: Annotated[dict[Annotated[str, Field(pattern=r"^[a-z0-9-]+$")], ProjectSpec], Field(min_length=1)]

    @model_validator(mode="after")
    def _awake_needs_a_daily_cadence(self) -> Self:
        if self.cadence_minutes != MINUTES_PER_DAY and any(
            spec.awake_max_percent is not None for spec in self.projects.values()
        ):
            raise ValueError("the awake alarm compares daily snapshots, so cadence_minutes must be 1440")
        return self


# -- Neon's answers: only the fields read here; anything else is ignored. --


class _Answer(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class _Stub(_Answer):
    id: str


class _Listing(_Answer):
    projects: list[_Stub]


class _Quota(_Answer):
    compute_time_seconds: int | None = None


class _Settings(_Answer):
    quota: _Quota | None = None


class _Project(_Answer):
    id: str
    name: str = ""
    consumption_period_start: str | None = None
    consumption_period_end: str | None = None
    data_transfer_bytes: float | None = None
    synthetic_storage_size: float | None = None
    compute_time_seconds: float | None = None
    active_time_seconds: float | None = None
    settings: _Settings | None = None


class _ProjectDetail(_Answer):
    project: _Project


class _Endpoint(_Answer):
    id: str
    type: str | None = None
    current_state: str | None = None
    suspend_timeout_seconds: float | None = None
    autoscaling_limit_min_cu: float | None = None
    autoscaling_limit_max_cu: float | None = None


class _Endpoints(_Answer):
    endpoints: list[_Endpoint]


class _Org(_Answer):
    plan: str | None = None


class _Metric(_Answer):
    metric_name: str
    value: float


class _Frame(_Answer):
    metrics: list[_Metric] = []


class _Period(_Answer):
    period_start: str
    period_end: str | None = None
    consumption: list[_Frame] = []


class _V2Project(_Answer):
    project_id: str
    periods: list[_Period] = []


class _V2(_Answer):
    projects: list[_V2Project] = []


class Usage(_Answer):
    """One project's figures for its current billing period from consumption history v2. A metric the
    answer never named is ``None``, never 0. ``whole`` is false when the period began before the queried
    window, so part of it was not read."""

    period_start: str
    compute_unit_seconds: float | None = None
    public_network_transfer_bytes: float | None = None
    root_branch_bytes_month: float | None = None
    child_branch_bytes_month: float | None = None
    instant_restore_bytes_month: float | None = None
    snapshot_storage_bytes_month: float | None = None
    whole: bool = True

    def storage_bytes_month(self) -> float | None:
        """The period's billed storage, or ``None`` when the answer named none of its metrics."""
        named = [value for value in (getattr(self, metric) for metric in STORAGE_METRICS) if value is not None]
        return sum(named) if named else None


# -- The snapshot. Field names are the earlier monitor's, which other programs read. --


class _PreviousRaw(_Answer):
    active_time_seconds: float | None = None
    compute_time_seconds: float | None = None
    data_transfer_bytes: float | None = None


class _PreviousFreshness(_Answer):
    level: str | None = None


class _PreviousEndpoint(_Answer):
    current_state: str | None = None


class _PreviousEntry(_Answer):
    consumption_period_start: str | None = None
    raw: _PreviousRaw | None = None
    endpoints: dict[str, _PreviousEndpoint] = {}
    reading_freshness: _PreviousFreshness | None = None


class _Previous(_Answer):
    """What the awake share reads back from a stored snapshot, of this module or the earlier monitor."""

    checked_at: AwareDatetime
    projects: dict[str, _PreviousEntry] = {}


class Api:
    """Neon's read API. Only GETs."""

    def __init__(self, key: str) -> None:
        self._key = key

    def get(self, path: str, params: Mapping[str, str | int] | None = None) -> bytes:
        with requests.Session() as session:
            session.headers.update({"Authorization": f"Bearer {self._key}", "Accept": "application/json"})
            response = request_with_retry(f"{API_BASE}{path}", params=params, session=session, timeout=30, label="neon")
        if response.status_code != 200:
            hint = ": the key is refused" if response.status_code in (401, 403) else ""
            raise NeonError(f"Neon answered HTTP {response.status_code} for {path.split('/')[1]}{hint}")
        return response.content


class S3Client(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, object]: ...  # noqa: N803
    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...  # noqa: N803


class _Body(Protocol):
    def read(self) -> bytes: ...


def _reason(exc: Exception) -> str:
    return str(exc) if isinstance(exc, NeonError) else failure_location(exc)


def _log(config: NeonConfig, step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": config.check_id, "step": step, "run_id": run_id, **fields}), flush=True)


def _iso(at: datetime) -> str:
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def expected(config: NeonConfig) -> tuple[str, ...]:
    keys: list[str] = ["projects", "plan", "snapshot"]
    for pid, spec in config.projects.items():
        keys += [f"{pid}:{axis}" for axis in AXES]
        keys += [f"{pid}:awake"] if spec.awake_max_percent is not None else []
        keys += [f"{pid}:quota", f"{pid}:max_cu"]
    return tuple(keys)


def discover(api: Api, org_id: str) -> list[str]:
    """Every project id of the organisation. A full page is refused: this reads one page only."""
    listing = _Listing.model_validate_json(api.get("/projects", {"org_id": org_id, "limit": PAGE_LIMIT}))
    if len(listing.projects) >= PAGE_LIMIT:
        raise NeonError(f"the listing returned a full page of {PAGE_LIMIT}; paging is not implemented")
    if not listing.projects:
        raise NeonError("the organisation lists no project: the key's scope changed or every project is gone")
    return [stub.id for stub in listing.projects]


def billing_month(now: datetime) -> tuple[datetime, datetime]:
    start = now.astimezone(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    return start, end


def _consumption_periods(api: Api, org_id: str, start: datetime, now: datetime) -> dict[str, list[Usage]]:
    """Read whole days daily and today's whole hours hourly; the daily report omits today."""
    day = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    hour = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    totals: dict[str, dict[datetime, dict[str, float]]] = {}
    for granularity, frm, to in (("daily", start, day), ("hourly", max(day, start), hour)):
        if to <= frm:
            continue
        page = _V2.model_validate_json(
            api.get(
                "/consumption_history/v2/projects",
                {
                    "org_id": org_id,
                    "from": _iso(frm),
                    "to": _iso(to),
                    "granularity": granularity,
                    "metrics": ",".join((*V2_METRICS.values(), *STORAGE_METRICS)),
                    "limit": V2_PAGE_LIMIT,
                },
            )
        )
        if len(page.projects) >= V2_PAGE_LIMIT:
            raise NeonError(f"consumption history returned a full page of {V2_PAGE_LIMIT}; paging is not implemented")
        for project in page.projects:
            by_period = totals.setdefault(project.project_id, {})
            for period in project.periods:
                try:
                    begun = _parse(period.period_start)
                except ValueError:
                    raise NeonError("consumption history returned a period_start that is not a date") from None
                if begun.tzinfo is None:
                    raise NeonError("consumption history returned a period_start with no time zone")
                entry = by_period.setdefault(begun, {})
                for metric in (m for frame in period.consumption for m in frame.metrics):
                    if metric.metric_name in (*V2_METRICS.values(), *STORAGE_METRICS):
                        if not math.isfinite(metric.value):
                            raise NeonError("consumption history returned a value that is not a number")
                        if metric.value < 0:
                            raise NeonError("consumption history returned a negative usage metric")
                        entry[metric.metric_name] = entry.get(metric.metric_name, 0.0) + metric.value
    return {
        pid: [Usage(period_start=_iso(begun), whole=begun >= start, **by_period[begun]) for begun in sorted(by_period)]
        for pid, by_period in totals.items() if by_period
    }


def consumption(api: Api, org_id: str, now: datetime) -> dict[str, Usage]:
    """Each project's latest billing period. One begun before the window is marked partly read."""
    periods = _consumption_periods(api, org_id, billing_month(now)[0], now)
    return {pid: readings[-1] for pid, readings in periods.items()}


def billing_cost(
    api: Api, org_id: str, now: datetime, *, compute_usd_per_cu_hour: float, transfer_usd_per_gb: float,
    storage_usd_per_gb_month: float, start: datetime,
) -> dict[str, object]:
    """Price discovered and metered projects, including usage from deleted projects in the window."""
    projects = discover(api, org_id)
    usage = _consumption_periods(api, org_id, start, now)
    if set(projects) - usage.keys():
        raise NeonError("a discovered project has no billing period")
    by_project: dict[str, dict[str, float]] = {}
    for pid, readings in usage.items():
        if any(not found.whole or _parse(found.period_start) >= now for found in readings):
            raise NeonError("a project's billing period is outside the window")
        compute = math.fsum(_number(found.compute_unit_seconds) for found in readings) / SECONDS_PER_HOUR
        transfer = math.fsum(_number(found.public_network_transfer_bytes) for found in readings) / BYTES_PER_GB
        storage = math.fsum(_billed_storage(found.storage_bytes_month()) for found in readings) / BYTES_PER_GB
        by_project[pid] = {
            "compute_cu_hours": compute,
            "data_transfer_gb": transfer,
            "storage_gb_month": storage,
            "compute_cost_usd": compute * compute_usd_per_cu_hour,
            "data_transfer_cost_usd": transfer * transfer_usd_per_gb,
            "storage_cost_usd": storage * storage_usd_per_gb_month,
        }
    costs = {
        key: math.fsum(project[key] for project in by_project.values())
        for key in ("compute_cost_usd", "data_transfer_cost_usd", "storage_cost_usd")
    }
    return {**costs, "total_cost_usd": math.fsum(costs.values()), "by_project": by_project}


class Reading(BaseModel):
    """One project as read now."""

    model_config = ConfigDict(frozen=True)

    project: _Project
    endpoints: list[_Endpoint]
    usage: Usage | None

    def billed(self, axis: str) -> float | None:
        """The axis's figure in consumption history, or ``None`` when its answer names none."""
        if self.usage is None:
            return None
        found = self.usage.storage_bytes_month() if axis == "storage" else getattr(self.usage, V2_METRICS[axis])
        if not self.usage.whole and (found is not None or axis != "storage"):
            raise NeonError(
                f"the billing period began {self.usage.period_start}, before this month, so its billed "
                "figure was only partly read"
            )
        return found

    def used(self, axis: str) -> float:
        if axis == "storage":
            return self._storage()
        if (value := self.billed(axis)) is None:
            if axis != "compute":
                raise NeonError(
                    "consumption history has no figure, and the project counter counts private transfer as well as "
                    "public, so it cannot grade the public line"
                )
            value = _number(self.project.compute_time_seconds)
        return value / (SECONDS_PER_HOUR if axis == "compute" else BYTES_PER_GB)

    def period_start(self, now: datetime) -> str:
        return self.project.consumption_period_start or _iso(billing_month(now)[0])

    def _storage(self) -> float:
        """GB-months billed this period. A database is never empty, so a 0 is a figure Neon does not give."""
        if (found := self.billed("storage")) is not None:
            return _billed_storage(found) / BYTES_PER_GB
        value = _number(self.project.synthetic_storage_size)
        if value <= 0:
            raise NeonError(
                "consumption history names no storage metric, and the project's synthetic_storage_size reads "
                "0, which Neon reports on this plan whatever the size"
            )
        return value / BYTES_PER_GB

    def unit(self, axis: str) -> str:
        """Storage billed from consumption history is GB-months for the period, not a size in GB."""
        if axis == "storage" and self.usage is not None and self.usage.storage_bytes_month() is not None:
            return "GB-month"
        return UNITS[axis]


def _number(value: float | None) -> float:
    if value is None or not math.isfinite(value):
        raise NeonError("a usage counter is missing from Neon's answer")
    return value


def _billed_storage(value: float | None) -> float:
    value = _number(value)
    if value <= 0:
        raise NeonError("billed storage reads 0 or less, and a database is never empty: Neon did not give the figure")
    return value


def read_project(api: Api, pid: str, usage: Mapping[str, Usage]) -> Reading:
    project = _ProjectDetail.model_validate_json(api.get(f"/projects/{pid}")).project
    if project.consumption_period_start is not None:
        try:
            start = _parse(project.consumption_period_start)
        except ValueError:
            raise NeonError("the project's consumption_period_start is not a date and time") from None
        if start.tzinfo is None:
            raise NeonError("the project's consumption_period_start has no time zone")
    endpoints = _Endpoints.model_validate_json(api.get(f"/projects/{pid}/endpoints")).endpoints
    return Reading(project=project, endpoints=endpoints, usage=usage.get(pid))


# -- Grading. Pure. --


def level(used: float, line: float | None, alert_at_percent: float) -> str:
    if line is None:
        return "UNCONFIGURED"
    percent = 100.0 * used / line
    return "CRITICAL" if percent >= 100.0 else "ALERT" if percent >= alert_at_percent else "OK"


def grade_axis(axis: str, reading: Reading, line: float, config: NeonConfig) -> tuple[State, str]:
    billed = reading.billed(axis) is not None
    if axis == "transfer" and not billed:
        return _grade_transfer_bound(reading, line, config)
    used = reading.used(axis)
    unit = reading.unit(axis)
    source = (
        (", GB-months billed this period" if billed else ", project size")
        if axis == "storage"
        else (", billed figure" if billed else ", project counter: consumption history has no figure")
    )
    detail = f"{used:.2f} of {line:g} {unit}, {100.0 * used / line:.0f}%{source}"
    if level(used, line, config.alert_at_percent) == "OK":
        return "ok", detail
    return (
        "attention",
        f"{detail}: at or past {config.alert_at_percent:g}% of the line. Find the caller, or raise the line",
    )


def _grade_transfer_bound(reading: Reading, line: float, config: NeonConfig) -> tuple[State, str]:
    """Without a v2 figure, the project counter (public and private transfer) bounds the public figure from above:
    under the alert level it proves the line is safe; at or past it, it proves nothing."""
    bound = _number(reading.project.data_transfer_bytes) / BYTES_PER_GB
    if level(bound, line, config.alert_at_percent) != "OK":
        raise NeonError(
            f"consumption history has no figure, and the project counter, {bound:.2f} of {line:g} GB, counts private "
            "transfer as well as public, so it cannot grade the public line"
        )
    return "ok", (
        f"at most {bound:.2f} of {line:g} GB, {100.0 * bound / line:.0f}%, project counter (public and private "
        "transfer): consumption history has no figure"
    )


def lines_of(spec: ProjectSpec, now: datetime) -> dict[str, float]:
    """Each axis's line. Compute is the lower of the line and a hard quota: Neon stops the project at the quota,
    so a warning measured only against the line would come after the stop."""
    compute = cause.compute_cu_hours if (cause := spec.known(now)) else spec.compute_cu_hours
    if spec.limits == "hard_quota" and spec.quota_compute_time_seconds is not None:
        compute = min(compute, spec.quota_compute_time_seconds / SECONDS_PER_HOUR)
    return {"compute": compute, "transfer": spec.transfer_gb, "storage": spec.storage_gb}


def grade_quota(spec: ProjectSpec, reading: Reading) -> tuple[State, str]:
    quota = reading.project.settings.quota if reading.project.settings else None
    live = (quota.compute_time_seconds if quota else None) or None  # 0 and absent both mean no quota
    if spec.limits == "alert_only":
        if live is None:
            return "ok", "alert_only, and no compute quota is set"
        return "attention", f"alert_only, but a compute quota of {live}s is live: remove it in the Neon console"
    want = spec.quota_compute_time_seconds
    if live == want:
        return "ok", f"compute quota {live}s, as declared"
    return "attention", f"compute quota is {'none' if live is None else f'{live}s'}, declared {want}s"


def grade_max_cu(spec: ProjectSpec, reading: Reading) -> tuple[State, str]:
    if not reading.endpoints:
        return "ok", "no endpoint"
    wrong: list[str] = []
    for endpoint in reading.endpoints:
        live = endpoint.autoscaling_limit_max_cu
        if live is None:
            wrong.append(f"{endpoint.id} unreadable")
        elif live != spec.max_cu:
            wrong.append(f"{endpoint.id} {live:g}{' (above)' if live > spec.max_cu else ''}")
    if wrong:
        return "attention", f"max_cu declared {spec.max_cu:g}; live {', '.join(wrong)}"
    return "ok", f"max_cu {spec.max_cu:g} on {len(reading.endpoints)} endpoint(s), as declared"


class AwakeReading(BaseModel):
    model_config = ConfigDict(frozen=True)

    at: datetime
    period: str
    seconds: float


def awake_from(previous: _Previous | None, pid: str, day: date) -> AwakeReading | None:
    """A stored snapshot's reading of one project, if it was taken on ``day`` and was not marked stale."""
    if previous is None or previous.checked_at.astimezone(timezone.utc).date() != day:
        return None
    entry = previous.projects.get(pid)
    if entry is None or not entry.consumption_period_start or entry.raw is None:
        return None
    if entry.reading_freshness is not None and entry.reading_freshness.level == "STALE_READING":
        return None
    seconds = entry.raw.active_time_seconds
    if seconds is None or not math.isfinite(seconds):
        return None
    return AwakeReading(at=previous.checked_at, period=entry.consumption_period_start, seconds=seconds)


def frozen_since(previous: _Previous | None, pid: str, day: date, reading: Reading, now: datetime) -> str | None:
    """When ``day``'s snapshot has this project in the same billing period with every one of
    :data:`FROZEN_COUNTERS` equal to now, and an endpoint of it was ``active`` at that check, that
    snapshot's time; else ``None``. A frozen reading would make the awake share 0% and pass, so it is
    never graded. Without an active endpoint at that check, flat counters are a real idle day: the
    compute that ran then is metered by now, so an endpoint awake then proves the counters should have
    moved, while one awake only now may not have reached the meter yet."""
    if previous is None or previous.checked_at.astimezone(timezone.utc).date() != day:
        return None
    entry = previous.projects.get(pid)
    if entry is None or entry.raw is None or entry.consumption_period_start != reading.period_start(now):
        return None
    if not any(endpoint.current_state == "active" for endpoint in entry.endpoints.values()):
        return None
    before, after = entry.raw.model_dump(), reading.project.model_dump()
    if all(before[name] is not None and before[name] == after[name] for name in FROZEN_COUNTERS):
        return previous.checked_at.isoformat()
    return None


Share = tuple[float, float]
"""A daily awake share as its lowest and highest possible value; equal when it is known exactly."""


def awake_share(before: AwakeReading | None, after: AwakeReading | None, config: NeonConfig) -> Share | None:
    """Awake seconds per wall-clock second between two readings one cadence apart, or ``None``. Across a
    billing-period reset the counter restarts, so the time before the reset is not read: it counts as
    anything from idle to awake throughout, and the share is a range over the whole interval."""
    if before is None or after is None:
        return None
    elapsed = after.at - before.at
    cadence, grace = timedelta(minutes=config.cadence_minutes), timedelta(minutes=config.grace_minutes)
    if not cadence - grace <= elapsed <= cadence + grace:
        return None
    if before.period == after.period:
        if not 0 <= before.seconds <= after.seconds:
            return None
        share = (after.seconds - before.seconds) / elapsed.total_seconds()
        return share, share
    start = _parse(after.period)  # the counters restarted at the new period's start
    if not before.at <= start < after.at or not 0 <= after.seconds <= (after.at - start).total_seconds():
        return None
    total, unread = elapsed.total_seconds(), (start - before.at).total_seconds()
    return after.seconds / total, (after.seconds + unread) / total


def _shown(share: Share | None) -> str:
    if share is None:
        return "unknown"
    low, high = share
    return f"{100 * low:.1f}%" if low == high else f"{100 * low:.1f}% to {100 * high:.1f}%"


def exact(share: Share | None) -> float | None:
    """The share when it is known exactly, else ``None``."""
    return share[0] if share is not None and share[0] == share[1] else None


def grade_awake(limit: float, shares: Sequence[Share | None]) -> tuple[State, str]:
    shown = ", ".join(_shown(share) for share in shares)
    detail = f"daily awake shares, oldest first: {shown}"
    if any(share is not None and 100 * share[1] <= limit for share in shares):
        return "ok", detail
    if any(share is None or 100 * share[0] <= limit for share in shares):
        return "unknown", f"{detail}; a missing, incomparable or partly read day could decide it"
    return "attention", (
        f"{detail}: above {limit:g}% on each of {len(shares)} day(s). "
        "Find the callers that keep it awake and move them into a shared window"
    )


# -- The run. --


def _snapshot_entry(
    reading: Reading,
    spec: ProjectSpec | None,
    now: datetime,
    config: NeonConfig,
    share: Share | None,
    frozen: str | None,
) -> dict[str, object]:
    project = reading.project
    lines = lines_of(spec, now) if spec else {}
    axes: dict[str, object] = {}
    for axis in AXES:
        try:
            used = reading.used(axis)
            billed = reading.billed(axis) is not None
        except NeonError:
            continue  # no reading: left out, because readers format "used" as a number
        axes[axis] = {
            "used": round(used, 4),
            "unit": reading.unit(axis),
            "quota": lines.get(axis),
            "level": level(used, lines.get(axis), config.alert_at_percent),
            "source": "consumption_history_v2" if billed else "project_counters",
        }
    usage = reading.usage
    return {
        "name": project.name or project.id,
        "consumption_period_start": reading.period_start(now),
        "consumption_period_end": project.consumption_period_end,
        "axes": axes,
        "endpoints": {e.id: e.model_dump(exclude={"id"}) for e in reading.endpoints},
        "raw": project.model_dump(
            include={"data_transfer_bytes", "synthetic_storage_size", "compute_time_seconds", "active_time_seconds"}
        ),
        "usage_period_start": usage.period_start if usage else None,
        "usage_v2": usage.model_dump(exclude={"period_start", "whole"}) if usage else None,
        "quota_compute_time_seconds": (
            project.settings.quota.compute_time_seconds if project.settings and project.settings.quota else None
        ),
        "awake_share": None if (known := exact(share)) is None else round(known, 4),
        "reading_freshness": (
            {"level": "STALE_READING", "counters_unchanged_since": frozen} if frozen else {"level": "OK"}
        ),
    }


def _read_previous(s3: S3Client, config: NeonConfig, day: date) -> _Previous | None:
    """The stored snapshot of ``day``; ``None`` when it is missing or not understood."""
    try:
        found = s3.get_object(Bucket=config.snapshot_bucket, Key=config.snapshot_key.format(day=day.isoformat()))
        return _Previous.model_validate_json(cast("_Body", found["Body"]).read())
    except Exception:  # noqa: BLE001 - a day that cannot be read is a missing day, stated by the awake key
        return None


class _State(Protocol):
    """Adds one measurement to the run's result."""

    def __call__(self, key: str, st: State, detail: str, value: float | None = None) -> None: ...


def _grade_plan(api: Api, config: NeonConfig, state: _State) -> str | None:
    """Grade the organisation's plan against the declared one, and return it, or None when it could not be read."""
    try:
        plan = _Org.model_validate_json(api.get(f"/organizations/{config.org_id}")).plan
        if plan is None:
            raise NeonError("the organisation's answer names no plan")
        state(
            "plan",
            "ok" if plan == config.plan else "attention",
            f"plan {plan}"
            + (
                ""
                if plan == config.plan
                else f", declared {config.plan}: a plan change moves "
                "every price and limit. Confirm it and update the config"
            ),
        )
    except Exception as exc:  # noqa: BLE001
        plan = None
        state("plan", "unknown", f"the plan could not be read: {_reason(exc)}")
    return plan


def _grade_project(
    pid: str,
    spec: ProjectSpec,
    config: NeonConfig,
    now: datetime,
    state: _State,
    s3: S3Client,
    *,
    discovered: Sequence[str],
    failures: Mapping[str, str],
    readings: Mapping[str, Reading],
    stored: dict[date, _Previous | None],
    shares: dict[str, Share | None],
    frozen: dict[str, str | None],
) -> None:
    """Grade one declared project. One that was read also gets its entry in ``shares`` and ``frozen``. ``stored``
    holds the snapshots read so far, so that no day is read twice."""
    keys = [f"{pid}:{axis}" for axis in AXES] + [f"{pid}:quota", f"{pid}:max_cu"]
    keys += [f"{pid}:awake"] if spec.awake_max_percent is not None else []
    name = f"{spec.label} ({pid})"
    if pid not in discovered:
        for key in keys:
            state(key, "attention", f"{name} is declared but not in the organisation: remove it from the config")
        return
    if pid in failures:
        for key in keys:
            state(key, "unknown", f"{name} could not be read: {failures[pid]}")
        return
    reading = readings[pid]
    lines = lines_of(spec, now)
    for axis in AXES:
        try:
            st, detail = grade_axis(axis, reading, lines[axis], config)
        except NeonError as exc:
            st, detail = "unknown", str(exc)
        state(f"{pid}:{axis}", st, f"{name}: {detail}")
    for key, grade in (("quota", grade_quota), ("max_cu", grade_max_cu)):
        st, detail = grade(spec, reading)
        state(f"{pid}:{key}", st, f"{name}: {detail}")
    today = now.astimezone(timezone.utc).date()
    days = [today - timedelta(days=back) for back in range(config.awake_days, 0, -1)]
    for day in days:
        if day not in stored:
            stored[day] = _read_previous(s3, config, day)
    frozen[pid] = frozen_since(stored[days[-1]], pid, days[-1], reading, now)
    current = None
    if reading.project.active_time_seconds is not None and frozen[pid] is None:
        current = AwakeReading(at=now, period=reading.period_start(now), seconds=reading.project.active_time_seconds)
    chain = [awake_from(stored[day], pid, day) for day in days] + [current]
    daily = [awake_share(before, after, config) for before, after in zip(chain[:-1], chain[1:])]
    shares[pid] = daily[-1]
    if spec.awake_max_percent is not None:
        st, detail = grade_awake(spec.awake_max_percent, daily)
        if st == "attention" and (cause := spec.known(now)):
            st, detail = "ok", f"{detail}. Known until {cause.until}: {cause.why}"
        if frozen[pid] is not None:  # a frozen day must never pass on the strength of an earlier one
            st = "unknown"
            detail += f"; the counters are unchanged since {frozen[pid]}: Neon's reading is frozen"
        today_share = exact(daily[-1])
        state(f"{pid}:awake", st, f"{name}: {detail}", None if today_share is None else round(100 * today_share, 2))


def _publish_snapshot(s3: S3Client, config: NeonConfig, snapshot: Mapping[str, object], today: date) -> None:
    """Write the snapshot under the day's key and under ``latest``."""
    body = json.dumps(snapshot, indent=2).encode()
    for day in (today.isoformat(), "latest"):
        s3.put_object(
            Bucket=config.snapshot_bucket,
            Key=config.snapshot_key.format(day=day),
            Body=body,
            ContentType="application/json",
        )


def measure(
    config: NeonConfig, now: datetime, run_id: str, *, secret: Callable[[str], str], s3: S3Client, publish: bool
) -> list[Measurement]:
    """Read the organisation, grade it, and write the snapshot when publishing. Never raises for Neon or S3."""
    out: list[Measurement] = []

    def state(key: str, st: State, detail: str, value: float | None = None) -> None:
        out.append(
            Measurement(key=key, state=st, detail=detail, observed_at=now, max_age=MAX_AGE, final_at=now, value=value)
        )
        _log(config, "measure", run_id, key=key, state=st)

    try:
        api = Api(secret(config.secret))
        discovered = discover(api, config.org_id)
    except Exception as exc:  # noqa: BLE001 - every key is then unknown, without exception text
        why = f"Neon could not be read: {_reason(exc)}"
        for key in expected(config):
            state(key, "unknown", why)
        return out

    plan = _grade_plan(api, config, state)

    try:
        usage = consumption(api, config.org_id, now)
    except Exception as exc:  # noqa: BLE001 - the project counters stand in; each detail names its source
        usage = {}
        _log(config, "consumption", run_id, error=_reason(exc))

    undeclared = [pid for pid in discovered if pid not in config.projects]
    state(
        "projects",
        "attention" if undeclared else "ok",
        f"{len(discovered)} project(s); not declared: {', '.join(undeclared)}. Declare each with its lines and "
        "limits, or delete it"
        if undeclared
        else f"{len(discovered)} project(s), each declared",
    )

    readings: dict[str, Reading] = {}
    failures: dict[str, str] = {}
    for pid in discovered:
        try:
            readings[pid] = read_project(api, pid, usage)
        except Exception as exc:  # noqa: BLE001 - one unreadable project must not hide another
            failures[pid] = _reason(exc)

    stored: dict[date, _Previous | None] = {}
    today = now.astimezone(timezone.utc).date()
    shares: dict[str, Share | None] = {}
    frozen: dict[str, str | None] = {}
    for pid, spec in config.projects.items():
        _grade_project(
            pid,
            spec,
            config,
            now,
            state,
            s3,
            discovered=discovered,
            failures=failures,
            readings=readings,
            stored=stored,
            shares=shares,
            frozen=frozen,
        )

    projects = {
        pid: _snapshot_entry(reading, config.projects.get(pid), now, config, shares.get(pid), frozen.get(pid))
        for pid, reading in readings.items()
    }
    levels = [
        cast("dict[str, str]", axis)["level"]
        for entry in projects.values()
        for axis in cast("dict[str, object]", entry["axes"]).values()
    ]
    snapshot = {
        "schema_version": SCHEMA_VERSION,
        "checked_at": now.isoformat(),
        "plan": plan,
        "level": max(levels, key=LEVELS.index, default="OK"),
        "projects": projects,
    }
    if failures:
        state("snapshot", "unknown", f"not written: {len(failures)} project(s) could not be read")
        return out
    stale = bool(frozen) and all(since is not None for since in frozen.values())
    written = "complete; a dry run does not write it"
    if publish:
        try:
            _publish_snapshot(s3, config, snapshot, today)
            written = "written"
        except Exception as exc:  # noqa: BLE001
            state("snapshot", "unknown", f"may not have been written: {_reason(exc)}")
            return out
    if stale:
        state(
            "snapshot",
            "attention",
            f"{written}, but every declared project's counters are unchanged since the day before: Neon's reading "
            "is frozen, so usage and awake shares are not current. Check Neon's status",
        )
    else:
        state("snapshot", "ok", written)
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m nousergon_lib.costs.neon",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--publish", action="store_true", help="write the snapshot and the check; only the unit does")
    args = parser.parse_args(argv)
    publish: bool = args.publish
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())
    try:
        config = NeonConfig.model_validate(safe_load_unique(args.config.read_text(encoding="utf-8")))
    except Exception as exc:  # noqa: BLE001 - a library's own message can quote the rejected value
        print(
            json.dumps({"step": "config", "run_id": run_id, "error": config_refusal(exc, NeonConfig, ProjectSpec)}),
            flush=True,
        )
        return 1
    now = datetime.now(timezone.utc)

    def measured() -> list[Measurement]:
        import boto3  # pyright: ignore[reportMissingTypeStubs]
        from krepis.agent_slot.secret_files import ssm_secret
        from krepis.aws_region import resolve_region

        s3 = cast("S3Client", boto3.client("s3"))  # pyright: ignore[reportUnknownMemberType]
        return measure(config, now, run_id, secret=partial(ssm_secret, region=resolve_region()), s3=s3, publish=publish)

    code = run_check(
        config.check_id,
        measured,
        label="Neon",
        expected=expected(config),
        bucket=config.checks_bucket,
        cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes,
        publish=publish,
    )
    _log(config, "complete", run_id, exit_code=code)
    return code


if __name__ == "__main__":
    sys.exit(main())
