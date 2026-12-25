"""Prepaid credits: is one nearly empty?

A prepaid credit that runs out stops every caller at once, and the callers cannot report it: they fail on the
provider's refusal. So each configured balance is one ``balance:<line>`` measurement of the spend monitor's
check, beside its month-to-date lines, and it alerts through the same record and the same Healthchecks entry.

``attention`` while the account is suspended, while what is left is at or under ``floor_usd``, or while it lasts
fewer than ``warn_days`` at the burn; for a recorded credit also from ``warn_days`` days before it expires, that
day included. Unlike a budget threshold, this stays ``attention`` until someone tops the credit up, because the
condition stands.

* ``deepinfra_balance`` reads the account each run. The burn is how far the balance fell over the stored
  readings of the last ``burn_days``, per day of the intervals in which it did not rise: an interval holding a
  top-up says nothing about the spend in it, so it counts neither as negative spend nor as time without spend.
  Until those intervals span ``min_burn_hours`` the burn is not known, and the detail says so. A burn still not
  known after ``burn_days`` makes the line unknown, never ok. A balance that cannot be read now is stated from
  its last good reading, so the check makes it unknown after ``max_unread_hours``.
* ``recorded_balance`` is for a credit no key we hold can read. What is left now is the recorded balance less
  the recorded burn since it was read. It is ``unknown`` once the record is older than ``max_record_days``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Literal

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.run_check import Measurement
from nousergon_lib.spend.meters import Secret, deepinfra_balance
from nousergon_lib.spend.models import (
    BalanceReading,
    BalanceRow,
    BalanceSource,
    DeepInfraBalanceSource,
    RecordedBalanceSource,
    SpendError,
)

DAY = timedelta(days=1)
State = Literal["ok", "attention", "unknown"]


def _reason(exc: Exception) -> str:
    return str(exc) if isinstance(exc, SpendError) else failure_location(exc)


def read_balance(
    source: DeepInfraBalanceSource, before: BalanceRow | None, now: datetime, secret: Secret
) -> BalanceRow:
    """This run's row: the stored readings of the burn window, and this run's when it could be read."""
    kept = [reading for reading in (before.readings if before else []) if now - reading.at <= source.burn_days * DAY]
    error = None
    try:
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
    """Dollars a day by which the balance fell, over the intervals between readings in which it did not rise.

    An interval with a net rise holds a top-up, and its own spend is not known, so neither its change nor its
    length counts. ``None`` while the intervals that count span fewer than ``min_hours``.
    """
    fallen, span = 0.0, timedelta(0)
    for old, new in zip(readings, readings[1:], strict=False):
        if new.usd <= old.usd:
            fallen += old.usd - new.usd
            span += new.at - old.at
    if span <= timedelta(0) or span < timedelta(hours=min_hours):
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


def state_deepinfra(source: DeepInfraBalanceSource, row: BalanceRow | None, now: datetime) -> Measurement:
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
    return Measurement(
        key=key,
        state=state,
        detail=f"{source.label}: {detail}",
        observed_at=last.at,
        max_age=timedelta(hours=source.max_unread_hours),
        final_at=last.at,
    )


def state_recorded(source: RecordedBalanceSource, now: datetime) -> Measurement:
    key, age = f"balance:{source.line}", now - source.recorded_at
    recorded = f"{source.recorded_at.astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC"
    state: State
    if age > source.max_record_days * DAY or age < -timedelta(hours=1):
        state = "unknown"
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
    # Stated at the run's time: the record's own age is judged above, and fails closed to unknown.
    return Measurement(
        key=key,
        state=state,
        detail=f"{source.label}: {detail}",
        observed_at=now,
        max_age=timedelta(hours=1),
        final_at=now,
    )
