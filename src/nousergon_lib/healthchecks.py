"""Keep the checks at Healthchecks (https://healthchecks.io) as one declared list says.

    python -m nousergon_lib.healthchecks --checks CHECKS_JSON --api-key-file FILE --channel telegram
        --max-checks N --bucket BUCKET --cadence-minutes N --grace-minutes N [--publish]

CHECKS_JSON is a list of request bodies of the vendor's API, one for each scheduled job that pings, with times
in seconds::

    [{"slug": "example-hourly", "name": "example-hourly", "timeout": 3600, "grace": 1800}]

A run creates each check that is missing and updates one that differs, on the project's one channel of the kind
``--channel``. It then sends a new check its first ping: the vendor never reports the silence of a check that was
never pinged, so without it a job that never runs would alarm nobody. With it, that job alarms after its
``timeout`` plus ``grace``. The vendor also takes a ping that the check then filters out, so the run reads the checks
once more: one that isn't armed then is ``attention``. An update names only the settings that differ, and sending it
twice changes nothing.

It never deletes, pauses or resumes a check. One that the list lacks, one that exists twice and one that is
paused are ``attention``, for a person to settle on the project's page. So is a list longer than
``--max-checks``, of which nothing is written. A check that is ``down`` is ``attention`` too, so that whoever reads
this result learns of the silent job and not only the vendor's channel. The vendor alarms once, on the channel of that
moment: the text says so if this run had to change it.

Only checks with a ``timeout`` are supported. One that has a cron ``schedule`` when the run reads the checks is
``attention`` and is not written, because the vendor drops the schedule when it gets a ``timeout``. The vendor has no
conditional write. So a schedule that a person sets in the seconds between that read and the update is lost, but only
if the check's timeout was wrong too: otherwise the update names no timeout.

:func:`nousergon_lib.run_check.run_check` publishes the verdict. Without ``--publish`` only GET requests are sent.
It needs the read-write key also for that: a read-only key is refused the channel list. The API does not say
that the vendor disabled a channel, such as a chat that blocked its bot.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Final, Literal, cast

import requests
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.yaml_strict import safe_load_unique

State = Literal["ok", "attention", "unknown"]
API_URL: Final = "https://healthchecks.io/api/v3/"
PING_URL: Final = "https://hc-ping.com/"
#: The key of what concerns the whole project and no declared check.
PROJECT: Final = "project"
ARMED: Final = ("up", "grace", "down")  # the vendor's statuses whose silence alarms, or already did
TIMEOUT_SECONDS: Final = 15


class Declared(BaseModel):
    """One check. Every other setting of the vendor's API is sent and compared as it stands."""

    model_config = ConfigDict(extra="allow", strict=True)

    slug: str = Field(pattern=r"^[a-z0-9_-]+$")
    name: str
    timeout: int
    grace: int


class Held(BaseModel):
    """One check as the vendor holds it, with every setting it answers."""

    model_config = ConfigDict(extra="allow")

    slug: str
    status: str
    ping_url: str


class Channel(BaseModel):
    id: str = Field(min_length=1)
    kind: str


class _Checks(BaseModel):
    checks: list[Held]


class _Channels(BaseModel):
    channels: list[Channel]


def declared_list(text: str) -> list[Declared]:
    found = TypeAdapter(list[Declared]).validate_python(safe_load_unique(text))
    if not found or len({check.slug for check in found}) != len(found) or any(check.slug == PROJECT for check in found):
        raise ValueError("the list is empty, or a slug is declared twice or is a reserved word")
    return found


class Project:
    """The vendor's project that the key opens."""

    def __init__(self, key: str) -> None:
        self.session = requests.Session()
        # Each request can be repeated: a write names its check by the slug, and a ping only says "alive".
        again = Retry(3, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504), allowed_methods=None,
                      redirect=0, raise_on_status=False)
        self.session.mount("https://", HTTPAdapter(max_retries=again))
        self.key = {"X-Api-Key": key}
        #: The slug of each check that got its first ping, by its ping URL, which no other check has.
        self.pinged: dict[str, str] = {}

    def _call(self, method: str, url: str, headers: dict[str, str], body: dict[str, JsonValue] | None = None) -> bytes:
        # A redirect is not followed: requests would send the key on to the other host.
        reply = self.session.request(method, url, headers=headers, json=body, timeout=TIMEOUT_SECONDS, allow_redirects=False)
        if not 200 <= reply.status_code < 300:
            raise requests.HTTPError(reply.status_code)
        return reply.content

    def checks(self) -> list[Held]:
        return _Checks.model_validate_json(self._call("GET", f"{API_URL}checks/", self.key)).checks

    def channels(self) -> list[Channel]:
        return _Channels.model_validate_json(self._call("GET", f"{API_URL}channels/", self.key)).channels

    def write(self, settings: dict[str, JsonValue]) -> Held:
        body: dict[str, JsonValue] = {**settings, "unique": ["slug"]}
        return Held.model_validate_json(self._call("POST", f"{API_URL}checks/", self.key, body))

    def ping(self, check: Held) -> None:
        if not check.ping_url.startswith(PING_URL):
            raise ValueError("the ping address is not the vendor's")
        # The vendor answers 200 also for a ping that it dropped, with the reason after the OK.
        if self._call("POST", check.ping_url, {}).strip() != b"OK":
            raise ValueError("the first ping was not taken")
        self.pinged[check.ping_url] = check.slug


def _differs(want: dict[str, JsonValue], held: Held) -> list[str]:
    has = cast(dict[str, object], held.model_dump())
    return [field for field, value in want.items() if type(has.get(field)) is not type(value) or has[field] != value]


def settle(project: Project, want: dict[str, JsonValue], held: list[Held], *, write: bool) -> tuple[State, str]:
    """Bring one check to its settings if ``write``, and say how it is now."""
    if len(held) > 1:
        return "attention", f"{len(held)} checks have this slug: delete all but one on the project's page"
    if held and (held[0].model_extra or {}).get("schedule"):
        return "attention", "it has a cron schedule, which the list can't hold: give it a timeout on the project's page"
    did, missed = "", False
    if write and not held:
        did, held = "created; ", [project.write(want)]
    elif write and (wrong := _differs(want, held[0])):
        did, missed = "updated; ", held[0].status == "down" and "channels" in wrong
        held = [project.write({field: want[field] for field in ("slug", *wrong)})]
    if not held:
        return "attention", "the check does not exist, so nobody is told when the job stops"
    [now] = held
    if differs := _differs(want, now):
        return "attention", f"{did}the vendor holds another {', '.join(differs)}"
    if write and now.status == "new":
        project.ping(now)
        return "ok", f"{did}as declared, and sent its first ping"
    if now.status not in ARMED:
        why = {"new": "it was never pinged", "paused": "it is paused"}.get(now.status, "its status is unknown")
        return "attention", f"{did}{why}, so its silence alarms nobody"
    if now.status == "down":
        return "attention", f"{did}the job failed or is silent" + (", and the alarm did not go to this channel" if missed else "")
    return "ok", f"{did}as declared"


def sync(project: Project, declared: Sequence[Declared], *, kind: str, most: int, write: bool) -> dict[str, tuple[State, str]]:
    """The state of the project and of each declared check. It prints and returns no text that the vendor sent."""
    slugs = [check.slug for check in declared]
    channels = [channel.id for channel in project.channels() if channel.kind == kind]
    held = project.checks()
    problems: list[str] = []
    if len(channels) != 1:
        problems.append(f"{len(channels)} channels of the kind {kind}, but exactly one is needed")
    if len(declared) > most:
        problems.append(f"{len(declared)} checks are declared and {most} are allowed")
    write = write and not problems
    if undeclared := sum(check.slug not in slugs for check in held):
        problems.append(f"{undeclared} checks are not in the list: delete them on the project's page, or declare them")
    found: dict[str, tuple[State, str]] = {
        PROJECT: ("attention", "; ".join(problems)) if problems else ("ok", f"one channel, {len(declared)} of {most} checks")}
    for check in declared:
        want: dict[str, JsonValue] = {**cast(dict[str, JsonValue], check.model_dump()), "channels": channels[0] if len(channels) == 1 else ""}
        try:
            found[check.slug] = settle(project, want, [one for one in held if one.slug == check.slug], write=write)
        except Exception as failure:  # noqa: BLE001 -- one check that can't be written stops no other
            found[check.slug] = "unknown", _why(failure)
        print(json.dumps({"component": "healthchecks", "step": "settle", "check": check.slug,
                          "state": found[check.slug][0], "detail": found[check.slug][1]}), flush=True)
    if project.pinged:
        armed = {check.ping_url for check in project.checks() if check.status in ARMED}
        for ping_url, slug in project.pinged.items():
            if ping_url not in armed:
                found[slug] = "attention", "its first ping did not arm it: look on the project's page for a filter that drops it"
    return found


def _why(failure: Exception) -> str:
    """An exception's text can hold the key or a refused value; a status can't."""
    if isinstance(failure, requests.HTTPError) and failure.args and type(failure.args[0]) is int:
        return f"the vendor answered HTTP {failure.args[0]} (401: a wrong or read-only key; 403: over the plan's limit)"
    return failure_location(failure)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.healthchecks", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--checks", required=True, type=Path, help="the declared list")
    _ = parser.add_argument("--api-key-file", required=True, type=Path, help="holds the project's read-write API key")
    _ = parser.add_argument("--channel", required=True, help="kind of the one channel that alarms, such as telegram")
    _ = parser.add_argument("--max-checks", type=int, required=True, help="a longer list is not applied")
    _ = parser.add_argument("--bucket", required=True, help="S3 bucket the check is published to")
    _ = parser.add_argument("--check-id", default="healthchecks-sync", help="default %(default)s")
    _ = parser.add_argument("--cadence-minutes", type=int, required=True, help="minutes between scheduled runs")
    _ = parser.add_argument("--grace-minutes", type=int, required=True, help="minutes a run may be late")
    _ = parser.add_argument("--publish", action="store_true", help="write to the vendor and publish; only the scheduled unit does")
    args = parser.parse_args(argv)
    publish, started = cast(bool, args.publish), datetime.now(timezone.utc)
    try:
        declared, unread = declared_list(cast(Path, args.checks).read_text(encoding="utf-8")), ""
    except Exception as failure:  # noqa: BLE001 -- published as unknown
        declared, unread = list[Declared](), f"the declared list can't be read: {failure_location(failure)}"

    def measure() -> list[Measurement]:
        found: dict[str, tuple[State, str]]
        try:
            if unread:
                raise ValueError
            project = Project(cast(Path, args.api_key_file).read_text(encoding="utf-8").strip())
            found = sync(project, declared, kind=cast(str, args.channel), most=cast(int, args.max_checks), write=publish)
        except Exception as failure:  # noqa: BLE001 -- published as unknown
            found = {key: ("unknown", unread or _why(failure)) for key in (PROJECT, *(check.slug for check in declared))}
        now = datetime.now(timezone.utc)
        return [Measurement(key=key, state=state, detail=detail, observed_at=now, max_age=timedelta(hours=1), final_at=started)
                for key, (state, detail) in found.items()]

    return run_check(cast(str, args.check_id), measure, label="Healthchecks entries",
                     expected=(PROJECT, *(check.slug for check in declared)), bucket=cast(str, args.bucket),
                     cadence_minutes=cast(int, args.cadence_minutes), grace_minutes=cast(int, args.grace_minutes), publish=publish)


if __name__ == "__main__":
    raise SystemExit(main())
