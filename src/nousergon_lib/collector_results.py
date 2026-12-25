"""Log each failed collector as an error of its own.

Many Alpha Engine orchestrators (alpha-engine-data weekly_collector, the
predictor training pipeline stages, research per-team collectors) catch
exceptions and convert them into a return-dict of the form::

    {"status": "error", "error": "<message>"}

The orchestrator aggregates per-collector dicts into a final results
structure and continues running the remaining collectors. Its one "non-ok
status" summary line then hides which collectors failed and why.

:func:`report_collector_errors` emits one ``logger.error()`` per
error-status entry, with the collector's name and its error message, so
each failure is its own log record and its own alert.

Typical usage in an orchestrator's finalize step::

    from nousergon_lib.collector_results import report_collector_errors

    # ... run collectors, populate results["collectors"] ...
    report_collector_errors(results["collectors"])
    # write manifest, return results, etc.

Idempotent — safe to call multiple times in the same process.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import cast


def report_collector_errors(
    collectors: Mapping[str, object],
    logger: logging.Logger | None = None,
) -> int:
    """Log one ERROR per collector with ``status == "error"``.

    :param collectors: Mapping of collector name → result dict. Each
        result dict is expected to have a ``"status"`` key; entries
        with status ``"error"`` also typically carry an ``"error"``
        key with the message string.
    :param logger: Logger to emit through. Defaults to
        ``logging.getLogger(__name__)``.
    :return: Number of error entries logged.

    Non-mapping values, missing ``status`` keys, and any non-error
    status are ignored silently. The function never raises.
    """
    log = logger or logging.getLogger(__name__)
    count = 0
    for name, info in collectors.items():
        if not isinstance(info, Mapping):
            continue
        result = cast("Mapping[str, object]", info)
        if result.get("status") != "error":
            continue
        err = result.get("error", "<no error message>")
        log.error("collector %s failed: %s", name, err)
        count += 1
    return count
