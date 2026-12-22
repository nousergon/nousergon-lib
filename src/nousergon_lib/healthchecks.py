"""Keep the checks at Healthchecks (https://healthchecks.io) equal to one declared list.

    python -m nousergon_lib.healthchecks checks.yaml --max-checks 20 \\
        --channel-kind telegram --api-key-file /path/to/key

``checks.yaml`` is a list. Times are in seconds, as in the vendor's API. ``schedule`` is a cron or
systemd OnCalendar expression in UTC; a single past date after 2000 means "never overdue"::

    - {slug: example-hourly, timeout: 3600, grace: 1800}
    - {slug: example-nightly, schedule: "0 3 * * *", grace: 3600}

Each run creates or updates every declared check by slug and attaches the project's notification
channels of the one kind asked for, and no other, then reads all checks back and compares both ways. Exit 1 names each difference; it
never deletes. More checks than the maximum, or a repeated slug, is refused before anything is
written. The vendor never reports the silence of a check that was never pinged, so one that an
earlier run created and that is still new is an error too. A channel the vendor disabled, such as a
chat that blocked its bot, looks attached: its API does not say so. The jobs ping with
``nousergon_lib.healthchecks_ping``.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Annotated, Final, Literal, cast

import requests
from krepis.http_retry import DEFAULT_TRANSIENT_STATUS, call_with_retry
from pydantic import BaseModel, Field, TypeAdapter, ValidationError, model_validator

from nousergon_lib.yaml_strict import safe_load_unique

API_URL: Final = "https://healthchecks.io/api/v3/"
Seconds = Annotated[int, Field(ge=60, le=31_536_000)]  # the vendor's own limits


class Declared(BaseModel, extra="forbid", strict=True):
    slug: Annotated[str, Field(pattern=r"^[a-z0-9_-]+$", max_length=100)]
    timeout: Seconds | None = None
    schedule: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    grace: Seconds

    @model_validator(mode="after")
    def _one_expectation(self) -> Declared:
        if (self.timeout is None) == (self.schedule is None):
            raise ValueError("state exactly one of timeout or schedule")
        return self


class Stored(BaseModel):
    """A check at the vendor. A read-only key returns no `channels`, so it is refused here."""

    slug: str
    name: str
    status: str
    channels: str
    grace: int
    timeout: int | None = None
    schedule: str | None = None
    tz: str = "UTC"  # returned with a schedule only


CHECKS: Final = TypeAdapter(dict[Literal["checks"], list[Stored]])
CHANNELS: Final = TypeAdapter(dict[Literal["channels"], list[dict[str, str]]])
Call = Callable[[str, dict[str, object] | None], bytes]


def request(key: str, path: str, body: dict[str, object] | None) -> bytes:
    """POST the body, or GET the list without one."""
    # A redirect is a refusal: requests would send the key on to the other host.
    verb, data = ("GET", None) if body is None else ("POST", json.dumps(body))
    keyed = {"X-Api-Key": key}
    reply = requests.request(verb, API_URL + path, data=data, headers=keyed, timeout=15, allow_redirects=False)
    if reply.status_code not in (200, 201):
        raise requests.HTTPError(reply.status_code)
    return reply.content


def _transient(error: BaseException) -> bool:  # every write is an upsert, so repeating one is safe
    return isinstance(error, requests.HTTPError) and error.args[0] in DEFAULT_TRANSIENT_STATUS


def _repeated(checks: Sequence[Declared] | Sequence[Stored]) -> list[str]:
    slugs = [check.slug for check in checks if check.slug]
    return [f"{slug}: several checks have this slug" for slug in sorted(set(slugs)) if slugs.count(slug) > 1]


def sync(declared: Sequence[Declared], maximum: int, kind: str, call: Call) -> list[str]:
    """Write the declared checks, then return every way the vendor's checks differ from them."""
    before = CHECKS.validate_json(call("checks/", None))["checks"]
    known = {check.slug for check in before}
    channels = CHANNELS.validate_json(call("channels/", None))["channels"]
    attached = ",".join(sorted(item["id"] for item in channels if item["kind"] == kind))  # as the vendor lists them
    same = {"channels": attached, "tz": "UTC"}
    wanted = {c.slug: {**c.model_dump(exclude_none=True), "name": c.slug, **same} for c in declared}
    refused = [] if attached else [f"the project has no {kind} channel"]
    refused += _repeated(declared) + _repeated(before) + ([] if wanted else ["no check is declared"])
    if (total := len(before) + len(wanted.keys() - known)) > maximum:
        refused.append(f"{total} checks, declared or already there, are more than the maximum of {maximum}")
    if refused:
        return refused
    for check in wanted.values():
        _ = call("checks/", {**check, "unique": ["slug"]})
    after = CHECKS.validate_json(call("checks/", None))["checks"]
    problems = [f"{slug}: missing at the vendor" for slug in wanted if slug not in {check.slug for check in after}]
    problems += _repeated(after)
    problems += [f"{c.slug or c.name}: not declared; declare or delete it" for c in after if c.slug not in wanted]
    for check in after:
        if differs := sorted(field for field, _ in wanted.get(check.slug, {}).items() - check.model_dump().items()):
            problems.append(f"{check.slug}: the vendor holds another {', '.join(differs)}")
        if check.status == "paused" or (check.status == "new" and check.slug in known):
            problems.append(f"{check.slug}: {check.status}, so its silence does not alarm; run its job once")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.healthchecks")
    _ = parser.add_argument("checks", type=Path, help="YAML list of checks")
    _ = parser.add_argument("--max-checks", type=int, required=True)
    _ = parser.add_argument("--channel-kind", required=True, help="the vendor's name for it, such as telegram")
    _ = parser.add_argument("--api-key-file", type=Path, required=True, help="holds the read-write API key")
    args = parser.parse_args(argv)
    try:
        key = cast(Path, args.api_key_file).read_text(encoding="utf-8").strip()
        listed = cast(Path, args.checks).read_text(encoding="utf-8")
        declared = TypeAdapter(list[Declared]).validate_python(safe_load_unique(listed))

        def call(path: str, body: dict[str, object] | None) -> bytes:
            return call_with_retry(partial(request, key, path, body), is_retryable=_transient, max_attempts=2)

        problems = sync(declared, cast(int, args.max_checks), cast(str, args.channel_kind), call)
    except ValidationError as error:
        # An unknown name in the list is rejected input, so only its entry's number is shown.
        items = [(i["loc"][: -1 if i["type"] == "extra_forbidden" else None], i["msg"]) for i in error.errors()]
        problems = [f"{'.'.join(map(str, where))}: {message}" for where, message in items]
    except requests.HTTPError as error:
        problems = [f"not synced: HTTP {error} (401: wrong key; 403: at the check limit)"]
    except Exception as error:  # noqa: BLE001 -- its text can hold the key
        problems = [f"not synced: {type(error).__name__}"]
    sys.stderr.writelines(f"{problem}\n" for problem in problems)
    print(json.dumps({"event": "healthchecks_sync", "ok": not problems, "problems": len(problems)}))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
