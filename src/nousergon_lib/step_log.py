"""The one structured line each check prints per step.

A check's operator reads these lines to follow a run: which component acted, which step
it was in, the run id that ties the lines together, and then what that step found. Every
check that prints one imports this function rather than carrying its own copy, so a new
standard field is added once.
"""

from __future__ import annotations

import json


def step_log(component: str, step: str, run_id: str, **fields: object) -> None:
    """Print one line: ``component``, ``step``, ``run_id``, then ``fields``, as JSON, and flush.

    ``fields`` come last so a reader finds the three fixed columns at the start of every line.
    """
    print(json.dumps({"component": component, "step": step, "run_id": run_id, **fields}), flush=True)
