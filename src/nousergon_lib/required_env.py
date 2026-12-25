"""Read an environment variable that a check needs, and stop when it is not set.

A check reads its token and database address with :func:`required_env`, so a missing one fails the run with
a message that names it. This module needs only the standard library.
"""

from __future__ import annotations

import os


def required_env(name: str) -> str:
    """The value of the environment variable ``name``, or ``RuntimeError`` when it is empty or not set."""
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} is not set")
    return value
