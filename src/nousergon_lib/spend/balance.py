"""Prepaid credits: is one nearly empty?

A prepaid credit that runs out stops every caller at once, and the callers cannot report it: they fail on the
provider's refusal. So each configured balance is one ``balance:<line>`` measurement of the spend monitor's
check, beside its month-to-date lines, and it alerts through the same record and the same Healthchecks entry.

``attention`` while the account is suspended, while what is left is at or under ``floor_usd``, or while it lasts
fewer than ``warn_days`` at the burn; for a recorded credit also from ``warn_days`` days before it expires, that
day included. Unlike a budget threshold, this stays ``attention`` until someone tops the credit up, because the
condition stands.

* ``deepinfra_balance`` and ``deepseek_balance`` read the account each run. The burn is how far the balance
  fell per day over the stored readings of the last ``burn_days``. A rise is a top-up, and earlier readings say
  nothing about the credit now, so the burn uses only readings from the last top-up onward. Until those
  readings span ``min_burn_hours`` the burn is not known, and the detail says so; a balance that has not fallen
  since a top-up is not known either, never "nothing was spent". A burn still not known after ``burn_days``
  makes the line unknown instead of ok, though ``attention`` for the floor or a suspension wins over unknown. A
  balance that cannot be read now is stated from its last good reading, so the check makes it unknown after
  ``max_unread_hours``.

  Known limit: a top-up smaller than the spend between two readings shows only as a smaller fall, so balances
  alone cannot see it and the burn reads low for that interval. The floor still catches a credit near empty.
* ``published_balance`` reads a balance that another job publishes in S3, at the time that job read it, and
  measures the burn the same way. A publisher that stops leaves its last reading, which turns unknown after
  ``max_unread_hours``.
* ``recorded_balance`` is for a credit no key we hold can read. What is left now is the recorded balance less
  the recorded burn since it was read. A record older than ``max_record_days`` needs
  ``attention``. A record more than an hour in the future is a configuration error and gives ``unknown``.

Every balance pages when ``attention``, except through ``quiet_until``, set with a ``quiet_why`` while a person
keeps a credit empty on purpose. The line still shows its state, with the reason; the day after, it pages again.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Literal

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.run_check import Measurement
from nousergon_lib.spend.meters import Secret, deepinfra_balance, deepseek_balance, published_balance
from nousergon_lib.spend.models import (
    BalanceReading,
    BalanceRow,
    BalanceSource,
    DeepSeekBalanceSource,
    MeasuredBalanceSource,
    PublishedBalanceSource,
    RecordedBalanceSource,
    SpendError,
)

DAY = timedelta(days=1)
State = Literal["ok", "attention", "unknown"]


def _reason(exc: Exception) -> str:
    return str(exc) if isinstance(exc, SpendError) else failure_location(exc)


def read_balance(
    source: MeasuredBalanceSource,
    before: BalanceRow | None,
    now: datetime,
    secret: Secret,
    fetch: Callable[[str], bytes] | None = None,
) -> BalanceRow:
    """This run's row: the stored readings of the burn window, and this run's when it could be read. A
    published balance is read at the publisher's own time, and a reading no newer than the last is not kept
    again, so a publisher that stopped ages into unknown instead of looking current."""
    kept = [reading for reading in (before.readings if before else []) if now - reading.at <= source.burn_days * DAY]
    error = None
    try:
        if isinstance(source, PublishedBalanceSource):
            if fetch is None:
                raise SpendError("no S3 reader was given")
            usd, at = published_balance(source, fetch)
            if at > now:
                raise SpendError(f"{source.at_field} is later than this run")
            if not kept or at > kept[-1].at:
                kept.append(BalanceReading(at=at, usd=usd, suspended=False))
        else:
            if isinstance(source, DeepSeekBalanceSource):
                usd, suspended = deepseek_balance(source, secret)
            else:
                usd, suspended = deepinfra_balance(source, secret)
            kept.append(BalanceReading(at=now, usd=usd, suspended=suspended))
    except Exception as exc:  # noqa: BLE001 - one unreadable balance must not hide another line
        error = _reason(exc)
    since = None
    if burn_per_day(kept, source.min_burn_hours) is None:
        since = (before.burn_unknown_since if before else None) or now
    return BalanceRow(
        key=source.line,
        label=source.label,
        status="error" if error else "ok",
        error=error,
        readings=kept,
        burn_unknown_since=since,
    )


def burn_per_day(readings: list[BalanceReading], min_hours: float) -> float | None:
    """Dollars a day by which the balance fell since the last top-up in the readings, or over all of them.

    A top-up is a reading higher than the one before. ``None`` while the readings since it span fewer than
    ``min_hours``, and while the balance has not fallen since it. A top-up smaller than the spend in its
    interval is a fall, so it lowers the burn: balances alone cannot tell it apart.
    """
    first = max((i for i in range(1, len(readings)) if readings[i].usd > readings[i - 1].usd), default=0)
    since = readings[first:]
    if len(since) < 2:
        return None
    span = since[-1].at - since[0].at
    if span <= timedelta(0) or span < timedelta(hours=min_hours):
        return None
    fallen = since[0].usd - since[-1].usd
    if first and fallen <= 0:
        return None
    return fallen / (span / DAY)


def judge(usd: float, burn: float | None, source: BalanceSource, *, measured: bool = True) -> tuple[State, str]:
    """The state and the words for what is left, at the burn. ``measured`` is false for a burn a person stated."""
    left = f"${usd:,.2f} left"
    if burn is None:
        detail = f"{left}; the burn is not measured yet"
        days = None
    elif burn <= 0:
        detail, days = f"{left}; {'nothing was spent' if measured else 'no burn is expected'}", None
    else:
        days = max(usd, 0.0) / burn
        detail = f"{left}, about {days:.1f} days at ${burn:,.2f} a day"
    if usd <= source.floor_usd or (days is not None and days < source.warn_days):
        return "attention", f"{detail}. Top it up before it runs out: every caller stops when it does"
    return "ok", detail


def _quiet(source: MeasuredBalanceSource | RecordedBalanceSource, detail: str, now: datetime) -> tuple[str, bool]:
    """The detail, and whether the line pages: not through ``quiet_until``."""
    if source.quiet_until is None or now.astimezone(timezone.utc).date() > source.quiet_until:
        return detail, True
    return f"{detail}. Not paging through {source.quiet_until:%Y-%m-%d}: {source.quiet_why}", False


def state_deepinfra(source: MeasuredBalanceSource, row: BalanceRow | None, now: datetime) -> Measurement:
    """The state of a balance read each run."""
    key = f"balance:{source.line}"
    last = row.readings[-1] if row and row.readings else None
    if last is None:
        error = row.error if row else "not read"
        return Measurement(
            key=key,
            state="unknown",
            detail=f"{source.label}: no good reading ({error})",
            observed_at=now,
            max_age=timedelta(hours=source.max_unread_hours),
            final_at=now,
        )
    burn = burn_per_day(row.readings if row else [], source.min_burn_hours)
    state, detail = judge(last.usd, burn, source)
    since = row.burn_unknown_since if row else None
    if burn is None and state == "ok" and since is not None and now - since > source.burn_days * DAY:
        state = "unknown"
        detail = (
            f"{detail}, and has not been since {since:%Y-%m-%d %H:%M} UTC. "
            "The readings are too sparse to measure it: see why the balance is not read each run"
        )
    if last.suspended:
        state, detail = "attention", f"DeepInfra has suspended the account; {detail}"
    if row and row.status == "error":
        detail = f"not read ({row.error}); at {last.at:%Y-%m-%d %H:%M} UTC: {detail}"
    detail, pages = _quiet(source, detail, now)
    return Measurement(
        key=key,
        state=state,
        detail=f"{source.label}: {detail}",
        observed_at=last.at,
        max_age=timedelta(hours=source.max_unread_hours),
        final_at=last.at,
        pages=pages,
    )


def state_recorded(source: RecordedBalanceSource, now: datetime) -> Measurement:
    key, age = f"balance:{source.line}", now - source.recorded_at
    recorded = f"{source.recorded_at.astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC"
    state: State
    stale = age > source.max_record_days * DAY
    if stale or age < -timedelta(hours=1):
        state = "attention" if stale else "unknown"
        detail = (
            f"the balance recorded at {recorded} is {age / DAY:.1f} days old. "
            "Read it on the provider's page and record it again"
        )
    elif source.expires_on is not None and now.date() > source.expires_on:
        state = "attention"
        detail = (
            f"the credit expired on {source.expires_on:%Y-%m-%d}, so nothing is left of it. "
            "Top it up or remove it from the config"
        )
    else:
        usd = source.balance_usd - source.burn_usd_per_day * max(age / DAY, 0.0)
        state, detail = judge(usd, source.burn_usd_per_day, source, measured=False)
        detail = f"about {detail} (estimated from the balance recorded at {recorded})"
        if source.expires_on is not None and (source.expires_on - now.date()).days <= source.warn_days:
            state = "attention"
            detail += f". The credit expires on {source.expires_on:%Y-%m-%d}"
    detail, pages = _quiet(source, detail, now)
    # Stated at the run's time: the record's own age is judged above.
    return Measurement(
        key=key,
        state=state,
        detail=f"{source.label}: {detail}",
        observed_at=now,
        max_age=timedelta(hours=1),
        final_at=now,
        pages=pages,
    )
