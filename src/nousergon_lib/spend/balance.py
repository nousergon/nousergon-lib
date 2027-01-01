"""Prepaid credits: is one nearly empty?

A prepaid credit that runs out stops every caller at once, and the callers cannot report it: they fail on the
provider's refusal. So each configured balance is one ``balance:<line>`` measurement of the spend monitor's
check, beside its month-to-date lines, and it alerts through the same record and the same Healthchecks entry.

``attention`` while the account is suspended, while what is left is at or under ``floor_usd``, or while it lasts
fewer than ``warn_days`` at the burn; for a recorded credit also from ``warn_days`` days before it expires, that
day included. Unlike a budget threshold, this stays ``attention`` until someone tops the credit up, because the
condition stands.

* ``deepinfra_balance`` and ``deepseek_balance`` read the account each run. DeepInfra warns within ``warn_days`` of
  the next UTC month if the projected invoice including tax would take all the credit. Its burn is the rise
  in unbilled usage since the last invoice. For older readings and DeepSeek the burn is how far the balance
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
"""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, Decimal
from itertools import pairwise
from typing import Literal

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.run_check import Measurement
from nousergon_lib.spend.meters import Secret, deepinfra_balance, deepseek_balance, published_balance
from nousergon_lib.spend.models import (
    BalanceReading,
    BalanceRow,
    BalanceSource,
    DeepInfraBalanceSource,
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
            unbilled = None
            if isinstance(source, DeepSeekBalanceSource):
                usd, suspended = deepseek_balance(source, secret)
            else:
                usd, suspended, unbilled = deepinfra_balance(source, secret)
            reading = BalanceReading(at=now, usd=usd, suspended=suspended, unbilled_usd=unbilled)
            if unbilled is None or not kept or kept[-1] != reading:
                kept.append(reading)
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


def _spent(before: BalanceReading, after: BalanceReading) -> float:
    """A negative interval marks an invoice, or a top-up for balance-only readings."""
    if before.unbilled_usd is not None and after.unbilled_usd is not None:
        return after.unbilled_usd - before.unbilled_usd
    return before.usd - after.usd


def burn_per_day(readings: list[BalanceReading], min_hours: float) -> float | None:
    """Daily usage since the last reset, once there is enough history to measure it."""
    if len(readings) < 2:
        return None
    start = readings[0]
    spent = 0.0
    for before, after in pairwise(readings):
        change = _spent(before, after)
        if change < 0:
            start, spent = after, 0.0
        else:
            spent += change
    span = readings[-1].at - start.at
    if span <= timedelta(0) or span < timedelta(hours=min_hours):
        return None
    if start is not readings[0] and spent == 0:
        return None
    return spent / (span / DAY)


def _invoice_warning(source: DeepInfraBalanceSource, last: BalanceReading, burn: float, now: datetime) -> str:
    if last.unbilled_usd is None:
        return ""
    at = last.at.astimezone(timezone.utc)
    end = at.replace(day=monthrange(at.year, at.month)[1], hour=0, minute=0, second=0, microsecond=0) + DAY
    if (end - now) / DAY > source.warn_days:
        return ""
    credit = last.usd + last.unbilled_usd
    invoice = (last.unbilled_usd + burn * ((end - at) / DAY)) * (1 + source.invoice_tax_rate)
    # Compare at the checklist balance's precision so a float rounding error cannot hide an exact match.
    shortfall = round(invoice - credit, 4)
    if shortfall < 0:
        return ""
    top_up = "Top up to keep credit after the invoice"
    if shortfall:
        amount = Decimal(str(shortfall)).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
        top_up = f"Top up by ${amount:,.2f} to cover it"
    return f". The projected invoice on {end:%Y-%m-%d} UTC is ${invoice:,.2f} against ${credit:,.2f} credit. {top_up}"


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


def state_deepinfra(source: MeasuredBalanceSource, row: BalanceRow | None, now: datetime) -> Measurement:
    """The state of a balance read each run."""
    key = f"balance:{source.line}"
    readings = row.readings if row else []
    last = readings[-1] if readings else None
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
    burn = burn_per_day(readings, source.min_burn_hours)
    state, detail = judge(last.usd, burn, source)
    if isinstance(source, DeepInfraBalanceSource) and burn is not None:
        warning = _invoice_warning(source, last, burn, now)
        if warning:
            state, detail = "attention", detail + warning
    since = row.burn_unknown_since if row else None
    if burn is None and state == "ok" and since is not None and now - since > source.burn_days * DAY:
        state = "unknown"
        detail = (
            f"{detail}, and has not been since {since:%Y-%m-%d %H:%M} UTC. "
            "The readings are too sparse to measure it: see why the balance is not read each run"
        )
    if last.suspended:
        if (
            isinstance(source, DeepInfraBalanceSource)
            and len(readings) >= 2
            and last.unbilled_usd is not None
            and readings[-2].unbilled_usd is not None
            and _spent(readings[-2], last) < 0
        ):
            detail = "the invoice took the credit. Top it up to restore service"
        state, detail = "attention", f"DeepInfra has suspended the account; {detail}"
    if row and row.status == "error":
        detail = f"not read ({row.error}); at {last.at:%Y-%m-%d %H:%M} UTC: {detail}"
    return Measurement(
        key=key,
        state=state,
        detail=f"{source.label}: {detail}",
        observed_at=last.at,
        max_age=timedelta(hours=source.max_unread_hours),
        final_at=last.at,
        pages=True,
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
    # Stated at the run's time: the record's own age is judged above.
    return Measurement(
        key=key,
        state=state,
        detail=f"{source.label}: {detail}",
        observed_at=now,
        max_age=timedelta(hours=1),
        final_at=now,
        pages=True,
    )
