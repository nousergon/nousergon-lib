"""Which red lines an issue is on before any change exists, for routing work before it is drafted.

The same policy and path rules as :func:`~nousergon_lib.redline.diff.classify` (through
:func:`~nousergon_lib.redline.diff.classify_paths`), plus the policy's issue topics: labels and text
that name a red line. Landing still classifies the change itself; this reading only decides who drafts.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from nousergon_lib.redline.diff import Authority, Finding, classify_paths, dedupe
from nousergon_lib.redline.policy import RedLinePolicy, Topic


def _line(topic: Topic, match: re.Match[str]) -> int:
    named = match.groupdict().get("line")
    return int(named) if named is not None and named in {"1", "2", "3", "4", "5"} else topic.line


def classify_issue(
    repo: str,
    paths: Iterable[str],
    policy: RedLinePolicy,
    *,
    title: str = "",
    body: str = "",
    labels: Iterable[str] = (),
    authority: Authority | None = None,
) -> list[Finding]:
    """Every red-line finding of an issue: its declared ``paths`` in ``repo`` (a repository name,
    selecting its trading paths), its ``labels`` and its ``title`` and ``body``. Empty: not on a red line."""
    out = classify_paths(repo, paths, policy, authority=authority)
    for label in labels:
        out += [
            Finding(_line(t, m), "(issue label)", "issue-label", label)
            for t in policy.issue_labels
            if (m := re.fullmatch(t.pattern, label, re.IGNORECASE))
        ]
    text = f"{title}\n{body}"
    out += [
        Finding(_line(t, m), "(issue text)", "issue-text", m.group(0))
        for t in policy.issue_text
        if (m := re.search(t.pattern, text, re.IGNORECASE))
    ]
    return dedupe(out)
