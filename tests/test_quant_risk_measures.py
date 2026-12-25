"""Tests for nousergon_lib/quant/risk_measures.py (VaR / CVaR estimators)."""

import pytest

from nousergon_lib.quant import risk_measures as rm


class TestHistorical:
    def test_var_is_loss_quantile(self):
        # 100 returns from -0.10 to +0.89: exactly 5 returns are ≤ -0.05, so the
        # 95% VaR (loss exceeded 1-in-20) lands at ~0.05.
        returns = [(-10 + i) / 100 for i in range(100)]  # -0.10 .. 0.89
        var = rm.historical_var(returns, confidence=0.95)
        assert var == pytest.approx(0.0505, abs=1e-3)

    def test_cvar_is_mean_of_tail_beyond_var(self):
        returns = [-0.10, -0.08, -0.05, 0.0, 0.02, 0.03, 0.04, 0.05, 0.06, 0.07]
        var = rm.historical_var(returns, confidence=0.90)
        cvar = rm.historical_cvar(returns, confidence=0.90)
        assert cvar >= var > 0

    def test_all_gains_gives_zero_var_and_cvar(self):
        # Every period gains → no loss in the tail → both floor at 0.
        assert rm.historical_var([0.01, 0.02, 0.03, 0.04], confidence=0.95) == 0.0
        assert rm.historical_cvar([0.01, 0.02, 0.03, 0.04], confidence=0.95) == 0.0

    def test_none_when_too_short(self):
        assert rm.historical_var([0.01]) is None
        assert rm.historical_cvar([0.01]) is None
