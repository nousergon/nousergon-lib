"""Tests for ``nousergon_lib.signals``.

Validates:
- ``fallback_research_date_keys`` — weekday skipping, sentinel
  fallback, malformed date handling, configurable max_weekdays.
"""
from __future__ import annotations

from nousergon_lib.signals import (
    fallback_research_date_keys,
)

# ── fallback_research_date_keys ──────────────────────────────────────


class TestFallbackResearchDateKeys:

    def test_monday_sees_previous_friday(self):
        """Monday 2026-07-20: last weekday is Friday 2026-07-17.
        The chain starts with 2026-07-20, walks back through prior
        weekdays skipping Sat(18) and Sun(19), then ends with latest.json.
        """
        keys = fallback_research_date_keys("2026-07-20")
        assert keys[0] == "signals/2026-07-20/signals.json"
        assert "signals/2026-07-18/signals.json" not in keys  # Saturday
        assert "signals/2026-07-19/signals.json" not in keys  # Sunday
        assert keys[-1] == "signals/latest.json"
        # Expect: Mon, Fri, Thu, Wed + latest.json sentinel
        # (Sat+Sun are skipped; range(6) covers today + 5 prior calendar days)
        assert len(keys) == 5

    def test_friday_gets_full_week(self):
        """Friday 2026-07-24: all 5 prior weekdays (Mon-Thu) should
        appear, plus Friday itself, plus latest.json.
        """
        keys = fallback_research_date_keys("2026-07-24")
        assert keys[0] == "signals/2026-07-24/signals.json"
        # range(6) = today + 5 prior calendar days → Fri, Thu, Wed, Tue, Mon
        # (Sat/Sun wouldn't appear in the 5 prior days starting from Friday)
        dated = [k for k in keys if k != "signals/latest.json"]
        assert len(dated) == 5  # Fri, Thu, Wed, Tue, Mon

    def test_bad_date_returns_only_sentinel(self):
        keys = fallback_research_date_keys("not-a-date")
        assert keys == ["signals/latest.json"]

    def test_custom_max_weekdays(self):
        keys = fallback_research_date_keys("2026-07-24", max_weekdays=1)
        # Only Fri + the sentinel, since max_weekdays=1 only goes back 1
        # weekday (Thursday — Saturday/Sunday skipped)
        assert keys[0] == "signals/2026-07-24/signals.json"
        assert keys[-1] == "signals/latest.json"
        dated = [k for k in keys if k != "signals/latest.json"]
        assert len(dated) == 2  # Fri + Thu (max_weekdays=1 after self)

    def test_empty_date_str_falls_back_to_sentinel(self):
        keys = fallback_research_date_keys("")
        assert keys == ["signals/latest.json"]
