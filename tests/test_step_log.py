"""The shared step line: one JSON object, its three fixed columns ahead of the step's fields."""

from __future__ import annotations

import json

from nousergon_lib.step_log import step_log


def test_step_log_prints_component_step_run_id_then_fields(capsys) -> None:
    step_log("check.example", "read", "run-1", state="ok", detail="one line")

    line = capsys.readouterr().out
    assert line.endswith("\n")
    written = json.loads(line)
    assert written == {"component": "check.example", "step": "read", "run_id": "run-1",
                       "state": "ok", "detail": "one line"}
    assert list(written) == ["component", "step", "run_id", "state", "detail"]
