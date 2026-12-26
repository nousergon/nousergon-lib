"""Close the open issues that nobody will finish, so that every open issue is one that somebody will.

    python -m nousergon_lib.issue_expiry --config FILE --ledger FILE --bucket BUCKET --cadence-minutes N --grace-minutes N
        [--publish]

An issue has a **home** when one of these holds for it, or for an issue in the same family (its parents and sub-issues):

* the plan holds it: it is a track (see :mod:`nousergon_lib.issue_ledger`), or an issue of the track repository that has
  sub-issues, or a sub-issue of any issue there. So a track that loses its label keeps its items;
* someone is assigned;
* its repository is one of ``kept_repositories``;
* it has one of ``kept_labels``, or one of the labels that a work queue takes from its repository (``queues``);
* an open pull request names it;
* it has a date that has not passed: its milestone's, or that of its last comment line
  ``Waiting for: <what> until <YYYY-MM-DD>``.

A family without a home closes when the last of its issues is due: as "not planned", with a comment that says how to
bring it back and the label ``label``. An issue is due once it has been open for ``days``. When ``new_since`` is set, one
that an app or a bot opened from that day on has only ``new_days`` to get a home. A reopened issue gets the same time
again. An issue by a person outside the organization is never closed here; a bot is an App that the organization installed.

Each run writes ``rows.json`` next to the check's verdict: one row for each issue without a home, with the day on which
it is due. The measurement ``expired`` is ``attention`` when a run stopped at ``most`` closes; the next run goes on.
The other measurements count the open issues, those opened and closed in the last day, and those without a home.

It reads with ``GITHUB_TOKEN``. Without ``--publish`` it closes nothing and prints the rows. With it, it writes with the
GitHub App of :func:`nousergon_lib.github_app.installation_token`, one repository and issues only for each token. It
calls no model. A run that can't read everything fails before it closes anything.

Standard considered: GitHub's own ``actions/stale``. It runs inside one repository, so every repository would need the
workflow, and it can't see a track, a parent issue or a work queue.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import cast
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from nousergon_lib import issue_ledger
from nousergon_lib.config_refusal import config_refusal
from nousergon_lib.github_app import installation_token
from nousergon_lib.github_http import api_json
from nousergon_lib.github_repos import org_repos
from nousergon_lib.issue_ledger import GitHub, Key, Reading, Thing
from nousergon_lib.required_env import required_env
from nousergon_lib.run_check import Measurement, add_arguments, run_check, store_rows
from nousergon_lib.yaml_strict import load_private

EXPECTED = ("expired", "open", "opened", "closed", "without_home")
DAY = timedelta(days=1)
MAX_AGE = timedelta(hours=1)

Write = Callable[[str, str, str, Mapping[str, object]], object]


class Settings(BaseModel):
    """The private file named by ``--config``. What the ledger's own file says is read from there (``--ledger``)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    days: int = Field(gt=0)
    new_days: int = Field(default=1, gt=0)
    #: Not given: every issue has ``days``.
    new_since: date | None = None
    kept_labels: frozenset[str]
    kept_repositories: frozenset[str] = frozenset()
    #: By repository name: the labels with which a work queue takes an issue.
    queues: Mapping[str, frozenset[str]]
    label: str
    #: The most closes in one run. GitHub refuses more than about 500 comments an hour.
    most: int = Field(gt=0)


def root(things: Mapping[Key, Thing], key: Key) -> Key:
    """The highest issue of the family that GitHub's lists hold."""
    seen = {key}
    while (one := things.get(key)) and one.parent and one.parent not in seen:
        key = one.parent
        seen.add(key)
    return key


def planned(one: Thing, ledger: issue_ledger.Settings) -> bool:
    """Whether it is a sub-issue of an issue in the track repository."""
    return one.parent is not None and one.parent.repo.partition("/")[2] == ledger.track_repository


def homes(reading: Reading, ledger: issue_ledger.Settings, settings: Settings, today: date) -> set[Key]:
    """The open issues that have a home, by what GitHub's lists say."""
    things = reading.things

    def held(one: Thing) -> bool:
        due = issue_ledger.as_date(one.due)
        return bool(
            planned(one, ledger) or issue_ledger.is_track(one, ledger) or one.assignees
            or (one.repo_name == ledger.track_repository and one.sub_issues)
            or one.repo_name in settings.kept_repositories
            or one.labels & (settings.kept_labels | settings.queues.get(one.repo_name, frozenset()))
            or (due and due >= today)
            or any(pull.is_open for pull in reading.naming.get(one.key, {}).values()))

    issues = [one for one in things.values() if one.is_open and not one.is_pull]
    families = {root(things, one.key) for one in issues if held(one)}
    return {one.key for one in issues if root(things, one.key) in families}


def closes_at(one: Thing, reopened: datetime | None, settings: Settings) -> datetime:
    new = one.automatic and settings.new_since is not None and one.created.date() >= settings.new_since
    return (reopened or one.created) + DAY * (settings.new_days if new else settings.days)


def _row(one: Thing, due: datetime | None) -> dict[str, object]:
    return {"repo": one.key.repo, "number": one.key.number, "title": one.title, "url": one.url,
            "opened": one.created.isoformat(), "closes_on": due.date().isoformat() if due else None}


def expire(github: GitHub, reading: Reading, homeless: Sequence[Thing], ledger: issue_ledger.Settings, settings: Settings,
           write: Write | None, now: datetime, run_id: str, pool: ThreadPoolExecutor) -> tuple[list[dict[str, object]], int, bool]:
    """Close what is due. Gives the rows of the issues that stay without a home, how many closed, and whether it
    stopped at the limit. Without ``write`` everything stays."""
    def read(one: Thing) -> tuple[Key, issue_ledger.History]:
        return one.key, issue_ledger.history(github.pages(
            f"/repos/{one.key.repo}/issues/{one.key.number}/timeline?per_page=100"), ledger)

    # Every history is read before the first close. It has the comments, the reopening and more pull requests.
    past = dict(pool.map(read, homeless))
    families: dict[Key, list[Thing]] = {}
    for one in sorted(homeless, key=lambda one: (one.created, one.key)):
        families.setdefault(root(reading.things, one.key), []).append(one)
    rows: list[dict[str, object]] = []
    closed = 0
    stopped = False
    for family in families.values():
        if any(_held(past[one.key], now.date()) for one in family):
            continue
        due = {one.key: closes_at(one, past[one.key].reopened, settings) for one in family if one.ours}
        if write is None or max(due.values(), default=now) > now:
            rows += [_row(one, due.get(one.key)) for one in family]
            continue
        for one in family:
            if not one.ours or closed >= settings.most:
                stopped = stopped or one.ours
                rows.append(_row(one, due.get(one.key)))
                continue
            latest = github.one(one.key)
            if latest is None or latest.updated > one.updated or not latest.is_open:
                continue  # someone touched it since the lists were read: the next run looks again
            _close(one, past[one.key], settings.label, write, now)
            closed += 1
            print(json.dumps({"component": "issue-expiry", "step": "close", "run_id": run_id, "issue": str(one.key)}), flush=True)
    return rows, closed, stopped


def _held(past: issue_ledger.History, today: date) -> bool:
    waits = next((found for comment in reversed(past.comments) if (found := issue_ledger.WAITS.search(comment.body))), None)
    until = issue_ledger.as_date(waits["until"]) if waits else None
    return bool(until and until >= today) or any(pull.is_open for pull in past.pulls)


def _close(one: Thing, past: issue_ledger.History, label: str, write: Write, now: datetime) -> None:
    age = (now - (past.reopened or one.created)).days
    text = (f"Dropped: not now. After {age} day{'' if age == 1 else 's'} nobody has this issue. Missing, and one is enough: "
            "a track that it is a sub-issue of, an assignee, an open pull request that names it, or a comment line "
            "`Waiting for: <what> until <YYYY-MM-DD>`. It stays searchable. To bring it back, reopen it and add one the "
            "same day, and say in its text when it is done.")
    path = f"/repos/{one.key.repo}/issues/{one.key.number}"
    if not any(comment.body.startswith("Dropped: not now.") for comment in past.comments[past.before_reopened:]):
        _ = write(one.repo_name, "POST", f"{path}/comments", {"body": text})
    _ = write(one.repo_name, "POST", f"{path}/labels", {"labels": [label]})
    _ = write(one.repo_name, "PATCH", path, {"state": "closed", "state_reason": "not_planned"})


def app_write(repo: str, method: str, path: str, body: Mapping[str, object]) -> object:
    """Write to one repository's issues as the GitHub App. ``repo`` has no owner."""
    token = installation_token(permissions={"issues": "write"}, repositories=[repo])
    return api_json(method, path, token, dict(body))


def measure(settings: Settings, ledger: issue_ledger.Settings, check_id: str, bucket: str, publish: bool, now: datetime,
            write: Write = app_write) -> list[Measurement]:
    token, run_id = required_env("GITHUB_TOKEN"), uuid4().hex
    repos = [cast("str", repo["full_name"]) for repo in org_repos(ledger.org, token)
             if not repo.get("archived") and cast("str", repo["name"]) not in ledger.left_out]
    github = GitHub(token)
    since = now - DAY
    with ThreadPoolExecutor(issue_ledger.READERS) as pool:
        reading = issue_ledger.read_lists(github, repos, since, ledger, pool)
        issues = [one for one in reading.things.values() if not one.is_pull]
        if not any(one.is_open and planned(one, ledger) for one in issues):
            # A renamed track repository or a parent that GitHub no longer shows: every planned issue would lose its home.
            raise ValueError("no open issue belongs to a track, so nothing can be said to be without one")
        safe = homes(reading, ledger, settings, now.date())
        homeless = [one for one in issues if one.is_open and one.key not in safe]
        rows, expired, stopped = expire(github, reading, homeless, ledger, settings, write if publish else None, now, run_id, pool)
    counts = {"open": sum(one.is_open for one in issues) - expired,
              "opened": sum(one.created >= since for one in issues),
              "closed": sum(one.closed is not None and one.closed >= since for one in issues) + expired,
              "without_home": len(rows)}
    print(json.dumps({"component": check_id, "step": "pass", "run_id": run_id, "repositories": len(repos),
                      "reads": github.reads, "expired": expired, **counts}), flush=True)
    store_rows(check_id, rows, bucket=bucket, now=now, publish=publish)
    ended = datetime.now(timezone.utc)
    return [
        Measurement(key="expired", state="attention" if stopped else "ok", value=expired,
                    detail=f"{expired} closed" + (", and more are due: it stopped at the limit" if stopped else ""),
                    observed_at=ended, max_age=MAX_AGE, final_at=now),
        *(Measurement(key=key, state="ok", detail=str(value), value=value, observed_at=ended, max_age=MAX_AGE, final_at=now)
          for key, value in counts.items())]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.issue_expiry", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    add_arguments(parser, check_id="issue-expiry")
    _ = parser.add_argument("--config", type=Path, required=True, help="the settings: see class Settings")
    _ = parser.add_argument("--ledger", type=Path, required=True, help="the settings of nousergon_lib.issue_ledger")
    args = parser.parse_args(argv)
    try:
        settings = Settings.model_validate(load_private(cast("Path", args.config)))
        ledger = issue_ledger.Settings.model_validate(load_private(cast("Path", args.ledger)))
    except Exception as exc:  # noqa: BLE001 - the message can quote a value of a private file
        parser.error(f"the settings are not valid: {config_refusal(exc, Settings, issue_ledger.Settings)}")
    check_id, bucket, publish = cast("str", args.check_id), cast("str", args.bucket), cast("bool", args.publish)
    now = datetime.now(timezone.utc)
    return run_check(check_id, lambda: measure(settings, ledger, check_id, bucket, publish, now), label="Issues without a home",
                     expected=EXPECTED, bucket=bucket, cadence_minutes=cast("int", args.cadence_minutes),
                     grace_minutes=cast("int", args.grace_minutes), publish=publish)


if __name__ == "__main__":
    raise SystemExit(main())
