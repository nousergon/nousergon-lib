"""Ask the merge bot for each small, green update that Dependabot offers, and fail when one waits too long.

    python -m nousergon_lib.dependency_updates --config FILE [--dry-run]

Run once a day with ``GITHUB_TOKEN``, which needs to read the repositories of the settings file (:class:`Settings`). Dependabot
opens its pull requests, and GitHub has no setting that merges them: each repository would need its own workflow with a token that
may write. So this one job asks the operator's agent-pr function (:mod:`nousergon_lib.agent_pr_lambda`), which judges each change
itself and refuses one that isn't green or needs a person. This job can't loosen that.

What counts as small is :func:`nousergon_lib.merge_policy.complexity_at`. An update is asked for once it is ``min_age_days`` old:
most releases with harmful code are found and withdrawn in their first days. Each repository gets one merge in a run, because the
next one would meet a moved ``main``; a request that failed counts too, since GitHub may still carry it out.

The alarm doesn't depend on the bot's answer: GitHub shows a small update that is still open after ``max_wait_days``, whatever holds
it, the owner's list included. Repair what its checks say, or close it, and Dependabot leaves that version out. The bot's own log says why it refused.

One JSON line for each pull request: ``young``, ``needs_review`` (not small), ``asked_owner`` (on the owner's list), ``behind`` (it must
take in ``main`` first), ``next_run``, or the bot's answer ``ok``, ``refused`` or ``failed``. Exit 1 when one is ``late`` or ``failed``.
"""

from __future__ import annotations

import argparse
import json
import os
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


class _State(BaseModel):
    mergeable_state: str


_PULLS = TypeAdapter(list[_Pull])


def _open_updates(get: Get, root: str) -> Iterator[_Pull]:
    page = 1
    while rows := _PULLS.validate_python(get(f"{root}/pulls?state=open&per_page=100&page={page}")):
        yield from (row for row in rows if row.user is not None and row.user.login == DEPENDABOT)
        page += 1


def _look(pull: _Pull, get: Get, root: str, settings: Settings, age: timedelta) -> tuple[str, bool]:
    """What keeps this run from asking for it, or ``small``; and whether it is small and has waited too long."""
    full = get(f"{root}/pulls/{pull.number}")
    if complexity_at(full, lambda path: get(f"{root}/{path}")) != "low":
        return "needs_review", False
    late = age > timedelta(days=settings.max_wait_days)
    if age < timedelta(days=settings.min_age_days):
        return "young", late
    if any(label.name == ASK_LABEL for label in pull.labels):
        return "asked_owner", late
    return "behind" if _State.model_validate(full).mergeable_state == "behind" else "small", late


def run(settings: Settings, get: Get, merge: Merge, now: datetime, run_id: str) -> int:
    failed = False

    def log(**line: object) -> None:
        print(json.dumps({"component": COMPONENT, "run_id": run_id, **line}, sort_keys=True), flush=True)

    for name in settings.repositories:
        root, asked = f"/repos/{settings.owner}/{name}", False
        try:
            for pull in list(_open_updates(get, root)):
                age = now - pull.created_at
                outcome, late = _look(pull, get, root, settings, age)
                if outcome == "small" and asked:
                    outcome = "next_run"
                elif outcome == "small":
                    answer = merge(name, pull.number, pull.head.sha).get("outcome")
                    outcome = answer if answer in ("ok", "refused") else "failed"
                    asked = outcome != "refused"  # after a failure GitHub may still merge it
                failed |= late or outcome == "failed"
                log(repo=name, pull=pull.number, age_days=age.days, outcome=outcome, late=late)
        except Exception as exc:  # noqa: BLE001 -- its text can hold a URL or an answer; the place is enough
            log(repo=name, outcome="failed", reason=failure_location(exc))
            failed = True
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.dependency_updates", description=(__doc__ or "").splitlines()[0])
    _ = parser.add_argument("--config", required=True, type=Path, help="the settings file (Settings)")
    _ = parser.add_argument("--dry-run", action="store_true", help="ask for no merge; each counts as refused")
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
            return {"outcome": "refused"}
        return agent_pr_lambda.ask(function.name, function.region, None, COMPONENT,
                                   {"action": "merge", "repo": name, "pull": pull, "head": head})

    return run(settings, lambda path: api_json("GET", path, token)[0], merge, datetime.now(timezone.utc), run_id)


if __name__ == "__main__":
    sys.exit(main())
