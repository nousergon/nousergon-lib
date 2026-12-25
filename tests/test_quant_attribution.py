"""Tests for nousergon_lib/quant/attribution.py — Brinson-Fachler + Cariño linking."""


import pytest

from nousergon_lib.quant.attribution import (
    brinson_fachler,
)


class TestBrinsonFachler:
    def test_effects_sum_to_active_return(self):
        # Fundamental Brinson identity: allocation + selection + interaction =
        # R_p − R_b, when weights each sum to 1.
        wp = {"Tech": 0.6, "Energy": 0.4}
        rp = {"Tech": 0.12, "Energy": 0.03}
        wb = {"Tech": 0.5, "Energy": 0.5}
        rb = {"Tech": 0.10, "Energy": 0.05}
        res = brinson_fachler(wp, rp, wb, rb)
        assert res.total_effect == pytest.approx(res.active_return)
        assert res.portfolio_return == pytest.approx(0.6 * 0.12 + 0.4 * 0.03)
        assert res.benchmark_return == pytest.approx(0.5 * 0.10 + 0.5 * 0.05)

    def test_per_group_components(self):
        wp = {"Tech": 0.6, "Energy": 0.4}
        rp = {"Tech": 0.12, "Energy": 0.03}
        wb = {"Tech": 0.5, "Energy": 0.5}
        rb = {"Tech": 0.10, "Energy": 0.05}
        res = brinson_fachler(wp, rp, wb, rb)
        rb_total = 0.5 * 0.10 + 0.5 * 0.05
        tech = next(g for g in res.groups if g.group == "Tech")
        assert tech.allocation == pytest.approx((0.6 - 0.5) * (0.10 - rb_total))
        assert tech.selection == pytest.approx(0.5 * (0.12 - 0.10))
        assert tech.interaction == pytest.approx((0.6 - 0.5) * (0.12 - 0.10))
        assert tech.total == pytest.approx(tech.allocation + tech.selection + tech.interaction)

    def test_pure_allocation_no_selection(self):
        # Portfolio holds the benchmark's exact group returns but tilts weights →
        # selection and interaction are zero; all active return is allocation.
        rb = {"A": 0.10, "B": 0.02}
        res = brinson_fachler({"A": 0.7, "B": 0.3}, dict(rb), {"A": 0.5, "B": 0.5}, dict(rb))
        assert res.selection == pytest.approx(0.0)
        assert res.interaction == pytest.approx(0.0)
        assert res.allocation == pytest.approx(res.active_return)

    def test_out_of_benchmark_group_defaults_neutral(self):
        # A group the benchmark doesn't hold: wb=0 → selection 0; rb defaults to
        # the overall benchmark return so its allocation baseline is neutral.
        wp = {"Tech": 0.5, "Crypto": 0.5}
        rp = {"Tech": 0.10, "Crypto": 0.30}
        wb = {"Tech": 1.0}
        rb = {"Tech": 0.08}
        res = brinson_fachler(wp, rp, wb, rb)
        crypto = next(g for g in res.groups if g.group == "Crypto")
        assert crypto.selection == pytest.approx(0.0)  # wb_crypto = 0
        # Identity still holds.
        assert res.total_effect == pytest.approx(res.active_return)

    def test_no_active_bets_zero_attribution(self):
        # Identical weights and returns → zero active return, zero effects.
        w = {"A": 0.5, "B": 0.5}
        r = {"A": 0.1, "B": 0.2}
        res = brinson_fachler(dict(w), dict(r), dict(w), dict(r))
        assert res.active_return == pytest.approx(0.0)
        assert res.total_effect == pytest.approx(0.0)


class TestCarinoLinking:
    def _period(self, wp, rp, wb, rb):
        return brinson_fachler(wp, rp, wb, rb)
