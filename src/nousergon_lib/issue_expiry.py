"""Close the open issues that nobody will finish, so that every open issue is one that somebody will.

    python -m nousergon_lib.issue_expiry --config FILE --ledger FILE --bucket BUCKET --cadence-minutes N --grace-minutes N
        [--publish]

An issue has a **home** when one of these holds:

* it is a track (see :mod:`nousergon_lib.issue_ledger`);
* someone is assigned, its repository is in ``kept_repositories``, or it has one of ``kept_labels``;
* an open pull request names it;
* its milestone day has not passed more than a day ago, or its last ``Waiting for: <what> until <YYYY-MM-DD>`` comment still holds;
* it has a work queue label for its repository (``queues``), or another issue in its family has a home.
  This last rule ends for issues whose milestone day passed more than a day ago. A track keeps its own home but gives
  none to its sub-issues, so a track ends a family in :func:`root`. Families follow parents and sub-issues up to, but
  excluding, a track.

Without a home, a planned issue is due immediately after its week ends. Otherwise the family closes when the last
eligible issue has been open for ``days`` since creation or reopening. Issues by outsiders and ``ad-hoc`` issues
are never closed here. A close adds ``label`` and marks the issue "not planned". Without a ``Dropped: <why>`` line
since reopening, it also explains how to bring it back.

Each run writes ``rows.json`` for issues still without a home and for over-age ad hoc issues, with no closing day
for issues this check cannot close. ``expired`` calls for attention if more closes are due at the limit,
``unexplained`` for issues closed after their week without a reason, and ``too_old`` for ad hoc issues open longer
than ``days``, except tracks, kept repositories, current waits and ``unlimited_labels``.

After closing, a published run labels unplanned issues ad-hoc and puts begun ad hoc work on the running sprint.
``kinds`` counts issues corrected and calls for attention if the shared limit leaves more due.

It reads with ``GITHUB_TOKEN``. Without ``--publish`` it closes nothing and prints the rows. With it, it writes with the
GitHub App of :func:`nousergon_lib.github_app.installation_token`, one repository and issues only for each token. It
calls no model. The issue lists and required histories are read before the first close.

Standard considered: GitHub's own ``actions/stale``. It runs inside one repository, so every repository would need the
workflow, and it can't see a track, a parent issue or a work queue.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import cast
from urllib.error import HTTPError
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from nousergon_lib import issue_ledger
from nousergon_lib.config_refusal import config_refusal
from nousergon_lib.github_app import installation_token
from nousergon_lib.github_http import api_json
from nousergon_lib.github_repos import org_repos
from nousergon_lib.issue_ledger import AD_HOC, GitHub, History, Key, Reading, Thing
from nousergon_lib.required_env import required_env
from nousergon_lib.run_check import Measurement, add_arguments, run_check, store_rows
from nousergon_lib.yaml_strict import load_private

EXPECTED = ("expired", "open", "opened", "closed", "without_home", "unexplained", "too_old", "kinds")
DAY = timedelta(days=1)
MAX_AGE = timedelta(hours=1)

Write = Callable[[str, str, str, Mapping[str, object]], object]


class Settings(BaseModel):
    """The private file named by ``--config``. What the ledger's own file says is read from there (``--ledger``)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    days: int = Field(gt=0)
    unlimited_labels: frozenset[str] = frozenset()
    kept_labels: frozenset[str]
    kept_repositories: frozenset[str] = frozenset()
    #: By repository name: the labels with which a work queue takes an issue.
    queues: Mapping[str, frozenset[str]]
    label: str
    #: The most issues closed or corrected in one run. GitHub refuses more than about 500 comments an hour.
    most: int = Field(gt=0)


def root(things: Mapping[Key, Thing], key: Key, tracks: set[Key]) -> Key:
    """The highest issue of the family that GitHub's lists hold."""
    seen = {key}
    while key not in tracks and (one := things.get(key)) and one.parent:
        if one.parent in seen or one.parent in tracks:
            break
        key = one.parent
        seen.add(key)
    return key


def _with_family(held: set[Key], roots: Mapping[Key, Key], ended: set[Key]) -> set[Key]:
    """An issue whose week ended can give its family a home but cannot inherit one."""
    families = {roots[key] for key in held}
    return held | {key for key, family in roots.items() if key not in ended and family in families}


def homes(reading: Reading, opened: Sequence[Thing], tracks: set[Key], settings: Settings,
          today: date) -> tuple[set[Key], dict[Key, Key], set[Key]]:
    """Return the issues held by the lists, family roots and planned issues whose week has ended."""
    held: set[Key] = set()
    ended: set[Key] = set()
    for one in opened:
        due = issue_ledger.as_date(one.due)
        if one.due and (due is None or not one.milestone):
            raise ValueError("invalid dated milestone")
        if due and due + DAY < today and AD_HOC not in one.labels:
            ended.add(one.key)
        if (one.key in tracks or one.assignees or one.repo_name in settings.kept_repositories
                or one.labels & settings.kept_labels
                or (one.key not in ended and one.labels & settings.queues.get(one.repo_name, frozenset()))
                or (due and due >= today)
                or any(pull.is_open for pull in reading.naming.get(one.key, {}).values())):
            held.add(one.key)

    roots = {one.key: root(reading.things, one.key, tracks) for one in opened}
    return _with_family(held, roots, ended), roots, ended


def _row(one: Thing, due: datetime | None) -> dict[str, object]:
    return {"repo": one.key.repo, "number": one.key.number, "title": one.title, "url": one.url,
            "opened": one.created.isoformat(), "closes_on": due.date().isoformat() if due else None}


def expire(github: GitHub, roots: Mapping[Key, Key], homeless: Sequence[Thing], past: Mapping[Key, History],
           ended: set[Key], settings: Settings, write: Write | None, now: datetime,
           run_id: str) -> tuple[list[dict[str, object]], set[Key], bool, list[Key]]:
    """Close what is due, keeping rows for remaining issues and the keys of unexplained sprint closes."""
    unexplained: list[Key] = []
    held = {one.key for one in homeless
            if _waiting(past[one.key], now.date()) or any(pull.is_open for pull in past[one.key].pulls)}
    safe = _with_family(held, roots, ended)
    families: dict[Key, list[Thing]] = {}
    for one in sorted(homeless, key=lambda one: (one.created, one.key)):
        if one.key not in safe:
            families.setdefault(roots[one.key], []).append(one)
    rows: list[dict[str, object]] = []
    closed: set[Key] = set()
    stopped = False
    for family in families.values():
        due = {one.key: now if one.key in ended else (past[one.key].reopened or one.created) + DAY * settings.days
               for one in family if one.ours and AD_HOC not in one.labels}
        family_due = max(due.values(), default=now) <= now
        for one in family:
            ready = one.key in due and (one.key in ended or family_due)
            if write is None or not ready or len(closed) >= settings.most:
                stopped = stopped or (write is not None and ready)
                rows.append(_row(one, due.get(one.key)))
                continue
            latest = github.one(one.key)
            if latest is None or latest.updated > one.updated or not latest.is_open:
                continue  # someone touched it since the lists were read: the next run looks again
            supplied = _close(one, past[one.key], settings.label, write, now, one.key in ended)
            if supplied and one.key in ended:
                unexplained.append(one.key)
            closed.add(one.key)
            print(json.dumps({"component": "issue-expiry", "step": "close", "run_id": run_id, "issue": str(one.key)}), flush=True)
    return rows, closed, stopped, unexplained


def _waiting(past: History, today: date) -> bool:
    waits = next((found for comment in reversed(past.comments) if (found := issue_ledger.WAITS.search(comment.body))), None)
    until = issue_ledger.as_date(waits["until"]) if waits else None
    return bool(until and until >= today)


def _close(one: Thing, past: History, label: str, write: Write, now: datetime, week: bool) -> bool:
    """Return whether we had to supply the reason."""
    path = f"/repos/{one.key.repo}/issues/{one.key.number}"
    dropped = issue_ledger._DROPPED  # pyright: ignore[reportPrivateUsage] - use the ledger's exact comment syntax
    reasons = [comment.body for comment in past.comments[past.before_reopened:] if dropped.search(comment.body)]
    age = (now - (past.reopened or one.created)).days
    reason = (f"not finished in {one.milestone}." if week else
              f"not now. After {age} day{'' if age == 1 else 's'} nobody has this issue.")
    text = (f"Dropped: {reason} To bring it back, reopen it and put it on the next week, assign it, "
            "or add a comment line `Waiting for: <what> until <YYYY-MM-DD>`.")
    if not reasons:
        _ = write(one.repo_name, "POST", f"{path}/comments", {"body": text})
    _ = write(one.repo_name, "POST", f"{path}/labels", {"labels": [label]})
    _ = write(one.repo_name, "PATCH", path, {"state": "closed", "state_reason": "not_planned"})
    # A failed close may already have posted our comment. It is still our reason on retry.
    return all(body == text for body in reasons)


def kinds(github: GitHub, reading: Reading, opened: Sequence[Thing], tracks: set[Key], closed: set[Key],
          settings: Settings, ledger: issue_ledger.Settings, write: Write, now: datetime) -> tuple[int, bool]:
    """Correct each remaining issue at most once against the shared limit."""
    plans = f"{ledger.org}/{ledger.track_repository}".lower()
    query = "milestones?state=all&per_page=100"
    starts: dict[str, datetime] = {}
    milestones: dict[str, issue_ledger.Json] = {}
    if ledger.cycle_prefix:
        # The ledger's _milestones keeps only two plans and discards the description needed for copies.
        for plan in github.pages(f"/repos/{plans}/{query}"):
            title = cast("str", plan["title"])
            if not title.startswith(ledger.cycle_prefix):
                continue
            start = issue_ledger._starts(cast("str", plan.get("description") or ""))  # pyright: ignore[reportPrivateUsage]
            start = start or issue_ledger._time(plan.get("created_at"))  # pyright: ignore[reportPrivateUsage]
            if start is None:
                raise ValueError("missing sprint start")
            due = plan.get("due_on")
            if due is not None and (not isinstance(due, str) or issue_ledger.as_date(due[:10]) is None):
                raise ValueError("invalid sprint due date")
            starts[title] = start
            milestones[title] = plan
    running = max((title for title, start in starts.items() if start <= now), key=starts.__getitem__, default=None)
    local = {plans: milestones[running]} if running else {}
    corrected = 0
    candidates = [one for one in reading.things.values()
                  if not one.is_pull and (one.is_open or (one.completed and one.closed is not None
                      and one.closed >= now - timedelta(days=2)))]
    for one in candidates:
        if (one.key in tracks or one.key in closed or not one.ours or "sprint" in one.labels
                or one.repo_name in settings.kept_repositories):
            continue
        undated = one.milestone is None or one.due is None
        label = undated and AD_HOC not in one.labels and one.is_open
        begun = bool(one.assignees) or bool(one.labels.intersection(ledger.start_labels)) or any(
            pull.is_open for pull in reading.naming.get(one.key, {}).values())
        recent = (not one.is_open and one.completed and one.closed is not None
                  and one.closed >= now - timedelta(days=2))
        is_ad_hoc = AD_HOC in one.labels
        makes_ad_hoc = is_ad_hoc or label
        move = False
        if running and (begun or recent) and (makes_ad_hoc or recent):
            if undated or (one.milestone in starts and starts[one.milestone] < starts[running]):
                move = True
        if not label and not move:
            continue
        latest = github.one(one.key)
        if latest != one:
            continue
        if len(closed) + corrected >= settings.most:
            return corrected, True
        repo = one.key.repo
        path = f"/repos/{repo}/issues/{one.key.number}"
        if label:
            _ = write(one.repo_name, "POST", f"{path}/labels", {"labels": [AD_HOC]})
        if move and running:
            lookup = repo not in local
            if lookup:
                path_to_plans = f"/repos/{repo}/{query}"
                found = next((item for item in github.pages(path_to_plans) if item["title"] == running), None)
                if found is None:
                    plan = local[plans]
                    body = {key: plan.get(key) for key in ("title", "due_on", "description") if plan.get(key) is not None}
                    try:
                        result = write(one.repo_name, "POST", f"/repos/{repo}/milestones", body)
                    except HTTPError as exc:
                        if exc.code != 422:
                            raise
                        # Another run may have created it since the list was read.
                        found = next((item for item in github.pages(path_to_plans) if item["title"] == running), None)
                        if found is None:
                            raise
                    else:
                        found = cast("issue_ledger.Json", result[0] if isinstance(result, tuple) else result)
                local[repo] = found
            number = local[repo]["number"]
            if type(number) is not int or number <= 0:
                raise ValueError("invalid milestone number")
            # A label write or a milestone lookup may have left time for a close or reassignment.
            if label or lookup:
                latest = github.one(one.key)
                if label and latest is not None:
                    one = replace(one, updated=latest.updated, labels=one.labels | {AD_HOC})
                if latest != one:
                    corrected += int(label)
                    continue
            _ = write(one.repo_name, "PATCH", path, {"milestone": number})
        corrected += 1
    return corrected, False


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
        opened = [one for one in issues if one.is_open]
        tracks = {one.key for one in issues if issue_ledger.is_track(one, ledger)}
        if not any(one.key in tracks for one in opened):
            raise ValueError("no open issue is a track")
        today = now.date()
        safe, roots, ended = homes(reading, opened, tracks, settings, today)
        homeless = [one for one in opened if one.key not in safe]
        cutoff = now - DAY * settings.days
        candidates = [one for one in opened if AD_HOC in one.labels and one.created < cutoff and one.key not in tracks
                      and one.repo_name not in settings.kept_repositories and not one.labels & settings.unlimited_labels]

        def read(one: Thing) -> tuple[Key, History]:
            return one.key, issue_ledger.history(github.pages(
                f"/repos/{one.key.repo}/issues/{one.key.number}/timeline?per_page=100"), ledger)

        # Read every needed history before the first close, including old ad hoc issues with a home.
        past = dict(pool.map(read, homeless + [one for one in candidates if one.key in safe]))
        old = sorted((at, one.key) for one in candidates
                     if (at := past[one.key].reopened or one.created) < cutoff and not _waiting(past[one.key], today))
        rows, closed, stopped, unexplained = expire(
            github, roots, homeless, past, ended, settings, write if publish else None, now, run_id)
    expired = len(closed)
    corrected, more = kinds(github, reading, opened, tracks, closed, settings, ledger, write, now) if publish else (0, False)
    counts = {"open": len(opened) - expired,
              "opened": sum(one.created >= since for one in issues),
              "closed": sum(one.closed is not None and one.closed >= since for one in issues) + expired,
              "without_home": len(rows)}
    listed = {(row["repo"], row["number"]) for row in rows}
    rows.extend(_row(reading.things[key], None) for _, key in old if key not in listed)
    first = ", ".join(str(key) for key in unexplained[:5])
    ages = ", ".join(f"{key} ({(now - at).days} days)" for at, key in old[:5])
    print(json.dumps({"component": check_id, "step": "pass", "run_id": run_id, "repositories": len(repos),
                      "reads": github.reads, "expired": expired, **counts}), flush=True)
    store_rows(check_id, rows, bucket=bucket, now=now, publish=publish)
    observed = datetime.now(timezone.utc)
    return [
        Measurement(key="expired", state="attention" if stopped else "ok", value=expired,
                    detail=f"{expired} closed" + (", and more are due: it stopped at the limit" if stopped else ""),
                    observed_at=observed, max_age=MAX_AGE, final_at=now),
        Measurement(key="kinds", state="attention" if more else "ok", value=corrected,
                    detail=f"{corrected} corrected" + (", and more are due: it stopped at the limit" if more else ""),
                    observed_at=observed, max_age=MAX_AGE, final_at=now),
        Measurement(key="unexplained", state="attention" if unexplained else "ok", value=len(unexplained),
                    detail=f"Closed without a reason: {first}" if first else "0",
                    observed_at=observed, max_age=MAX_AGE, final_at=now),
        Measurement(key="too_old", state="attention" if old else "ok", value=len(old),
                    detail=f"{ages}. Finish it, put it on the next week, or close it with Dropped: <why>." if ages else "0",
                    observed_at=observed, max_age=MAX_AGE, final_at=now),
        *(Measurement(key=key, state="ok", detail=str(value), value=value, observed_at=observed, max_age=MAX_AGE, final_at=now)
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
