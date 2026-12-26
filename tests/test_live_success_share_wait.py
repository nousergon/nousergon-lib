"""The waits of `live_success_share.py`, on a clock of this test's own: no systemd is needed."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest


class Stopped(Exception):
    pass


def test_calendar_timer_fires_before_it_is_stopped(monkeypatch):
    """A wait that ends on the interval timer alone stops the calendar timer before its first run."""
    spec = importlib.util.spec_from_file_location("live_success_share", Path(__file__).with_name("live_success_share.py"))
    assert spec is not None and spec.loader is not None
    live = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(live)
    start = 5.0  # seconds into a minute
    clock = [start]
    started = []

    def runs(name):
        if not started:
            return []
        # The calendar timer fires at the start of a minute; the interval timer at once, then at its spacing.
        due = [60.0] if name == "calendar" else [start, start + live.INTERVAL_SECONDS]
        return [SimpleNamespace(outcome="good") for at in due if at <= clock[0]]

    def sh(*argv):
        if argv[1] == "start":
            started.append(True)
            return ""
        assert argv[1] == "stop"
        raise Stopped

    def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(live, "runs", runs)
    monkeypatch.setattr(live, "sh", sh)
    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    with pytest.raises(Stopped):
        live.test_a_timer_that_stops_shows_as_occasions_without_a_result()
    assert runs("calendar")
    assert len(runs("interval")) == 2
