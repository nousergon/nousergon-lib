"""Is this process part of a pipeline rehearsal, and where do its records go?

:mod:`krepis.rehearsal` decides both; this module gives its names to the callers in this library, which know
the prefix as :data:`REHEARSAL_EXECUTION_PREFIX`. New code imports :mod:`krepis.rehearsal`.
"""

from __future__ import annotations

from krepis.rehearsal import (
    NAMESPACE_SEGMENT,
    PIPELINE_ROLE_ENV,
    REHEARSAL_PREFIX,
    RUN_TOKEN_ENV,
    UNNAMED_TOKEN,
    namespaced_key,
    rehearsal_token,
)

REHEARSAL_EXECUTION_PREFIX = REHEARSAL_PREFIX

__all__ = [
    "NAMESPACE_SEGMENT",
    "PIPELINE_ROLE_ENV",
    "REHEARSAL_EXECUTION_PREFIX",
    "RUN_TOKEN_ENV",
    "UNNAMED_TOKEN",
    "namespaced_key",
    "rehearsal_token",
]
