"""Assert every workflow that assumes an AWS role via OIDC also grants
``id-token: write``.

WHY THIS EXISTS
---------------
`aws-actions/configure-aws-credentials` needs a GitHub OIDC token to assume a
role. Without `id-token: write` in the workflow's (or job's) `permissions`
block, the action does NOT fail fast with "no OIDC token": it falls back to
whatever ambient credentials the runner has and dies later with

    Could not assume role with user credentials: User: ...
    is not authorized to perform: sts:TagSession on resource: ...

which reads as an IAM grant problem somewhere else entirely. A scheduled
workflow that fails this way posts no pull-request check and pages nobody, so
it can fail every run unnoticed. That misdirection is the whole reason this
check is mechanical rather than left to review.

GitHub REPLACES a workflow-level ``permissions:`` block with a job-level one
rather than merging them, so a job-level block must grant ``id-token: write``
itself.

A workflow that gets its credentials another way opts out with the comment
``# oidc-permissions: exempt -- <reason>`` on the ``uses:`` line. A file that
is not valid YAML is a violation.

Usage (from the repository root):
  python3 -m nousergon_lib.workflow_oidc_permissions            # all workflows
  python3 -m nousergon_lib.workflow_oidc_permissions --changed a.yml b.yml
  python3 -m nousergon_lib.workflow_oidc_permissions --dir path/to/workflows
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import yaml

#: The directory read when ``--dir`` is not given, relative to the working
#: directory (a workflow step runs from the repository root).
WORKFLOW_DIR = Path(".github") / "workflows"

# Actions that perform an OIDC role assumption. Matched on the pre-`@` path so
# a SHA pin still matches.
OIDC_ACTIONS = ("aws-actions/configure-aws-credentials",)

# A workflow may legitimately opt out by declaring the credentials come from
# somewhere other than OIDC (static keys in secrets, an ambient instance role).
# Opt out with a `# oidc-permissions: exempt -- <reason>` comment on the
# `uses:` line, so the exemption carries its own justification inline.
EXEMPT_MARKER = "oidc-permissions: exempt"


def _perms_grant_id_token(perms: object) -> bool:
    """True if a `permissions:` value grants `id-token: write`.

    `permissions: write-all` grants it too; a bare string of any other value
    (`read-all`, `{}`) does not."""
    if isinstance(perms, str):
        return perms.strip() == "write-all"
    if isinstance(perms, dict):
        return str(cast(dict[object, object], perms).get("id-token", "")).strip() == "write"
    return False


def check_workflow(path: Path) -> list[str]:
    """Violations for one workflow file. Empty list == conformant. Pure apart
    from the read."""
    raw = path.read_text()
    try:
        doc = cast(object, yaml.safe_load(raw))
    except yaml.YAMLError as exc:
        return [f"{path.name}: unparseable YAML ({exc})"]
    if not isinstance(doc, dict):
        return [f"{path.name}: workflow is not a mapping"]
    workflow = cast(dict[object, object], doc)

    top_ok = _perms_grant_id_token(workflow.get("permissions"))
    problems: list[str] = []

    jobs = cast(dict[object, object], workflow.get("jobs") or {})
    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        job_map = cast(dict[object, object], job)
        steps = cast(list[object], job_map.get("steps") or [])
        uses_oidc: list[object] = [
            s for s in steps
            if isinstance(s, dict)
            and any(
                (cast(str, cast(dict[object, object], s).get("uses")) or "").startswith(a)
                for a in OIDC_ACTIONS
            )
        ]
        if not uses_oidc:
            continue
        # An inline exemption on the `uses:` line, read from the raw text
        # because the YAML parser discards comments.
        if EXEMPT_MARKER in raw:
            continue
        if "permissions" in job_map:
            if _perms_grant_id_token(job_map.get("permissions")):
                continue
            problems.append(
                f"{path.name}: job `{job_name}` assumes a role via OIDC but its "
                f"job-level `permissions:` omits `id-token: write` "
                f"(a job-level block REPLACES the workflow-level one)"
            )
            continue
        if not top_ok:
            problems.append(
                f"{path.name}: job `{job_name}` assumes a role via OIDC but no "
                f"`id-token: write` is granted at workflow or job level"
            )
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dir", type=Path, default=WORKFLOW_DIR,
                    help="workflow directory (default: .github/workflows)")
    ap.add_argument("--changed", nargs="*", default=None,
                    help="only check these workflow files (paths or basenames)")
    args = ap.parse_args(argv)
    workflow_dir = cast(Path, args.dir)
    changed = cast(list[str] | None, args.changed)

    if changed:
        names = {Path(c).name for c in changed}
        files = sorted(p for p in workflow_dir.glob("*.y*ml") if p.name in names)
    else:
        files = sorted(workflow_dir.glob("*.y*ml"))

    problems: list[str] = []
    for f in files:
        problems.extend(check_workflow(f))

    for p in problems:
        print(f"::error::{p}")
    if problems:
        print(
            f"\n{len(problems)} workflow(s) assume an AWS role via OIDC without "
            f"`id-token: write`.\n"
            f"Symptom when this ships: the run does NOT say 'no OIDC token' — it "
            f"fails with `sts:TagSession` denied against the runner's ambient "
            f"role, which reads as an unrelated IAM problem.\n"
            f"Fix: add `id-token: write` to the workflow's `permissions:` block."
        )
        return 1
    print(f"OK: {len(files)} workflow(s) checked, OIDC permissions conformant")
    return 0


if __name__ == "__main__":
    sys.exit(main())
