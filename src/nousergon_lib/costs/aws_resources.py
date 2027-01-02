"""Every AWS resource with what AWS itself advises for it, so that nothing unused keeps costing.

Run with ``--config FILE [--publish]`` once a day. ``run_check`` owns the verdict and ``ops/checks/<check_id>/latest.json``; this module
adds ``as_of``, ``resources`` and the totals ``resource_count``, ``with_advice`` and ``monthly_savings_usd``.

The list is that of Resource Explorer's default view in the region that gathers the others. It is read with ``ListResources``, which needs
the permission of ``Search`` and has no limit, while ``Search`` ends after 1,000 resources. The advice is that of Cost Optimization Hub,
which gives the best one for each resource. A figure that AWS doesn't give is null, never 0. If either can't be read in full, nothing is listed.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal, NamedTuple, Protocol, cast
from uuid import uuid4

import boto3  # pyright: ignore[reportMissingTypeStubs] - untyped SDK
from botocore.exceptions import ClientError  # pyright: ignore[reportMissingTypeStubs] - untyped SDK
from pydantic import Field

from nousergon_lib.check_settings import CheckSettings
from nousergon_lib.config_refusal import config_refusal
from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.step_log import step_log
from nousergon_lib.yaml_strict import safe_load_unique

MAX_AGE = timedelta(hours=6)
RESOURCES, ADVICE = "Resource Explorer", "Cost Optimization Hub"
#: Cost Optimization Hub answers in this region alone, for all of them.
HUB_REGION = "us-east-1"

Name = Annotated[str, Field(pattern=r"^\S+$")]
Item = Mapping[str, object]


class AwsResourcesConfig(CheckSettings):
    checks_bucket: Name
    #: The region whose index of Resource Explorer gathers those of the others.
    aggregator_region: Name
    #: Both reads go through this role.
    role_arn: Annotated[str, Field(pattern=r"^arn:aws[a-z-]*:iam::\d{12}:role/\S+$")]


class Row(NamedTuple):
    arn: str
    type: str | None
    region: str | None
    service: str | None
    name: str
    action: str | None = None
    current: str | None = None
    summary: str | None = None
    monthly_cost_usd: float | None = None
    monthly_savings_usd: float | None = None
    advice_as_of: str | None = None
    """When AWS made the advice, which can be days before this run."""


class _Pages(Protocol):
    def paginate(self) -> Iterable[Mapping[str, object]]: ...


class Client(Protocol):
    def get_paginator(self, name: str) -> _Pages: ...


#: Gives the client of a service in a region.
Clients = Callable[[str, str], Client]


def borrowed(role_arn: str) -> Clients:
    """Clients with the rights of a role."""
    lent = cast("dict[str, dict[str, str]]", boto3.client("sts").assume_role(RoleArn=role_arn, RoleSessionName="aws-resources"))["Credentials"]  # pyright: ignore[reportUnknownMemberType] - SDK boundary

    def client(service: str, region: str) -> Client:
        return cast(Client, boto3.client(  # pyright: ignore[reportUnknownMemberType] - SDK boundary
            service, region_name=region, aws_access_key_id=lent["AccessKeyId"], aws_secret_access_key=lent["SecretAccessKey"],
            aws_session_token=lent["SessionToken"]))
    return client


def _items(client: Client, operation: str, key: str) -> list[Item]:
    """What all pages hold. A page without the list is a cut answer."""
    return [item for page in client.get_paginator(operation).paginate() for item in cast("list[Item]", page[key])]


def _text(item: Item, key: str) -> str | None:
    value = item.get(key)
    return value if isinstance(value, str) and value else None


def _usd(item: Item, key: str) -> float | None:
    value = item.get(key)
    if value is None:
        return None
    if item.get("currencyCode", "USD") != "USD":
        raise ValueError("an amount is not in US dollars")
    if not isinstance(value, float | int) or not math.isfinite(value):
        raise ValueError("an amount is no number")
    return float(value)


def _tag(item: Item) -> str | None:
    """The tag ``Name``."""
    for prop in cast("list[Item]", item.get("Properties") or []):
        if prop.get("Name") == "tags":
            for tag in cast("list[Item]", prop.get("Data") or []):
                if tag.get("Key") == "Name":
                    return _text(tag, "Value")
    return None


def _last(arn: str) -> str:
    return re.split(r"[/:]", arn)[-1] or arn


def listed(item: Item) -> Row:
    """A resource of Resource Explorer."""
    arn = cast(str, item["Arn"])
    return Row(arn, _text(item, "ResourceType"), _text(item, "Region"), _text(item, "Service"), _tag(item) or _last(arn))


def advised(item: Item) -> Row:
    """A piece of advice, as the row of a resource that isn't listed. Advice to buy a plan has no resource, and is known by its own id."""
    arn = _text(item, "resourceArn") or _text(item, "resourceId") or cast(str, item["recommendationId"])
    parts = arn.split(":")
    made = cast("datetime | None", item.get("lastRefreshTimestamp"))
    return Row(arn, _text(item, "currentResourceType"), _text(item, "region"), parts[2] if parts[0] == "arn" and len(parts) > 2 else None, _last(arn),
               action=_text(item, "actionType"), current=_text(item, "currentResourceSummary"), summary=_text(item, "recommendedResourceSummary"),
               monthly_cost_usd=_usd(item, "estimatedMonthlyCost"), monthly_savings_usd=_usd(item, "estimatedMonthlySavings"),
               advice_as_of=made.astimezone(timezone.utc).isoformat() if made else None)


def joined(resources: Iterable[Row], advice: Iterable[Row]) -> tuple[list[Row], int]:
    """Every resource once, the largest savings first and those without advice last, by type. And how many have advice."""
    def savings(row: Row) -> float:
        return -math.inf if row.monthly_savings_usd is None else row.monthly_savings_usd

    best: dict[str, Row] = {}
    for row in advice:
        if row.arn not in best or savings(row) > savings(best[row.arn]):
            best[row.arn] = row
    known = {row.arn: row for row in resources}
    first = [one._replace(type=known[arn].type, region=known[arn].region, service=known[arn].service, name=known[arn].name) if arn in known else one
             for arn, one in best.items()]
    rest = [row for arn, row in known.items() if arn not in best]
    return [*sorted(first, key=lambda row: (-savings(row), row.arn)), *sorted(rest, key=lambda row: (row.type or "", row.arn))], len(first)


def document(resources: Iterable[Row], advice: Iterable[Row], now: datetime) -> dict[str, object]:
    """What is published beside the verdict. The savings are null if those of one piece of advice are unknown."""
    rows, with_advice = joined(resources, advice)
    savings = [row.monthly_savings_usd for row in rows[:with_advice]]
    return {"as_of": now.isoformat(), "resource_count": len(rows), "with_advice": with_advice,
            "monthly_savings_usd": None if None in savings else float(sum((Decimal(str(one)) for one in savings), Decimal(0))),
            "resources": [row._asdict() for row in rows]}


def _reason(exc: Exception) -> str:
    """AWS's own code for the error. Its message can name an account or a policy."""
    if isinstance(exc, ClientError):
        code = cast("dict[str, dict[str, str]]", exc.response).get("Error", {}).get("Code", "")
        return code if re.fullmatch(r"[\w.]+", code) else "an error without a code"
    return failure_location(exc)


class Check:
    """One run: what it read, and what it adds to the record."""

    def __init__(self, config: AwsResourcesConfig, now: datetime, run_id: str) -> None:
        self._config: AwsResourcesConfig = config
        self._now: datetime = now
        self._run_id: str = run_id
        self._rows: dict[str, list[Row]] = {}

    def _read(self, service: str, clients: Clients) -> list[Row]:
        if service == RESOURCES:
            rows = [listed(item) for item in _items(clients("resource-explorer-2", self._config.aggregator_region), "list_resources", "Resources")]
            if not rows:
                # The role that reads is a resource too, so an empty list is that of a view without an index.
                raise ValueError("the list is empty")
            return rows
        return [advised(item) for item in _items(clients("cost-optimization-hub", HUB_REGION), "list_recommendations", "items")]

    def measure(self) -> list[Measurement]:
        measured: list[Measurement] = []
        for service in (RESOURCES, ADVICE):
            state: Literal["ok", "unknown"]
            try:
                self._rows[service] = self._read(service, borrowed(self._config.role_arn))
                state, detail = "ok", f"{len(self._rows[service])} read"
            except Exception as exc:  # noqa: BLE001 - no service text is published
                state, detail = "unknown", _reason(exc)
            step_log(self._config.check_id, "read", self._run_id, service=service, state=state, detail=detail)
            measured.append(Measurement(key=service, state=state, detail=detail, observed_at=self._now, max_age=MAX_AGE, final_at=self._now))
        return measured

    def document(self) -> dict[str, object]:
        return document(self._rows[RESOURCES], self._rows[ADVICE], self._now)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.costs.aws_resources", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--publish", action="store_true", help="publish the check record")
    args = parser.parse_args(argv)
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())
    try:
        config = AwsResourcesConfig.model_validate(safe_load_unique(args.config.read_text(encoding="utf-8")))
    except Exception as exc:  # noqa: BLE001 - parser messages can expose config values
        print(json.dumps({"step": "config", "run_id": run_id, "error": config_refusal(exc, AwsResourcesConfig)}), flush=True)
        return 1
    check = Check(config, datetime.now(timezone.utc), run_id)
    return run_check(
        config.check_id, check.measure, label="AWS resources and what AWS advises", expected=frozenset({RESOURCES, ADVICE}),
        bucket=config.checks_bucket, cadence_minutes=config.cadence_minutes, grace_minutes=config.grace_minutes, publish=args.publish,
        document=check.document)


if __name__ == "__main__":
    sys.exit(main())
