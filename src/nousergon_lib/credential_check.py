"""Do the providers still accept the long-lived secrets we hold, and until when?

    python -m nousergon_lib.credential_check --config FILE [--publish]

A provider can revoke a token, or its last day can pass, without a change on this side. The first sign is then the
failure of a job that uses it. For tokens this asks the provider with a cheap GET request. The config file is YAML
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
A credential with a fixed life instead names ``lifetime_days`` and no URL, headers, reads, creates or ``expiry_header``;
it is never called, and its last day is the parameter's last-modified date plus ``lifetime_days``. ``warn_days`` can be
set on a credential to override the config's default.
For an IAM Roles Anywhere sign-in certificate, give only ``name``, ``certificate`` (the exact common name) and optionally
``warn_days``. The last day comes from the certificate AWS saw most recently.

============= =====================================================================================================
ok            accepted, with the access for all of ``reads`` and ``creates``, and good for more than ``warn_days``
attention     refused (401), or without the access for one of those (401, 403, 404), or it ends within ``warn_days``, or
              no value is stored or AWS has never seen the subject
unknown       everything else: an outage, a time limit, a 403 from ``url``, which GitHub also sends to a caller that
              asks too often, a redirect, an empty POST that was accepted, a value that can't be read
============= =====================================================================================================

:func:`nousergon_lib.run_check.run_check` publishes the verdict. HTTP findings use paths as the config writes them.
Certificate findings give the last use and expiry dates when available. No secret, answer or exception text is printed
or published.
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import partial
from pathlib import Path
from typing import Annotated, Final, Literal, Protocol, TypedDict, cast
from urllib.parse import urlsplit

import boto3  # pyright: ignore[reportMissingTypeStubs]
import requests
import yaml
from botocore.exceptions import ClientError  # pyright: ignore[reportMissingTypeStubs]  # botocore ships none
from cryptography import x509
from krepis.agent_slot.secret_files import ssm_secret
from krepis.aws_region import resolve_region
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from nousergon_lib.check_settings import CheckSettings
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
    parameter: Text | None = None
    certificate: Text | None = None
    url: Address | None = None
    headers: dict[Text, Text] = {}
    reads: list[OnHost] = []
    creates: list[OnHost] = []
    expiry_header: Text | None = None
    lifetime_days: Annotated[int, Field(gt=0)] | None = None
    warn_days: Annotated[int, Field(gt=0)] | None = None

    @model_validator(mode="after")
    def _is_sent(self) -> Credential:
        if "certificate" in self.model_fields_set:
            if self.certificate is None or self.model_fields_set - {"name", "certificate", "warn_days"}:
                raise ValueError("certificate takes only name and warn_days")
            return self
        if self.parameter is None:
            raise ValueError("parameter is required unless certificate is set")
        if self.lifetime_days is not None:
            if self.url is not None or self.headers or self.reads or self.creates or self.expiry_header is not None:
                raise ValueError(
                    "lifetime_days cannot be combined with url, headers, reads, creates or expiry_header")
            return self
        if self.url is None:
            raise ValueError("url is required unless lifetime_days is set")
        if not any(SECRET in text for text in (self.url, *self.headers.values())):
            raise ValueError("neither url nor headers holds {secret}, so the provider would never see it")
        return self


class Config(CheckSettings):
    """The operator's config file."""

    bucket: Text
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


class _Parameter(TypedDict):
    LastModifiedDate: datetime


class _Description(TypedDict):
    Parameters: list[_Parameter]


class _SSM(Protocol):
    def describe_parameters(
        self, *, ParameterFilters: list[dict[str, object]]
    ) -> _Description: ...


def ssm_last_modified(parameter: str, *, region: str) -> datetime | None:
    """The parameter's last-modified date from its metadata, without reading its value."""
    client = cast(_SSM, boto3.client("ssm", region_name=region))  # pyright: ignore[reportUnknownMemberType]
    found = client.describe_parameters(
        ParameterFilters=[{"Key": "Name", "Option": "Equals", "Values": [parameter]}]
    )["Parameters"]
    return found[0]["LastModifiedDate"] if found else None


def _last_day(text: str) -> datetime:
    """GitHub writes ``2026-09-01 00:00:00 UTC`` or ``2026-09-01 00:00:00 +0000``; others ISO 8601 or an HTTP date."""
    try:
        found = datetime.fromisoformat(text.strip().replace(" UTC", "+00:00").replace(" +", "+").replace(" -", "-"))
    except ValueError:
        found = parsedate_to_datetime(text)
    return found if found.tzinfo else found.replace(tzinfo=timezone.utc)


def ask(item: Credential, secret: str, now: datetime, warn_days: int) -> tuple[State, str]:
    """One credential's state, from its provider's answers."""

    url = cast(Address, item.url)
    host = "https://" + urlsplit(url).netloc

    def send(session: requests.Session, method: Literal["GET", "POST"], address: str) -> requests.Response:
        headers = {name: value.replace(SECRET, secret) for name, value in item.headers.items()}
        # A redirect is not followed: the secret would go to the other host. The body is never read.
        with session.request(method, address.replace(SECRET, secret), headers=headers, timeout=TIMEOUT_SECONDS,
                             json={} if method == "POST" else None, allow_redirects=False, stream=True) as reply:
            return reply

    with _session() as session:
        reply = send(session, "GET", url)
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


def _lifetime_state(stored: datetime, lifetime_days: int, now: datetime, warn_days: int) -> tuple[State, str]:
    if stored.tzinfo is None:
        stored = stored.replace(tzinfo=timezone.utc)
    ends = stored + timedelta(days=lifetime_days)
    soon = ends - now <= timedelta(days=warn_days)
    return "attention" if soon else "ok", (
        f"stored {stored:%Y-%m-%d}, good until {ends:%Y-%m-%d}{': make a new one' if soon else ''}")


class _Subjects(Protocol):
    def paginate(self) -> Iterable[dict[str, list[dict[str, str]]]]: ...


class _Seen(TypedDict):
    seenAt: datetime
    x509CertificateData: str


class _RolesAnywhere(Protocol):
    def get_paginator(self, name: str) -> _Subjects: ...
    def get_subject(self, *, subjectId: str) -> dict[str, dict[str, list[_Seen]]]: ...


def _certificate_state(common_name: str, now: datetime, warn_days: int) -> tuple[State, str]:
    client = cast(_RolesAnywhere, boto3.client("rolesanywhere", region_name=resolve_region()))  # pyright: ignore[reportUnknownMemberType]
    matches: list[str] = []
    for page in client.get_paginator("list_subjects").paginate():
        for subject in page["subjects"]:
            name = x509.Name.from_rfc4514_string(re.sub(r"(?<!\\), +", ",", subject["x509Subject"]))
            if [attr.value for attr in name.get_attributes_for_oid(x509.NameOID.COMMON_NAME)] == [common_name]:
                matches.append(subject["subjectId"])
    if not matches:
        return "attention", "AWS has never seen this subject"
    if len(matches) != 1:
        return "unknown", "more than one subject has this common name"
    credentials = client.get_subject(subjectId=matches[0])["subject"]["credentials"]
    latest = max(credentials, key=lambda entry: entry["seenAt"])
    if latest["seenAt"].tzinfo is None or sum(entry["seenAt"] == latest["seenAt"] for entry in credentials) != 1:
        return "unknown", "the last use does not identify one certificate"
    ends = x509.load_pem_x509_certificate(latest["x509CertificateData"].encode()).not_valid_after_utc
    soon = ends - now <= timedelta(days=warn_days)
    return "attention" if soon else "ok", f"last used {latest['seenAt']:%Y-%m-%d}, good until {ends:%Y-%m-%d}"


def measure(
    config: Config, now: datetime, read: Callable[[str], str],
    modified: Callable[[str], datetime | None] | None = None,
) -> list[Measurement]:
    measured: list[Measurement] = []
    for item in config.credentials:
        state: State = "attention"
        detail = "no value is stored"
        warn_days = item.warn_days if item.warn_days is not None else config.warn_days
        try:
            if item.certificate is not None:
                state, detail = _certificate_state(item.certificate, now, warn_days)
            elif item.parameter is None:
                raise ValueError("missing parameter")
            elif item.lifetime_days is not None:
                if modified is None:
                    modified = partial(ssm_last_modified, region=resolve_region())
                stored = modified(item.parameter)
                if stored is not None:
                    state, detail = _lifetime_state(stored, item.lifetime_days, now, warn_days)
            elif secret := read(item.parameter).strip():
                state, detail = ask(item, secret, now, warn_days)
        except ClientError as exc:
            code = cast(dict[str, dict[str, str]], exc.response).get("Error", {}).get("Code")
            if item.certificate is not None or code != "ParameterNotFound":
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
    modified = partial(ssm_last_modified, region=resolve_region())
    return run_check(
        config.check_id, lambda: measure(config, now, read, modified), label="Long-lived secrets",
        expected=tuple(item.name for item in config.credentials), bucket=config.bucket,
        cadence_minutes=config.cadence_minutes, grace_minutes=config.grace_minutes, publish=cast(bool, args.publish))


if __name__ == "__main__":
    raise SystemExit(main())
