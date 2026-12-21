"""Keep the checks at Healthchecks (healthchecks.io, or a self-hosted copy) equal to one declared list.

    python -m nousergon_lib.healthchecks checks.yaml --max-checks 20 --api-key-file /path/to/key

``checks.yaml`` is a list. Times are in seconds, as in the vendor's API. ``schedule`` is a cron or
systemd OnCalendar expression in UTC; a single past date after 2000 means "never overdue"::

    - {slug: example-hourly, timeout: 3600, grace: 1800}
    - {slug: example-nightly, schedule: "0 3 * * *", grace: 3600}

Each run creates or updates every declared check by slug and attaches every notification channel of
the project, then reads all checks back and compares both ways. Exit 1 names each difference; it
never deletes. More checks than the maximum, or a repeated slug, is refused before anything is
written. The vendor never reports a check that was never pinged, so one that an earlier run created
and that is still new is an error too. The jobs ping by themselves, with curl.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Annotated, Final, cast

import requests
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from nousergon_lib.yaml_strict import safe_load_unique

API_URL: Final = "https://healthchecks.io/api/v3/checks/"
Seconds = Annotated[int, Field(ge=60, le=31_536_000)]  # the vendor's own limits


class Declared(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    slug: Annotated[str, Field(pattern=r"^[a-z0-9_-]+$", max_length=100)]
    timeout: Seconds | None = None
    schedule: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    grace: Seconds

    @model_validator(mode="after")
    def _one_expectation(self) -> Declared:
        if (self.timeout is None) == (self.schedule is None):
            raise ValueError("state exactly one of timeout or schedule")
        return self

    def settings(self) -> dict[str, object]:
        return {**self.model_dump(exclude_none=True), **({"tz": "UTC"} if self.schedule else {})}


class Stored(BaseModel):
    """A check at the vendor. A read-only key returns no `channels`, so it is refused here."""

    slug: str
    name: str
    status: str
    channels: str
    grace: int
    timeout: int | None = None
    schedule: str | None = None
    tz: str | None = None


class Listing(BaseModel):
    checks: list[Stored]


#: POST the body, or GET without one; the reply's body.
Call = Callable[[dict[str, object] | None], bytes]


def request(url: str, key: str, body: dict[str, object] | None) -> bytes:
    # A redirect is a refusal: requests would send the key on to the other host.
    verb, data = ("GET", None) if body is None else ("POST", json.dumps(body))
    reply = requests.request(verb, url, data=data, headers={"X-Api-Key": key}, timeout=15, allow_redirects=False)
    if reply.status_code not in (200, 201):
        raise requests.HTTPError(response=reply)
    return reply.content


def _repeated(checks: Sequence[Declared] | Sequence[Stored]) -> list[str]:
    slugs = [check.slug for check in checks if check.slug]
    return [f"{slug}: several checks have this slug" for slug in sorted(set(slugs)) if slugs.count(slug) > 1]


def sync(declared: Sequence[Declared], maximum: int, call: Call) -> list[str]:
    """Write the declared checks, then return every way the vendor's checks differ from them."""
    wanted = {check.slug: check for check in declared}
    before = Listing.model_validate_json(call(None)).checks
    known = {check.slug for check in before}
    refused = _repeated(declared) + _repeated(before) + ([] if wanted else ["no check is declared"])
    if (total := len(before) + len(wanted.keys() - known)) > maximum:
        refused.append(f"{total} checks, declared or already there, are more than the maximum of {maximum}")
    if refused:
        return refused
    for slug, check in wanted.items():
        _ = call({**check.settings(), "name": slug, "channels": "*", "unique": ["slug"]})
    after = Listing.model_validate_json(call(None)).checks
    problems = [f"{slug}: missing at the vendor" for slug in wanted if slug not in {check.slug for check in after}]
    problems += _repeated(after)
    for check in after:
        if (want := wanted.get(check.slug)) is None:
            problems.append(f"{check.slug or check.name}: not declared; declare it, or delete it at the vendor")
            continue
        if not check.channels:
            problems.append(f"{check.slug}: no notification channel; add one to the project")
        if want.settings().items() - check.model_dump().items():
            problems.append(f"{check.slug}: the vendor did not store what is declared")
        if check.status == "paused" or (check.status == "new" and check.slug in known):
            problems.append(f"{check.slug}: {check.status}, so it cannot alarm; run its job once")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.healthchecks")
    _ = parser.add_argument("checks", type=Path, help="YAML list of checks")
    _ = parser.add_argument("--max-checks", type=int, required=True)
    _ = parser.add_argument("--api-key-file", type=Path, required=True, help="holds the read-write API key")
    _ = parser.add_argument("--api-url", default=API_URL)
    args = parser.parse_args(argv)
    try:
        key = cast(Path, args.api_key_file).read_text(encoding="utf-8").strip()
        listed = safe_load_unique(cast(Path, args.checks).read_text(encoding="utf-8"))
        declared = TypeAdapter(list[Declared]).validate_python(listed)
        problems = sync(declared, cast(int, args.max_checks), lambda body: request(cast(str, args.api_url), key, body))
    except ValidationError as error:
        problems = [f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in error.errors(include_input=False)]
    except requests.HTTPError as error:
        code = error.response.status_code if error.response is not None else "none"
        problems = [f"the API refused, HTTP {code} (401: wrong key; 403: the account is at its check limit)"]
    except Exception as error:  # noqa: BLE001 -- its text can hold the key or the URL
        problems = [f"not synced: {type(error).__name__}"]
    for problem in problems:
        print(problem, file=sys.stderr)
    print(
        json.dumps({"event": "healthchecks_sync", "outcome": "failed" if problems else "ok", "problems": len(problems)})
    )
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
