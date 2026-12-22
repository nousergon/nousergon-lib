"""Compare the checks at Healthchecks (https://healthchecks.io) with one declared list. Read only.

Usage: python -m nousergon_lib.healthchecks CHECKS_JSON API_KEY_FILE CHANNEL_KIND

CHECKS_JSON is the list of bodies the checks were created from, with times in seconds::

    [{"slug": "example-hourly", "name": "example-hourly", "timeout": 3600, "grace": 1800}]

Exit 0 only if every declared check exists once with these values, has exactly the project's one
channel of CHANNEL_KIND (such as telegram) and is armed, and no other check exists. Anything else is
exit 1. The vendor never reports the silence of a check that was never pinged, so that is an error.
A job that was down when a setup ping armed its check looks up until its next silence.

It sends only GET requests, but needs the read-write API key: a read-only key is refused the channel
list and gets checks without their channels. A channel the vendor disabled, such as a chat that
blocked its bot, looks attached: the API does not say so.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Final

import requests
from krepis.http_retry import request_with_retry
from pydantic import BaseModel, Field, TypeAdapter

from nousergon_lib.yaml_strict import safe_load_unique

API_URL: Final = "https://healthchecks.io/api/v3/"
ARMED: Final = ("up", "grace", "down")  # the vendor's statuses whose silence alarms, or already has


class Declared(BaseModel, extra="forbid", strict=True):
    slug: str
    name: str
    timeout: int
    grace: int


DECLARED: Final = TypeAdapter(Annotated[list[Declared], Field(min_length=1)])
REPLY: Final = TypeAdapter(dict[str, list[dict[str, object]]])


def _get(session: requests.Session, what: str) -> list[dict[str, object]]:
    reply = request_with_retry(f"{API_URL}{what}/", session=session)
    if reply.status_code != 200:
        raise requests.HTTPError(reply.status_code)
    return REPLY.validate_json(reply.content)[what]


def compare(declared: Sequence[Declared], checks: list[dict[str, object]], channel: object) -> list[str]:
    """Every way the vendor's checks differ from the declared ones. Prints no text the vendor sent."""
    slugs = [check.get("slug") for check in checks]
    problems: list[str] = []
    for want in declared:
        if (count := slugs.count(want.slug)) != 1:
            problems.append(f"{want.slug}: {count} checks have this slug")
            continue
        held = checks[slugs.index(want.slug)]
        expected = {**want.model_dump(), "channels": channel}
        if differs := [field for field, value in expected.items() if held.get(field) != value]:
            problems.append(f"{want.slug}: the vendor holds another {', '.join(differs)}")
        if held.get("status") not in ARMED:
            problems.append(f"{want.slug}: not armed (never pinged, paused or unknown), so silence does not alarm")
    if undeclared := sum(slug not in [want.slug for want in declared] for slug in slugs):
        problems.append(f"checks not declared: {undeclared}; see the project page")
    return problems


def main(argv: Sequence[str]) -> int:
    if len(argv) != 3:
        sys.stderr.write(__doc__ or "")
        return 2
    try:
        declared = DECLARED.validate_python(safe_load_unique(Path(argv[0]).read_text(encoding="utf-8")))
        with requests.Session() as session:
            session.headers["X-Api-Key"] = Path(argv[1]).read_text(encoding="utf-8").strip()
            session.max_redirects = 0  # requests would send the key on to the other host
            checks, channels = _get(session, "checks"), _get(session, "channels")
        chosen = [channel.get("id") for channel in channels if channel.get("kind") == argv[2]]
        if len(chosen) == 1 and chosen[0]:
            problems = compare(declared, checks, chosen[0])
        else:
            problems = [f"the project must have exactly one usable channel of the kind asked for, found {len(chosen)}"]
    except requests.HTTPError as error:
        problems = [f"not compared: HTTP {error} (401: wrong or read-only key)"]
    except Exception as error:  # noqa: BLE001 -- its text can hold the key or a rejected value
        problems = [f"not compared: {type(error).__name__}"]
    sys.stderr.writelines(f"{problem}\n" for problem in problems)
    print(json.dumps({"event": "healthchecks_compare", "ok": not problems, "problems": len(problems)}))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
