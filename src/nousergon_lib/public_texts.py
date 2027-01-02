"""Check public GitHub issues, pulls and comments, including earlier findings.

Use --owner OWNER and repeat --repo NAME. Without --bucket, use the research
bucket from NE_ENV_REGISTRY for the selected environment. Reads with GITHUB_TOKEN and uses
issue_rules.check_text (Gitleaks, AGENT_PR_PRIVATE_NAMES and AGENT_PR_PRIVATE_TEXT). Only --publish
replaces the S3 checkpoint, after the complete verdict has been published.
"""

from __future__ import annotations

import argparse
import importlib
import os
import re
from collections import defaultdict
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, BinaryIO, Protocol, cast
from urllib.error import HTTPError
from urllib.parse import urlencode

from botocore.exceptions import ClientError  # pyright: ignore[reportMissingTypeStubs]  # no inline types
from krepis.strict_config import json_document
from pydantic import BaseModel, Field

from nousergon_lib import env, issue_rules, rehearsal
from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.github_http import api_json, github_time
from nousergon_lib.run_check import DEFAULT_ROWS_NAME, Measurement, add_arguments, rows_key, run_check, store_rows

PAGE = 100
FIRST_LOOKBACK = timedelta(days=1)
OWNER = r"(?=[^/]{1,39}/)[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*"
NAME = r"(?!\.{1,2}(?:/|$))[A-Za-z0-9._-]{1,100}"
FULL = rf"{OWNER}/{NAME}"
NUMBER = r"[1-9][0-9]*"
# GitHub's issues endpoint also serves pulls and their conversation comments.
LISTINGS = {
    "issue": ("issues", rf"(?:issues|pull)/({NUMBER})"),
    "comment": ("issues/comments", rf"(?:issues|pull)/{NUMBER}#issuecomment-({NUMBER})"),
    "review-comment": ("pulls/comments", rf"pull/{NUMBER}#discussion_r({NUMBER})"),
}


class _S3(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> dict[str, BinaryIO]: ...  # noqa: N803 - boto3's names


class _Repo(BaseModel):
    id: int = Field(gt=0)
    full_name: str
    private: bool


class _Row(BaseModel):
    repo: str
    url: str
    kind: str
    found: list[Annotated[str, Field(pattern=r"^[\w.-]+ in line [1-9][0-9]*$")]] = Field(min_length=1)


class _Checkpoint(BaseModel):
    generated_utc: str
    rows: list[_Row]


class _Item(BaseModel):
    html_url: str
    updated_at: str
    title: str | None = None
    body: str | None


def _checkpoint(bucket: str, check_id: str, now: datetime) -> tuple[datetime, list[_Row]]:
    key = rehearsal.namespaced_key(rows_key(check_id, DEFAULT_ROWS_NAME), rehearsal.rehearsal_token())
    s3 = cast("_S3", importlib.import_module("boto3").client("s3"))
    try:
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchKey":
            raise
        return now - FIRST_LOOKBACK, []
    saved = _Checkpoint.model_validate(json_document(body.decode()), strict=True)
    at = datetime.fromisoformat(saved.generated_utc)
    if at.tzinfo is None or at > now:
        raise ValueError("invalid checkpoint time")
    return at.astimezone(UTC) - timedelta(hours=1), saved.rows


def _address(kind: str, url: str) -> tuple[str, str]:
    endpoint, page = LISTINGS[kind]
    match = re.fullmatch(rf"https://github\.com/({FULL})/{page}", url)
    if not match:
        raise ValueError("invalid GitHub page")
    return match[1].lower(), f"{endpoint}/{match[2]}"


def _metadata(full: str, token: str) -> _Repo:
    data, _ = api_json("GET", f"/repos/{full}", token)
    repo = _Repo.model_validate(data, strict=True)
    if not re.fullmatch(FULL, repo.full_name):
        raise ValueError("invalid repository")
    return repo


def _outstanding(rows: list[_Row], cache: dict[str, _Repo | None],
                 token: str) -> tuple[dict[int, dict[str, str]], str]:
    error = ""
    pending: dict[int, dict[str, str]] = defaultdict(dict)
    configured = {repo.id for repo in cache.values() if repo}
    for row in rows:
        full, resource = _address(row.kind, row.url)
        if full.split("/")[1] != row.repo.lower():
            raise ValueError("wrong saved repository")
        if full not in cache:
            try:
                cache[full] = _metadata(full, token)
            except Exception as exc:  # noqa: BLE001 - still recheck other saved repositories
                if not isinstance(exc, HTTPError) or exc.code not in (404, 410):
                    error = failure_location(exc)
                cache[full] = None
        repo = cache[full]
        if repo and repo.id in configured:
            pending[repo.id][resource] = row.kind
    return pending, error


def _listing(root: str, endpoint: str, since: datetime, token: str) -> Iterator[_Item]:
    params = {"since": since.strftime("%Y-%m-%dT%H:%M:%SZ"), "per_page": str(PAGE)}
    if endpoint == "issues":
        params["state"] = "all"
    page = 1
    while True:
        query = urlencode({**params, "page": page})
        data, _ = api_json("GET", f"{root}/{endpoint}?{query}", token)
        if not isinstance(data, list):
            raise ValueError("expected a list")
        batch = cast(list[object], data)
        for item in batch:
            yield _Item.model_validate(item, strict=True)
        if len(batch) < PAGE:
            return
        page += 1


def _scan(full: str, since: datetime, pending: dict[str, str], token: str) -> list[_Row]:
    root = f"/repos/{full}"
    items: dict[str, tuple[str, _Item]] = {}

    def include(kind: str, item: _Item, expected: str | None = None) -> None:
        source, resource = _address(kind, item.html_url)
        if source != full.lower():
            if expected is not None:
                return  # A transfer. Only the destination's listings may supply its text.
            raise ValueError("wrong listing repository")
        if expected is not None and resource != expected:
            raise ValueError("wrong recheck resource")
        if kind == "issue" and "title" not in item.model_fields_set:
            raise ValueError("missing title")
        _ = github_time(item.updated_at)
        items[resource] = kind, item

    for kind, (endpoint, _) in LISTINGS.items():
        for item in _listing(root, endpoint, since, token):
            include(kind, item)

    for resource, kind in pending.items():
        if resource in items:
            continue
        try:
            data, _ = api_json("GET", f"{root}/{resource}", token)
        except HTTPError as exc:
            if exc.code in (404, 410):
                continue
            raise
        include(kind, _Item.model_validate(data, strict=True), resource)

    rows: list[_Row] = []
    for kind, item in items.values():
        parts = (item.title, item.body) if kind == "issue" else (item.body,)
        try:
            issue_rules.check_text("\n".join(part for part in parts if part is not None))
        except issue_rules.Stopped as exc:
            if exc.reason != "private_text":
                raise
            rows.append(_Row.model_validate({
                "repo": full.split("/")[1], "url": item.html_url, "kind": kind, "found": exc.fields["found"],
            }, strict=True))
    return rows


def measure(owner: str, repos: Sequence[str], bucket: str, check_id: str, now: datetime,
            rows: list[dict[str, object]]) -> list[Measurement]:
    token = os.environ["GITHUB_TOKEN"]
    now = now.astimezone(UTC)
    cache: dict[str, _Repo | None] = {}
    errors: dict[str, str] = {}
    for name in repos:
        full = f"{owner}/{name}"
        if full.lower() in cache:
            continue
        try:
            repo = _metadata(full, token)
            cache[full.lower()] = repo
        except Exception as exc:  # noqa: BLE001 - keep reading independent repositories
            cache[full.lower()] = None
            errors[full.lower()] = failure_location(exc)

    configured = {name: cache[f"{owner}/{name}".lower()] for name in repos}
    for repo in configured.values():
        if repo:
            cache.setdefault(repo.full_name.lower(), repo)
    history_error = ""
    try:
        since, saved = _checkpoint(bucket, check_id, now)
        pending, history_error = _outstanding(saved, cache, token)
    except Exception as exc:  # noqa: BLE001 - no public scan can vouch for missing history
        history_error = failure_location(exc)
        since, pending = now - FIRST_LOOKBACK, {}

    # Visibility can change between two alias lookups. Never let lookup order
    # decide whether to scan a repository or discard its outstanding findings.
    visibility: dict[int, set[bool]] = defaultdict(set)
    for repo in cache.values():
        if repo:
            visibility[repo.id].add(repo.private)

    results: dict[int, Measurement] = {}
    measured: list[Measurement] = []
    for name, repo in configured.items():
        if repo and repo.id in results:
            measured.append(results[repo.id].model_copy(update={"key": name}))
            continue
        if not repo:
            state, detail = "unknown", errors[f"{owner}/{name}".lower()]
        elif len(visibility[repo.id]) > 1:
            state, detail = "unknown", "inconsistent repository visibility"
        elif repo.private:
            state, detail = "ok", "private"
        else:
            try:
                findings = _scan(repo.full_name, since, pending.get(repo.id, {}), token)
                rows.extend(row.model_dump() for row in findings)
                state, detail = "attention" if findings else "ok", f"{len(findings)} findings"
                if history_error:
                    state, detail = "unknown", history_error
            except Exception as exc:  # noqa: BLE001 - a partial scan must not advance the checkpoint
                state, detail = "unknown", failure_location(exc)
        result = Measurement(key=name, state=state, detail=detail, observed_at=now,
                             max_age=timedelta(hours=2), final_at=now)
        measured.append(result)
        if repo:
            results[repo.id] = result
    if history_error and all(item.state == "ok" for item in measured):
        raise ValueError("unreadable checkpoint")
    return measured


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.public_texts", description=__doc__)
    _ = parser.add_argument("--owner", required=True)
    _ = parser.add_argument("--repo", action="append", required=True)
    add_arguments(parser, check_id="public-texts", require_bucket=False)
    args = parser.parse_args(argv)
    owner, repos = cast(str, args.owner), tuple(dict.fromkeys(cast("list[str]", args.repo)))
    if not all(re.fullmatch(FULL, f"{owner}/{name}") for name in repos):
        parser.error("invalid owner or repository")
    bucket = cast("str | None", args.bucket)
    if bucket is None:
        try:
            bucket = env.resolve().bucket("research")
        except env.EnvRegistryError as exc:
            parser.error(f"cannot resolve --bucket: {failure_location(exc)}")
    check_id, publish = cast(str, args.check_id), cast(bool, args.publish)
    now = datetime.now(UTC)
    rows: list[dict[str, object]] = []

    def save() -> None:
        store_rows(check_id, rows, bucket=bucket, now=now, publish=publish)

    def read() -> list[Measurement]:
        measured = measure(owner, repos, bucket, check_id, now, rows)
        if not publish and all(item.state != "unknown" for item in measured):
            save()
        return measured

    return run_check(check_id, read, label="Public texts", expected=repos, bucket=bucket,
                     cadence_minutes=cast(int, args.cadence_minutes), grace_minutes=cast(int, args.grace_minutes),
                     publish=publish, on_published=save)


if __name__ == "__main__":
    raise SystemExit(main())
