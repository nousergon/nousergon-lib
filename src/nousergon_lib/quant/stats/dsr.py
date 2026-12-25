"""dsr — Probabilistic Sharpe Ratio (PSR).

Confidence-adjusted Sharpe per López de Prado:
  - PSR (Bailey & López de Prado 2012): probability that the *true* Sharpe
    is above a benchmark, given the observed sample size + skew + kurtosis.
    Answers "is this Sharpe distinguishable from the benchmark, given how
    little data we have?"

Mathematical reference:
  Bailey & López de Prado (2012) "The Sharpe Ratio Efficient Frontier"

Pure-compute. Operates on a daily return series + sample-size metadata;
no I/O.
"""

from __future__ import annotations

import math
from typing import TypedDict

import numpy as np
import pandas as pd  # pyright: ignore[reportMissingTypeStubs]  # pandas ships no stubs and pandas-stubs is not a dependency
from numpy.typing import NDArray

_TRADING_DAYS_PER_YEAR = 252


class _PSRResultRequired(TypedDict):
    # ``status`` is set on every compute_psr() return path (both the
    # early insufficient_data exit and both "ok" returns) — required so
    # callers that key off it don't need a defensive .get() for a field
    # that's never actually absent.
    status: str


class PSRResult(_PSRResultRequired, total=False):
    n: int
    sharpe: float           # observed annualized Sharpe
    sharpe_benchmark: float # benchmark Sharpe being tested against
    psr: float              # probability in [0, 1] that true SR > benchmark
    skew: float
    kurtosis: float


def _normal_cdf(x: float) -> float:
    """Standard normal CDF — pure-Python, no scipy dependency."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _annualized_sharpe(returns: NDArray[np.float64], periods_per_year: float = _TRADING_DAYS_PER_YEAR) -> float:
    """Annualized Sharpe (risk-free = 0), sample-std (ddof=1)."""
    if returns.size < 2:
        return 0.0
    mean = float(returns.mean())
    std = float(returns.std(ddof=1))
    if std == 0.0:
        return 0.0
    return mean / std * math.sqrt(periods_per_year)


def _sample_skew_kurtosis(returns: NDArray[np.float64]) -> tuple[float, float]:
    """Sample skewness and excess kurtosis. Pearson-style; scipy-equivalent.

    Excess kurtosis = K - 3 (so a normal has 0 excess kurtosis).
    Returns (0, 0) on insufficient sample.
    """
    n = returns.size
    if n < 4:
        return 0.0, 0.0
    mean = returns.mean()
    centered = returns - mean
    var = float((centered * centered).mean())
    if var == 0.0:
        return 0.0, 0.0
    std = math.sqrt(var)
    skew = float((centered ** 3).mean() / (std ** 3))
    kurt_excess = float((centered ** 4).mean() / (var * var)) - 3.0
    return skew, kurt_excess


def compute_psr(
    daily_returns: pd.Series | NDArray[np.generic],
    sharpe_benchmark: float = 0.0,
    periods_per_year: float = _TRADING_DAYS_PER_YEAR,
) -> PSRResult:
    """Probabilistic Sharpe Ratio.

    Parameters
    ----------
    daily_returns : array-like
        Periodic simple returns, one observation per period. NaN dropped.
        Named for the common case (daily); pass ``periods_per_year`` to match
        whatever cadence the series is actually sampled at.
    sharpe_benchmark : float
        Annualized Sharpe to test against (default 0.0, i.e. "is the
        true SR positive?").
    periods_per_year : float
        Observations per year implied by the series' sampling cadence
        (default 252, i.e. daily trading days). Must match the actual
        cadence of ``daily_returns`` — the annualization and the
        per-period conversion inside the PSR formula both scale off this;
        an irregular or non-daily series annualized at the wrong
        ``periods_per_year`` silently mis-states both the reported
        ``sharpe`` and the resulting ``psr`` probability.

    Returns
    -------
    PSRResult dict with:
        status: "ok" | "insufficient_data"
        n: sample size
        sharpe: observed annualized SR
        sharpe_benchmark: as input
        psr: probability that true SR > benchmark
        skew, kurtosis: moments of the return series

    Formula (Bailey & López de Prado 2012):
        PSR(SR*) = Phi(  (SR_hat - SR*) * sqrt(n - 1)
                        / sqrt(1 - skew * SR_hat + (kurtosis - 1)/4 * SR_hat^2) )

    where SR_hat is the *non-annualized* (per-period) observed Sharpe and
    SR* is the benchmark on the same scale. We compute on per-period
    Sharpe internally and convert benchmarks accordingly.
    """
    r = np.asarray(daily_returns, dtype=np.float64)
    r = r[np.isfinite(r)]
    n = r.size
    if n < 30:  # PSR is asymptotic; small samples produce nonsense
        return {"status": "insufficient_data", "n": n}

    sr_annualized = _annualized_sharpe(r, periods_per_year=periods_per_year)
    # PSR formula uses the per-period SR. Convert annualized benchmark back down.
    sr_daily = sr_annualized / math.sqrt(periods_per_year)
    sr_bench_daily = sharpe_benchmark / math.sqrt(periods_per_year)

    skew, kurt_excess = _sample_skew_kurtosis(r)
    # The "kurtosis" term in López de Prado's formula is the raw 4th
    # moment / variance^2 (so 3.0 for a normal); we have excess kurtosis.
    kurt_raw = kurt_excess + 3.0

    denom_sq = 1.0 - skew * sr_daily + (kurt_raw - 1.0) / 4.0 * sr_daily ** 2
    if denom_sq <= 0.0:
        # Pathological skew/kurtosis combo; PSR formula breaks down.
        return {
            "status": "ok",
            "n": n,
            "sharpe": sr_annualized,
            "sharpe_benchmark": sharpe_benchmark,
            "psr": 0.5,  # max-uncertainty fallback
            "skew": skew,
            "kurtosis": kurt_excess,
        }
    z = (sr_daily - sr_bench_daily) * math.sqrt(n - 1) / math.sqrt(denom_sq)
    psr = _normal_cdf(z)

    return {
        "status": "ok",
        "n": n,
        "sharpe": sr_annualized,
        "sharpe_benchmark": sharpe_benchmark,
        "psr": float(psr),
        "skew": skew,
        "kurtosis": kurt_excess,
    }
