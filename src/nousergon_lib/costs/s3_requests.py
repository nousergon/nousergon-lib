"""Count yesterday's S3 requests by caller, from the buckets' server access logs: who makes the S3 request bill?

Run with ``--config FILE [--publish]`` once a day. ``run_check`` owns the verdict and ``ops/checks/<check_id>/latest.json``; this module
adds ``day``, ``as_of``, ``rows`` (the largest groups of bucket, operation, key prefix and requester), ``totals`` by tier and ``unparsed``.

A day is that of the log objects' names, in S3's simple form ``<log_prefix>YYYY-mm-DD-HH-MM-SS-<unique>``. S3 names an object when it
delivers it, mostly within a few hours of the requests, so a day also holds the last requests of the day before, and each request is in
exactly one day. S3 promises no complete log; the counts show who asks, and the bill what it costs.

``estimated_usd`` is an estimate from two configured prices. AWS bills PUT, COPY, POST and lists in the first tier, GET and the rest in
the second, and nothing for a DELETE. Nothing else of a line is published: no account id, address, request id or query.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Annotated, Literal, NamedTuple, Protocol, cast
from uuid import uuid4

import boto3  # pyright: ignore[reportMissingTypeStubs] - untyped SDK
from pydantic import BaseModel, ConfigDict, Field

from nousergon_lib.check_settings import CheckSettings
from nousergon_lib.config_refusal import config_refusal
from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.step_log import step_log
from nousergon_lib.yaml_strict import safe_load_unique

LARGEST = 50
MAX_AGE = timedelta(hours=6)
#: Log objects are small and many.
READERS = 16
Tier = Literal["tier1", "tier2", "free"]
TIERS: tuple[Tier, ...] = ("tier1", "tier2", "free")
#: A line of S3 in three parts, each field by its kind, so that a cut or foreign line doesn't count. Between them stand the texts of the
#: caller, which may hold quotes: owner, bucket, time, address, requester, request id, operation and key; then, behind the request, its
#: status, error, bytes sent, size, total time and turn-around time; then, behind the agent, seven fields, and two that are newer.
START = re.compile(r"\S+ (?P<bucket>\S+) \[\d\d/[A-Z][a-z]{2}/\d{4}:\d\d:\d\d:\d\d [+-]\d{4}\] \S+ (?P<requester>\S+) \S+"
                   + r" (?P<operation>[A-Z0-9]+(?:\.[A-Z0-9_]+)+) (?P<key>\S+) ")
MEASURED = re.compile(r'["-] (?:\d{3}|-) \S+(?: (?:\d+|-)){4} ["-]')
REST = re.compile(r'(?: \S+){7,}')
#: The reads that AWS bills as lists.
LISTS = frozenset({"REST.GET.BUCKET", "REST.GET.BUCKETVERSIONS", "REST.GET.SERVICE", "REST.GET.UPLOADS", "REST.GET.UPLOAD"})
#: The callers that have a name of ours. A federated user's is chosen by whoever asked for the session.
CALLER = re.compile(r"arn:[a-z-]+:(?:sts::\d{12}:assumed-role/(?P<role>[\w+=,.@-]+)/.+|iam::\d{12}:(?:user|role)/(?:.*/)?(?P<own>[\w+=,.@-]+))")
ACCOUNT = re.compile(r"(?<!\d)\d{12}(?!\d)")

Name = Annotated[str, Field(pattern=r"^\S+$")]
Price = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class Logs(BaseModel):
    """Where one bucket's log is delivered."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    log_bucket: Name
    log_prefix: Name


class S3RequestsConfig(CheckSettings):
    checks_bucket: Name
    logs: Annotated[list[Logs], Field(min_length=1)]
    #: How many parts of a key name its group.
    key_depth: Annotated[int, Field(ge=1)] = 3
    #: US dollars for 1,000 requests.
    tier1_per_1000: Price
    tier2_per_1000: Price


class Group(NamedTuple):
    bucket: str
    operation: str
    key_prefix: str
    requester: str


class _Body(Protocol):
    def read(self) -> bytes: ...


class _Pages(Protocol):
    def paginate(self, *, Bucket: str, Prefix: str) -> Iterable[Mapping[str, object]]: ...  # noqa: N803 - boto3's names


class S3(Protocol):
    def get_paginator(self, name: str) -> _Pages: ...
    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, object]: ...  # noqa: N803 - boto3's names


def requester_name(requester: str) -> str:
    """A role's or a user's own name. What else S3 writes can name an account or a person, and stays out."""
    if requester == "-":
        return "anonymous"
    found = CALLER.fullmatch(requester)
    return (found["role"] or found["own"]) if found else "other"


def tier(operation: str) -> Tier:
    """Which price a request has. A line that is no caller's request of its own has none: S3's own work, each object of a batch delete,
    the reading half of a copy."""
    source, _, rest = operation.partition(".")
    if source not in ("REST", "WEBSITE", "SOAP") or rest.startswith("DELETE.") or operation.endswith("_GET"):
        return "free"
    return "tier1" if operation in LISTS or rest.startswith(("PUT.", "COPY.", "POST.")) else "tier2"


def _request(line: str) -> re.Match[str] | None:
    """The start of a line that is whole."""
    start = START.match(line)
    return start if start and MEASURED.search(line, start.end()) and REST.fullmatch(line.rpartition('"')[2]) else None


def count(text: str, key_depth: int) -> tuple[Counter[Group], int]:
    """The requests of one log object by group, and how many lines aren't in S3's format."""
    *lines, rest = text.split("\n")
    groups, unparsed = Counter[Group](), int(bool(rest))  # a line without its end is cut
    for line in lines:
        if not line.strip():
            continue
        if (found := _request(line)) is None:
            unparsed += 1
            continue
        prefix = "/".join(found["key"].split("/")[:key_depth])
        groups[Group(*(ACCOUNT.sub("<account>", part) for part in (
            found["bucket"], found["operation"], prefix, requester_name(found["requester"]))))] += 1
    return groups, unparsed


def document(groups: Mapping[Group, int], unparsed: int, config: S3RequestsConfig, day: date, now: datetime) -> dict[str, object]:
    """What is published. The totals are of all groups, also of those that are too small for a row."""
    prices: dict[Tier, Decimal] = {"tier1": Decimal(str(config.tier1_per_1000)), "tier2": Decimal(str(config.tier2_per_1000)), "free": Decimal(0)}

    def usd(which: Tier, requests: int) -> float:
        return float(prices[which] * requests / 1000)

    totals = dict.fromkeys(TIERS, 0)
    for group, requests in groups.items():
        totals[tier(group.operation)] += requests
    largest = sorted(groups.items(), key=lambda item: (-item[1], item[0]))[:LARGEST]
    return {
        "day": day.isoformat(), "as_of": now.isoformat(), "unparsed": unparsed,
        "rows": [{**group._asdict(), "count": requests, "estimated_usd": usd(tier(group.operation), requests)} for group, requests in largest],
        "totals": {which: {"count": requests, "estimated_usd": usd(which, requests)} for which, requests in totals.items()},
    }


def _read(s3: S3, bucket: str, key_depth: int, key: str) -> tuple[Counter[Group], int] | None:
    try:
        body = cast(_Body, s3.get_object(Bucket=bucket, Key=key)["Body"])
        return count(body.read().decode("utf-8", errors="replace"), key_depth)
    except Exception:  # noqa: BLE001 - counted by the caller, without the service's words
        return None


class Check:
    """One run: what it measured, and what it adds to the record."""

    def __init__(self, config: S3RequestsConfig, s3: S3, now: datetime, run_id: str) -> None:
        self._config: S3RequestsConfig = config
        self._s3: S3 = s3
        self._now: datetime = now
        self._run_id: str = run_id
        self._day: date = now.astimezone(timezone.utc).date() - timedelta(days=1)
        self._groups: Counter[Group] = Counter()
        self._unparsed: int = 0

    def _log(self, logs: Logs) -> tuple[Literal["ok", "unknown"], str]:
        pages = self._s3.get_paginator("list_objects_v2").paginate(Bucket=logs.log_bucket, Prefix=f"{logs.log_prefix}{self._day}-")
        keys = [cast(str, item["Key"]) for page in pages for item in cast("list[dict[str, object]]", page.get("Contents", []))]
        if not keys:
            return "unknown", f"no access logs for {self._day}"
        with ThreadPoolExecutor(READERS) as readers:
            read = list(readers.map(partial(_read, self._s3, logs.log_bucket, self._config.key_depth), keys))
        if failed := read.count(None):
            return "unknown", f"{failed} of {len(keys)} log objects of {self._day} could not be read"
        requests = unparsed = foreign = 0
        for groups, lines in (one for one in read if one is not None):
            self._groups.update(groups)
            requests += groups.total()
            unparsed += lines
            foreign += not groups
        self._unparsed += unparsed
        if foreign:
            return "unknown", f"{foreign} of {len(keys)} log objects of {self._day} hold no request in S3's format"
        return "ok", f"{requests} requests on {self._day}; {unparsed} lines are not in S3's format"

    def measure(self) -> list[Measurement]:
        measured: list[Measurement] = []
        for key, logs in keyed(self._config).items():
            try:
                state, detail = self._log(logs)
            except Exception as exc:  # noqa: BLE001 - one bad log stays its own, and no service text is published
                state, detail = "unknown", failure_location(exc)
            step_log(self._config.check_id, "read", self._run_id, log=key, state=state, detail=detail)
            measured.append(Measurement(key=key, state=state, detail=detail, observed_at=self._now, max_age=MAX_AGE, final_at=self._now))
        return measured

    def document(self) -> dict[str, object]:
        return document(self._groups, self._unparsed, self._config, self._day, self._now)


def keyed(config: S3RequestsConfig) -> dict[str, Logs]:
    """Each log under its place in the configuration. Its bucket and prefix can hold an account id, and the key is published."""
    return {f"log {place}": logs for place, logs in enumerate(config.logs, 1)}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.costs.s3_requests", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--publish", action="store_true", help="publish the check record")
    args = parser.parse_args(argv)
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())
    try:
        config = S3RequestsConfig.model_validate(safe_load_unique(args.config.read_text(encoding="utf-8")))
    except Exception as exc:  # noqa: BLE001 - parser messages can expose config values
        print(json.dumps({"step": "config", "run_id": run_id, "error": config_refusal(exc, S3RequestsConfig)}), flush=True)
        return 1
    check = Check(config, cast(S3, boto3.client("s3")), datetime.now(timezone.utc), run_id)  # pyright: ignore[reportUnknownMemberType] - SDK boundary
    return run_check(
        config.check_id, check.measure, label="S3 requests by caller", expected=frozenset(keyed(config)), bucket=config.checks_bucket,
        cadence_minutes=config.cadence_minutes, grace_minutes=config.grace_minutes, publish=args.publish, document=check.document)


if __name__ == "__main__":
    sys.exit(main())
