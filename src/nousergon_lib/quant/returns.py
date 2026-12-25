"""Return math: XIRR (money-weighted) and time-weighted return, stdlib only.

Every function takes plain values and cash flows, so it is unit-testable alone
and independent of any front end. These measure what happened to a portfolio;
they give no advice.

Money-weighted return answers what the investor earned and is sensitive to the
timing of contributions and withdrawals; time-weighted return answers what the
manager earned by chaining sub-period returns geometrically, which is the GIPS
basis for comparing against a benchmark.

Sign convention, Excel ``XIRR`` compatible: a cash flow is signed from the
investor's side — money into the portfolio is negative (it left your pocket),
money out, including the terminal market value treated as a final liquidating
inflow, is positive.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

_DAYS_PER_YEAR = 365.0


@dataclass(frozen=True)
class CashFlow:
    """A dated external cash flow, signed from the investor's perspective.

    ``amount < 0`` is money invested into the portfolio, ``amount > 0`` is money
    returned to you (a withdrawal, or the terminal value as a final positive
    flow).
    """

    when: date
    amount: float


@dataclass(frozen=True)
class ValuationPoint:
    """Portfolio market value at a date, with any external flow on that date.

    ``value`` is the market value at ``when`` before ``flow`` is applied.
    ``flow`` is signed from the portfolio's perspective (``> 0`` a contribution,
    ``< 0`` a withdrawal); time-weighted return needs the value at each flow date
    to separate market performance from cash movements.
    """

    when: date
    value: float
    flow: float = 0.0


#: What a power of a rate raises when the result leaves the range of a float.
_TOO_EXTREME = (OverflowError, ZeroDivisionError)


def _year_fraction(d0: date, d1: date) -> float:
    """Actual/365 year fraction between two dates."""
    return (d1 - d0).days / _DAYS_PER_YEAR


def _npv(rate: float, flows: list[CashFlow], t0: date) -> float:
    """Net present value of dated flows at an annual ``rate`` (actual/365)."""
    return sum(cf.amount / (1.0 + rate) ** _year_fraction(t0, cf.when) for cf in flows)


def _npv_derivative(rate: float, flows: list[CashFlow], t0: date) -> float:
    """d(NPV)/d(rate), for Newton's method."""
    deriv = 0.0
    for cf in flows:
        yf = _year_fraction(t0, cf.when)
        if yf == 0.0:
            continue
        deriv -= yf * cf.amount / (1.0 + rate) ** (yf + 1.0)
    return deriv


def xirr(
    flows: list[CashFlow],
    *,
    guess: float = 0.1,
    tol: float = 1e-7,
    max_iter: int = 100,
) -> float | None:
    """Money-weighted annualized return: the IRR over irregular dated cash flows.

    Solves for the annual rate ``r`` at which the actual/365-discounted NPV of
    ``flows`` is zero, by Newton's method with a bisection fallback. Returns
    None when there is no sign change (no IRR exists) or the iteration does not
    converge; a caller reads None as not computable, never as 0.

    ``flows`` must include the terminal portfolio value as a final positive flow,
    otherwise the IRR is undefined.
    """
    if len(flows) < 2:
        return None
    flows = sorted(flows, key=lambda cf: cf.when)
    # An IRR requires at least one inflow and one outflow.
    if not (any(cf.amount > 0 for cf in flows) and any(cf.amount < 0 for cf in flows)):
        return None
    t0 = flows[0].when

    rate = guess
    for _ in range(max_iter):
        try:
            value = _npv(rate, flows, t0)
            deriv = _npv_derivative(rate, flows, t0)
        except _TOO_EXTREME:
            break
        if abs(value) < tol:
            return rate
        if deriv == 0.0:
            break
        new_rate = rate - value / deriv
        if new_rate <= -1.0:  # keep (1+r) positive so discounting stays defined
            new_rate = (rate - 1.0) / 2.0
        if abs(new_rate - rate) < tol:
            return new_rate
        rate = new_rate

    try:
        return _bisect(flows, t0, tol)
    except _TOO_EXTREME:
        return None


def _bisect(flows: list[CashFlow], t0: date, tol: float) -> float | None:
    lo, hi = -0.9999, 100.0
    f_lo = _npv(lo, flows, t0)
    f_hi = _npv(hi, flows, t0)
    if not f_lo * f_hi <= 0:  # the same sign, or no number at all
        return None
    for _ in range(200):
        mid = (lo + hi) / 2.0
        f_mid = _npv(mid, flows, t0)
        if abs(f_mid) < tol:
            return mid
        if f_lo * f_mid < 0:
            hi = mid
        else:
            lo, f_lo = mid, f_mid
    return (lo + hi) / 2.0


def time_weighted_return(points: list[ValuationPoint]) -> float | None:
    """Time-weighted return: the geometric chain of sub-period returns.

    ``points`` must be sorted ascending and cover the full window, each carrying
    the portfolio value before its external ``flow``. Between consecutive points
    the sub-period return is::

        r = end_value / (begin_value + begin_flow) - 1

    the next point's pre-flow value over the prior point's value after its flow.
    The result is the geometric product minus 1, which neutralizes cash-flow
    timing. None if fewer than two points or a sub-period starts from
    non-positive capital.
    """
    if len(points) < 2:
        return None
    pts = sorted(points, key=lambda p: p.when)
    growth = 1.0
    for begin, end in zip(pts, pts[1:]):  # one shorter on purpose
        invested = begin.value + begin.flow
        if invested <= 0:
            return None
        growth *= end.value / invested
    return growth - 1.0


def cumulative_return(begin_value: float, end_value: float, net_contributions: float = 0.0) -> float | None:
    """Cumulative return adjusted for net external contributions.

    ``(end_value - net_contributions) / begin_value - 1``, which for a window
    with no flows is ``end_value / begin_value - 1``. None if ``begin_value`` is
    non-positive.
    """
    if begin_value <= 0:
        return None
    return (end_value - net_contributions) / begin_value - 1.0


def annualize(total_return: float, days: float) -> float | None:
    """Annualize a cumulative ``total_return`` observed over ``days`` (actual/365).

    ``(1 + total_return) ** (365/days) - 1``. None if ``days <= 0`` or the base
    is non-positive, since a return of -100% or worse cannot be annualized, or if
    the result is too large for a float.
    """
    if days <= 0:
        return None
    base = 1.0 + total_return
    if base <= 0:
        return None
    try:
        return base ** (_DAYS_PER_YEAR / days) - 1.0
    except OverflowError:
        return None
