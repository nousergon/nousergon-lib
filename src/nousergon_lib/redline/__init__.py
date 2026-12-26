"""Red-line classification of a change, shared by CI gates and Praxis.

``classify`` reads what a change does and ``classify_issue`` what an issue declares before one exists;
:class:`RedLinePolicy` says which of the caller's paths are guard code, trading configuration and the like.
The ``nousergon-redline`` console script wraps ``classify`` over a Git clone (see :mod:`nousergon_lib.redline.cli` for its contract).
"""

from nousergon_lib.redline.diff import (
    RED_LINES,
    Change,
    Finding,
    Unclassifiable,
    authority_globs,
    classify,
    classify_paths,
    declared,
    iam_widening,
    left_to_a_person,
    lines_of,
)
from nousergon_lib.redline.git import classify_change, classify_git, commits, git_changes, git_message
from nousergon_lib.redline.issue import classify_issue
from nousergon_lib.redline.policy import POLICY_FILE, PolicyError, RedLinePolicy, Topic, load_policy, policy_at

__all__ = [
    "POLICY_FILE",
    "RED_LINES",
    "PolicyError",
    "Change",
    "Finding",
    "RedLinePolicy",
    "Topic",
    "Unclassifiable",
    "authority_globs",
    "classify",
    "classify_change",
    "classify_issue",
    "classify_paths",
    "classify_git",
    "commits",
    "declared",
    "git_changes",
    "git_message",
    "iam_widening",
    "left_to_a_person",
    "lines_of",
    "load_policy",
    "policy_at",
]
