"""Check a command-line argument against a pattern, for argparse's ``type=``.

The standard library only: a module that parses its arguments can use this without any extra.
"""

from __future__ import annotations

import argparse
import re
from collections.abc import Callable


def argument_pattern(pattern: str, what: str) -> Callable[[str], str]:
    """A function for ``argparse.add_argument(..., type=...)`` that keeps a text matching ``pattern``.

    The text is matched whole, so ``pattern`` needs no anchors of its own. One that does not match is refused with
    ``not <what>``, which is what the parser shows in its usage message.
    """

    def checked(text: str) -> str:
        if not re.fullmatch(pattern, text):
            raise argparse.ArgumentTypeError(f"not {what}")
        return text

    return checked
