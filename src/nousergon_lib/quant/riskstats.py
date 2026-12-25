"""Risk-adjusted performance statistics for a periodic return series, stdlib only.

These describe a return stream; they give no advice. Returns go in and
annualized ratios come out, at ``periods_per_year`` periods a year.

This is the fleet's only implementation of these statistics. A consumer that
needs a variant takes it as an argument here rather than re-deriving the
arithmetic, so two copies cannot drift apart.
"""

from __future__ import annotations

import math

_TRADING_DAYS = 252


def volatility(returns: list[float], *, periods_per_year: int = _TRADING_DAYS) -> float | None:
    """Annualized volatility: sample stdev of periodic returns × √``periods_per_year``.

    None if fewer than two observations.
    """
    if len(returns) < 2:
        return None
    mean = sum(returns) / len(returns)
    var = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    return math.sqrt(var) * math.sqrt(periods_per_year)


def sharpe_ratio(
    returns: list[float],
    *,
    risk_free_rate: float = 0.0,
    periods_per_year: int = _TRADING_DAYS,
) -> float | None:
    """Annualized Sharpe ratio.

    ``risk_free_rate`` is an annual rate; it is divided by ``periods_per_year``
    before computing excess returns. None if fewer than two observations or zero
    volatility.
    """
    if len(returns) < 2:
        return None
    rf_period = risk_free_rate / periods_per_year
    excess = [r - rf_period for r in returns]
    mean = sum(excess) / len(excess)
    var = sum((r - mean) ** 2 for r in excess) / (len(excess) - 1)
    sd = math.sqrt(var)
    if sd == 0:
        return None
    return (mean / sd) * math.sqrt(periods_per_year)


_FULL = "full"

# The rejected variant: the RMS of below-target shortfalls divided by the
# below-target count instead of by all n, which understates the Sortino ratio by
# sqrt(n / n_down). Its arithmetic is gone; passing the name raises.
_RETIRED_DOWNSIDE = "downside"


def downside_deviation(
    returns: list[float],
    *,
    target: float = 0.0,
    denominator: str = _FULL,
) -> float | None:
    """Per-period downside deviation: the Sortino denominator.

    Not annualized; annualization belongs to the ratio (see
    :func:`sortino_ratio`).

    ``target`` is a per-period target in the same units as ``returns``, not
    de-annualized — contrast :func:`sortino_ratio`'s ``risk_free_rate``.

    ``denominator`` accepts only ``"full"``: the RMS of ``min(0, r - target)``
    over all n observations, above-target ones contributing zero.

    The parameter keeps a single legal value on purpose: naming ``"downside"``
    and rejecting it makes a reintroduction fail loudly at every call site.
    Removing the parameter waits until no caller passes it.

    Returns
    -------
    float | None
        ``None`` if fewer than two observations; ``0.0`` when nothing is below
        target (a measured zero). A caller forming a ratio out of this must
        treat ``0.0`` as undefined; :func:`sortino_ratio` does.

    Raises
    ------
    ValueError
        If ``denominator`` is anything other than ``"full"``.
    """
    if denominator == _RETIRED_DOWNSIDE:
        raise ValueError(
            f"denominator={_RETIRED_DOWNSIDE!r} is retired: it divides the sum of "
            "squared shortfalls by the below-target count, which understates "
            f"Sortino by sqrt(n / n_down); pass {_FULL!r}."
        )
    if denominator != _FULL:
        raise ValueError(f"denominator must be {_FULL!r}, got {denominator!r}")
    if len(returns) < 2:
        return None
    shortfalls = [r - target for r in returns if r < target]
    return math.sqrt(sum(d * d for d in shortfalls) / len(returns))


def sortino_ratio(
    returns: list[float],
    *,
    risk_free_rate: float = 0.0,
    periods_per_year: int = _TRADING_DAYS,
    denominator: str = _FULL,
) -> float | None:
    """Annualized Sortino ratio: Sharpe, penalizing only downside deviation.

    Downside deviation runs against the de-annualized risk-free target and comes
    from :func:`downside_deviation`; ``denominator`` is passed through, and
    ``"full"`` is its only legal value.

    None if fewer than two observations or the downside deviation is zero (the
    ratio is then undefined, never infinite).
    """
    if len(returns) < 2:
        return None
    rf_period = risk_free_rate / periods_per_year
    excess = [r - rf_period for r in returns]
    mean = sum(excess) / len(excess)
    dd = downside_deviation(excess, target=0.0, denominator=denominator)
    if not dd:
        return None
    return (mean / dd) * math.sqrt(periods_per_year)


def max_drawdown(values: list[float]) -> float | None:
    """Maximum peak-to-trough decline of a value series, as a negative fraction.

    The most negative ``(value/peak - 1)`` of the running peak; ``-0.25`` is a
    25% drawdown, and a monotonically non-decreasing series gives 0.0. None if
    fewer than two values or a non-positive peak is met.
    """
    if len(values) < 2:
        return None
    peak = values[0]
    worst = 0.0
    for v in values:
        if v > peak:
            peak = v
        if peak <= 0:
            return None
        dd = v / peak - 1.0
        if dd < worst:
            worst = dd
    return worst
