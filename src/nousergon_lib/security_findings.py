"""Which security findings are open across the organization and its hosts?

    python -m nousergon_lib.security_findings --config FILE [--publish]

Each run reads five sources and publishes one measurement per source. A source with an open finding is
``attention`` with a ``condition`` of its own, so that the alert sorter routes each source apart; one that
cannot be read is ``unknown``, never ``ok``. An open finding always pages. Only current evidence can make a source
``ok``: the GitHub lists are read live, and an image scan or a host's patch scan counts as clean only if it ended within ``cadence_minutes``.

``dependabot``       open Dependabot alerts of the organization, one family per repository and package
``code_scanning``    open code scanning alerts, one family per repository and rule
``secret_scanning``  open secret scanning alerts, one family per repository and secret type
``images``           the newest image of each container registry repository, from its newest finished scan
``patch``            the configured hosts' missing or failed patches, from each host's newest patch scan

Basic image scanning runs only when an image is pushed, so an image that stays in the registry is never
checked against a newer advisory. After reading the scans, each run starts a new scan of every newest image,
which the next run reads. A repeated scan within a day is refused by the registry, and counts as started.

The config file is YAML (:class:`Config`)::

    check_id: security-findings
    bucket: example-bucket
    cadence_minutes: 10080
    grace_minutes: 360
    organization: example-org
    region: us-east-1
    hosts: [i-0123456789abcdef0]

``hosts`` is configuration, so a replaced host must not silently drop out of the count: an id the service refuses
makes ``patch`` unknown, and a host without a clean patch scan within ``cadence_minutes`` is ``not scanned``.

``GH_TOKEN`` must read the organization's Dependabot, code scanning and secret scanning alerts. The host's role
needs ``ecr:DescribeRepositories``, ``ecr:DescribeImages``, ``ecr:DescribeImageScanFindings``,
``ecr:StartImageScan`` and ``ssm:DescribeInstancePatchStates``. A detail names a family and how many findings
it holds, never a secret's value or a finding's text.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import sys
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Protocol, cast

import yaml
from pydantic import Field, StringConstraints

from nousergon_lib.check_settings import CheckSettings
from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.github_http import api_json
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.yaml_strict import safe_load_unique

Text = Annotated[str, StringConstraints(min_length=1)]
KEYS = ("dependabot", "code_scanning", "secret_scanning", "images", "patch")
#: Families named in one detail; the rest are counted.
NAMED = 40
#: How the registry refuses a second scan of one image within a day; botocore versions name it differently.
QUOTA = {"LimitExceededException", "ScanQuotaExceededException"}


class Config(CheckSettings):
    """The operator's config file."""

    bucket: Text
    organization: Text
    region: Text
    hosts: Annotated[list[Text], Field(min_length=1)]


Get = Callable[[str], tuple[object, str]]
Json = dict[str, object]


class Paginator(Protocol):
    def paginate(self, **kwargs: object) -> Iterable[Json]: ...


class Ecr(Protocol):
    def get_paginator(self, name: str) -> Paginator: ...
    def describe_image_scan_findings(self, *, repositoryName: str, imageId: dict[str, str]) -> Json: ...  # noqa: N803
    def start_image_scan(self, *, repositoryName: str, imageId: dict[str, str]) -> object: ...  # noqa: N803


class Ssm(Protocol):
    def get_paginator(self, name: str) -> Paginator: ...


def _obj(value: object) -> Json:
    return cast("Json", value) if isinstance(value, dict) else {}


def _list(value: object) -> list[Json]:
    items: list[object] = cast("list[object]", value) if isinstance(value, list) else []
    return [_obj(item) for item in items if _obj(item)]


def _pages(get: Get, path: str) -> Iterator[Json]:
    """Every item of a listed GitHub path, page by page."""
    while path:
        page, link = get(path)
        if not isinstance(page, list):
            raise ValueError(f"{path.split('?')[0]} did not answer with a list")
        yield from _list(cast("list[object]", page))
        following = re.search(r'<([^>]+)>; rel="next"', link)
        path = following[1] if following else ""


def _field(item: Json, *names: str) -> str:
    value: object = item
    for name in names:
        value = _obj(value).get(name)
    return value if isinstance(value, str) and value else "unknown"


def _families(items: Iterable[tuple[str, str]]) -> dict[str, dict[str, int]]:
    """``{family: {severity: count}}`` from ``(family, severity)`` pairs."""
    out: dict[str, dict[str, int]] = {}
    for family, severity in items:
        counts = out.setdefault(family, {})
        counts[severity.lower()] = counts.get(severity.lower(), 0) + 1
    return out


def _detail(families: dict[str, dict[str, int]], what: str) -> str:
    if not families:
        return f"no open {what}"
    named = [f"{family} ({', '.join(f'{n} {s}' for s, n in sorted(counts.items()))})"
             for family, counts in sorted(families.items())]
    more = len(named) - NAMED
    return f"{len(named)} with open {what}: " + "; ".join(named[:NAMED]) + (f"; and {more} more" if more > 0 else "")


def github_families(get: Get, organization: str) -> dict[str, dict[str, dict[str, int]]]:
    """The open alerts of the organization's three alert lists, by source and family."""
    base = f"/orgs/{organization}"
    # An archived repository is read-only: nobody can fix its alerts, so counting them would keep the check red for good.
    archived = {_field(r, "full_name") for r in _pages(get, f"{base}/repos?type=all&per_page=100") if r.get("archived")}

    def repo(alert: Json) -> str:
        return _field(alert, "repository", "full_name")

    def live(path: str) -> Iterator[Json]:
        return (a for a in _pages(get, path) if repo(a) not in archived)

    dependabot = _families(
        (f"{repo(a)} {_field(a, 'dependency', 'package', 'ecosystem')}/{_field(a, 'dependency', 'package', 'name')}",
         _field(a, "security_advisory", "severity"))
        for a in live(f"{base}/dependabot/alerts?state=open&per_page=100"))
    code = _families(
        (f"{repo(a)} {_field(a, 'rule', 'id')}",
         _field(a, "rule", "security_severity_level") if _obj(a.get("rule")).get("security_severity_level")
         else _field(a, "rule", "severity"))
        for a in live(f"{base}/code-scanning/alerts?state=open&per_page=100"))
    # A leaked secret can be used until it is revoked, whatever its type.
    secret = _families((f"{repo(a)} {_field(a, 'secret_type')}", "critical")
                       for a in live(f"{base}/secret-scanning/alerts?state=open&per_page=100"))
    return {"dependabot": dependabot, "code_scanning": code, "secret_scanning": secret}


def image_families(ecr: Ecr, since: datetime) -> tuple[dict[str, dict[str, int]], list[str]]:
    """``(families, problems)`` from the newest finished scan of each repository's newest image, then a new scan.

    A newest image without a scan finished after `since` is a family of its own (``not scanned``): an older clean
    scan never saw the newer advisories, so it is no proof the image is clean. An older scan's findings still count.
    """
    families: dict[str, dict[str, int]] = {}
    problems: list[str] = []
    repositories = [_field(r, "repositoryName") for page in ecr.get_paginator("describe_repositories").paginate()
                    for r in _list(page.get("repositories"))]
    for name in repositories:
        images = [i for page in ecr.get_paginator("describe_images").paginate(repositoryName=name)
                  for i in _list(page.get("imageDetails"))]
        if not images:
            continue
        newest = max(images, key=lambda i: cast("datetime", i["imagePushedAt"]))
        image = {"imageDigest": _field(newest, "imageDigest")}
        try:
            found = ecr.describe_image_scan_findings(repositoryName=name, imageId=image)
            status = _field(found, "imageScanStatus", "status")
            completed = _obj(found.get("imageScanFindings")).get("imageScanCompletedAt")
            counts = _obj(_obj(found.get("imageScanFindings")).get("findingSeverityCounts"))
        except Exception as exc:  # noqa: BLE001 - an image that was never scanned has no findings to read
            if type(exc).__name__ != "ScanNotFoundException":
                problems.append(f"{name}: {failure_location(exc)}")
                continue
            status, counts, completed = "unknown", {}, None
        found_counts = {severity.lower(): n for severity, n in counts.items() if isinstance(n, int) and n}
        current = isinstance(completed, datetime) and completed >= since
        if status == "COMPLETE" and found_counts:
            families[name] = found_counts
        elif not (status == "COMPLETE" and current):  # in progress, failed, never or not lately scanned
            families[name] = {"not scanned": 1}
        try:
            ecr.start_image_scan(repositoryName=name, imageId=image)
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ not in QUOTA:
                problems.append(f"{name}: scan not started, {failure_location(exc)}")
    if not repositories:
        problems.append("the registry lists no repository")
    return families, problems


def patch_families(ssm: Ssm, hosts: Sequence[str], since: datetime) -> dict[str, dict[str, int]]:
    """Each configured host's missing and failed patches from its newest patch scan, whatever its age.

    A host with none, and no patch scan ended after `since`, is ``not scanned``, as an image is: an old clean scan, or
    none at all, is no proof the host is patched.
    """
    states = {_field(item, "InstanceId"): item
              for page in ssm.get_paginator("describe_instance_patch_states").paginate(InstanceIds=list(hosts))
              for item in _list(page.get("InstancePatchStates"))}
    out: dict[str, dict[str, int]] = {}
    for host in hosts:
        state = states.get(host, {})
        counts = {name: n for name, key in (("missing", "MissingCount"), ("failed", "FailedCount"))
                  if isinstance(n := state.get(key), int) and n > 0}
        ended = state.get("OperationEndTime")
        if counts:
            out[host] = counts
        elif not (isinstance(ended, datetime) and ended >= since):
            out[host] = {"not scanned": 1}
    return out


def measure(config: Config, now: datetime, get: Get, ecr: Ecr, ssm: Ssm) -> list[Measurement]:
    max_age = timedelta(minutes=config.cadence_minutes)

    def measurement(key: str, families: dict[str, dict[str, int]] | None, problems: Sequence[str] = (),
                    what: str = "findings") -> Measurement:
        unknown = families is None or bool(problems)
        detail = "; ".join([*problems, *([] if families is None else [_detail(families, what)])])
        return Measurement(key=key, state="unknown" if unknown else "attention" if families else "ok",
                           detail=detail, observed_at=now, max_age=max_age, final_at=now,
                           value=float(sum(sum(c.values()) for c in (families or {}).values())),
                           condition=f"security_{key}", pages=True)

    out: list[Measurement] = []
    try:
        github = github_families(get, config.organization)
        out += [measurement(key, github[key]) for key in ("dependabot", "code_scanning", "secret_scanning")]
    except Exception as exc:  # noqa: BLE001 - one unreadable list makes all three unknown, never ok
        out += [measurement(key, None, [f"GitHub alerts not read: {failure_location(exc)}"])
                for key in ("dependabot", "code_scanning", "secret_scanning")]
    try:
        images, problems = image_families(ecr, now - max_age)
        out.append(measurement("images", images, problems, "image findings"))
    except Exception as exc:  # noqa: BLE001
        out.append(measurement("images", None, [f"image scans not read: {failure_location(exc)}"]))
    try:
        out.append(measurement("patch", patch_families(ssm, config.hosts, now - max_age), what="missing or failed patches"))
    except Exception as exc:  # noqa: BLE001
        out.append(measurement("patch", None, [f"patch compliance not read: {failure_location(exc)}"]))
    print(json.dumps({"component": config.check_id, "step": "read",
                      **{m.key: {"state": m.state, "findings": m.value} for m in out}}), flush=True)
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.security_findings", description=__doc__,
                                     allow_abbrev=False, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--publish", action="store_true", help="store the record; only the unit file passes this")
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        parser.error("unrecognized arguments")
    try:
        config = Config.model_validate(safe_load_unique(cast("Path", args.config).read_text(encoding="utf-8")))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(json.dumps({"component": "security_findings", "step": "config", "status": "error",
                          "reason": failure_location(exc)}), flush=True)
        return 1
    token = os.environ.get("GH_TOKEN", "")
    client = cast("Callable[..., object]", importlib.import_module("boto3").client)
    now = datetime.now(timezone.utc)
    return run_check(
        config.check_id,
        lambda: measure(config, now, lambda path: api_json("GET", path, token),
                        cast("Ecr", client("ecr", region_name=config.region)),
                        cast("Ssm", client("ssm", region_name=config.region))),
        label="Open security findings", expected=KEYS, bucket=config.bucket, cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes, publish=args.publish)


if __name__ == "__main__":
    sys.exit(main())
