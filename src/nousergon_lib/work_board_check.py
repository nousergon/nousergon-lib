"""Compare Work's open cards with GitHub REST, which returns the closure reason and time.

Schedule with --cadence-minutes 1440. GITHUB_TOKEN needs issue read access.
Use --owner for repo#number cards without a GitHub issue URL.
For each Gen track, check the item from the most recently taken lead run.
Shipru also reviews pull requests that have no issue, so its cards may name one; another source's card may not.
"""

from __future__ import annotations

import argparse
import importlib
import re
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Protocol, cast
from urllib.error import HTTPError

from krepis.rehearsal import namespaced_key, rehearsal_token
from krepis.strict_config import json_document
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from nousergon_lib import run_check
from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.github_http import api_json, github_time
from nousergon_lib.required_env import required_env
from nousergon_lib.run_check import CLOCK_SKEW, Measurement

_LIMIT = 400
_MAX_AGE = timedelta(hours=2)
_REPO = r"[A-Za-z0-9][A-Za-z0-9-]*/(?!\.{1,2}[/#])[A-Za-z0-9_.-]+"
_ROOT = rf"https://github\.com/({_REPO})"
_PULL = re.compile(rf"{_ROOT}/pull/[1-9][0-9]*")
_ISSUE = re.compile(rf"{_ROOT}/issues/([1-9][0-9]*)")
_KEY = re.compile(rf"({_REPO})#([1-9][0-9]*)")
_Row = dict[str, object]


class _Record(BaseModel):
    model_config = ConfigDict(strict=True)

    generated: str = Field(validation_alias=AliasChoices("generated_utc", "ran_at"))
    valid_until: str | None = None
    status: Literal["ok", "attention"] = "ok"
    rows: list[_Row]


class _Body(Protocol):
    def read(self) -> bytes: ...
    def close(self) -> None: ...


class _S3(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> dict[str, _Body]: ...  # noqa: N803


@dataclass(frozen=True)
class _Card:
    source: str
    issue: str
    state: str
    bad_pull: bool = False
    #: When what the card says was last true, if that is earlier than its record: a lead run that ended says no more.
    until: datetime | None = None

    @property
    def key(self) -> str:
        return f"{self.source}:{self.issue}"


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing text")
    return value


def _time(value: object) -> datetime:
    stamp = datetime.fromisoformat(_text(value))
    if stamp.tzinfo is None:
        raise ValueError("missing time zone")
    return stamp


def _issue(row: _Row, owner: str | None) -> str:
    ref = row.get("issue", row.get("item"))
    if isinstance(ref, int) or ref is None:
        ref = f"{_text(row['repo'])}#{ref if ref is not None else row['number']}"
    key = _text(ref)
    if match := _ISSUE.fullmatch(key):
        key = f"{match[1]}#{match[2]}"
    elif "issue" not in row and row.get("table", row.get("kind")) == "issue":
        key = key.partition(":")[0]
    if row.get("url"):
        match = _ISSUE.fullmatch(_text(row["url"]))
        if not match:
            raise ValueError("invalid issue URL")
        full = f"{match[1]}#{match[2]}".lower()
        if key.lower() not in (full, full.partition("/")[2]):
            raise ValueError("issue and URL disagree")
        key = full
    elif "/" not in key:
        key = f"{_text(owner)}/{key}"
    if not _KEY.fullmatch(key):
        raise ValueError("invalid issue")
    return key.lower()


def _cards(source: str, rows: list[_Row], owner: str | None) -> Iterator[_Card]:
    latest: dict[str, tuple[datetime, _Row]] = {}
    conflicts: set[str] = set()
    for row in rows:
        table = _text(row.get("table", row.get("kind")))
        if source == "ledger" and table == "item":
            state = _text(row["state"])
            if state in ("done", "dropped") or (state == "waiting" and _text(row["waits_for"]).startswith("proof")):
                continue
            if state not in ("not started", "in progress", "waiting"):
                raise ValueError("unknown ledger state")
            yield _Card(source, _issue(row, owner), state)
        elif source == "shipru" and table == "issue":
            if row.get("ended"):
                _ = _time(row["ended"])
                continue
            stage = _text(row["stage"])
            if stage in ("landed", "already_done", "stopped", "withdrawn"):
                continue
            if not re.fullmatch("[a-z][a-z0-9_-]*", stage):
                raise ValueError("invalid stage")
            pull = row.get("pull")
            bad = pull is not None and (not isinstance(pull, str) or not _PULL.fullmatch(pull))
            yield _Card(source, _issue(row, owner), stage, bad)
        elif source == "gen" and table == "lead_run":
            track = _text(row["track"])
            try:
                stamp = _time(row["taken"])
            except KeyError as exc:
                raise ValueError("missing lead run time") from exc
            if track in latest and stamp == latest[track][0] and row["item"] != latest[track][1]["item"]:
                conflicts.add(track)
            if track not in latest or stamp > latest[track][0]:
                conflicts.discard(track)
                latest[track] = stamp, row
    if conflicts:
        raise ValueError("conflicting latest lead runs")
    for _, row in latest.values():
        if row["item"] is not None:
            yield _Card(source, _issue(row, owner), "lead_run", until=_time(row["ended"]) if row.get("ended") else None)


def _github(issue: str, token: str) -> tuple[str, datetime | None, bool]:
    """What is wrong with an open card for this issue, since when if that is known, and whether it is a pull request."""
    repo, number = issue.split("#")
    try:
        data, _ = api_json("GET", f"/repos/{repo}/issues/{number}", token)
    except HTTPError as exc:
        if exc.code not in (403, 404):
            raise
        return f"cannot be read (HTTP {exc.code})", None, False
    if not isinstance(data, dict):
        raise ValueError("missing issue")
    result = cast("_Row", data)
    if type(result["number"]) is not int or result["number"] != int(number):
        raise ValueError("unexpected issue")
    pull = "pull_request" in result
    if result["state"] == "open" and result["closed_at"] is None:
        return "", None, pull
    closed = github_time(result["closed_at"])
    if result["state"] != "closed" or closed is None:
        raise ValueError("invalid closure")
    reason = result["state_reason"]
    if reason not in ("completed", "not_planned", "duplicate", None):
        raise ValueError("invalid state reason")
    return f"closed but shown open (state_reason={reason}, closed_at={result['closed_at']})", closed, pull


# Per issue, each card with its state and the time it speaks of: its record's, or the end of its lead run.
_Board = dict[str, dict[str, tuple[str, datetime]]]


def _measure(board: _Board, findings: dict[str, str], error: str, now: datetime, expires: dict[str, datetime]) -> Iterator[Measurement]:
    if error:
        yield Measurement(key="board", state="unknown", detail=error, observed_at=now, final_at=now, max_age=_MAX_AGE)
        return
    # run_check judges age at the end, including time spent retrying GitHub.
    for source, deadline in expires.items():
        yield Measurement(key=source, state="ok", detail="record fresh", observed_at=now, final_at=now, max_age=deadline - now)
    for key, detail in findings.items():
        yield Measurement(key=key, state="attention", detail=detail, observed_at=now, final_at=now, max_age=_MAX_AGE)
    token = required_env("GITHUB_TOKEN")
    for issue, cards in board.items():
        try:
            fault, since, pull = _github(issue, token)
        except (KeyError, TypeError, ValueError) as exc:  # one answer that can't be judged must not hide the other cards
            for key in cards:
                yield Measurement(key=key, state="unknown", detail=f"GitHub's answer can't be judged: {failure_location(exc)}",
                                  observed_at=now, final_at=now, max_age=_MAX_AGE)
            continue
        for key, (state, written) in cards.items():
            if pull and not key.startswith("shipru:"):
                yield Measurement(key=key, state="attention", detail=f"{state}: names a pull request, not an issue",
                                  observed_at=now, final_at=now, max_age=_MAX_AGE)
                continue
            # A card can't know of a closure that came after the time it speaks of.
            bad = bool(fault) and (since is None or since <= written)
            yield Measurement(key=key, state="attention" if bad else "ok", detail=f"{state}: {fault or 'open'}",
                              observed_at=now, final_at=now, max_age=_MAX_AGE)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.work_board_check", description=__doc__)
    sources = ("ledger", "shipru", "gen")
    for source in sources:
        _ = parser.add_argument(f"--{source}-key", required=True)
    _ = parser.add_argument("--owner")
    run_check.add_arguments(parser, check_id="work-board")
    args = parser.parse_args(argv)
    bucket = cast(str, args.bucket)
    now = datetime.now(timezone.utc)
    board: _Board = {}
    findings: dict[str, str] = {}
    expires: dict[str, datetime] = {}
    error = ""
    # Declare every card before run_check measures it. Protect the S3 reads just as run_check protects HTTP.
    with run_check._text_withheld():  # pyright: ignore[reportPrivateUsage] - same guard while declaring keys
        source = "board"
        try:
            s3 = cast("_S3", importlib.import_module("boto3").client("s3"))
            token = rehearsal_token()
            keys = {name: namespaced_key(cast(str, getattr(args, f"{name}_key")), token) for name in sources}
            if len(set(keys.values())) != len(sources):
                raise ValueError("each source needs its own record")
            for source, key in keys.items():
                with closing(s3.get_object(Bucket=bucket, Key=key)["Body"]) as body:
                    record = _Record.model_validate(json_document(body.read().decode()))
                generated = _time(record.generated)
                expires[source] = generated + _MAX_AGE
                if record.valid_until is not None:
                    expires[source] = min(expires[source], _time(record.valid_until))
                if expires[source] <= now:
                    error = f"{source} record stale"
                    break
                if generated > now + CLOCK_SKEW:
                    raise ValueError("future record")
                for card in _cards(source, record.rows, cast("str | None", args.owner)):
                    # A broken pull link and a closed issue can both need attention on one card.
                    if card.bad_pull:
                        findings[f"shipru-pull:{card.issue}"] = "pull link not a pull request"
                    if card.issue not in board and len(board) == _LIMIT:
                        findings["limit"] = f"GitHub issue limit reached ({_LIMIT})"
                        continue
                    board.setdefault(card.issue, {})[card.key] = card.state, card.until or generated
        except Exception as exc:  # noqa: BLE001 - publish even a failed board read
            error = f"{source} record missing or unreadable: {failure_location(exc)}"
    if not board:
        error = error or "no open cards to check"
    expected = ("board",) if error else (*sources, *findings, *(key for cards in board.values() for key in cards))
    return run_check.run_check(
        cast(str, args.check_id), lambda: _measure(board, findings, error, now, expires),
        label="Work board", expected=expected, bucket=bucket, publish=cast(bool, args.publish),
        cadence_minutes=cast(int, args.cadence_minutes), grace_minutes=cast(int, args.grace_minutes),
    )


if __name__ == "__main__":
    raise SystemExit(main())
