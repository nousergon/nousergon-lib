"""Red-line classification of a change, shared by CI gates and Praxis.

``classify`` reads what a change does; :class:`RedLinePolicy` says which of the caller's paths are guard
code, trading configuration and the like. The ``nousergon-redline`` console script wraps both over a
Git clone (see :mod:`nousergon_lib.redline.cli` for its contract).
"""

from nousergon_lib.redline.diff import (
    RED_LINES,
    Change,
    Finding,
    Unclassifiable,
    authority_globs,
    classify,
    declared,
    iam_widening,
    lines_of,
)
from nousergon_lib.redline.git import classify_git, commits, git_changes, git_message
from nousergon_lib.redline.policy import PolicyError, RedLinePolicy, load_policy

__all__ = [
    "RED_LINES",
    "PolicyError",
    "Change",
    "Finding",
    "RedLinePolicy",
    "Unclassifiable",
    "authority_globs",
    "classify",
    "classify_git",
    "commits",
    "declared",
    "git_changes",
    "git_message",
    "iam_widening",
    "lines_of",
    "load_policy",
]
