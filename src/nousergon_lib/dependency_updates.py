"""Ask the merge bot for each small, green update that Dependabot offers, and fail when one waits too long.

    python -m nousergon_lib.dependency_updates --config FILE [--dry-run]

Run once a day with ``GITHUB_TOKEN``, which needs to read the repositories of the settings file (:class:`Settings`). Dependabot
opens its pull requests, and GitHub has no setting that merges them: each repository would need its own workflow with a token that
may write. So this one job asks the operator's agent-pr function (:mod:`nousergon_lib.agent_pr_lambda`), which judges each change
itself and refuses one that isn't green or needs a person. This job can't loosen that.

What counts as small is :func:`nousergon_lib.merge_policy.complexity_at`. An update is asked for once it is ``min_age_days`` old:
most releases with harmful code are found and withdrawn in their first days.

One JSON line for each pull request says what came of it: ``young``, ``needs_review`` (not small), ``asked_owner`` (the bot has put it
on the owner's list), ``merged``, ``waiting`` with the bot's reason (``enqueued``: the merge queue has it and can still refuse it),
``late``: small and still open after ``max_wait_days``, or ``failed``: GitHub or the bot gave no answer. For a late one, repair what its
checks say, or close it, and Dependabot leaves that version out. Exit 1 when one is late or anything failed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from nousergon_lib import agent_pr_lambda
from nousergon_lib.agent_pr import ASK_LABEL
from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.github_http import api_json
from nousergon_lib.merge_policy import DEPENDABOT, complexity_at
from nousergon_lib.release_follow import Function
from nousergon_lib.yaml_strict import safe_load_unique

COMPONENT: Final = "dependency-updates"

#: GitHub's refusal when another merge in the same run moved ``main``. The next run asks again.
MOVED: Final = "merge_refused_by_github"
_CODE: Final = re.compile(r"[A-Za-z0-9_]{1,80}")

#: GitHub's answer to an API path.
Get = Callable[[str], object]
#: Asks for the merge of (repository name, pull request, full commit) and returns the bot's last log line.
Merge = Callable[[str, int, str], dict[str, object]]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    agent_pr_function: Function
    owner: str
    #: Names without the owner. Each must be one in which the function may merge.
    repositories: Annotated[tuple[str, ...], Field(min_length=1)]
    min_age_days: Annotated[int, Field(ge=0)] = 3
    max_wait_days: Annotated[int, Field(gt=0)] = 14


class _Login(BaseModel):
    login: str


class _Label(BaseModel):
    name: str


class _Head(BaseModel):
    sha: str


class _Pull(BaseModel):
    number: int
    created_at: datetime
    user: _Login | None
    labels: list[_Label]
    head: _Head


_PULLS = TypeAdapter(list[_Pull])


def _open_updates(get: Get, root: str) -> Iterator[_Pull]:
    page = 1
    while rows := _PULLS.validate_python(get(f"{root}/pulls?state=open&per_page=100&page={page}")):
        yield from (row for row in rows if row.user is not None and row.user.login == DEPENDABOT)
        page += 1


def _outcome(pull: _Pull, get: Get, root: str, ask: Callable[[], dict[str, object]], settings: Settings,
             now: datetime) -> dict[str, object]:
    age = now - pull.created_at
    if age < timedelta(days=settings.min_age_days):
        return {"outcome": "young"}
    if any(label.name == ASK_LABEL for label in pull.labels):
        return {"outcome": "asked_owner"}
    if complexity_at(get(f"{root}/pulls/{pull.number}"), lambda path: get(f"{root}/{path}")) != "low":
        return {"outcome": "needs_review"}
    said = ask()
    if said.get("state") == "merged":
        return {"outcome": "merged"}
    # A function that broke gives its error's own text as the reason, and that can quote anything.
    reason = str(said.get("state") or said.get("reason"))
    reason = reason if _CODE.fullmatch(reason) else "unknown"
    if said.get("outcome") not in ("ok", "refused") and reason != MOVED:
        return {"outcome": "failed", "reason": reason}
    late = age > timedelta(days=settings.max_wait_days)
    return {"outcome": "late" if late else "waiting", "reason": reason}


def run(settings: Settings, get: Get, merge: Merge, now: datetime, run_id: str) -> int:
    failed = False

    def log(**line: object) -> None:
        print(json.dumps({"component": COMPONENT, "run_id": run_id, **line}, sort_keys=True), flush=True)

    for name in settings.repositories:
        root = f"/repos/{settings.owner}/{name}"
        try:
            pulls = list(_open_updates(get, root))
        except Exception as exc:  # noqa: BLE001 -- its text can hold a URL or an answer; the place is enough
            log(repo=name, outcome="failed", reason=failure_location(exc))
            failed = True
            continue
        for pull in pulls:
            try:
                line = _outcome(pull, get, root, lambda pull=pull, name=name: merge(name, pull.number, pull.head.sha), settings, now)
            except Exception as exc:  # noqa: BLE001 -- as above, and the other updates still get their turn
                line = {"outcome": "failed", "reason": failure_location(exc)}
            failed |= line["outcome"] in ("late", "failed")
            log(repo=name, pull=pull.number, age_days=(now - pull.created_at).days, **line)
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.dependency_updates", description=(__doc__ or "").splitlines()[0])
    _ = parser.add_argument("--config", required=True, type=Path, help="the settings file (Settings)")
    _ = parser.add_argument("--dry-run", action="store_true", help="ask for no merge; each would stay `waiting`")
    args = parser.parse_args(argv)
    config, dry_run = Path(args.config), bool(args.dry_run)
    run_id = f"{COMPONENT}:{os.environ.get('GITHUB_RUN_ID', 'local')}"
    try:
        settings = Settings.model_validate(safe_load_unique(config.read_text(encoding="utf-8")))
        token = os.environ["GITHUB_TOKEN"]
    except Exception as exc:  # noqa: BLE001 -- its text can quote the file
        print(json.dumps({"component": COMPONENT, "run_id": run_id, "outcome": "failed", "reason": f"settings_{type(exc).__name__}"}))
        return 1
    function = settings.agent_pr_function

    def merge(name: str, pull: int, head: str) -> dict[str, object]:
        if dry_run:
            return {"outcome": "refused", "reason": "dry_run"}
        return agent_pr_lambda.ask(function.name, function.region, None, COMPONENT,
                                   {"action": "merge", "repo": name, "pull": pull, "head": head})

    return run(settings, lambda path: api_json("GET", path, token)[0], merge, datetime.now(timezone.utc), run_id)


if __name__ == "__main__":
    sys.exit(main())
