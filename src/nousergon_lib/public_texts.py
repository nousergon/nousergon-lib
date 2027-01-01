"""Find private text on public GitHub issues, pull requests and comments.

Read with GITHUB_TOKEN and scan with issue_rules.check_text (Gitleaks and AGENT_PR_PRIVATE_NAMES).
Read the past day on the first run, then overlap the last complete read by an hour and revisit
each outstanding finding. Without --publish print the rows and verdict. Never write to GitHub.
"""

from __future__ import annotations

import argparse
import importlib
import os
import re
from collections.abc import Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol, cast
from urllib.error import HTTPError
from urllib.parse import quote

from krepis.rehearsal import namespaced_key, rehearsal_token
from krepis.strict_config import json_document
from pydantic import AwareDatetime, BaseModel, Field, StrictBool, TypeAdapter

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.github_http import api_json
from nousergon_lib.issue_rules import Stopped, check_text
from nousergon_lib.run_check import DEFAULT_ROWS_NAME, Measurement, add_arguments, rows_key, run_check, store_rows

MAX_AGE = timedelta(hours=2)
PAGE = 100
OWNER = r"[A-Za-z0-9-]+"
NAME = r"(?!\.{1,2}(?:/|$))[A-Za-z0-9._-]+"
Kind = Literal["issue", "comment", "review_comment"]
PATHS: dict[Kind, str] = {"issue": "issues", "comment": "issues/comments", "review_comment": "pulls/comments"}


class _Body(Protocol):
    def read(self) -> bytes: ...
    def close(self) -> None: ...


class _S3(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> dict[str, _Body]: ...  # noqa: N803


class _Repository(BaseModel):
    private: StrictBool


class _Text(BaseModel):
    updated_at: AwareDatetime
    html_url: str
    title: str | None = None
    body: str | None


_PAGE = TypeAdapter(list[_Text])


class _Row(BaseModel, extra="forbid"):
    repo: str = Field(min_length=1)
    url: str = Field(min_length=1)
    kind: Kind
    found: list[str] = Field(min_length=1)


class _Rows(BaseModel, extra="forbid"):
    generated_utc: str
    rows: list[_Row]


def _previous(bucket: str, check_id: str, now: datetime) -> tuple[datetime, list[_Row]]:
    key = namespaced_key(rows_key(check_id, DEFAULT_ROWS_NAME), rehearsal_token())
    s3 = cast("_S3", importlib.import_module("boto3").client("s3"))
    try:
        stream = s3.get_object(Bucket=bucket, Key=key)["Body"]
    except Exception as exc:
        if getattr(exc, "response", {}).get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return now - timedelta(days=1), []
        raise
    with closing(stream):
        previous = _Rows.model_validate(json_document(stream.read().decode("utf-8")))
    generated = datetime.fromisoformat(previous.generated_utc)
    if generated > now:
        raise ValueError("rows from the future")
    return generated - timedelta(hours=1), previous.rows


class _OtherRepository(ValueError):
    """A valid GitHub page in another repository."""


def _address(repo: str, kind: Kind, url: str) -> str:
    """Map a GitHub page to its REST resource. Pull requests are also issues."""
    match = re.fullmatch(rf"https://github.com/({OWNER}/{NAME})/(issues|pull)/([1-9][0-9]*)"
                         r"(?:#(issuecomment-|discussion_r)([1-9][0-9]*))?", url, re.IGNORECASE | re.ASCII)
    if not match:
        raise ValueError("invalid GitHub page")
    target, page, number, anchor, comment = match.groups()
    if (kind == "issue" and not anchor or kind == "comment" and anchor == "issuecomment-"
            or kind == "review_comment" and page == "pull" and anchor == "discussion_r"):
        if target.lower() != repo.lower():
            raise _OtherRepository
        return f"/repos/{repo}/{PATHS[kind]}/{comment or number}"
    raise ValueError("wrong GitHub page for kind")


def _scan(name: str, kind: Kind, item: _Text) -> _Row | None:
    if kind == "issue" and "title" not in item.model_fields_set:
        raise ValueError("missing title")
    try:
        check_text("\n".join(part for part in (item.title, item.body) if part is not None))
    except Stopped as exc:
        if exc.outcome != "refused" or exc.reason != "private_text":
            raise
        return _Row(repo=name, url=item.html_url, kind=kind, found=cast("list[str]", exc.fields["found"]))
    return None


def _public(owner: str, name: str, token: str, since: str, pending: dict[str, Kind]) -> list[_Row]:
    repo = f"{owner}/{name}"
    found: dict[str, _Row] = {}
    for kind, path in PATHS.items():
        query = "state=all&" if kind == "issue" else ""
        page = 1
        while True:
            body, _ = api_json("GET", f"/repos/{repo}/{path}?{query}since={since}&per_page={PAGE}&page={page}", token)
            items = _PAGE.validate_python(body)
            for item in items:
                address = _address(repo, kind, item.html_url)
                _ = pending.pop(address, None)
                if row := _scan(name, kind, item):
                    found[address] = row
            if len(items) < PAGE:
                break
            page += 1
    for address, kind in pending.items():
        try:
            raw, _ = api_json("GET", address, token)
        except HTTPError as exc:
            if exc.code in (404, 410):
                continue
            raise
        item = _Text.model_validate(raw)
        try:
            current = _address(repo, kind, item.html_url)
        except _OtherRepository:
            # urllib followed a transfer. The text is gone from this repository.
            continue
        if current != address:
            raise ValueError("different GitHub resource")
        if row := _scan(name, kind, item):
            found[address] = row
    return [found[address] for address in sorted(found)]


def measure(owner: str, repos: Sequence[str], bucket: str, check_id: str, publish: bool,
            now: datetime) -> list[Measurement]:
    token = os.environ["GITHUB_TOKEN"]
    start, previous = _previous(bucket, check_id, now)
    names = {name.lower(): name for name in repos}
    pending: dict[str, dict[str, Kind]] = {name: {} for name in repos}
    for row in previous:
        name = names.get(row.repo.lower())
        address = _address(f"{owner}/{name or row.repo}", row.kind, row.url)
        if name is not None:
            pending[name][address] = row.kind
    since = quote(start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
    rows: list[_Row] = []
    measured: list[Measurement] = []
    for name in repos:
        try:
            body, _ = api_json("GET", f"/repos/{owner}/{name}", token)
            if _Repository.model_validate(body).private:
                state, detail = "ok", "private"
            else:
                findings = _public(owner, name, token, since, pending[name])
                rows.extend(findings)
                state = "attention" if findings else "ok"
                detail = "1 finding" if len(findings) == 1 else f"{len(findings)} findings"
        except Exception as exc:  # noqa: BLE001 - keep the last complete rows and withhold the text
            state, detail = "unknown", failure_location(exc)
        measured.append(Measurement(key=name, state=state, detail=detail, observed_at=now, max_age=MAX_AGE, final_at=now))
    if all(item.state != "unknown" for item in measured):
        store_rows(check_id, [row.model_dump() for row in rows], bucket=bucket, now=now, publish=publish)
    return measured


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.public_texts", description=__doc__)
    _ = parser.add_argument("--owner", required=True)
    _ = parser.add_argument("--repo", action="append", required=True)
    add_arguments(parser, check_id="public-texts")
    args = parser.parse_args(argv)
    owner = cast(str, args.owner)
    repos = tuple({name.lower(): name for name in cast("list[str]", args.repo)}.values())
    if not re.fullmatch(OWNER, owner) or any(not re.fullmatch(NAME, name) for name in repos):
        parser.error("expected a GitHub owner and repository names")
    bucket, check_id, publish = cast(str, args.bucket), cast(str, args.check_id), cast(bool, args.publish)
    now = datetime.now(UTC)
    return run_check(
        check_id, lambda: measure(owner, repos, bucket, check_id, publish, now),
        label="Public texts", expected=repos, bucket=bucket, cadence_minutes=cast(int, args.cadence_minutes),
        grace_minutes=cast(int, args.grace_minutes), publish=publish,
    )


if __name__ == "__main__":
    raise SystemExit(main())
