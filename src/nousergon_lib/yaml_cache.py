"""``yaml.safe_load`` that parses a given text at most once per process.

Test modules that build parametrize lists from every workflow file at import
time parse the same YAML once per module, and under ``pytest -n auto`` once per
module per worker. ``safe_load`` here is a drop-in replacement that shares one
parse across callers:

* **Keyed on the text, not the path.** A file whose content changes mid-process
  is parsed again; two callers that read the same bytes share one parse. So the
  result is identical to calling ``yaml.safe_load`` on that text, and nothing a
  caller asserts can be answered from a stale parse.
* **A parse error is never cached.** ``functools.cache`` stores only returns, so
  a malformed text is re-parsed and raises its own ``yaml.YAMLError`` on every
  call, and each caller's ``except`` branch still runs.
* **Every call returns a fresh deep copy.** A caller that mutates the document
  it was handed cannot leak that mutation into another caller's view.

The cache is unbounded and lives for the process; it is meant for a bounded
set of repository files read by tests and checks, not for arbitrary input.
PyYAML only.
"""

from __future__ import annotations

import copy
import functools
from typing import Any

import yaml

__all__ = ["safe_load"]


@functools.cache
def _parse(text: str) -> Any:  # pyright: ignore[reportExplicitAny]  # yaml.safe_load's own return type
    return yaml.safe_load(text)


def safe_load(text: str) -> Any:  # pyright: ignore[reportExplicitAny]  # drop-in for yaml.safe_load, so the same type
    """``yaml.safe_load(text)``, parsed at most once per process per text."""
    return copy.deepcopy(_parse(text))
