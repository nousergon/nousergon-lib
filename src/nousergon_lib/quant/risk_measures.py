"""Value-at-Risk and Conditional VaR (expected shortfall) of a return series.

Pure stdlib, data-source-agnostic. Two estimators, the institutional pair:

  - **parametric (Gaussian)** — assumes returns are normal, so VaR is a multiple of
    the standard deviation; CVaR follows in closed form. Smooth, but understates
    fat tails.
  - **historical** — the empirical loss quantile and the mean loss beyond it. Makes
    no distributional assumption (captures observed fat tails) but is noisier and
    bounded by the worst sample.

All outputs are **positive loss fractions** at the chosen horizon (e.g. ``0.04`` =
a 4% loss), so a 1-day 95% VaR of 0.018 reads "a 1-in-20 day loses ≥ 1.8%". Risk
*measurement* — descriptive, no advice.
"""

from __future__ import annotations

import math

_TRADING_DAYS = 252


def historical_var(returns: list[float], *, confidence: float = 0.95) -> float | None:
    """Empirical 1-period VaR — the ``1−c`` loss quantile as a positive fraction.

    Uses linear interpolation between order statistics (the standard quantile
    convention). None if fewer than two observations.
    """
    if len(returns) < 2:
        return None
    losses = sorted(-r for r in returns)  # ascending losses (gains negative)
    rank = confidence * (len(losses) - 1)
    lo = int(math.floor(rank))
    hi = min(lo + 1, len(losses) - 1)
    frac = rank - lo
    return max(0.0, losses[lo] + frac * (losses[hi] - losses[lo]))


def historical_cvar(returns: list[float], *, confidence: float = 0.95) -> float | None:
    """Empirical CVaR — the mean loss in the worst ``1−c`` tail, positive fraction.

    Averages all losses at or beyond the historical VaR threshold (falls back to
    the single worst loss when the tail is otherwise empty). None if < 2 obs.
    """
    if len(returns) < 2:
        return None
    # historical_var only returns None when len(returns) < 2 (its own
    # early-return, mirrored above), so var is never None on this path.
    var = historical_var(returns, confidence=confidence)
    assert var is not None  # noqa: S101 -- type-narrowing invariant, not input validation
    losses = [-r for r in returns]
    tail = [loss for loss in losses if loss >= var]
    if not tail:
        return max(0.0, max(losses))
    return max(0.0, sum(tail) / len(tail))
