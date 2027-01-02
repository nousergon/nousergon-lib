"""Keep one ledger in Postgres of every issue on which work started, until it is done with proof or dropped.

Each run reads GitHub, works out where every started issue stands, and adds a row for each one that moved. No worker
reports to it, so a worker that stops can't lose an issue.

**What enters.** An issue with a start label, an assignee, a pull request that names it with a closing keyword or on a
``Tracker:`` line, or a claim in a work queue (``claims``) or in a tool's record in the bucket (``claim_records``). A
record starts an issue at ``taken`` without a label or person. Claims that ended since the last run count too, unless
the ledger already marked the issue done or dropped. An open pull request that names no open issue enters by itself.
A closed sub-issue of a track (an issue of ``track_repository`` with a label ``track:<name>`` and a ``## Goal`` in its
text; an issue with the label alone only names its track) that nothing started enters with its close, so that its proof
is looked for too; one closed as not planned stays out. The authors in ``ignored_authors`` are left out. The first run
takes every open issue whose history holds such a start; an issue that closed before that run stays out.

**Where an item stands** is worked out from its whole GitHub history, so a missed event repairs itself. A run reads the
history of each item that is in progress or that something touched since the last run. The first run of each UTC day
reads every item, also the waiting ones that nothing touched:

==================  ============================================================================================
open                ``in progress`` while someone holds it and its issue or pull request changed within ``quiet_hours``;
                    otherwise ``waiting`` for a new owner. A comment line ``Waiting for: <what> until <YYYY-MM-DD>``
                    (the date may be left out) makes it wait for that, until a newer start.
completed with      ``done``: a merged pull request names it with a closing keyword; or a closing comment links a
proof               merged pull request that names it, or a run record (``run_records``); or a comment line
                    ``Proof: <link>`` (or ``Landed by <name>: <link>``) gives any merged pull request, as a public one
                    can't name a private issue
closed as not       ``dropped`` even with open sub-issues. Evidence is a ``Dropped: <why>`` comment or the closer's
planned or          comment just before closing. Otherwise the issue itself is evidence and the reason is
duplicate           "no reason given".
completed without   ``waiting`` for proof
proof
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
its own schema by name and column. ``nousergon.sprint`` keeps one row per milestone title in the same transaction.
Its tracks freeze at the start. Its items, reasons, ad hoc work and retro follow GitHub until the sprint issue closes.
The database refuses deletes and changes to closed rows. The console views are ``sprint`` and ``sprint_item``.
``sprints.json`` has all weeks with their counts. ``cycle.json`` leaves out issues labelled ``ad-hoc``.

**The plan.** ``rows.json``, next to the check's verdict, has one row for each track that is open or closed within
``PLAN_KEEPS``, with its counts, and one for each of its sub-issues, in the track's order, with the ledger's state of it. A sub-issue
that is not on the ledger is ``not started``; if it was closed it is ``dropped`` when GitHub says "not planned", and
else ``waiting`` for proof. Each sub-issue lists what blocks it (``blocked_by``), from GitHub's issue dependencies,
with whether each blocker is still open. Every author's track counts, also one in ``ignored_authors``. A track's
``rank`` is its place
in the ``priorities`` file; it is null for a track the file leaves out, and for every track when the file can't be read,
which also puts the books out of balance so that an unknown order never reads as no order.
It also carries what the track's own text says, so the
list of priorities has one home: ``goal``, the first line under ``## Goal``; ``priorities``, the tasks under
``## Priorities`` in order, each ``open``, ``done`` (ticked) or ``dropped`` (ticked, with ``(dropped: why)``); each is
null when the text has no such section. ``focus`` says whether the track has the ``focus_label``.
``paths.json`` has every move of each item that is on the plan or that moved within ``PATH_DAYS``, in order, so a
reader can show an item's whole path from its rows: the states it went through, when, for whom, and what it waited for.

With ``--publish``, ``lost`` checks each unclosed sprint through its due date (UTC). It counts issues that left
(except moves to a later week) and each open track's shortfall against its saved priority count. Open, done and
dropped priorities all count. A missing section counts as zero. Any loss is ``attention``.

**What merged.** ``merged.json``, next to it, has one row for each pull request of the organization that was merged in
the last 24 hours, newest first, as GitHub's search lists them (at most 1,000).

**What closed.** ``settled.json`` lists the organization's issues closed in the last eight days, newest first.
``how`` is ``not_planned`` for issues closed as not planned or duplicate and ``completed`` for those closed as
completed or without a reason. A search gives at most 1,000 results, so this file, ``levels.json`` and ``live.json``
are read in parts. If GitHub gives fewer results than it counts, three times, the run fails and the previous files stay.

With ``levels_label``, ``levels.json`` gives the demand count and first-review level of each issue with that
label updated in the last 28 days. An issue without text has zero demands and a null level.
``whole`` gives the reason for keeping the issue together, or null. ``written_at`` and ``landed_at`` give the UTC
times of creation and completion, with the same close reasons as ``settled.json``. ``nousergon.issue_level`` keeps
the latest rating per issue. The console view ``issue_level_day`` counts both events by UTC day and level.

With ``deploys``, ``live.json`` follows 45 days of merges in the configured repositories. Each row's
``issues`` lists the issues the pull request closes as ``owner/repo#number``. Each product's ``live_since``
is the earliest proven activation since the last confirmed exclusion. An unknown observation
keeps that time only in ``proven_since``. Comparisons need read access to repository contents.

**Open reviews.** ``reviews.key`` names the reviewer's record in the check's bucket. Each issue in ``reviewing``
without an end counts from ``taken``. The check reports waits longer than ``reviews.hours``. The snapshot in
``reviews.json`` lists all waits oldest first. Pull requests already read for the ledger supply titles and links
to the items they name in the plan.

**Each day's share.** With ``share`` in the settings, ``share.json``, next to it, has one row for each of the last 14
days in the configured time zone, newest first, with the day, how many pull requests of the organization were merged
that day, and how many of those the configured author merged. Repositories and title phrases in the settings are left
out of both counts.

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
import itertools
import json
import re
import urllib.error
import urllib.parse
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, Protocol, cast
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import boto3  # pyright: ignore[reportMissingTypeStubs]  # boto3 ships no inline types.
from botocore.exceptions import ClientError  # pyright: ignore[reportMissingTypeStubs]
from krepis import rehearsal
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator
from pydantic.types import AwareDatetime

from nousergon_lib import issue_level
from nousergon_lib.fleet_check_result import key_for
from nousergon_lib.github_http import api_json, api_request, safe_urlopen
from nousergon_lib.github_repos import org_repos
from nousergon_lib.pg_schema import create_schema
from nousergon_lib.release_channel import VERSION, release_tag
from nousergon_lib.required_env import required_env
from nousergon_lib.review_request import Sha
from nousergon_lib.run_check import CLOCK_SKEW, Measurement, add_arguments, rows_key, run_check, store_rows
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
LOST = "lost"
REVIEW_KEYS = ("open_reviews", "oldest_review_hours")
MAX_AGE = timedelta(hours=1)
#: Read again on the next run: GitHub's lists can lag its events.
OVERLAP = timedelta(minutes=10)
#: A closing comment may come just before the close.
BEFORE_CLOSE = timedelta(hours=1)
#: The comment with which someone closes an item comes at most this long before the close.
WITH_CLOSE = timedelta(minutes=5)
TRACK_LABEL = "track:"
AD_HOC = "ad-hoc"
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
CREATE TABLE IF NOT EXISTS nousergon.issue_level (
  item       text PRIMARY KEY,
  repo       text NOT NULL,
  number     integer NOT NULL,
  demands    integer NOT NULL,
  level      smallint,
  whole      text,
  written_at timestamptz NOT NULL,
  landed_at  timestamptz,
  read_to    timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS nousergon.sprint (
  week text PRIMARY KEY, title text, url text, starts timestamptz, due date,
  tracks jsonb NOT NULL, items jsonb NOT NULL, ad_hoc jsonb NOT NULL,
  retro text, note text, closed_at timestamptz, run_id text NOT NULL
);
CREATE OR REPLACE FUNCTION nousergon.refuse_change() RETURNS trigger LANGUAGE plpgsql AS
  $$ BEGIN RAISE EXCEPTION 'rows of % are only added', TG_TABLE_NAME; END $$;
CREATE OR REPLACE TRIGGER only_added BEFORE UPDATE OR DELETE OR TRUNCATE ON nousergon.issue_move
  FOR EACH STATEMENT EXECUTE FUNCTION nousergon.refuse_change();
CREATE OR REPLACE TRIGGER only_added BEFORE UPDATE OR DELETE OR TRUNCATE ON nousergon.issue_pass
  FOR EACH STATEMENT EXECUTE FUNCTION nousergon.refuse_change();
CREATE OR REPLACE TRIGGER keep_sprint BEFORE DELETE OR TRUNCATE ON nousergon.sprint
  FOR EACH STATEMENT EXECUTE FUNCTION nousergon.refuse_change();
CREATE OR REPLACE TRIGGER keep_closed BEFORE UPDATE ON nousergon.sprint
  FOR EACH ROW WHEN (OLD.closed_at IS NOT NULL) EXECUTE FUNCTION nousergon.refuse_change()"""
#: The console reads these by name and column, so renaming one breaks it. They live in its schema, which its read-only
#: role can read; a view runs with its owner's rights, so that role needs no grant on nousergon.
VIEWS = """CREATE OR REPLACE VIEW {schema}.issue_item AS
SELECT DISTINCT ON (m.item) m.item, m.kind,
  m.repo, m.number, i.url, m.track, m.to_state AS state,
  m.waits_for, m.owner, m.until, coalesce(m.until < current_date, false) AS overdue, m.evidence,
  s.at AS started_at, m.at AS moved_at, floor(extract(epoch FROM now() - s.at) / 86400)::integer AS age_days,
  CASE WHEN m.to_state = 'dropped' AND m.kind = 'issue' AND lower(m.evidence) = i.url
       THEN 'no reason given' END AS reason
FROM nousergon.issue_move m JOIN nousergon.issue_move s ON s.item = m.item AND s.seq = 1
CROSS JOIN LATERAL (SELECT 'https://github.com/' || m.repo || '/issues/' || m.number AS url) i
ORDER BY m.item, m.seq DESC;
CREATE OR REPLACE VIEW {schema}.issue_day AS
SELECT (at AT TIME ZONE 'UTC')::date AS day, repo, coalesce(track, '') AS track,
  count(*) FILTER (WHERE seq = 1) AS started,
  count(*) FILTER (WHERE to_state = 'done' AND from_state <> 'done') AS done,
  count(*) FILTER (WHERE to_state = 'dropped' AND from_state <> 'dropped') AS dropped
FROM nousergon.issue_move GROUP BY 1, 2, 3;
CREATE OR REPLACE VIEW {schema}.issue_level_day AS
SELECT (at AT TIME ZONE 'UTC')::date AS day, level,
  count(*) FILTER (WHERE NOT landed) AS written, count(*) FILTER (WHERE landed) AS landed
FROM nousergon.issue_level
CROSS JOIN LATERAL (VALUES (written_at, false), (landed_at, true)) AS event(at, landed)
WHERE at IS NOT NULL GROUP BY 1, 2;
CREATE OR REPLACE VIEW {schema}.issue_pass AS SELECT run_id, read_to, finished_at FROM nousergon.issue_pass;
CREATE OR REPLACE VIEW {schema}.sprint AS
SELECT week, title, url, starts, due, tracks, items, ad_hoc, retro, note, closed_at FROM nousergon.sprint;
CREATE OR REPLACE VIEW {schema}.sprint_item AS
SELECT s.week, s.due, i.* FROM nousergon.sprint s CROSS JOIN LATERAL jsonb_to_recordset(s.items)
  AS i(item text, title text, url text, track text, state text, added boolean, was_ad_hoc boolean, why text)"""
SAVE_LEVEL = """INSERT INTO nousergon.issue_level
  (item, repo, number, demands, level, whole, written_at, landed_at, read_to)
VALUES (%(item)s, %(repo)s, %(number)s, %(demands)s, %(level)s, %(whole)s, %(written_at)s, %(landed_at)s, %(read_to)s)
ON CONFLICT (item) DO UPDATE SET repo = excluded.repo, number = excluded.number, demands = excluded.demands,
  level = excluded.level, whole = excluded.whole, written_at = excluded.written_at, landed_at = excluded.landed_at,
  read_to = excluded.read_to
WHERE nousergon.issue_level.read_to <= excluded.read_to"""
SAVE_SPRINT = """INSERT INTO nousergon.sprint
  (week, title, url, starts, due, tracks, items, ad_hoc, retro, note, closed_at, run_id)
VALUES (%(week)s, %(title)s, %(url)s, %(starts)s, %(due)s, %(tracks)s, %(items)s, %(ad_hoc)s,
        %(retro)s, %(note)s, %(closed_at)s, %(run_id)s)
ON CONFLICT (week) DO UPDATE SET title = excluded.title, url = excluded.url, starts = excluded.starts,
  due = excluded.due, tracks = excluded.tracks, items = excluded.items, ad_hoc = excluded.ad_hoc,
  retro = excluded.retro, note = excluded.note, closed_at = excluded.closed_at, run_id = excluded.run_id
WHERE nousergon.sprint.closed_at IS NULL"""
CURRENT = """SELECT DISTINCT ON (item) item, seq, repo, number, kind, track, to_state, waits_for, owner, until, evidence,
  pulls, at, min(at) FILTER (WHERE seq = 1) OVER (PARTITION BY item) AS started
FROM nousergon.issue_move ORDER BY item, seq DESC"""
INSERT = """INSERT INTO nousergon.issue_move
  (item, seq, repo, number, kind, track, from_state, to_state, waits_for, owner, until, evidence, pulls, at, event_id,
   run_id)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""
#: Every move of each item that moved within a span, or that is on the plan: the path that the console shows for it.
#: Each item's whole path is chosen by its permanent id and keyed by where it is now, so a move made before the issue
#: was transferred stays in the path under the key the plan's rows use.
PATHS = """WITH place AS (SELECT DISTINCT ON (item) item, repo, number FROM nousergon.issue_move ORDER BY item, seq DESC)
SELECT p.repo, p.number, m.seq, m.from_state, m.to_state, m.waits_for, m.owner, m.evidence, m.pulls, m.at
FROM nousergon.issue_move m JOIN place p USING (item)
WHERE m.item IN (SELECT item FROM nousergon.issue_move WHERE at >= %s)
   OR (p.repo, p.number) IN (SELECT * FROM unnest(%s::text[], %s::integer[]))
ORDER BY p.repo, p.number, m.seq"""
#: How far back a moved item keeps its path in ``paths.json``.
PATH_DAYS = 30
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


class Share(BaseModel):
    """The author whose share of each day's merged pull requests is written."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: A GitHub login as its search takes it, such as ``app/some-bot``.
    author: str = Field(min_length=1)
    #: Repository names without the organization, left out of both counts.
    left_out_repos: tuple[str, ...] = ()
    #: Phrases left out of both counts when they appear in a title.
    left_out_titles: tuple[str, ...] = ()
    zone: str = "UTC"

    @field_validator("left_out_repos", "left_out_titles", mode="before")
    @classmethod
    def _none_is_empty(cls, value: object) -> object:
        return () if value is None else value

    @field_validator("zone")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        try:
            _ = ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("zone: unknown zone") from None
        return value


class Reviews(BaseModel):
    """The reviewer's record in the check's bucket and how long to wait."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str = Field(min_length=1)
    hours: float = Field(gt=0, allow_inf_nan=False, strict=True)


class Deploy(BaseModel):
    """The product, GitHub repository and installed package of one deploy check."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    product: str = Field(min_length=1)
    repo: str = Field(pattern=r"^[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+$")
    package: str = Field(min_length=1)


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
    #: The label of the tracks that this week's plan is about.
    focus_label: str = "focus"
    levels_label: str | None = Field(default=None, pattern=r'^[^"\\\r\n]*[^\s"\\][^"\\\r\n]*$')
    quiet_hours: int = Field(gt=0)
    #: The title that names a week's plan: every milestone whose title starts with it, in any repository, is one. An
    #: issue on it is expected; one put on it after the plan starts is added. A milestone's description gives the start
    #: as a line ``starts: <ISO time>``; without one, the plan starts when the milestone was made.
    cycle_prefix: str | None = None
    #: A track with more open items than this has to choose. It is shown, and stops nothing.
    track_items: int = Field(default=15, gt=0)
    #: Queries for the claims in work queues of the same database. Each gives repo (owner/name), number, owner, since.
    claims: tuple[str, ...] = ()
    #: Records in the check's bucket of issues that a program has taken, each with the owner to show and its key.
    claim_records: tuple[ClaimRecord, ...] = ()
    #: The author whose share of each day's merged pull requests is written, and what is left out of it.
    share: Share | None = None
    reviews: Reviews | None = None
    deploys: Mapping[str, Deploy] = Field(default_factory=dict)

    @field_validator("deploys")
    @classmethod
    def _deploys(cls, value: Mapping[str, Deploy]) -> Mapping[str, Deploy]:
        if any(not re.fullmatch(r"[A-Za-z0-9._-]+", key) for key in value):
            raise ValueError("invalid deploy check id")
        if len({(spec.repo.lower(), spec.product) for spec in value.values()}) != len(value):
            raise ValueError("duplicate product for repository")
        return value

    @field_validator("claim_records", mode="before")
    @classmethod
    def _claim_records(cls, value: object) -> object:
        if value is None:
            return ()
        if isinstance(value, Mapping):
            return [{"owner": owner, "key": key} for owner, key in cast("Json", value).items()]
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
    return datetime.fromisoformat(value.upper().replace("Z", "+00:00")) if isinstance(value, str) else None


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


_TASK = re.compile(r"^[-*][ \t]+\[(?P<box>[ xX])\][ \t]+(?P<text>\S.*?)[ \t\r]*$", re.MULTILINE)
_REASON = re.compile(r"\(dropped:[ \t]*\S", re.IGNORECASE)


def _section(body: str, name: str) -> str | None:
    """The text under the ``## name`` heading, up to the next heading of that level or above."""
    found = re.search(rf"^##[ \t]+{name}[ \t\r]*$(.*?)(?=^##?[ \t]|\Z)", body, re.IGNORECASE | re.MULTILINE | re.DOTALL)
    return found[1] if found else None


def _goal(body: str) -> str | None:
    return next((line.strip() for line in (_section(body, "Goal") or "").splitlines() if line.strip()), None)


def _priorities(body: str) -> tuple[tuple[str, str], ...] | None:
    section = _section(body, "Priorities")
    if section is None:
        return None
    return tuple((task["text"], "open" if task["box"] == " " else "dropped" if _REASON.search(task["text"]) else "done")
                 for task in _TASK.finditer(section))


def _keys(matches: Iterable[re.Match[str]], repo: str) -> frozenset[Key]:
    """The issues that the matches name: ``#1`` is one of ``repo``, ``name#1`` and ``name-I1`` are of its owner."""
    found: set[Key] = set()
    for match in matches:
        name = match["url"] or match["full"] or match["short"] or repo
        if "/" not in name:
            name = f"{repo.partition('/')[0]}/{name}"
        found.add(Key(name.lower(), int(match["url_n"] or match["full_n"] or match["short_n"])))
    return frozenset(found)


def closed_by(body: str, repo: str) -> frozenset[Key]:
    """The issues that a pull request of ``repo`` with this body closes."""
    return _keys(_CLOSES.finditer(body), repo)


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
    #: What a track's text says: its goal, and its priorities, each with its state. None without the section.
    goal: str | None = None
    priorities: tuple[tuple[str, str], ...] | None = None
    #: How many issues GitHub's dependencies say block it, open or closed.
    blocked_by: int = 0
    completed: bool = False

    @property
    def cycle_state(self) -> str:
        return "open" if self.is_open else "finished" if self.completed else "not planned"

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
    closes = closed_by(body if pull else "", repo)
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
        completed=payload.get("state_reason") == "completed",
        not_planned=payload.get("state_reason") in ("not_planned", "duplicate"), author=_login(payload.get("user")) or "",
        ours=bot or payload.get("author_association") in MEMBERS,
        automatic=bot or bool(payload.get("performed_via_github_app")),
        created=created, updated=_time(payload["updated_at"]) or created, closed=_time(payload.get("closed_at")),
        closed_by=_login(payload.get("closed_by")), merged=bool(_json(pull).get("merged_at")),
        labels=frozenset(cast("str", _json(label)["name"]) for label in cast("list[object]", payload.get("labels", []))),
        assignees=tuple(login for one in cast("list[object]", payload.get("assignees") or []) if (login := _login(one))),
        parent=Key(parent[1].lower(), int(parent[2])) if parent else None,
        sub_issues=total, open_sub_issues=total > completed, closes=closes, names=closes | tracked,
        finish_line=bool(_FINISH.search(body)), goal=_goal(body), priorities=_priorities(body),
        blocked_by=cast("int", _json(payload.get("issue_dependencies_summary")).get("total_blocked_by", 0)))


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


def _counts_as_ours(event: Json) -> bool:
    return event.get("author_association") in MEMBERS or _json(event.get("user")).get("type") == "Bot"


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
            if _counts_as_ours(event):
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
    """Whether an issue is itself a track: it has a track label and says its goal. The label alone may only name a track."""
    return (item.repo_name == settings.track_repository and not item.is_pull and item.goal is not None
            and any(label.startswith(TRACK_LABEL) for label in item.labels))


def _proofs(past: History) -> list[Key]:
    """The pull requests that a ``Proof:`` line since the item was last reopened gives, oldest first."""
    return [Key(m[1].lower(), int(m[2])) for comment in past.comments[past.before_reopened:]
            for m in _PROOF.finditer(comment.body)]


def _closed(item: Thing, past: History, pulls: Sequence[Thing], proof: Thing | None, settings: Settings) -> Stand:
    at = cast("datetime", item.closed)
    event_id = past.others[-1].id if past.others else f"{item.id}:closed"
    words = [comment for comment in past.comments[past.before_reopened:] if comment.at >= at - BEFORE_CLOSE]

    def drop_comment() -> str | None:
        given = [comment for comment in words if _DROPPED.search(comment.body)] or [
            comment for comment in past.comments[past.before_reopened:past.before_closed]
            if comment.who == item.closed_by and comment.at >= at - WITH_CLOSE]
        return given[-1].url if given else None

    if item.not_planned:
        return Stand(DROPPED, at, event_id, owner=item.closed_by, evidence=drop_comment() or item.url)
    if item.repo_name == settings.track_repository and item.open_sub_issues:
        return Stand(WAITING, at, event_id, SUB_ISSUES, item.closed_by)
    linked = {Key(m[1].lower(), int(m[2])) for comment in words for m in _PULL.finditer(comment.body)}
    if item.is_pull and item.merged:
        return Stand(DONE, at, event_id, owner=item.author, evidence=item.url)
    for pull in pulls:
        news = past.reopened is None or (pull.closed is not None and pull.closed > past.reopened)
        if pull.merged and ((news and item.key in pull.closes) or pull.key in linked):
            return Stand(DONE, at, event_id, owner=pull.author, evidence=pull.url)
    if proof:
        return Stand(DONE, at, event_id, owner=proof.author, evidence=proof.url)
    for comment in words:
        for pattern in settings.run_records:
            if record := pattern.search(comment.body):
                return Stand(DONE, at, event_id, owner=item.closed_by, evidence=record[0])
    if item.is_pull and (reason := drop_comment()):
        return Stand(DROPPED, at, event_id, owner=item.closed_by, evidence=reason)
    return Stand(WAITING, at, event_id, PROOF, item.closed_by)


def _holding(item: Thing, pulls: Sequence[Thing], claims: Sequence[Claim],
             settings: Settings) -> tuple[bool, str | None, Claim | None]:
    """Whether something holds an issue, by whom, and its active claim: the one place that decides it."""
    active_claim = max((one for one in claims if one.ended is None),
                       key=lambda one: (one.since, one.owner), default=None)
    live = [pull for pull in pulls if pull.is_open and pull.author not in settings.ignored_authors
            and pull.key.repo.startswith(f"{settings.org.lower()}/")]
    holder = (active_claim.owner if active_claim else None) or next(iter(item.assignees), None) or (
        live[-1].author if live else None)
    return holder is not None or bool(item.labels & set(settings.holding_labels)), holder, active_claim


def stand(item: Thing, past: History, pulls: Sequence[Thing], claim: Claim | Sequence[Claim] | None,
          begun: Sequence[Event], proof: Thing | None, settings: Settings, now: datetime) -> Stand:
    """Where an item is now. ``pulls`` are the pull requests that name it, ``proof`` the merged one that a
    ``Proof:`` line gives, ``begun`` its starts: at least one."""
    if not item.is_open:
        return _closed(item, past, pulls, proof, settings)
    claims = _claims(claim)
    held, holder, active_claim = _holding(item, pulls, claims, settings)
    held = held or item.is_pull
    live = [pull for pull in pulls if pull.is_open]
    ended_ids = {f"claim:{one.owner}@{one.since.isoformat()}" for one in claims if one.ended is not None}
    holder = holder or (next((start.who for start in reversed(begun)
                              if start.who and start.id not in ended_ids), None) if held else None)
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


#: A search with more results is read in halves. GitHub gives 1,000; the rest is room for what is added meanwhile.
SEARCH_HALVES = 900

#: How often a search is read until it is whole.
SEARCH_READS = 3


class GitHub:
    """The reads of one run. Any failure but a missing issue raises, which ends the run before it writes."""

    def __init__(self, token: str, read: Callable[[str], tuple[object, str]] | None = None) -> None:
        self._read: Callable[[str], tuple[object, str]] = read or (lambda path: api_json("GET", path, token))
        self._token: str = token
        self.reads: int = 0

    def get(self, path: str) -> tuple[object, str]:
        self.reads += 1
        return self._read(path)

    def pages(self, path: str) -> Iterator[Json]:
        """Every item of a list or a search. A search that GitHub didn't give whole raises."""
        if not path.startswith("/search/"):
            for page in self._answers(path):
                yield from self._items(page)
            return
        found: dict[object, Json] = {}
        most = 0
        # A match that comes or goes meanwhile moves the others between the pages, so that one turns up twice and
        # another not at all. Only as many different ones as GitHub counts are the whole; anything else is read again.
        for _ in range(SEARCH_READS):
            found, most = {}, 0
            for page in self._answers(path):
                answer = _json(page)
                count = answer.get("total_count")
                if type(count) is not int or count < 0:
                    raise ValueError("GitHub's search answered without a count")
                most = max(most, count)
                items = self._items(answer.get("items") if answer.get("incomplete_results") is False else None)
                found.update((item.get("node_id"), item) for item in items)
            if len(found) == most:
                yield from found.values()
                return
        raise ValueError(f"GitHub's search gave {len(found)} different results of its {most}")

    def _answers(self, path: str) -> Iterator[object]:
        while path:
            page, link = self.get(path)
            yield page
            following = re.search(r'<([^>]+)>; rel="next"', link)
            path = following[1] if following else ""

    @staticmethod
    def _items(page: object) -> list[Json]:
        if not isinstance(page, list):
            raise TypeError("GitHub answered a list request with something else")
        return cast("list[Json]", page)

    def count(self, query: str) -> int:
        """How many items a search finds, in one request that asks for no items."""
        found, _ = self.get(f"/search/issues?q={urllib.parse.quote(query)}&per_page=1")
        page = _json(found)
        total = page.get("total_count")
        if (page.get("incomplete_results") is not False or not isinstance(total, int)
                or isinstance(total, bool) or total < 0):
            raise TypeError("GitHub answered a count request with something else")
        return total

    def within(self, query: str, field: str, start: datetime, end: datetime) -> Iterator[Json]:
        """Every item of a search whose ``field`` (closed, merged or created) is between two moments, both included.

        A search gives at most 1,000 results, so a longer time is read in halves.
        """
        part = f"{query} {field}:{start:%Y-%m-%dT%H:%M:%SZ}..{end:%Y-%m-%dT%H:%M:%SZ}"
        half = timedelta(seconds=(end - start) // timedelta(seconds=2))
        if half and self.count(part) > SEARCH_HALVES:
            yield from self.within(query, field, start, start + half)
            yield from self.within(query, field, start + half + timedelta(seconds=1), end)
        else:
            yield from self.search(part)

    def search(self, query: str) -> Iterator[Json]:
        return self.pages(f"/search/issues?q={urllib.parse.quote(query)}&sort=created&per_page=100")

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
        try:
            found, _ = self.get(path)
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


def _track(item: Thing, settings: Settings, github: GitHub, seen: dict[Key, Thing | None]) -> Thing | None:
    """The nearest track above an issue, through parents in any repository."""
    for _ in range(GITHUB_NESTING):
        key = item.parent
        if key is None:
            return None
        if key not in seen:
            seen[key] = github.one(key)
        if (parent := seen[key]) is None or is_track(parent, settings):
            return parent
        item = parent
    return None


def work_out(github: GitHub, repos: Sequence[str], rows: Mapping[str, Row], since: datetime | None,
             opened: datetime, claims: Iterable[Claim], settings: Settings, now: datetime,
             pool: ThreadPoolExecutor, frozen: Iterable[Key] = (),
             archived: Iterable[str] = (), tracks: Iterable[tuple[Thing, Sequence[Thing]]] = ()) -> tuple[Reading, list[Move]]:
    """Read GitHub and give the moves that bring ``rows`` up to date. ``opened`` is when the first run read.

    ``archived`` names the repositories (owner/name) that GitHub has made read-only. Nobody can finish an item that is
    still there, so one that has not ended is dropped, with the repository as its evidence; one moved out before the
    archive is followed to its new place as usual. Nothing in an archived repository starts.
    """
    reading = read_lists(github, repos, since, settings, pool)
    membership = {item.key: track for track, items in tracks for item in items}
    parents: dict[Key, Thing | None] = dict(reading.things)

    def track_of(item: Thing) -> Thing | None:
        if is_track(item, settings):
            return item
        if track := membership.get(item.key) or _track(item, settings, github, parents):
            return track
        # Keep the ledger's direct grouping even when the parent no longer has its track label.
        parent = parents.get(item.parent) if item.parent else None
        if parent and not parent.parent and parent.repo_name == settings.track_repository:
            return parent
        return None

    shut = {repo.lower() for repo in archived}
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
        if one.updated >= since or one.is_open is closed:
            return False
        track = track_of(one)
        return (one.id, one.key, str(track.key) if track else None) == (row.item, row.key, row.track)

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
        # Judged where it is now, so a transfer out of the repository before its archive is followed.
        archived_now = item.key.repo in shut
        if archived_now and (row is None or row.state in ENDED):
            return []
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
        proofs = _proofs(past) if item.closed and not item.is_pull and not item.not_planned else ()
        proof = next((found for key in proofs if ours(key)
                      and (found := reading.things.get(key) or github.one(key)) and found.merged), None)
        named = sorted((pull for pull in naming.values() if pull.author not in settings.ignored_authors
                        and ours(pull.key)), key=lambda pull: pull.created)
        if (item.key in frozen_keys and row is not None and row.state not in ENDED and item.is_open
                and not _holding(item, named, item_claims, settings)[0]):
            return []
        begun = starts(item, past, named, item_claims, settings, row.started if row else None)
        track = track_of(item)
        if not begun:
            if not item.closed or item.not_planned or not track or track.key == item.key or not is_track(track, settings):
                return []
            begun = [Event(f"{item.id}:closed", item.closed, item.closed_by)]
        if item.is_pull and item.is_open and not alone(item):
            issue = next(reading.things[key] for key in sorted(item.names) if key in reading.things)
            to = Stand(DROPPED, now, f"{issue.id}:named", owner=item.author, evidence=issue.url)
        else:
            to = stand(item, past, named, item_claims, begun, proof, settings, now)
        if archived_now and to.state not in ENDED:  # finished before the archive stays finished; nobody can finish the rest
            to = Stand(DROPPED, now, f"archived@{now.isoformat()}", owner=to.owner,
                       evidence=f"https://github.com/{item.key.repo}")
        return moves(row, item_id, item.key, item.kind, str(track.key) if track else None,
                     tuple(sorted(str(pull.key) for pull in named)), begun[0], to)

    return reading, [move for made in pool.map(look, [item for item in items if item not in settled]) for move in made]


def read_tracks(github: GitHub, settings: Settings, now: datetime,
                pool: ThreadPoolExecutor) -> list[tuple[Thing, list[Thing]]]:
    """The tracks of the plan, each with its descendants in depth-first order.

    It reads the track repository itself: the run's lists leave out authors and repositories that the plan must show.
    """
    since = now - PLAN_KEEPS
    path = f"/repos/{settings.org}/{settings.track_repository}/issues?sort=updated&direction=desc&per_page=100&state="
    found = {one.key: one for query in ("open", f"closed&since={since.strftime('%Y-%m-%dT%H:%M:%SZ')}")
             for one in map(thing, github.pages(path + query))
             if is_track(one, settings) and (one.closed is None or one.closed >= since)}
    tracks = [found[key] for key in sorted(found)]

    def direct(parent: Thing) -> list[Thing]:
        items = [thing(one) for one in github.pages(
            f"/repos/{parent.key.repo}/issues/{parent.key.number}/sub_issues?per_page=100")]
        count = len({item.key for item in items})
        if count < parent.sub_issues:  # GitHub leaves out what the token may not see
            raise ValueError(f"{parent.key} has {parent.sub_issues} sub-issues and {count} can be read")
        return items

    seen = set(found)

    def children(items: list[Thing], depth: int) -> Iterator[Thing]:
        for item in items:
            if item.key in seen or is_track(item, settings):
                continue
            seen.add(item.key)
            yield item
            if item.sub_issues and depth < GITHUB_NESTING:
                yield from children(direct(item), depth + 1)

    return [(track, list(children(items, 1))) for track, items in zip(tracks, pool.map(direct, tracks), strict=True)]


#: An RFC 3339 time: seconds, and a zone that is Z or a real offset; T and Z may be lower case (RFC 3339 § 5.6).
_RFC3339 = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", re.IGNORECASE | re.ASCII)


def _starts(description: str) -> datetime | None:
    """The start that a plan's description gives on its own ``starts: <RFC 3339 time>`` line, or ``None``.

    Read line by line, as people write it in any line ending; a value that is not exactly an RFC 3339 time gives none.
    """
    for line in description.splitlines():
        name, colon, value = line.partition(":")
        if colon and name.strip().lower() == "starts":
            value = value.strip()
            if not _RFC3339.fullmatch(value):
                return None
            try:
                return datetime.fromisoformat(value.upper().replace("Z", "+00:00"))
            except ValueError:  # a date that does not exist, such as 30 February
                return None
    return None


#: How many plans are kept: this week's and the one before, so a finished week's score stays to be read.
CYCLES_KEPT = 2
#: How deep GitHub nests sub-issues.
GITHUB_NESTING = 8


@dataclass
class Weeks:
    """Keep even empty milestones and the timelines behind the score for the sprint ledger."""

    starts: dict[str, datetime | None] = field(default_factory=dict)
    due: dict[str, str | None] = field(default_factory=dict)
    timelines: dict[str, list[Json]] = field(default_factory=dict)
    parents: dict[str, Thing] = field(default_factory=dict)
    used: dict[str, set[str]] = field(default_factory=dict)
    texts: dict[str, Json] = field(default_factory=dict)
    issues: dict[str, Thing] = field(default_factory=dict)


def _timeline(github: GitHub, key: Key) -> list[Json]:
    return list(github.pages(f"/repos/{key.repo}/issues/{key.number}/timeline?per_page=100"))


def _put(events: Sequence[Json], week: str) -> int | None:
    """Index of the last assignment, in GitHub order even for events in the same second.

    An event keeps the milestone's name of its time. So after a rename the last assignment before the removal counts, or the last of all.
    """
    def last(kind: str, before: int, title: str | None) -> int | None:
        return next((i for i in reversed(range(before)) if events[i].get("event") == kind
                     and title in (None, _json(events[i].get("milestone")).get("title"))), None)

    named, removed = last("milestoned", len(events), week), last("demilestoned", len(events), week)
    return named if named is not None else last("milestoned", len(events) if removed is None else removed, None)


def _added(events: Sequence[Json], put: int | None, start: datetime | None) -> bool:
    """Put on after the start. Before it, or when the timeline can't say: expected, so the score is never flattered."""
    on = _time(events[put]["created_at"]) if put is not None else None
    return bool(on and start and on > start)


def _ad_hoc_marks(events: Sequence[Json]) -> list[bool]:
    """In order, each time the ad-hoc label was put on (true) or taken off (false)."""
    return [event.get("event") == "labeled" for event in events
            if event.get("event") in ("labeled", "unlabeled") and _json(event.get("label")).get("name") == AD_HOC]


def _milestones(github: GitHub, settings: Settings) -> Weeks:
    if not settings.cycle_prefix:
        return Weeks()
    plans = sorted((one for one in github.pages(
        f"/repos/{settings.org}/{settings.track_repository}/milestones?state=all&per_page=100")
        if cast("str", one.get("title") or "").startswith(settings.cycle_prefix)),
        key=lambda one: cast("str", one.get("created_at") or ""), reverse=True)[:CYCLES_KEPT]
    weeks = Weeks()
    for one in plans:
        week = cast("str", one["title"])
        weeks.used[week] = set()
        weeks.due[week] = (cast("str | None", one.get("due_on")) or "")[:10] or None
        weeks.starts[week] = (_starts(cast("str | None", one.get("description")) or "")
                              or _time(one.get("created_at")))

    return weeks


def _read_weeks(github: GitHub, settings: Settings) -> Weeks:
    """Check for competing sprint issues before preparing any tables."""
    weeks = _milestones(github, settings)
    if not weeks.starts:
        return weeks
    texts = weeks.texts
    path = f"/repos/{settings.org}/{settings.track_repository}/issues?state=all&labels=sprint&per_page=100"
    for payload in github.pages(path):
        issue = thing(payload)
        if issue.is_pull or "sprint" not in issue.labels:
            continue
        for week in weeks.starts:
            if issue.title.startswith(week + ":"):
                if week in texts and texts[week]["node_id"] != issue.id:
                    raise ValueError("two sprint issues for one milestone")
                if payload["state"] not in ("open", "closed") or issue.is_open != (issue.closed is None):
                    raise ValueError("inconsistent sprint closing time")
                if payload["body"] is not None and not isinstance(payload["body"], str):
                    raise ValueError("invalid sprint body")
                texts[week] = payload

    return weeks


def cycle(github: GitHub, settings: Settings, pool: ThreadPoolExecutor,
          weeks: Weeks | None = None) -> list[dict[str, object]]:
    """Every issue on the newest weeks' plans, one row each: where it stands and whether it was added.

    A plan is a milestone of the track repository whose title starts with ``cycle_prefix``; the same title in another
    repository holds that repository's issues of the plan. An issue is added when the newest time it was put on the
    milestone (its timeline's ``milestoned`` event) is after the plan starts. Finished means closed as completed; one
    closed any other way stays expected and unfinished as not planned. The track is the issue's nearest ancestor that is
    a track, so work grouped under a sub-goal still counts toward the track above it.
    """
    weeks = weeks or _milestones(github, settings)
    starts = weeks.starts

    def members(title: str) -> list[Json]:
        if '"' in title:  # GitHub's search can't quote it, so its issues can't be found: fail rather than miss them
            raise ValueError("the plan title has a double quote, which GitHub's search can't hold")
        query = urllib.parse.quote(f'org:{settings.org} is:issue milestone:"{title}"')
        return [one for one in github.pages(f"/search/issues?q={query}&per_page=100")
                if _json(one.get("milestone")).get("title") == title]

    # A search can repeat an issue across its pages while results change: each issue is one row.
    for title in starts:
        for issue in map(thing, members(title)):
            weeks.issues[str(issue.key)] = issue
    seen: dict[Key, Thing | None] = {}

    def row(one: Thing) -> dict[str, object] | None:
        title = cast("str", one.milestone)
        track = _track(one, settings, github, seen)
        parent = None
        if track:
            parent = str(track.key)
            weeks.parents[parent] = track
            weeks.used[title].add(parent)
        if AD_HOC in one.labels:
            return None
        start = starts[title]
        events = weeks.timelines[str(one.key)] = _timeline(github, one.key)
        put = _put(events, title)
        on = _time(events[put]["created_at"]) if put is not None else None
        return {"table": "cycle", "milestone": title, "starts": start.isoformat() if start else None,
                "due": one.due, "item": str(one.key), "title": one.title, "url": one.url,
                "track": parent,
                # Finished only when GitHub says completed; any other close leaves it expected and unfinished.
                "state": one.cycle_state,
                "closed_at": one.closed.astimezone(timezone.utc).isoformat() if one.closed else None,
                "milestoned_at": on.astimezone(timezone.utc).isoformat() if on else None,
                "added": _added(events, put, start)}

    planned = (item for item in pool.map(row, weeks.issues.values()) if item is not None)
    return sorted(planned, key=lambda one: (str(one["starts"]), str(one["item"])), reverse=True)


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


def _landed_at(one: Thing, item: Json) -> datetime | None:
    if one.is_open:
        return None
    if item["state_reason"] is not None and not (one.completed or one.not_planned):
        raise ValueError("unknown issue close reason")
    return None if one.not_planned else one.closed


def settled(github: GitHub, settings: Settings, now: datetime) -> list[dict[str, object]]:
    """Every issue closed in the eight days before ``now``, newest first."""
    until = now.replace(microsecond=0)
    since = until - timedelta(days=8)
    rows: dict[str, dict[str, object]] = {}
    for item in github.within(f"org:{settings.org} is:issue", "closed", since, until):
        one = thing(item)
        if (one.is_pull or item["state"] != "closed" or one.closed is None or one.closed.tzinfo is None
                or one.closed < since or not one.id.strip()
                or type(one.key.number) is not int or one.key.number < 1
                or not re.fullmatch(r"[\w.-]+/[\w.-]+", one.key.repo)
                or one.url.lower() != f"https://github.com/{one.key.repo}/issues/{one.key.number}"):
            raise ValueError("GitHub's closed issue search returned an invalid issue")
        rows[one.id] = {"repo": one.key.repo, "number": one.key.number, "url": one.url,
                        "closed_at": item["closed_at"], "how": "completed" if _landed_at(one, item) else "not_planned"}
    return sorted(rows.values(), key=lambda row: str(row["closed_at"]), reverse=True)


def levels(github: GitHub, settings: Settings, now: datetime) -> dict[str, dict[str, object]] | None:
    """Recently updated labelled issues by permanent id, ordered by repository and number."""
    label = settings.levels_label
    if label is None:
        return None
    until = now.replace(microsecond=0)
    since = until - timedelta(days=28)
    query = f'org:{settings.org} is:issue label:"{label}" updated:>={since:%Y-%m-%dT%H:%M:%SZ}'
    rows: dict[str, dict[str, object]] = {}
    keys: dict[Key, str] = {}
    # Split by the time of creation, which no edit during the read can change.
    for item in itertools.chain(github.search(f"{query} created:<{since:%Y-%m-%dT%H:%M:%SZ}"),
                                github.within(query, "created", since, until)):
        body = item.get("body")
        if "body" not in item or (body is not None and not isinstance(body, str)):
            raise ValueError("invalid issue body")
        one = thing(item)
        key = one.key
        if ("pull_request" in item or item["state"] not in ("open", "closed") or not one.id.strip() or one.id in rows
                or not isinstance(item["updated_at"], str) or one.updated.tzinfo is None or one.updated < since
                or not isinstance(item["created_at"], str) or one.created.tzinfo is None or one.created > one.updated
                or (not one.is_open and (one.closed is None or one.closed.tzinfo is None
                                         or not one.created <= one.closed <= one.updated))
                or label.casefold() not in {name.casefold() for name in one.labels}
                or type(key.number) is not int or key.number < 1 or key in keys
                or not re.fullmatch(r"[\w.-]+/[\w.-]+", key.repo) or not key.repo.startswith(settings.org.lower() + "/")
                or one.url.lower() != f"https://github.com/{key.repo}/issues/{key.number}"):
            raise ValueError("GitHub's labelled issue search returned an invalid issue")
        landed = _landed_at(one, item)
        keys[key] = one.id
        count = issue_level.demands(body or "")
        rows[one.id] = {"repo": key.repo, "number": key.number, "demands": count,
                        "level": issue_level.level_for_count(count) if body and body.strip() else None,
                        "whole": issue_level.whole_reason(body or ""),
                        "written_at": one.created.astimezone(timezone.utc).isoformat(),
                        "landed_at": landed.astimezone(timezone.utc).isoformat() if landed else None}
    return {item: rows[item] for _, item in sorted(keys.items())}


@dataclass(frozen=True)
class ReviewWait:
    key: Key
    asked: datetime
    commit: str | None
    pull: Thing | None = None

    @property
    def name(self) -> str:
        return f"{self.key.repo}#{self.key.number}"

    def hours(self, now: datetime) -> float:
        return max(0.0, (now - self.asked).total_seconds() / 3600)

    def row(self, now: datetime) -> dict[str, object]:
        return {"table": "review", "pull": self.name, "title": self.pull.title if self.pull else None,
                "url": self.pull.url if self.pull else f"https://github.com/{self.key.repo}/pull/{self.key.number}",
                "commit": self.commit, "asked": self.asked.isoformat(), "hours": round(self.hours(now), 1),
                "items": [str(item) for item in sorted(self.pull.names)] if self.pull else []}


def review_figures(reviews: Sequence[ReviewWait], spec: Reviews, now: datetime, observed_at: datetime) -> list[Measurement]:
    oldest = round(reviews[0].hours(now), 1) if reviews else 0.0
    late = [one.name for one in reviews if one.hours(now) > spec.hours]
    detail = (f"waited more than {spec.hours:g} hours for a review: {', '.join(late[:NAMED])}"
              + (f" and {len(late) - NAMED} more" if len(late) > NAMED else ""))
    count_key, oldest_key = REVIEW_KEYS
    return [Measurement(key=count_key, state="ok", detail=str(len(reviews)), value=len(reviews),
                        observed_at=observed_at, max_age=MAX_AGE, final_at=min(now, observed_at)),
            Measurement(key=oldest_key, state="attention" if late else "ok",
                        detail=detail if late else f"longest wait {oldest:g} hours", value=oldest,
                        observed_at=observed_at, max_age=MAX_AGE, final_at=min(now, observed_at))]


def share(github: GitHub, settings: Settings, now: datetime) -> list[dict[str, object]]:
    """The merged count and the configured author's count for each of the last 14 days, newest first."""
    spec = settings.share
    if spec is None:
        return []
    zone = ZoneInfo(spec.zone)
    today = now.astimezone(zone).date()
    left_out = "".join(f" -repo:{settings.org}/{name}" for name in spec.left_out_repos)
    # GitHub reads a minus before a phrase as a word to find, and one ``in:title`` counts for the whole query.
    left_out += "".join(f' NOT "{phrase}"' for phrase in spec.left_out_titles)
    left_out += " in:title" if spec.left_out_titles else ""
    rows: list[dict[str, object]] = []
    for back in range(14):
        day = today - timedelta(days=back)
        start = datetime.combine(day, time.min, tzinfo=zone).astimezone(timezone.utc)
        end = (datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone).astimezone(timezone.utc)
               - timedelta(seconds=1))
        span = f"{start.strftime('%Y-%m-%dT%H:%M:%SZ')}..{end.strftime('%Y-%m-%dT%H:%M:%SZ')}"
        query = f"org:{settings.org} is:pr merged:{span}{left_out}"
        rows.append({"day": day.isoformat(), "merged": github.count(query),
                     "author": github.count(f"{query} author:{spec.author}")})
    return rows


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


def blockers(github: GitHub, tracks: Iterable[tuple[Thing, Sequence[Thing]]],
             pool: ThreadPoolExecutor) -> dict[Key, list[dict[str, object]]]:
    """What blocks each track item, as GitHub's issue dependencies say, with each blocker's live state."""
    blocked = [item for _, items in tracks for item in items if item.blocked_by]

    def read(item: Thing) -> list[dict[str, object]]:
        found = [thing(one) for one in github.pages(
            f"/repos/{item.key.repo}/issues/{item.key.number}/dependencies/blocked_by?per_page=100")]
        if len(found) < item.blocked_by:  # GitHub leaves out what the token may not see
            raise ValueError(f"{item.key} is blocked by {item.blocked_by} issues and {len(found)} can be read")
        return [{"item": str(one.key), "title": one.title, "url": one.url, "open": one.is_open} for one in found]

    return dict(zip((item.key for item in blocked), pool.map(read, blocked), strict=True))


def _track_fields(track: Thing, settings: Settings) -> dict[str, object]:
    return {"track": str(track.key), "title": track.title, "url": track.url,
            "goal": track.goal, "focus": settings.focus_label in track.labels,
            "priorities": None if track.priorities is None
            else [{"text": text, "state": state} for text, state in track.priorities]}


_SPRINT_REF = r"(?:[\w.-]+/)?[\w.-]+#[1-9]\d*"
_SUNDAY = re.compile(rf"-\s+({_SPRINT_REF}):\s*(\S.*)")
_VERDICT = re.compile(rf"-\s+({_SPRINT_REF}(?:,\s*{_SPRINT_REF})*):\s*"
                      rf"(?:rightly ad hoc|belonged to (no track|{_SPRINT_REF})):\s*(\S.*)")
_WHY = re.compile(r"^[ \t]*(?:Dropped|Moved|Not done):[ \t]*(\S.*)$", re.IGNORECASE | re.MULTILINE)


def _short(ref: str, org: str) -> str:
    return ref.lower().removeprefix(org.lower() + "/")


def _verdicts(body: str, org: str, items: dict[str, dict[str, object]], source: str, rejected: list[str]) -> None:
    section = (_section(body, "Ad hoc") or "").removeprefix("\n")
    for number, line in enumerate(section.splitlines(), 1):
        if not line.strip():
            continue
        match = _VERDICT.fullmatch(line.strip())
        names = [_short(name.strip(), org) for name in match[1].split(",")] if match else []
        # Identify the offending line without copying untrusted text to the log.
        if not match or not all(name in items for name in names):
            rejected.append(f"{source} Ad hoc line {number}")
            continue
        track = match[2]
        for name in names:
            items[name].update(verdict="planned" if track else "ad hoc", why=match[3],
                               track=_short(track, org) if track and track != "no track" else None)


def _sprint_items(week: str, weeks: Weeks, score: Sequence[Json], previous: Sequence[Json],
                  now: datetime) -> list[dict[str, object]]:
    start, due = weeks.starts[week], weeks.due[week]
    current = {str(row["item"]): {k: row[k] for k in ("item", "title", "url", "track", "state", "added")}
               for row in score if row["milestone"] == week}
    items: list[dict[str, object]] = []
    combined = {str(old["item"]): old for old in previous}
    combined.update(current)
    for name, row in combined.items():
        events = weeks.timelines[name]
        put = _put(events, week)
        after = events[put + 1:] if put is not None else []
        before, since = _ad_hoc_marks(events[:put or 0]), _ad_hoc_marks(after)
        one = weeks.issues.get(name)
        if name not in current and one and one.milestone == week:  # off the plan only by its ad-hoc label
            if before and before[-1] and all(since):  # since it was put on, it was never anything but ad hoc work
                continue
            row = {**row, "state": one.cycle_state, "added": _added(events, put, start)}
        elif name not in current:
            one = weeks.issues[name]
            removed = next((_time(event.get("created_at")) for event in after if event.get("event") == "demilestoned"
                            and _json(event.get("milestone")).get("title") == week), None)
            if start and (removed or now) < start:
                continue
            later = one.milestone != week and due and one.due and one.due > due
            row = {**row, "state": "moved" if later else "left"}
        reasons = [match[1].strip() for event in after if event.get("event") == "commented" and _counts_as_ours(event)
                   for match in _WHY.finditer(cast("str", event.get("body") or ""))]
        items.append({**row, "was_ad_hoc": any(before), "why": reasons[-1] if reasons else None})
    return items


def sprints(github: GitHub, settings: Settings, weeks: Weeks, score: Sequence[Json], tracks: Iterable[Thing],
            previous: Mapping[str, Json], now: datetime, rejected: list[str]) -> list[dict[str, object]]:
    running = next((week for week, start in weeks.starts.items() if (not start or start <= now)
                    and (not weeks.due[week] or str(weeks.due[week]) >= now.date().isoformat())), None)
    if running and not previous.get(running, {}).get("closed_at"):
        query = urllib.parse.quote(f"org:{settings.org} is:issue is:open label:{AD_HOC} no:milestone")
        for one in map(thing, github.pages(f"/search/issues?q={query}&per_page=100")):
            if one.is_open and not one.is_pull and not one.milestone and AD_HOC in one.labels:
                weeks.issues.setdefault(str(one.key), one)

    parents = {**weeks.parents, **{str(track.key): track for track in tracks}}
    result: list[dict[str, object]] = []
    for week, start in weeks.starts.items():
        old = previous.get(week, {})
        if old.get("closed_at"):
            continue
        text = weeks.texts.get(week, {})
        body = cast("str", text.get("body") or "")
        before = cast("list[Json]", old.get("items", []))
        # An issue off both plans no longer has a timeline in the score.
        for item in before:
            name = str(item["item"])
            if name not in weeks.timelines:
                repo, number = name.split("#")
                key = Key(f"{settings.org}/{repo}", int(number))
                found = weeks.issues.get(name) or github.one(key)
                if found is None:
                    raise ValueError("cannot locate an issue from the sprint")
                if found.milestone in weeks.starts and AD_HOC not in found.labels:
                    raise ValueError("milestone search missed a sprint issue")
                weeks.issues[name] = found
                weeks.timelines[name] = _timeline(github, found.key)
        items = _sprint_items(week, weeks, score, before, now)
        snapshot: list[dict[str, object]]
        if old and start and now >= start:
            snapshot = cast("list[dict[str, object]]", old["tracks"])
        else:
            sunday = {_short(match[1], settings.org): match[2] for line in (_section(body, "Tracks") or "").splitlines()
                      if (match := _SUNDAY.fullmatch(line.strip()))}
            snapshot = []
            for name, track in sorted(parents.items()):
                focus = track.is_open and settings.focus_label in track.labels
                if focus or name in weeks.used[week]:
                    snapshot.append({**_track_fields(track, settings), "focus": focus, "by_sunday": sunday.get(name)})
        extra: dict[str, dict[str, object]] = {}
        planned = {item["item"] for item in items}
        for name, one in sorted(weeks.issues.items()):
            if name not in planned and AD_HOC in one.labels and (one.milestone == week or (not one.milestone and one.is_open and week == running)):
                extra[name] = {"item": name, "title": one.title, "url": one.url, "state": one.cycle_state,
                               "opened": one.created.date().isoformat(), "begun": bool(one.milestone),
                               "verdict": None, "track": None, "why": None}
        _verdicts(body, settings.org, extra, f"{settings.track_repository}#{text.get('number')}", rejected)
        result.append({"week": week, "title": text.get("title"), "url": text.get("html_url"),
                       "starts": start.isoformat() if start else None, "due": weeks.due[week],
                       "tracks": snapshot, "items": items, "ad_hoc": list(extra.values()),
                       "retro": (_section(body, "Retro") or "").strip() or None,
                       "note": (_section(body, "Note") or "").strip() or None, "closed_at": text.get("closed_at")})
    return result


def _with_counts(row: Json) -> dict[str, object]:
    items = cast("list[Json]", row["items"])
    states = Counter(item["state"] for item in items)
    added = sum(bool(item["added"]) for item in items)
    begun = [one for one in cast("list[Json]", row["ad_hoc"]) if one["begun"]]
    counts = {key.replace(" ", "_"): states[key] for key in ("finished", "not planned", "moved", "left", "open")}
    if sum(counts.values()) != len(items):
        raise ValueError("unrecognized sprint item state")
    counts.update(planned=len(items) - added, added=added, ad_hoc=len(begun),
                  ad_hoc_finished=sum(one["state"] == "finished" for one in begun))
    return {**row, "counts": counts}


def lost(github: GitHub, settings: Settings, snapshots: Iterable[Json], tracks: Iterable[Thing], now: datetime) -> Measurement:
    current = {str(track.key): track for track in tracks}
    today = now.astimezone(timezone.utc).date()
    total = 0
    names: list[str] = []
    for row in snapshots:
        if row["closed_at"] or (row["due"] and date.fromisoformat(str(row["due"])) < today):
            continue
        for item in cast("list[Json]", row["items"]):
            if item["state"] == "left":
                total += 1
                names.append(f"{item['item']} left {row['week']}")
        for saved in cast("list[Json]", row["tracks"]):
            name = str(saved["track"])
            if name not in current:
                # A track can lose its goal or label while still open, or have closed before PLAN_KEEPS.
                repo, number = name.split("#")
                if repo != settings.track_repository or not number.isdecimal():
                    raise ValueError("invalid sprint track")
                found = github.one(Key(f"{settings.org}/{repo}", int(number)))
                if found is None:
                    raise ValueError("cannot locate a track from the sprint")
                current[name] = found
            track = current[name]
            if not track.is_open:
                continue
            before = saved["priorities"]
            if before is not None and not isinstance(before, list):
                raise ValueError("invalid sprint priorities")
            fewer = len(cast("list[object] | None", before) or ()) - len(track.priorities or ())
            if fewer > 0:
                total += fewer
                noun = "priority" if fewer == 1 else "priorities"
                names.append(f"{name} has {fewer} {noun} fewer than when the sprint began")
    return Measurement(key=LOST, state="attention" if total else "ok", value=total,
                       detail=", ".join(names[:NAMED]) or "0", observed_at=datetime.now(timezone.utc),
                       max_age=MAX_AGE, final_at=now)


def plan(tracks: Iterable[tuple[Thing, Sequence[Thing]]], rows: Mapping[str, Row], settings: Settings,
         now: datetime, ranks: Mapping[int, int] | None = None,
         blocked: Mapping[Key, list[dict[str, object]]] | None = None,
         reviews: Sequence[ReviewWait] | None = None) -> list[dict[str, object]]:
    """The rows of the console's plan page, which reads them by name. ``rank`` is null when unlisted or unknown."""
    places = {row.key: row for row in rows.values()}
    oldest: dict[Key, ReviewWait] = {}
    for review in reviews or ():
        if review.pull is None:
            continue
        for key in review.pull.names:
            _ = oldest.setdefault(key, review)
    made: list[dict[str, object]] = []
    for track, items in tracks:
        made.append({"table": "track", **_track_fields(track, settings),
                     "state": "open" if track.is_open else "closed", "due": track.due, "milestone": track.milestone,
                     "rank": (ranks or {}).get(track.key.number),
                     "most": settings.track_items, **_counts(items, rows, now)})
        for order, item in enumerate(items, 1):
            row = rows.get(item.id) or places.get(item.key)
            # Closed and never on the ledger: nothing proves the work, and it must not be offered as the next item.
            state, waits_for = ((row.state, row.waits_for) if row else ("not started", None) if item.is_open
                                else (DROPPED, None) if item.not_planned else (WAITING, "proof: it was closed without the ledger"))
            review = oldest.get(item.key)
            review_fields = {} if reviews is None else {"review_since": review.asked.isoformat() if review else None,
                                                        "review_url": review.pull.url if review and review.pull else None}
            made.append({
                "table": "item", "track": str(track.key), "item": str(item.key), "title": item.title, "url": item.url,
                "order": order, "state": state, "waits_for": waits_for, "blocked_by": (blocked or {}).get(item.key, []),
                "owner": row.owner if row else None, "until": row.until.isoformat() if row and row.until else None,
                "moved_at": (row.at if row else item.closed or item.created).astimezone(timezone.utc).isoformat(),
                **review_fields})
    return made


def paths(moves: Iterable[tuple[object, ...]]) -> list[dict[str, object]]:
    """Each move of ``PATHS`` as a row of ``paths.json``, keyed by where its item is now, as the plan's rows key it."""
    return [{"table": "move", "item": str(Key(cast("str", repo), cast("int", number))), "seq": seq, "from": was,
             "to": to, "waits_for": waits, "owner": owner, "evidence": evidence, "pulls": list(cast("list[str]", pulls)),
             "at": cast("datetime", at).astimezone(timezone.utc).isoformat()}
            for repo, number, seq, was, to, waits, owner, evidence, pulls, at in moves]


def disagreements(reading: Reading, rows: Mapping[str, Row], settings: Settings, archived: Iterable[str] = ()) -> list[str]:
    """The items on which the ledger and GitHub's lists differ, each with how. One in an ``archived`` repository can't."""
    wrong: list[str] = []
    places = {row.key: row for row in rows.values()}
    shut = {repo.lower() for repo in archived}
    for key, one in reading.things.items():
        if key.repo in shut:
            continue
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


def _sprint_rows(cursor: Cursor, console_schema: str) -> list[dict[str, object]]:
    from psycopg2 import sql
    from psycopg2.extras import register_default_json

    register_default_json(cursor)
    cursor.execute(sql.SQL("SELECT row_to_json(s) FROM {}.sprint s ORDER BY starts DESC NULLS LAST, due DESC, week DESC")
                   .format(sql.Identifier(console_schema)))
    return [row for (row,) in cast("list[tuple[dict[str, object]]]", cursor.fetchall())]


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


def _record_rows(s3: _RecordS3, bucket: str, path: str) -> tuple[datetime, list[Json]]:
    body = s3.get_object(Bucket=bucket, Key=path)["Body"].read()
    payload = _json(json.loads(body))
    ran_at = _time(payload.get("ran_at"))
    if ran_at is None or ran_at.tzinfo is None:
        raise ValueError("record has no readable ran_at")
    rows = payload.get("rows")
    if not isinstance(rows, list):
        raise ValueError("record has no rows list")
    return ran_at, [_json(value) for value in cast("list[object]", rows)]


def _record_item(row: Json) -> tuple[Key, datetime, datetime | None]:
    key = _record_key(row.get("item"))
    taken = _time(row.get("taken"))
    if key is None or taken is None or taken.tzinfo is None:
        raise ValueError("issue row has no readable item or taken")
    ended_value = row.get("ended")
    ended = _time(ended_value) if ended_value is not None else None
    if ended_value is not None and (ended is None or ended.tzinfo is None):
        raise ValueError("issue row has an unreadable ended")
    return key, taken, ended


_REVIEW_COMMIT = TypeAdapter(Sha | None)


def review_waits(bucket: str, spec: Reviews, now: datetime) -> tuple[datetime, list[ReviewWait]]:
    s3 = cast("_RecordS3", boto3.client("s3"))  # pyright: ignore[reportUnknownMemberType]  # boto3 has no stubs
    ran_at, rows = _record_rows(s3, bucket, spec.key)
    if not -CLOCK_SKEW <= now - ran_at <= MAX_AGE:
        raise ValueError("review record is not current")
    waits: list[ReviewWait] = []
    for row in rows:
        table = row.get("table")
        if not isinstance(table, str) or not table or table != table.strip():
            raise ValueError("review record has no readable table")
        if table != "issue":
            continue
        stage = row.get("stage")
        if not isinstance(stage, str) or not stage or stage != stage.strip():
            raise ValueError("review record has no stage")
        if stage != "reviewing":
            continue
        key, taken, ended = _record_item(row)
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", key.repo) or key.number < 1 or taken > ran_at + CLOCK_SKEW:
            raise ValueError("invalid review item or start")
        if ended is not None:
            if not taken <= ended <= ran_at + CLOCK_SKEW:
                raise ValueError("invalid review end")
            continue
        commit = _REVIEW_COMMIT.validate_python(row.get("commit"))
        waits.append(ReviewWait(key, taken.astimezone(timezone.utc), commit))
    return ran_at, sorted(waits, key=lambda one: (one.asked, one.key))


def read_claim_records(bucket: str, settings: Settings, now: datetime,
                       last_run: datetime | None = None,
                       closed: Iterable[Key] = ()) -> tuple[list[Claim], list[str], dict[str, set[Key]]]:
    """The claims in the configured records, the failures that make the books look, and the keys each failed
    record is known to hold. An ended row counts only if it ended after ``last_run`` and its issue is not
    already ``closed``."""
    claims: list[Claim] = []
    failures: list[str] = []
    failed: dict[str, set[Key]] = {}
    ended_closed = set(closed)
    s3: _RecordS3 | None = None
    for record in settings.claim_records:
        try:
            if s3 is None:
                s3 = cast("_RecordS3", boto3.client("s3"))  # pyright: ignore[reportUnknownMemberType]  # boto3 has no stubs
            ran_at, rows = _record_rows(s3, bucket, record.key)
            issues = (row for row in rows if row.get("table") == "issue")
            found = [Claim(key, record.owner, taken, ended) for key, taken, ended in map(_record_item, issues)]
        except Exception:  # noqa: BLE001 - one bad record must not stop the run
            failures.append(f"claim record {record.owner} ({record.key}) cannot be read")
            failed.setdefault(record.owner, set())
            continue
        if now - ran_at > MAX_AGE:
            failures.append(f"claim record {record.owner} ({record.key}) is more than an hour old")
            failed.setdefault(record.owner, set()).update(one.key for one in found if one.ended is None)
        else:
            claims.extend(
                one for one in found
                if one.ended is None or (
                    (last_run is None or one.ended > last_run) and one.key not in ended_closed))
    return claims, failures, failed


class _Product(BaseModel):
    product: str
    version: str | None
    live_since: AwareDatetime | None
    unknown: bool
    proven_since: AwareDatetime | None


class _LiveRow(BaseModel):
    repo: str
    pull: int
    merge_sha: Sha | None
    merged_at: AwareDatetime
    issues: list[str]
    products: list[_Product]
    included: dict[str, bool]


class _History(BaseModel):
    rows: list[_LiveRow]


def _previous_live(s3: _RecordS3, bucket: str, check_id: str) -> dict[Key, _LiveRow]:
    try:
        key = rehearsal.namespaced_key(rows_key(check_id, "live"), rehearsal.rehearsal_token())
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchKey":
            raise
        return {}
    # Only a first publication starts without history. Never replace unreadable proof.
    rows = _History.model_validate_json(body, strict=True).rows
    return {Key(row.repo, row.pull): row for row in rows}


def _deploy(payload: Json, spec: Deploy, now: datetime) -> tuple[str, datetime] | None:
    ran = _time(payload.get("ran_at"))
    if ran is None or ran.tzinfo is None or ran > now + CLOCK_SKEW:
        raise ValueError("invalid deploy time")
    if "valid_until" in payload:
        until = _time(payload["valid_until"])
    else:
        minutes = payload.get("cadence_minutes")
        if type(minutes) is not int or minutes <= 0:
            raise ValueError("invalid deploy cadence")
        until = ran + timedelta(minutes=minutes)
    if until is None or until.tzinfo is None or until <= now or until <= ran:
        raise ValueError("deploy record is not current")
    if "release" not in payload and "live_since" not in payload:
        return None
    release = _json(payload.get("release"))
    version = release.get("version")
    since = _time(payload.get("live_since"))
    if (release.get("package") != spec.package or not isinstance(version, str) or not VERSION.fullmatch(version)
            or since is None or since.tzinfo is None or since > min(now, ran) + CLOCK_SKEW):
        raise ValueError("invalid deploy release")
    return version, since


def _includes(github: GitHub, repo: str, sha: str, version: str) -> bool:
    result, _ = github.get(f"/repos/{repo}/compare/{sha}...{release_tag(version)}")
    status = cast("str", _json(result)["status"])
    return {"ahead": True, "identical": True, "behind": False, "diverged": False}[status]


_MERGE_SHA = TypeAdapter(Sha)


def live(github: GitHub, settings: Settings, now: datetime, bucket: str, check_id: str,
         problems: list[str]) -> list[dict[str, object]]:
    """Keep comparisons for immutable release tags and proof across gaps in observation."""
    s3 = cast("_RecordS3", boto3.client("s3"))  # pyright: ignore[reportUnknownMemberType]  # boto3 has no stubs
    previous = _previous_live(s3, bucket, check_id)
    deployed: dict[str, dict[str, tuple[str, datetime] | None]] = {}
    for source, spec in settings.deploys.items():
        try:
            body = s3.get_object(Bucket=bucket, Key=key_for(source))["Body"].read()
            payload = _json(json.loads(body))
            if payload.get("check_id", source) != source:
                raise ValueError("wrong deploy record")
            release = _deploy(payload, spec, datetime.now(timezone.utc))
        except Exception:  # noqa: BLE001 - one bad record affects only its product
            problems.append(f"deploy record {source} is unavailable or invalid")
            release = None
        deployed.setdefault(spec.repo.lower(), {})[spec.product] = release

    since = (now - timedelta(days=45)).replace(microsecond=0)
    rows: list[_LiveRow] = []
    for repo, releases in deployed.items():
        seen: set[Key] = set()
        answers = {row.merge_sha: row.included for row in previous.values() if row.repo == repo and row.merge_sha}
        failed: set[tuple[str, str]] = set()
        missing = 0
        for item in github.within(f"repo:{repo} is:pr", "merged", since, now):
            pull = thing(item)
            key = pull.key
            if key.repo != repo or key in seen:
                continue
            seen.add(key)
            old = previous.get(key)
            try:
                detail, _ = github.get(f"/repos/{repo}/pulls/{key.number}")
                sha = _MERGE_SHA.validate_python(_json(detail).get("merge_commit_sha"))
            except Exception:  # noqa: BLE001 - retry this pull next pass
                missing += 1
                sha = None
            if old and sha and old.merge_sha != sha:
                old = None
            prior = {one.product: one.proven_since for one in old.products} if old else {}
            saved = sha or (old.merge_sha if old else None)
            included = answers.setdefault(saved, {}) if saved else {}
            products: list[_Product] = []
            for product, release in releases.items():
                proven = prior.get(product)
                version = release[0] if release else None
                contains = None
                if sha and release:
                    version, activated = release
                    if version not in included and (sha, version) not in failed:
                        try:
                            included[version] = _includes(github, repo, sha, version)
                        except Exception:  # noqa: BLE001 - never cache a failed comparison
                            failed.add((sha, version))
                    contains = included.get(version)
                    if contains is not None:
                        proven = min(proven or activated, activated) if contains else None
                products.append(_Product(product=product, version=version, unknown=contains is None,
                                         live_since=proven if contains else None, proven_since=proven))
            rows.append(_LiveRow(repo=repo, pull=key.number, merge_sha=saved,
                                 merged_at=datetime.fromisoformat(cast("str", _json(item["pull_request"])["merged_at"])),
                                 issues=sorted(f"{issue.repo}#{issue.number}" for issue in pull.closes),
                                 products=products, included=included))
        if any(key.repo == repo and key not in seen and row.merged_at >= since for key, row in previous.items()):
            raise ValueError("GitHub search omitted a previously recorded merge")
        if missing:
            problems.append(f"{repo} missing merge details for {missing} pulls")
        if failed:
            problems.append(f"{repo} has {len(failed)} unavailable release comparisons")
    return [row.model_dump(mode="json") for row in sorted(rows, key=lambda row: row.merged_at, reverse=True)]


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
    repos = org_repos(settings.org, token)
    covered = [cast("str", repo["full_name"]) for repo in repos
               if not repo.get("archived") and cast("str", repo["name"]) not in settings.left_out]
    archived = [cast("str", repo["full_name"]) for repo in repos if repo.get("archived")]
    github = GitHub(token)
    spec = settings.reviews
    # Fail an incomplete review read before even preparing the database.
    reviewed_at, reviews = review_waits(bucket, spec, now) if spec is not None else (now, None)
    connect: Callable[[], Connection] | None = None
    rows: dict[str, Row] = {}
    previous: dict[str, Json] = {}
    weeks = _read_weeks(github, settings)
    rejected: list[str] = []
    since, opened, claims, last_run = None, now, [], None
    if publish:
        import psycopg2
        from psycopg2.extras import register_default_jsonb

        url = required_env("DATABASE_URL")
        connect = lambda: psycopg2.connect(url, connect_timeout=30, application_name=check_id)  # noqa: E731
        with closing(connect()) as conn, conn, conn.cursor() as cursor:
            prepare(cursor, console_schema)
            rows = current(cursor)
            cursor.execute("SELECT min(read_to), max(read_to) FROM nousergon.issue_pass")
            first, last = cast("tuple[datetime | None, datetime | None]", cursor.fetchone())
            since, opened, last_run = (last - OVERLAP if last else None), first or now, last
            claims = read_claims(cursor, settings)
            if weeks.starts:
                register_default_jsonb(cursor)
                cursor.execute("SELECT week, tracks, items, closed_at FROM nousergon.sprint WHERE week = ANY(%s)",
                               (list(weeks.starts),))
                previous = {name: {"tracks": saved, "items": items, "closed_at": closed}
                            for name, saved, items, closed in cast("list[tuple[str, object, object, object]]", cursor.fetchall())}
    record_claims, record_problems, record_failed = read_claim_records(
        bucket, settings, now, last_run, (row.key for row in rows.values() if row.state in ENDED))
    frozen = {key for keys in record_failed.values() for key in keys}
    for owner in record_failed:
        frozen.update(row.key for row in rows.values() if row.owner == owner and row.state == IN_PROGRESS)
    claims = [*claims, *record_claims]
    # The database is not connected while GitHub is read, which takes minutes on the first run.
    with ThreadPoolExecutor(READERS) as pool:
        tracks = read_tracks(github, settings, now, pool)
        reading, made = work_out(github, covered, rows, since, opened, claims, settings, now, pool, frozen=frozen,
                                 archived=archived, tracks=tracks)
        week = cycle(github, settings, pool, weeks)
        snapshots = sprints(github, settings, weeks, week, (track for track, _ in tracks), previous, now, rejected)
        blocked = blockers(github, tracks, pool)
    if reviews is not None:
        reviews = [replace(one, pull=reading.things.get(one.key)) for one in reviews]
    ranks = read_ranks(github, settings)
    landed = merged(github, settings, now)
    closed = settled(github, settings, now)
    rated = levels(github, settings, now)
    running = live(github, settings, now, bucket, check_id, record_problems) if settings.deploys else None
    shares = share(github, settings, now) if settings.share is not None else None
    broken: list[str] = []
    if connect:
        with closing(connect()) as conn, conn, conn.cursor() as cursor:
            if settings.cycle_prefix:
                # The plans were read outside the transaction. Never overwrite a concurrent pass with an older plan.
                cursor.execute("LOCK TABLE nousergon.sprint IN SHARE ROW EXCLUSIVE MODE")
                cursor.execute("SELECT max(read_to) FROM nousergon.issue_pass")
                if cursor.fetchone() != (last_run,) or (last_run and last_run > now):
                    raise ValueError("another ledger pass finished during the sprint read")
                for snapshot in snapshots:
                    cursor.execute(SAVE_SPRINT, {**snapshot, "run_id": run_id,
                                   **{key: json.dumps(snapshot[key]) for key in ("tracks", "items", "ad_hoc")}})
            if rated:
                # Lock rows in the same order even if an issue moved between overlapping reads.
                cursor.executemany(SAVE_LEVEL, [{**rated[item], "item": item, "read_to": now} for item in sorted(rated)])
            write(cursor, made, run_id, now)
            snapshots = [_with_counts(row) for row in _sprint_rows(cursor, console_schema)]
            rows = current(cursor)
            cursor.execute(BROKEN)
            broken = [f"{rows[item].key} has a break in its rows" for (item,) in cast("list[tuple[str]]", cursor.fetchall())]
            planned = [item.key for _, items in tracks for item in items]
            cursor.execute(PATHS, (now - timedelta(days=PATH_DAYS), [key.repo for key in planned],
                                   [key.number for key in planned]))
            steps = paths(cast("list[tuple[object, ...]]", cursor.fetchall()))
    else:
        rows = {move.row.item: move.row for move in made}
        steps = []
        snapshots = [_with_counts(row) for row in snapshots]
    losses = [lost(github, settings, snapshots, (track for track, _ in tracks), now)] if publish else []
    wrong = (record_problems + broken + disagreements(reading, rows, settings, archived)
             + (["the tracks' ranks can't be read"] if ranks is None else []))
    counts = figures(rows, now)
    print(json.dumps({"component": check_id, "step": "pass", "run_id": run_id, "first": since is None,
                      "repositories": len(covered), "reads": github.reads, "moves": len(made), **counts,
                      "tracks": len(tracks), "track_items": sum(len(items) for _, items in tracks),
                      "merged": len(landed), "rejected_ad_hoc": rejected,
                      "wrong": wrong}), flush=True)
    store_rows(check_id, plan(tracks, rows, settings, now, ranks, blocked, reviews), bucket=bucket, now=now, publish=publish)
    store_rows(check_id, landed, bucket=bucket, now=now, publish=publish, name="merged")
    store_rows(check_id, closed, bucket=bucket, now=now, publish=publish, name="settled")
    if rated is not None:
        store_rows(check_id, list(rated.values()), bucket=bucket, now=now, publish=publish, name="levels")
    if running is not None:
        store_rows(check_id, running, bucket=bucket, now=now, publish=publish, name="live")
    if reviews is not None:
        store_rows(check_id, [one.row(now) for one in reviews], bucket=bucket, now=now, publish=publish, name="reviews")
    if settings.cycle_prefix:
        store_rows(check_id, week, bucket=bucket, now=now, publish=publish, name="cycle")
        store_rows(check_id, snapshots, bucket=bucket, now=now, publish=publish, name="sprints")
    if connect:
        store_rows(check_id, steps, bucket=bucket, now=now, publish=publish, name="paths")
    if shares is not None:
        store_rows(check_id, shares, bucket=bucket, now=now, publish=publish, name="share")
    detail = f"does not balance: {', '.join(wrong[:NAMED])}" + (f" and {len(wrong) - NAMED} more" if len(wrong) > NAMED else "")
    ended = datetime.now(timezone.utc)
    return [
        Measurement(key="books", state="attention" if wrong else "ok",
                    detail=detail if wrong else f"{len(rows)} items agree with GitHub in {len(covered)} repositories, "
                           f"{github.reads} requests",
                    observed_at=ended, max_age=MAX_AGE, final_at=now),
        *(Measurement(key=key, state="ok", detail=f"{value:g}", value=value, observed_at=ended, max_age=MAX_AGE, final_at=now)
          for key, value in counts.items()),
        *losses,
        *(review_figures(reviews, spec, now, reviewed_at) if reviews is not None and spec is not None else [])]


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
    expected = EXPECTED + ((LOST,) if publish else ()) + (REVIEW_KEYS if settings.reviews is not None else ())
    return run_check(
        check_id, lambda: measure(settings, check_id, cast("str", args.console_schema), bucket, publish, now),
        label="Ledger of started issues", expected=expected, bucket=bucket,
        cadence_minutes=cast("int", args.cadence_minutes), grace_minutes=cast("int", args.grace_minutes), publish=publish)


if __name__ == "__main__":
    raise SystemExit(main())
