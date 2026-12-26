"""Do the providers still accept the long-lived secrets we hold, and until when?

    python -m nousergon_lib.credential_check --config FILE [--publish]

A provider can revoke a token, or its last day can pass, without a change on this side. The first sign is then the
failure of a job that uses it. This asks each provider with a cheap GET request. The config file is YAML
(:class:`Config`)::

    check_id: credentials
    bucket: example-bucket
    cadence_minutes: 1440
    grace_minutes: 120
    credentials:
      - name: billing-token
        parameter: /example/billing-token
        url: https://api.github.com/user
        headers: {Authorization: "Bearer {secret}"}
        reads: [/orgs/acme/settings/billing/usage]
        creates: [/repos/acme/widgets/issues]
        expiry_header: github-authentication-token-expiration

``parameter`` names an SSM parameter. ``{secret}`` in ``url``, or in a header, stands for its value. A provider also
accepts a token that lacks the access its job needs, so name that too, as paths on the host of ``url``: the secret goes
to no other host. ``reads`` are read. ``creates`` are where the job creates something: each gets a POST with an empty
object, which a provider refuses as incomplete (422) only after it has checked the access. List there only an address
that has a required field, as a GitHub issue has its title; an empty request to another would create something.
``expiry_header`` names the answer's header that holds the last day. A provider that sends none has none for this token.

============= =====================================================================================================
ok            accepted, with the access for all of ``reads`` and ``creates``, and good for more than ``warn_days``
attention     refused (401), or without the access for one of those (401, 403, 404), or it ends within ``warn_days``, or
              no value is stored
unknown       everything else: an outage, a time limit, a 403 from ``url``, which GitHub also sends to a caller that
              asks too often, a redirect, an empty POST that was accepted, a value that can't be read
============= =====================================================================================================

:func:`nousergon_lib.run_check.run_check` publishes the verdict. A finding names the credential, the HTTP status and
a path as the config writes it. No secret, answer or exception text is printed or published.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import partial
from pathlib import Path
from typing import Annotated, Final, Literal, cast
from urllib.parse import urlsplit

import requests
import yaml
from botocore.exceptions import ClientError  # pyright: ignore[reportMissingTypeStubs]  # botocore ships none
from krepis.agent_slot.secret_files import ssm_secret
from krepis.aws_region import resolve_region
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.yaml_strict import safe_load_unique

SECRET: Final = "{secret}"  # noqa: S105 - the placeholder, not a secret
TIMEOUT_SECONDS: Final = 15
LACKS_ACCESS: Final = (401, 403, 404)  # GitHub answers 404 for a private repository that the token can't see
INCOMPLETE: Final = 422  # the answer to an empty POST from a caller who may create there

State = Literal["ok", "attention", "unknown"]
Text = Annotated[str, StringConstraints(min_length=1)]
Address = Annotated[str, StringConstraints(pattern=r"^https://[^/\s{]+(/\S*)?$")]
OnHost = Annotated[str, StringConstraints(pattern=r"^/\S*$")]


class Credential(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: Text
    parameter: Text
    url: Address
    headers: dict[Text, Text] = {}
    reads: list[OnHost] = []
    creates: list[OnHost] = []
    expiry_header: Text | None = None

    @model_validator(mode="after")
    def _is_sent(self) -> Credential:
        if not any(SECRET in text for text in (self.url, *self.headers.values())):
            raise ValueError("neither url nor headers holds {secret}, so the provider would never see it")
        return self


class Config(BaseModel):
    """The operator's config file."""

    model_config = ConfigDict(extra="forbid", strict=True)

    check_id: Text
    bucket: Text
    #: How often the caller really runs this, and how late a run may be before its record is stale.
    cadence_minutes: Annotated[int, Field(gt=0)]
    grace_minutes: Annotated[int, Field(gt=0)]
    warn_days: Annotated[int, Field(gt=0)] = 14
    credentials: list[Credential] = Field(min_length=1)

    @model_validator(mode="after")
    def _names_differ(self) -> Config:
        if len({item.name for item in self.credentials}) != len(self.credentials):
            raise ValueError("two credentials have the same name")
        return self


def _session() -> requests.Session:
    session = requests.Session()
    session.auth = lambda request: request  # without it, an entry of ~/.netrc would replace the header under test
    again = Retry(3, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504), redirect=0, raise_on_status=False)
    session.mount("https://", HTTPAdapter(max_retries=again))
    return session


def _last_day(text: str) -> datetime:
    """GitHub writes ``2026-09-01 00:00:00 UTC`` or ``2026-09-01 00:00:00 +0000``; others ISO 8601 or an HTTP date."""
    try:
        found = datetime.fromisoformat(text.strip().replace(" UTC", "+00:00").replace(" +", "+").replace(" -", "-"))
    except ValueError:
        found = parsedate_to_datetime(text)
    return found if found.tzinfo else found.replace(tzinfo=timezone.utc)


def ask(item: Credential, secret: str, now: datetime, warn_days: int) -> tuple[State, str]:
    """One credential's state, from its provider's answers."""

    host = "https://" + urlsplit(item.url).netloc

    def send(session: requests.Session, method: Literal["GET", "POST"], address: str) -> requests.Response:
        headers = {name: value.replace(SECRET, secret) for name, value in item.headers.items()}
        # A redirect is not followed: the secret would go to the other host. The body is never read.
        with session.request(method, address.replace(SECRET, secret), headers=headers, timeout=TIMEOUT_SECONDS,
                             json={} if method == "POST" else None, allow_redirects=False, stream=True) as reply:
            return reply

    with _session() as session:
        reply = send(session, "GET", item.url)
        if reply.status_code == 401:
            return "attention", "the provider refuses it (HTTP 401)"
        if not 200 <= reply.status_code < 300:
            return "unknown", f"HTTP {reply.status_code} says nothing about the credential"
        reads = [(f"GET {path}", send(session, "GET", host + path).status_code) for path in item.reads]
        creates = [(f"POST {path}", send(session, "POST", host + path).status_code) for path in item.creates]
    if lacking := [f"{what} (HTTP {status})" for what, status in reads + creates if status in LACKS_ACCESS]:
        return "attention", f"accepted, but without the access for {', '.join(lacking)}"
    unclear = [f"{what} (HTTP {status})" for what, status in reads if not 200 <= status < 300]
    unclear += [f"{what} (HTTP {status})" for what, status in creates if status != INCOMPLETE]
    if unclear:
        return "unknown", f"accepted, but no clear answer about {', '.join(unclear)}"
    written = reply.headers.get(item.expiry_header) if item.expiry_header else None
    if written is None:
        return "ok", "accepted, and no last day is given" if item.expiry_header else "accepted"
    ends = _last_day(written)
    soon = ends - now <= timedelta(days=warn_days)
    return "attention" if soon else "ok", f"accepted, good until {ends:%Y-%m-%d}{': make a new one' if soon else ''}"


def measure(config: Config, now: datetime, read: Callable[[str], str]) -> list[Measurement]:
    measured: list[Measurement] = []
    for item in config.credentials:
        state: State = "attention"
        detail = "no value is stored"
        try:
            if secret := read(item.parameter).strip():
                state, detail = ask(item, secret, now, config.warn_days)
        except ClientError as exc:
            if cast(dict[str, dict[str, str]], exc.response).get("Error", {}).get("Code") != "ParameterNotFound":
                state, detail = "unknown", f"its value can't be read: {failure_location(exc)}"
        except Exception as exc:  # noqa: BLE001 - its text can hold the secret, and the other credentials still count
            state, detail = "unknown", f"it can't be tested: {failure_location(exc)}"
        print(json.dumps({"component": config.check_id, "step": "ask", "name": item.name, "state": state,
                          "detail": detail}), flush=True)
        measured.append(Measurement(key=item.name, state=state, detail=detail, observed_at=now,
                                    max_age=timedelta(hours=1), final_at=now, pages=True))
    return measured


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.credential_check", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--config", type=Path, required=True)
    _ = parser.add_argument("--publish", action="store_true", help="store the record; only the scheduled unit does")
    args = parser.parse_args(argv)
    try:
        config = Config.model_validate(safe_load_unique(cast(Path, args.config).read_text(encoding="utf-8")))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(json.dumps({"component": "credential_check", "step": "config", "status": "error",
                          "reason": failure_location(exc)}), flush=True)
        return 1
    now = datetime.now(timezone.utc)  # before run_check starts, which refuses an ok that became final later
    read = partial(ssm_secret, region=resolve_region())
    return run_check(
        config.check_id, lambda: measure(config, now, read), label="Long-lived secrets",
        expected=tuple(item.name for item in config.credentials), bucket=config.bucket,
        cadence_minutes=config.cadence_minutes, grace_minutes=config.grace_minutes, publish=cast(bool, args.publish))


if __name__ == "__main__":
    raise SystemExit(main())
