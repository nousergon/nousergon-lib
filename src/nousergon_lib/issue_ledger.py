"""Keep one ledger in Postgres of every issue on which work started, until it is done with proof or dropped with a reason.

Each run reads GitHub, works out where every started issue stands, and adds a row for each one that moved. No worker
reports to it, so a worker that stops can't lose an issue.

**What enters.** An issue with a start label, an assignee, a pull request that names it with a closing keyword or on a
``Tracker:`` line, or a claim in a work queue (``claims``) or in a tool's record in the bucket (``claim_records``). A
record enters an issue from when it was taken, whether or not the program still holds it, with no label or person
needed. An open pull request that names no open issue enters by itself. A closed sub-issue of a track (an issue of
``track_repository`` with a label ``track:<name>``) that nothing started enters with its close, so that its proof is
looked for too; one closed as not planned stays out. The authors in ``ignored_authors`` are left out. The first run
takes every open issue whose history holds such a start; an issue that closed before that run stays out.

**Where an item stands** is worked out from its whole GitHub history, so a missed event repairs itself. A run reads the
history of each item that is in progress or that something touched since the last run. The first run of each UTC day
reads every item, also the waiting ones that nothing touched:

==================  ============================================================================================
open                ``in progress`` while someone holds it and its issue or pull request changed within ``quiet_hours``;
                    otherwise ``waiting`` for a new owner. A comment line ``Waiting for: <what> until <YYYY-MM-DD>``
                    (the date may be left out) makes it wait for that, until a newer start.
closed, with proof  ``done``: a merged pull request names it with a closing keyword; or a closing comment links a
                    merged pull request that names it, or a run record (``run_records``); or a comment line
                    ``Proof: <link>`` (or ``Landed by <name>: <link>``) gives any merged pull request, as a public one
                    can't name a private issue
closed as not       ``dropped``: the reason is what whoever closed it wrote just before, as GitHub's "Close with
planned             comment" does; or a comment line ``Dropped: <why>``, then or later
closed, neither     ``waiting`` for proof
not found           ``waiting``: cannot be found, unless it was done or dropped
==================  ============================================================================================

An issue of ``track_repository`` can't be done while a sub-issue of it is open. Closing comments are those from an hour
before the close onwards. Only comments by a member of the organization or an app count. A reopened issue needs new
proof: nothing from before it was last reopened ends it again. What came first is read from GitHub's order of the
events, because its times are whole seconds. Several changes between two runs become one row,
so an item that left a state and came back to it within the hour shows no move.

**Tables.** ``nousergon.issue_move`` only grows: the database refuses updates and deletes. An item's current state is
its last row. ``nousergon.issue_pass`` has a row for each finished run, with the time that it read up to. A run writes
its moves and that row in one transaction, or nothing, so the next run reads the same span again. No row there means
that the opening balance is incomplete. The console reads the views ``issue_item``, ``issue_day`` and ``issue_pass`` in
its own schema by name and column.

**The plan.** ``rows.json``, next to the check's verdict, has one row for each track that is open or closed within
``PLAN_KEEPS``, with its counts, and one for each of its sub-issues, in the track's order, with the ledger's state of it. A sub-issue
that is not on the ledger is ``not started``; if it was closed it is ``dropped`` when GitHub says "not planned", and
else ``waiting`` for proof. Every author's track counts, also one in ``ignored_authors``. A track's ``rank`` is its place
in the ``priorities`` file; it is null for a track the file leaves out, and for every track when the file can't be read,
which also puts the books out of balance so that an unknown order never reads as no order.

**What merged.** ``merged.json``, next to it, has one row for each pull request of the organization that was merged in
the last 24 hours, newest first, as GitHub's search lists them (at most 1,000).

**The books.** The measurement ``books`` is ``attention`` and names the items when a move does not start where the last
one ended, an item disagrees with GitHub, or a claim record cannot be read or is more than an hour old. A failed
record does not change the state of an issue that only it holds. The other measurements carry the day's figures. A run
that can't read everything fails and writes nothing.

It reads ``GITHUB_TOKEN`` (read access to issues, pull requests and metadata) and, with ``--publish``,
``DATABASE_URL``. Without ``--publish`` it reads GitHub as a first run would and only prints the counts and the tables. It calls
no model and writes nothing on GitHub. Needs the ``[postgres]`` extra.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import urllib.error
import urllib.parse
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, Protocol, cast
from uuid import uuid4

import boto3  # pyright: ignore[reportMissingTypeStubs]  # boto3 ships no inline types.
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError, field_validator

from nousergon_lib.github_http import api_json, api_request, safe_urlopen
from nousergon_lib.github_repos import org_repos
from nousergon_lib.pg_schema import create_schema
from nousergon_lib.required_env import required_env
from nousergon_lib.run_check import Measurement, add_arguments, run_check, store_rows
from nousergon_lib.yaml_strict import load_private

if TYPE_CHECKING:
    from psycopg2.extensions import connection as Connection  # noqa: N812
    from psycopg2.extensions import cursor as Cursor  # noqa: N812

IN_PROGRESS, WAITING, DONE, DROPPED = "in progress", "waiting", "done", "dropped"
ENDED = frozenset({DONE, DROPPED})
NEW_OWNER, PROOF, SUB_ISSUES, MISSING = "a new owner", "proof", "its open sub-issues", "cannot be found"
#: An item that waits for one of these is closed on GitHub, or not there.
NOT_OPEN = frozenset({PROOF, SUB_ISSUES, MISSING})
EXPECTED = ("books", "started", "in_progress", "waiting", "done", "dropped", "oldest_open_days", "proven_percent")
MAX_AGE = timedelta(hours=1)
#: Read again on the next run: GitHub's lists can lag its events.
OVERLAP = timedelta(minutes=10)
#: A closing comment may come just before the close.
BEFORE_CLOSE = timedelta(hours=1)
#: The comment with which someone closes an item comes at most this long before the close.
WITH_CLOSE = timedelta(minutes=5)
TRACK_LABEL = "track:"
#: A closed track stays on the plan this long.
PLAN_KEEPS = timedelta(days=7)
#: GitHub allows 900 reads a minute; four at a time stay below it.
READERS = 4
#: Items named in the verdict; the log has all of them.
NAMED = 10
MEMBERS = frozenset({"OWNER", "MEMBER"})

DDL = create_schema("nousergon") + """;
CREATE TABLE IF NOT EXISTS nousergon.issue_move (
  -- GitHub's permanent id of the issue or pull request.
  item       text        NOT NULL,
  seq        integer     NOT NULL,
  repo       text        NOT NULL,
  number     integer     NOT NULL,
  kind       text        NOT NULL CHECK (kind IN ('issue', 'pull request')),
  -- The issue of the track repository that this one is a sub-issue of, as repo#number.
  track      text,
  from_state text        NOT NULL,
  to_state   text        NOT NULL CHECK (to_state IN ('in progress', 'waiting', 'done', 'dropped')),
  waits_for  text        CHECK ((waits_for IS NOT NULL) = (to_state = 'waiting')),
  owner      text,
  until      date,
  evidence   text,
  -- The pull requests that name it, as repo#number: GitHub's timeline shows only those that name it GitHub's way.
  pulls      text[]      NOT NULL,
  at         timestamptz NOT NULL,
  event_id   text        NOT NULL,
  run_id     text        NOT NULL,
  PRIMARY KEY (item, seq)
);
CREATE TABLE IF NOT EXISTS nousergon.issue_pass (
  run_id      text        PRIMARY KEY,
  read_to     timestamptz NOT NULL,
  finished_at timestamptz NOT NULL DEFAULT now()
);
CREATE OR REPLACE FUNCTION nousergon.refuse_change() RETURNS trigger LANGUAGE plpgsql AS
  $$ BEGIN RAISE EXCEPTION 'rows of % are only added', TG_TABLE_NAME; END $$;
CREATE OR REPLACE TRIGGER only_added BEFORE UPDATE OR DELETE OR TRUNCATE ON nousergon.issue_move
  FOR EACH STATEMENT EXECUTE FUNCTION nousergon.refuse_change();
CREATE OR REPLACE TRIGGER only_added BEFORE UPDATE OR DELETE OR TRUNCATE ON nousergon.issue_pass
  FOR EACH STATEMENT EXECUTE FUNCTION nousergon.refuse_change()"""
#: The console reads these by name and column, so renaming one breaks it. They live in its schema, which its read-only
#: role can read; a view runs with its owner's rights, so that role needs no grant on nousergon.
VIEWS = """CREATE OR REPLACE VIEW {schema}.issue_item AS
SELECT DISTINCT ON (m.item) m.item, m.kind,
  m.repo, m.number, 'https://github.com/' || m.repo || '/issues/' || m.number AS url, m.track, m.to_state AS state,
  m.waits_for, m.owner, m.until, coalesce(m.until < current_date, false) AS overdue, m.evidence,
  s.at AS started_at, m.at AS moved_at, floor(extract(epoch FROM now() - s.at) / 86400)::integer AS age_days
FROM nousergon.issue_move m JOIN nousergon.issue_move s ON s.item = m.item AND s.seq = 1
ORDER BY m.item, m.seq DESC;
CREATE OR REPLACE VIEW {schema}.issue_day AS
SELECT (at AT TIME ZONE 'UTC')::date AS day, repo, coalesce(track, '') AS track,
  count(*) FILTER (WHERE seq = 1) AS started,
  count(*) FILTER (WHERE to_state = 'done' AND from_state <> 'done') AS done,
  count(*) FILTER (WHERE to_state = 'dropped' AND from_state <> 'dropped') AS dropped
FROM nousergon.issue_move GROUP BY 1, 2, 3;
CREATE OR REPLACE VIEW {schema}.issue_pass AS SELECT run_id, read_to, finished_at FROM nousergon.issue_pass"""
CURRENT = """SELECT DISTINCT ON (item) item, seq, repo, number, kind, track, to_state, waits_for, owner, until, evidence,
  pulls, at, min(at) FILTER (WHERE seq = 1) OVER (PARTITION BY item) AS started
FROM nousergon.issue_move ORDER BY item, seq DESC"""
INSERT = """INSERT INTO nousergon.issue_move
  (item, seq, repo, number, kind, track, from_state, to_state, waits_for, owner, until, evidence, pulls, at, event_id,
   run_id)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""
#: Items whose rows do not form one chain from the pool.
BROKEN = """SELECT DISTINCT item FROM (
  SELECT item, seq, from_state, lag(seq, 1, 0) OVER w AS before, lag(to_state, 1, 'pool') OVER w AS ended
  FROM nousergon.issue_move WINDOW w AS (PARTITION BY item ORDER BY seq)) m
WHERE seq <> before + 1 OR from_state <> ended"""


class ClaimRecord(BaseModel):
    """One record in the bucket of issues that a program has taken."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    #: The name to show as the holder.
    owner: str = Field(min_length=1, validation_alias=AliasChoices("owner", "name"))
    #: Its key in the check's bucket.
    key: str = Field(min_length=1)


class Settings(BaseModel):
    """The private file named by ``--config``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    org: str
    #: Repository names that are not read, each with the reason. Archived ones are left out by themselves.
    left_out: Mapping[str, str] = Field(default_factory=dict)
    #: Labels that start an issue. Only those under ``holding_labels`` also say that someone works on it.
    start_labels: tuple[str, ...]
    holding_labels: tuple[str, ...]
    ignored_authors: tuple[str, ...] = ()
    #: Patterns of a link to a run record.
    run_records: tuple[re.Pattern[str], ...] = ()
    track_repository: str
    #: The file in the track repository that ranks the tracks, one ``<rank>. #<track> ...`` line each. A track it
    #: leaves out has no rank.
    priorities: str | None = None
    quiet_hours: int = Field(gt=0)
    #: A track with more open items than this has to choose. It is shown, and stops nothing.
    track_items: int = Field(default=15, gt=0)
    #: Queries for the claims in work queues of the same database. Each gives repo (owner/name), number, owner, since.
    claims: tuple[str, ...] = ()
    #: Records in the check's bucket of issues that a program has taken, each with the owner to show and its key.
    claim_records: tuple[ClaimRecord, ...] = ()

    @field_validator("claim_records", mode="before")
    @classmethod
    def _claim_records(cls, value: object) -> object:
        if value is None:
            return ()
        if isinstance(value, Mapping):
            return [{"owner": owner, "key": key} for owner, key in value.items()]
        return value


class Key(NamedTuple):
    repo: str
    number: int

    def __str__(self) -> str:
        return f"{self.repo.partition('/')[2]}#{self.number}"


Json = Mapping[str, object]


def _json(value: object) -> Json:
    return cast("Json", value) if isinstance(value, dict) else {}


def _time(value: object) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else None


def as_date(text: str | None) -> date | None:
    try:
        return date.fromisoformat(text or "")
    except ValueError:  # none given, or one that a person mistyped
        return None


def _login(value: object) -> str | None:
    return cast("str | None", _json(value).get("login"))


_REFERENCE = (r"(?:https://github\.com/(?P<url>[\w.-]+/[\w.-]+)/(?:issues|pull)/(?P<url_n>\d+)"
              r"|(?P<full>(?:[\w.-]+/)?[\w.-]+)?#(?P<full_n>\d+)|(?P<short>[\w.-]+)-I(?P<short_n>\d+))\b")
_ANY = re.compile(_REFERENCE)
_CLOSES = re.compile(r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?):?\s+" + _REFERENCE, re.IGNORECASE)
_TRACKER = re.compile(r"^[^\w\n]*Tracker[^\w\n:]*:(.*)$", re.IGNORECASE | re.MULTILINE)
_FINISH = re.compile(r"^[^\w\n]*(?:Done when|Finish line|Acceptance)\b", re.IGNORECASE | re.MULTILINE)
_PULL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)\b")
WAITS = re.compile(r"^[ \t]*Waiting for:[ \t]*(?P<what>.*?\S)(?:[ \t]+until[ \t]+(?P<until>\d{4}-\d\d-\d\d)\.?)?[ \t\r]*$",
                    re.IGNORECASE | re.MULTILINE)
#: The proof that whoever closed the item gives in words. A public pull request can't name a private issue.
_PROOF = re.compile(r"^[^\w\n]*(?:Proof|Landed by \w+)[^\w\n]*:[^\w\n]*" + _PULL.pattern, re.IGNORECASE | re.MULTILINE)
_DROPPED = re.compile(r"^[ \t]*Dropped:[ \t]*\S", re.IGNORECASE | re.MULTILINE)


def _keys(matches: Iterable[re.Match[str]], repo: str) -> frozenset[Key]:
    """The issues that the matches name: ``#1`` is one of ``repo``, ``name#1`` and ``name-I1`` are of its owner."""
    found: set[Key] = set()
    for match in matches:
        name = match["url"] or match["full"] or match["short"] or repo
        if "/" not in name:
            name = f"{repo.partition('/')[0]}/{name}"
        found.add(Key(name.lower(), int(match["url_n"] or match["full_n"] or match["short_n"])))
    return frozenset(found)


@dataclass(frozen=True)
class Thing:
    """An issue or a pull request, as GitHub's lists describe it."""

    id: str
    key: Key
    url: str
    title: str
    milestone: str | None
    #: The day that its milestone is due, as YYYY-MM-DD.
    due: str | None
    is_pull: bool
    is_open: bool
    not_planned: bool
    author: str
    #: Whether a member of the organization or an app wrote it, and whether an app or a bot did.
    ours: bool
    automatic: bool
    created: datetime
    updated: datetime
    closed: datetime | None
    closed_by: str | None
    merged: bool
    labels: frozenset[str]
    assignees: tuple[str, ...]
    parent: Key | None
    #: How many sub-issues it has, and whether one is open.
    sub_issues: int
    open_sub_issues: bool
    #: For a pull request: the issues it names with a closing keyword, and those plus the ones on its Tracker line.
    closes: frozenset[Key]
    names: frozenset[Key]
    #: Whether its text says when it is done.
    finish_line: bool

    @property
    def kind(self) -> str:
        return "pull request" if self.is_pull else "issue"

    @property
    def repo_name(self) -> str:
        return self.key.repo.partition("/")[2]


def thing(payload: Json) -> Thing:
    repo = cast("str", payload["repository_url"]).partition("/repos/")[2].lower()
    pull = payload.get("pull_request")
    body = cast("str | None", payload.get("body")) or ""
    tracker = "\n".join(cast("list[str]", _TRACKER.findall(body)))
    closes = _keys(_CLOSES.finditer(body if pull else ""), repo)
    tracked = _keys(_ANY.finditer(tracker if pull else ""), repo)
    children = _json(payload.get("sub_issues_summary"))
    total, completed = cast("int", children.get("total", 0)), cast("int", children.get("completed", 0))
    milestone = _json(payload.get("milestone"))
    bot = _json(payload.get("user")).get("type") == "Bot"
    parent = re.search(r"/repos/([^/]+/[^/]+)/issues/(\d+)$", cast("str | None", payload.get("parent_issue_url")) or "")
    created = cast("datetime", _time(payload["created_at"]))
    return Thing(
        id=cast("str", payload["node_id"]), key=Key(repo, cast("int", payload["number"])),
        url=cast("str", payload["html_url"]), title=cast("str", payload["title"]),
        milestone=cast("str | None", milestone.get("title")),
        due=(cast("str | None", milestone.get("due_on")) or "")[:10] or None,
        is_pull=bool(pull), is_open=payload["state"] == "open",
        not_planned=payload.get("state_reason") in ("not_planned", "duplicate"), author=_login(payload.get("user")) or "",
        ours=bot or payload.get("author_association") in MEMBERS,
        automatic=bot or bool(payload.get("performed_via_github_app")),
        created=created, updated=_time(payload["updated_at"]) or created, closed=_time(payload.get("closed_at")),
        closed_by=_login(payload.get("closed_by")), merged=bool(_json(pull).get("merged_at")),
        labels=frozenset(cast("str", _json(label)["name"]) for label in cast("list[object]", payload.get("labels", []))),
        assignees=tuple(login for one in cast("list[object]", payload.get("assignees") or []) if (login := _login(one))),
        parent=Key(parent[1].lower(), int(parent[2])) if parent else None,
        sub_issues=total, open_sub_issues=total > completed, closes=closes, names=closes | tracked,
        finish_line=bool(_FINISH.search(body)))


@dataclass(frozen=True)
class Comment:
    id: str
    at: datetime
    who: str | None
    url: str
    body: str


@dataclass(frozen=True)
class Event:
    """A start, or the end of what one started: ``who`` holds the item from ``at`` on."""

    id: str
    at: datetime
    who: str | None
    evidence: str | None = None


@dataclass(frozen=True)
class History:
    """What an item's timeline says that its list entry does not."""

    starts: tuple[Event, ...]
    #: Labels, assignees and closes that ended.
    others: tuple[Event, ...]
    #: Comments by a member or an app, oldest first.
    comments: tuple[Comment, ...]
    pulls: tuple[Thing, ...]
    reopened: datetime | None
    #: How many of the comments came before it was last reopened, and before it was last closed.
    before_reopened: int
    before_closed: int


def history(events: Iterable[Json], settings: Settings) -> History:
    starts: list[Event] = []
    others: list[Event] = []
    comments: list[Comment] = []
    pulls: list[Thing] = []
    reopened: datetime | None = None
    before_reopened = before_closed = 0
    for event in events:
        kind, at = event.get("event"), _time(event.get("created_at"))
        if kind == "cross-referenced":
            source = _json(_json(event.get("source")).get("issue"))
            if source.get("pull_request"):
                pulls.append(thing(source))
        elif at is None:
            continue
        elif kind == "commented":
            if event.get("author_association") in MEMBERS or _json(event.get("user")).get("type") == "Bot":
                comments.append(Comment(str(event["id"]), at, _login(event.get("user")), cast("str", event["html_url"]),
                                        cast("str | None", event.get("body")) or ""))
        elif kind == "assigned" or (kind == "labeled" and _json(event.get("label")).get("name") in settings.start_labels):
            who = _login(event.get("assignee")) if kind == "assigned" else _login(event.get("actor"))
            starts.append(Event(str(event["id"]), at, who))
        elif kind in ("unassigned", "unlabeled", "closed", "reopened"):
            others.append(Event(str(event["id"]), at, _login(event.get("actor"))))
            if kind == "reopened":
                reopened, before_reopened = at, len(comments)
            elif kind == "closed":
                before_closed = len(comments)
    return History(tuple(starts), tuple(others), tuple(comments), tuple(pulls), reopened, before_reopened, before_closed)


@dataclass(frozen=True)
class Claim:
    key: Key
    owner: str
    since: datetime
    #: When the program let it go, or ``None`` while it still holds it.
    ended: datetime | None = None


@dataclass(frozen=True)
class Stand:
    """Where an item is, and the event that brought it there."""

    state: str
    at: datetime
    event_id: str
    waits_for: str | None = None
    owner: str | None = None
    until: date | None = None
    evidence: str | None = None


def _claims(claim: Claim | Sequence[Claim] | None) -> list[Claim]:
    if claim is None:
        return []
    return [claim] if isinstance(claim, Claim) else list(claim)


def starts(item: Thing, past: History, pulls: Sequence[Thing], claim: Claim | Sequence[Claim] | None,
           settings: Settings, started: datetime | None) -> list[Event]:
    """Every start in the item's history, oldest first, with the one that put it on the ledger: a claim leaves no trace."""
    found = [*past.starts, *(Event(f"{pull.id}:opened", pull.created, pull.author, pull.url) for pull in pulls)]
    if item.is_pull:
        found.append(Event(f"{item.id}:opened", item.created, item.author, item.url))
    if started:
        found.append(Event("ledger", started, None))
    found += [Event(f"claim:{one.owner}@{one.since.isoformat()}", one.since, one.owner) for one in _claims(claim)]
    if not found and (item.assignees or item.labels & set(settings.start_labels)):
        found.append(Event(f"{item.id}:created", item.created, next(iter(item.assignees), item.author)))
    return sorted(found, key=lambda event: (event.at, event.id))


def is_track(item: Thing, settings: Settings) -> bool:
    return (item.repo_name == settings.track_repository and not item.is_pull
            and any(label.startswith(TRACK_LABEL) for label in item.labels))


def _proofs(past: History) -> list[Key]:
    """The pull requests that a ``Proof:`` line since the item was last reopened gives, oldest first."""
    return [Key(m[1].lower(), int(m[2])) for comment in past.comments[past.before_reopened:]
            for m in _PROOF.finditer(comment.body)]


def _closed(item: Thing, past: History, pulls: Sequence[Thing], proof: Thing | None, settings: Settings) -> Stand:
    at = cast("datetime", item.closed)
    event_id = past.others[-1].id if past.others else f"{item.id}:closed"
    if item.repo_name == settings.track_repository and item.open_sub_issues:
        return Stand(WAITING, at, event_id, SUB_ISSUES, item.closed_by)
    words = [comment for comment in past.comments[past.before_reopened:] if comment.at >= at - BEFORE_CLOSE]
    linked = {Key(m[1].lower(), int(m[2])) for comment in words for m in _PULL.finditer(comment.body)}
    if item.is_pull and item.merged:
        return Stand(DONE, at, event_id, owner=item.author, evidence=item.url)
    for pull in pulls:
        news = past.reopened is None or (pull.closed is not None and pull.closed > past.reopened)
        if pull.merged and ((news and item.key in pull.closes) or pull.key in linked):
            return Stand(DONE, at, event_id, owner=pull.author, evidence=pull.url)
    if proof and not item.not_planned:
        return Stand(DONE, at, event_id, owner=proof.author, evidence=proof.url)
    for comment in words:
        for pattern in settings.run_records:
            if record := pattern.search(comment.body):
                return Stand(DONE, at, event_id, owner=item.closed_by, evidence=record[0])
    if item.not_planned or item.is_pull:
        given = [comment for comment in words if _DROPPED.search(comment.body)] or [
            comment for comment in past.comments[past.before_reopened:past.before_closed]
            if comment.who == item.closed_by and comment.at >= at - WITH_CLOSE]
        if given:
            return Stand(DROPPED, at, event_id, owner=item.closed_by, evidence=given[-1].url)
    return Stand(WAITING, at, event_id, PROOF, item.closed_by)


def stand(item: Thing, past: History, pulls: Sequence[Thing], claim: Claim | Sequence[Claim] | None,
          begun: Sequence[Event], proof: Thing | None, settings: Settings, now: datetime) -> Stand:
    """Where an item is now. ``pulls`` are the pull requests that name it, ``proof`` the merged one that a
    ``Proof:`` line gives, ``begun`` its starts: at least one."""
    if not item.is_open:
        return _closed(item, past, pulls, proof, settings)
    claims = _claims(claim)
    active_claim = max((one for one in claims if one.ended is None), key=lambda one: (one.since, one.owner), default=None)
    live = [pull for pull in pulls if pull.is_open]
    holder = (active_claim.owner if active_claim else None) or next(iter(item.assignees), None) or (
        live[-1].author if live else None)
    held = item.is_pull or holder is not None or bool(item.labels & set(settings.holding_labels))
    holder = holder or (next((start.who for start in reversed(begun) if start.who), None) if held else None)
    for comment in reversed(past.comments):
        if waits := WAITS.search(comment.body):
            if comment.at > begun[-1].at:
                return Stand(WAITING, comment.at, comment.id, waits["what"], holder,
                             as_date(waits["until"]), comment.url)
            break
    if not held:
        ends = [*begun, *past.others, *(Event(f"{pull.id}:closed", pull.closed, None) for pull in pulls if pull.closed),
                *(Event(f"claim:{one.owner}@{one.since.isoformat()}:ended", one.ended, one.owner)
                  for one in claims if one.ended)]
        last = max(ends, key=lambda event: event.at)
        return Stand(WAITING, last.at, last.id, NEW_OWNER)
    active = max(item.updated, *(pull.updated for pull in live), active_claim.since if active_claim else item.updated)
    quiet_at = active + timedelta(hours=settings.quiet_hours)
    if now >= quiet_at:
        return Stand(WAITING, quiet_at, f"quiet@{active.isoformat()}", NEW_OWNER)
    return Stand(IN_PROGRESS, begun[-1].at, begun[-1].id, owner=holder,
                 evidence=live[-1].url if live else item.url if item.is_pull else None)


@dataclass(frozen=True)
class Row:
    """An item's last row."""

    item: str
    seq: int
    key: Key
    kind: str
    track: str | None
    state: str
    waits_for: str | None
    owner: str | None
    until: date | None
    evidence: str | None
    pulls: tuple[str, ...]
    at: datetime
    #: When its first row says that it started.
    started: datetime

    def place(self) -> tuple[object, ...]:
        return self.key, self.track, self.state, self.waits_for, self.owner, self.until, self.evidence, self.pulls


@dataclass(frozen=True)
class Move:
    row: Row
    from_state: str
    event_id: str


def moves(before: Row | None, item_id: str, key: Key, kind: str, track: str | None, pulls: tuple[str, ...], first: Event,
          to: Stand) -> list[Move]:
    """The rows that take an item from its last one to where it stands: none, one, or two for a new item that moved on."""
    made: list[Move] = []
    if before is None:
        before = Row(item_id, 1, key, kind, track, IN_PROGRESS, None, first.who, None, first.evidence, pulls, first.at,
                     first.at)
        made.append(Move(before, "pool", first.id))
        if to.state == IN_PROGRESS:
            return [Move(replace(before, owner=to.owner, evidence=to.evidence), "pool", first.id)]
    after = Row(item_id, before.seq + 1, key, kind, track, to.state, to.waits_for, to.owner, to.until, to.evidence,
                pulls, max(before.at, to.at), before.started)
    if after.place() != before.place():
        made.append(Move(after, before.state, to.event_id))
    return made


class GitHub:
    """The reads of one run. Any failure but a missing issue raises, which ends the run before it writes."""

    def __init__(self, token: str, read: Callable[[str], tuple[object, str]] | None = None) -> None:
        self._read: Callable[[str], tuple[object, str]] = read or (lambda path: api_json("GET", path, token))
        self._token: str = token
        self.reads: int = 0

    def pages(self, path: str) -> Iterator[Json]:
        while path:
            page, link = self._read(path)
            self.reads += 1
            if isinstance(page, dict):  # a search, and all of it
                found = cast("Json", page)
                page = found.get("items") if found.get("incomplete_results") is False else None
            if not isinstance(page, list):
                raise TypeError("GitHub answered a list request with something else")
            yield from cast("list[Json]", page)
            following = re.search(r'<([^>]+)>; rel="next"', link)
            path = following[1] if following else ""

    def one(self, key: Key) -> Thing | None:
        """The issue or pull request, where it is now, or ``None`` when GitHub does not show it."""
        self.reads += 1
        try:
            with safe_urlopen(api_request("GET", f"/repos/{key.repo}/issues/{key.number}", self._token),
                              absent_ok=True) as answer:
                return thing(cast("Json", json.loads(answer.read())))
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 410):
                return None
            raise

    def text(self, path: str) -> str | None:
        """A file's text, or ``None`` when the token may not read it or it is not there."""
        self.reads += 1
        try:
            found, _ = self._read(path)
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 404):
                return None
            raise
        return base64.b64decode(cast("str", _json(found)["content"])).decode()


_RANK = re.compile(r"^(\d+)\.\s+#(\d+)\b", re.MULTILINE)


def read_ranks(github: GitHub, settings: Settings) -> dict[int, int] | None:
    """Each listed track's rank by its issue number, ``{}`` with no file named, ``None`` when the file can't be read."""
    if not settings.priorities:
        return {}
    text = github.text(f"/repos/{settings.org}/{settings.track_repository}/contents/{urllib.parse.quote(settings.priorities)}")
    if text is None:
        return None
    ranks: dict[int, int] = {}
    for found in _RANK.finditer(text):
        _ = ranks.setdefault(int(found[2]), int(found[1]))  # a track listed twice keeps its higher place
    return ranks


@dataclass
class Reading:
    """What one run read: every open issue and pull request, every changed one, and the others it needed."""

    things: dict[Key, Thing]
    ids: dict[str, Thing]
    #: Pull requests by the issues they name.
    naming: dict[Key, dict[str, Thing]]

    def add(self, found: Thing) -> None:
        known = self.things.get(found.key)
        if known and known.updated > found.updated:
            return
        self.things[found.key] = self.ids[found.id] = found
        if found.is_pull:
            for key in found.names:
                self.naming.setdefault(key, {})[found.id] = found


def read_lists(github: GitHub, repos: Sequence[str], since: datetime | None, settings: Settings,
               pool: ThreadPoolExecutor) -> Reading:
    """Every open issue and pull request, and every one that changed since ``since``: all of them on the first run."""
    # Newest first, so that an issue that changes while the pages are read is seen twice, never skipped.
    paths = [f"/repos/{repo}/issues?state=all&sort=updated&direction=desc&per_page=100"
             + (f"&since={since.strftime('%Y-%m-%dT%H:%M:%SZ')}" if since else "") for repo in repos]
    if since:
        paths += [f"/repos/{repo}/issues?state=open&sort=created&direction=desc&per_page=100" for repo in repos]
    reading = Reading({}, {}, {})

    def read(path: str) -> list[Thing]:
        # The first run reads every item there ever was, and needs only the open ones and the pull requests' names.
        return [one for one in map(thing, github.pages(path)) if since or one.is_open or one.names]

    for found in pool.map(read, paths):
        for one in found:
            if one.author not in settings.ignored_authors:
                reading.add(one)
    return reading


def _track(item: Thing, settings: Settings) -> str | None:
    if item.repo_name == settings.track_repository and item.sub_issues:
        return str(item.key)
    if item.parent and item.parent.repo.partition("/")[2] == settings.track_repository:
        return str(item.parent)
    return None


def work_out(github: GitHub, repos: Sequence[str], rows: Mapping[str, Row], since: datetime | None,
             opened: datetime, claims: Iterable[Claim], settings: Settings, now: datetime,
             pool: ThreadPoolExecutor, frozen: Iterable[Key] = ()) -> tuple[Reading, list[Move]]:
    """Read GitHub and give the moves that bring ``rows`` up to date. ``opened`` is when the first run read."""
    reading = read_lists(github, repos, since, settings, pool)
    by_key: dict[Key, list[Claim]] = {}
    for claim in claims:
        by_key.setdefault(claim.key, []).append(claim)
    claimed = set(by_key)
    frozen_keys = set(frozen)
    covered = {repo.lower() for repo in repos}

    def fetch(keys: Iterable[Key]) -> dict[Key, Thing | None]:
        wanted = sorted(set(keys))
        found = dict(zip(wanted, pool.map(github.one, wanted), strict=True))
        for one in found.values():
            if one and one.author not in settings.ignored_authors:
                reading.add(one)
        return found

    # GitHub counts every request against one hourly limit, which this shares with others.
    daily = since is None or (since + OVERLAP).date() != now.date()

    def untouched(row: Row, one: Thing | None) -> bool:
        """Whether a waiting item can only stand where it stood: it, its pull requests and its claim are as they were."""
        if daily or since is None or row.state != WAITING or row.waits_for == SUB_ISSUES or row.key in claimed or any(
                pull.updated >= since for pull in reading.naming.get(row.key, {}).values()):
            return False
        closed = row.waits_for in NOT_OPEN
        if one is None:  # in no list, as expected of one that was closed or gone before the last run
            return closed
        return (one.updated < since and one.is_open is not closed
                and (one.id, one.key, _track(one, settings)) == (row.item, row.key, row.track))

    settled = {row.item for row in rows.values()
               if untouched(row, reading.ids.get(row.item) or reading.things.get(row.key))}
    # Items on the ledger, found by id, by place, or by asking GitHub, which follows a move to another repository.
    homeless = {row.item: row.key for row in rows.values()
                if row.state not in ENDED and row.item not in reading.ids and row.item not in settled}
    asked = fetch(homeless.values())
    items: dict[str, Thing | None] = {}
    for row in rows.values():
        if row.item in reading.ids:
            items[row.item] = reading.ids[row.item]
        elif row.item in homeless:
            items[row.item] = asked[row.key]
        elif row.key in reading.things:
            items[row.item] = reading.things[row.key]
    taken = {one.key for one in items.values() if one}


    def ours(key: Key) -> bool:
        """Also in a repository that is no longer read, such as one archived since: its pull requests stay proof."""
        return key.repo.startswith(f"{settings.org.lower()}/")

    def recent(one: Thing) -> bool:
        return one.is_open or (one.closed is not None and one.closed > opened)

    pulls = [one for one in reading.things.values() if one.is_pull and recent(one)]
    # Issues that these pull requests and the claims name, but the lists do not hold.
    _ = fetch(key for key in [*(key for pull in pulls for key in pull.names), *claimed]
              if key not in reading.things and key.repo in covered)

    def alone(pull: Thing) -> bool:
        """Whether no issue stands for this pull request."""
        named = [found for key in pull.names if (found := reading.things.get(key)) and not found.is_pull]
        return not any(one.is_open for one in named) if pull.is_open else not named

    for one in reading.things.values():
        # An issue that an earlier run saw without a start has one now only if it changed, or something names it, or
        # the settings changed.
        news = (since is None or one.updated >= since or one.key in reading.naming or one.key in claimed
                or one.assignees or one.labels & set(settings.start_labels))
        if one.key not in taken and recent(one) and (alone(one) if one.is_pull else news):
            items[one.id] = one

    def look(item_id: str) -> list[Move]:
        row, item = rows.get(item_id), items[item_id]
        if item is None:
            row = rows[item_id]
            gone = Stand(WAITING, now, f"missing@{now.isoformat()}", MISSING)
            return moves(row, item_id, row.key, row.kind, row.track, row.pulls, Event("", row.at, None), gone)
        item_claims = by_key.get(item.key, [])
        past = history(github.pages(f"/repos/{item.key.repo}/issues/{item.key.number}/timeline?per_page=100"), settings)
        naming = {pull.key: pull for pull in past.pulls if item.key in pull.names}
        naming.update({pull.key: pull for pull in reading.naming.get(item.key, {}).values()})
        # The timeline misses a pull request that names the issue another way: one that an earlier run saw, and one
        # that a worker links when it closes the issue by hand.
        others = {Key(m[1].lower(), int(m[2])) for comment in past.comments for m in _PULL.finditer(comment.body)}
        if row:
            others |= {Key(f"{settings.org.lower()}/{name}", int(number)) for name, number in (one.split("#") for one in row.pulls)}
        for key in others - set(naming):
            if ours(key) and (found := reading.things.get(key) or github.one(key)) and item.key in found.names:
                naming[key] = found
        # Kept apart from the pull requests that name the item: a proof doesn't start it.
        proof = next((found for key in (_proofs(past) if item.closed and not item.is_pull else ()) if ours(key)
                      and (found := reading.things.get(key) or github.one(key)) and found.merged), None)
        named = sorted((pull for pull in naming.values() if pull.author not in settings.ignored_authors
                        and ours(pull.key)), key=lambda pull: pull.created)
        claim = item_claims
        begun = starts(item, past, named, claim, settings, row.started if row else None)
        if not begun and item.closed and not item.not_planned and item.parent and _track(item, settings):
            track = reading.things.get(item.parent) or github.one(item.parent)
            if track and is_track(track, settings):
                begun = [Event(f"{item.id}:closed", item.closed, item.closed_by)]
        if not begun:
            return []
        if item.is_pull and item.is_open and not alone(item):
            issue = next(reading.things[key] for key in sorted(item.names) if key in reading.things)
            to = Stand(DROPPED, now, f"{issue.id}:named", owner=item.author, evidence=issue.url)
        else:
            to = stand(item, past, named, claim, begun, proof, settings, now)
        other_held = bool(item.assignees or item.labels & set(settings.holding_labels)
                          or any(one.ended is None for one in item_claims)
                          or any(pull.is_open for pull in naming.values()))
        if (item.key in frozen_keys and row is not None and row.state == IN_PROGRESS and not other_held
                and to.state == WAITING and to.waits_for == NEW_OWNER):
            return []
        return moves(row, item_id, item.key, item.kind, _track(item, settings),
                     tuple(sorted(str(pull.key) for pull in named)), begun[0], to)

    return reading, [move for made in pool.map(look, [item for item in items if item not in settled]) for move in made]


def read_tracks(github: GitHub, settings: Settings, now: datetime,
                pool: ThreadPoolExecutor) -> list[tuple[Thing, list[Thing]]]:
    """The tracks of the plan, each with its sub-issues in their order.

    It reads the track repository itself: the run's lists leave out authors and repositories that the plan must show.
    """
    since = now - PLAN_KEEPS
    path = f"/repos/{settings.org}/{settings.track_repository}/issues?sort=updated&direction=desc&per_page=100&state="
    found = {one.key: one for query in ("open", f"closed&since={since.strftime('%Y-%m-%dT%H:%M:%SZ')}")
             for one in map(thing, github.pages(path + query))
             if is_track(one, settings) and (one.closed is None or one.closed >= since)}
    tracks = [found[key] for key in sorted(found)]

    def children(track: Thing) -> list[Thing]:
        items = [thing(one) for one in github.pages(
            f"/repos/{track.key.repo}/issues/{track.key.number}/sub_issues?per_page=100")]
        if len(items) < track.sub_issues:  # GitHub leaves out what the token may not see
            raise ValueError(f"{track.key} has {track.sub_issues} sub-issues and {len(items)} can be read")
        return items

    return list(zip(tracks, pool.map(children, tracks), strict=True))


def merged(github: GitHub, settings: Settings, now: datetime) -> list[dict[str, object]]:
    """Every pull request merged in the 24 hours before ``now``, newest first."""
    since = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = urllib.parse.quote(f"org:{settings.org} is:pr merged:>={since}")
    rows: dict[str, dict[str, object]] = {}
    for item in github.pages(f"/search/issues?q={query}&sort=created&per_page=100"):
        one = thing(item)
        rows[one.url] = {"repo": one.key.repo, "number": one.key.number, "title": one.title, "url": one.url,
                         "author": one.author, "merged_at": _json(item["pull_request"])["merged_at"]}
    return sorted(rows.values(), key=lambda row: str(row["merged_at"]), reverse=True)


def _counts(items: Sequence[Thing], rows: Mapping[str, Row], now: datetime) -> dict[str, int]:
    """A track's open items, those opened and closed in the last seven days, those past the date they wait for, and
    the open ones whose text says no finish line."""
    week = now - timedelta(days=7)
    alive = [item for item in items if item.is_open]
    places = {row.key: row for row in rows.values()}
    return {"open": len(alive), "opened_7d": sum(item.created >= week for item in items),
            "closed_7d": sum(item.closed is not None and item.closed >= week for item in items),
            "overdue": sum(bool((row := rows.get(item.id) or places.get(item.key)) and row.until and row.until < now.date()) for item in alive),
            "no_finish_line": sum(not item.finish_line for item in alive)}


def plan(tracks: Iterable[tuple[Thing, Sequence[Thing]]], rows: Mapping[str, Row], settings: Settings,
         now: datetime, ranks: Mapping[int, int] | None = None) -> list[dict[str, object]]:
    """The rows of the console's plan page, which reads them by name. ``rank`` is null when unlisted or unknown."""
    places = {row.key: row for row in rows.values()}
    made: list[dict[str, object]] = []
    for track, items in tracks:
        made.append({"table": "track", "track": str(track.key), "title": track.title, "url": track.url,
                     "state": "open" if track.is_open else "closed", "due": track.due, "milestone": track.milestone,
                     "rank": (ranks or {}).get(track.key.number),
                     "most": settings.track_items, **_counts(items, rows, now)})
        for order, item in enumerate(items, 1):
            row = rows.get(item.id) or places.get(item.key)
            # Closed and never on the ledger: nothing proves the work, and it must not be offered as the next item.
            state, waits_for = ((row.state, row.waits_for) if row else ("not started", None) if item.is_open
                                else (DROPPED, None) if item.not_planned else (WAITING, "proof: it was closed without the ledger"))
            made.append({
                "table": "item", "track": str(track.key), "item": str(item.key), "title": item.title, "url": item.url,
                "order": order, "state": state, "waits_for": waits_for,
                "owner": row.owner if row else None, "until": row.until.isoformat() if row and row.until else None,
                "moved_at": (row.at if row else item.closed or item.created).astimezone(timezone.utc).isoformat()})
    return made


def disagreements(reading: Reading, rows: Mapping[str, Row], settings: Settings) -> list[str]:
    """The items on which the ledger and GitHub's lists differ, each with how."""
    wrong: list[str] = []
    places = {row.key: row for row in rows.values()}
    for key, one in reading.things.items():
        row = rows.get(one.id) or places.get(key)
        if row is None:
            held = bool(one.assignees or one.labels & set(settings.start_labels) or any(
                pull.is_open for pull in reading.naming.get(key, {}).values()))
            named = [reading.things[name] for name in one.names if name in reading.things]
            if one.is_open and (not any(issue.is_open for issue in named) if one.is_pull else held):
                wrong.append(f"{key} started, not on the ledger")
        elif one.is_open and (row.state in ENDED or row.waits_for in NOT_OPEN):
            if not (one.is_pull and row.state == DROPPED):
                wrong.append(f"{key} is open, the ledger says {row.waits_for or row.state}")
        elif not one.is_open and row.state not in ENDED and row.waits_for not in NOT_OPEN:
            wrong.append(f"{key} is closed, the ledger says {row.state}")
    return sorted(wrong)


_Current = tuple[str, int, str, int, str, "str | None", str, "str | None", "str | None", "date | None", "str | None", "list[str]",
                 datetime, datetime]


def current(cursor: Cursor) -> dict[str, Row]:
    cursor.execute(CURRENT)
    return {item: Row(item, seq, Key(repo, number), kind, track, state, waits_for, owner, until, evidence, tuple(pulls),
                      at, started)
            for item, seq, repo, number, kind, track, state, waits_for, owner, until, evidence, pulls, at, started
            in cast("list[_Current]", cursor.fetchall())}


def write(cursor: Cursor, made: Sequence[Move], run_id: str, read_to: datetime) -> None:
    cursor.executemany(INSERT, [
        (row.item, row.seq, row.key.repo, row.key.number, row.kind, row.track, move.from_state, row.state, row.waits_for, row.owner,
         row.until, row.evidence, list(row.pulls), row.at, move.event_id, run_id) for move in made for row in (move.row,)])
    cursor.execute("INSERT INTO nousergon.issue_pass (run_id, read_to) VALUES (%s, %s)", (run_id, read_to))


def prepare(cursor: Cursor, console_schema: str) -> None:
    from psycopg2 import sql

    cursor.execute("SET LOCAL statement_timeout = '60s'")
    cursor.execute(DDL)
    schema = sql.Identifier(console_schema)
    cursor.execute(create_schema(console_schema))
    cursor.execute(sql.SQL(VIEWS).format(schema=schema))


def read_claims(cursor: Cursor, settings: Settings) -> list[Claim]:
    found: list[Claim] = []
    for query in settings.claims:
        cursor.execute(query)
        found += [Claim(Key(repo.lower(), number), owner, since)
                  for repo, number, owner, since in cast("list[tuple[str, int, str, datetime]]", cursor.fetchall())]
    return found


class _RecordBody(Protocol):
    def read(self) -> bytes: ...


class _RecordS3(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, _RecordBody]: ...  # noqa: N803 - boto3's names


def _record_key(item: object) -> Key | None:
    if not isinstance(item, str):
        return None
    issue = item.partition(":")[0]
    repo, marker, number = issue.rpartition("#")
    if not marker or "/" not in repo or not number.isdigit():
        return None
    return Key(repo.lower(), int(number))


def _record_claims(payload: object, record: ClaimRecord, now: datetime) -> tuple[list[Claim], bool]:
    """The claims in one record, and whether its ``ran_at`` is stale."""
    if not isinstance(payload, Mapping):
        raise ValueError("record is not an object")
    ran_at = _time(payload.get("ran_at"))
    if ran_at is None or ran_at.tzinfo is None:
        raise ValueError("record has no readable ran_at")
    rows = payload.get("rows")
    if not isinstance(rows, list):
        raise ValueError("record has no rows list")
    found: list[Claim] = []
    for row in cast("list[object]", rows):
        if not isinstance(row, Mapping) or row.get("table") != "issue":
            continue
        key = _record_key(row.get("item"))
        taken = _time(row.get("taken"))
        if key is None or taken is None or taken.tzinfo is None:
            raise ValueError("issue row has no readable item or taken")
        ended_value = row.get("ended")
        ended = _time(ended_value) if ended_value is not None else None
        if ended_value is not None and (ended is None or ended.tzinfo is None):
            raise ValueError("issue row has an unreadable ended")
        found.append(Claim(key, record.owner, taken, ended))
    return found, now - ran_at > MAX_AGE


def read_claim_records(bucket: str, settings: Settings,
                       now: datetime) -> tuple[list[Claim], list[str], dict[str, set[Key]]]:
    """The claims in the configured records, the failures that make the books look, and the keys each failed
    record is known to hold."""
    raw: object = settings.claim_records
    if isinstance(raw, Mapping):
        configured: list[object] = [{"owner": owner, "key": key} for owner, key in raw.items()]
    else:
        configured = list(cast("Iterable[object]", raw))
    claims: list[Claim] = []
    failures: list[str] = []
    failed: dict[str, set[Key]] = {}
    s3: _RecordS3 | None = None
    for one in configured:
        try:
            record = one if isinstance(one, ClaimRecord) else ClaimRecord.model_validate(one)
        except ValidationError:
            continue
        try:
            if s3 is None:
                s3 = cast("_RecordS3", boto3.client("s3"))
            body = s3.get_object(Bucket=bucket, Key=record.key)["Body"].read()
            payload: object = json.loads(body)
            found, stale = _record_claims(payload, record, now)
        except Exception:  # noqa: BLE001 - one bad record must not stop the run
            failures.append(f"claim record {record.owner} ({record.key}) cannot be read")
            failed.setdefault(record.owner, set())
            continue
        if stale:
            failures.append(f"claim record {record.owner} ({record.key}) is more than an hour old")
            failed.setdefault(record.owner, set()).update(one.key for one in found if one.ended is None)
        else:
            claims.extend(found)
    return claims, failures, failed


def figures(rows: Mapping[str, Row], now: datetime) -> dict[str, float]:
    states = Counter(row.state for row in rows.values())
    unproven = sum(row.waits_for == PROOF for row in rows.values())
    ages = [(now - row.started).total_seconds() / 86400 for row in rows.values() if row.state not in ENDED]
    ended = states[DONE] + unproven
    return {"started": len(rows), "in_progress": states[IN_PROGRESS], "waiting": states[WAITING], "done": states[DONE],
            "dropped": states[DROPPED], "oldest_open_days": round(max(ages, default=0), 1),
            "proven_percent": round(100 * states[DONE] / ended, 1) if ended else 100}


def measure(settings: Settings, check_id: str, console_schema: str, bucket: str, publish: bool,
            now: datetime) -> list[Measurement]:
    token, run_id = required_env("GITHUB_TOKEN"), uuid4().hex
    covered = [cast("str", repo["full_name"]) for repo in org_repos(settings.org, token)
               if not repo.get("archived") and cast("str", repo["name"]) not in settings.left_out]
    connect: Callable[[], Connection] | None = None
    rows: dict[str, Row] = {}
    since, opened, claims = None, now, []
    if publish:
        import psycopg2

        url = required_env("DATABASE_URL")
        connect = lambda: psycopg2.connect(url, connect_timeout=30, application_name=check_id)  # noqa: E731
        with closing(connect()) as conn, conn, conn.cursor() as cursor:
            prepare(cursor, console_schema)
            rows = current(cursor)
            cursor.execute("SELECT min(read_to), max(read_to) FROM nousergon.issue_pass")
            first, last = cast("tuple[datetime | None, datetime | None]", cursor.fetchone())
            since, opened = (last - OVERLAP if last else None), first or now
            claims = read_claims(cursor, settings)
    record_claims, record_problems, record_failed = read_claim_records(bucket, settings, now)
    frozen = {key for keys in record_failed.values() for key in keys}
    for owner in record_failed:
        frozen.update(row.key for row in rows.values() if row.owner == owner and row.state == IN_PROGRESS)
    claims = [*claims, *record_claims]
    github = GitHub(token)
    # The database is not connected while GitHub is read, which takes minutes on the first run.
    with ThreadPoolExecutor(READERS) as pool:
        reading, made = work_out(github, covered, rows, since, opened, claims, settings, now, pool, frozen=frozen)
        tracks = read_tracks(github, settings, now, pool)
    ranks = read_ranks(github, settings)
    landed = merged(github, settings, now)
    broken: list[str] = []
    if connect:
        with closing(connect()) as conn, conn, conn.cursor() as cursor:
            write(cursor, made, run_id, now)
            rows = current(cursor)
            cursor.execute(BROKEN)
            broken = [f"{rows[item].key} has a break in its rows" for (item,) in cast("list[tuple[str]]", cursor.fetchall())]
    else:
        rows = {move.row.item: move.row for move in made}
    wrong = (broken + disagreements(reading, rows, settings) + record_problems
             + (["the tracks' ranks can't be read"] if ranks is None else []))
    counts = figures(rows, now)
    print(json.dumps({"component": check_id, "step": "pass", "run_id": run_id, "first": since is None,
                      "repositories": len(covered), "reads": github.reads, "moves": len(made), **counts,
                      "tracks": len(tracks), "track_items": sum(len(items) for _, items in tracks),
                      "merged": len(landed),
                      "wrong": wrong}), flush=True)
    store_rows(check_id, plan(tracks, rows, settings, now, ranks), bucket=bucket, now=now, publish=publish)
    store_rows(check_id, landed, bucket=bucket, now=now, publish=publish, name="merged")
    detail = f"does not balance: {', '.join(wrong[:NAMED])}" + (f" and {len(wrong) - NAMED} more" if len(wrong) > NAMED else "")
    ended = datetime.now(timezone.utc)
    return [
        Measurement(key="books", state="attention" if wrong else "ok",
                    detail=detail if wrong else f"{len(rows)} items agree with GitHub in {len(covered)} repositories, "
                           f"{github.reads} requests",
                    observed_at=ended, max_age=MAX_AGE, final_at=now),
        *(Measurement(key=key, state="ok", detail=f"{value:g}", value=value, observed_at=ended, max_age=MAX_AGE, final_at=now)
          for key, value in counts.items())]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.issue_ledger", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    add_arguments(parser, check_id="issue-ledger")
    _ = parser.add_argument("--config", type=Path, required=True, help="the settings: see class Settings")
    _ = parser.add_argument("--console-schema", default="console", help="schema of the console's views; default %(default)s")
    args = parser.parse_args(argv)
    check_id, publish = cast("str", args.check_id), cast("bool", args.publish)
    try:
        settings = Settings.model_validate(load_private(cast("Path", args.config)))
    except ValidationError as exc:
        # The file is private: say where it is wrong, not what it holds.
        places = "; ".join(f"{'.'.join(map(str, error['loc']))}: {error['type']}" for error in exc.errors())
        parser.error(f"the settings are not valid: {places}")
    now, bucket = datetime.now(timezone.utc), cast("str", args.bucket)
    return run_check(
        check_id, lambda: measure(settings, check_id, cast("str", args.console_schema), bucket, publish, now),
        label="Ledger of started issues", expected=EXPECTED, bucket=bucket,
        cadence_minutes=cast("int", args.cadence_minutes), grace_minutes=cast("int", args.grace_minutes), publish=publish)


if __name__ == "__main__":
    raise SystemExit(main())
