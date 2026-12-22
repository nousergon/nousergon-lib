"""The environment registry resolver: environment is one setting.

``nousergon_lib.env`` is the ONLY reader of the fleet environment registry
(clause ``ENV-REGISTRY`` of the delivery policy, plan S-03,
``alpha-engine-config-I12491``). Code asks it
for an account, region, bucket, stack, topic, instance or SSM prefix by ROLE
and never names one literally (``ENV-NO-LITERALS``)::

    from nousergon_lib import env

    e = env.resolve()                 # NE_ENV, default "prod"
    e.bucket("research")              # -> the research bucket's name
    e.topic_arn("pages")              # -> arn:aws:sns:<region>:<account>:<topic>
    e.s3_uri("crucible")              # -> s3://<crucible bucket>/<prefix>

Which environment: ``resolve(name)`` if given, else ``$NE_ENV``, else the
registry's declared ``default`` (``prod``).

Which registry: the ``registry`` argument if given, else ``$NE_ENV_REGISTRY``
(a local path). There is no default. The registry's values (account ids,
bucket names, instance ids, SSM prefixes) are the operator's private
deployment facts, so this public library ships only the schema and the
loader; the operator keeps the file in its private configuration and points
``NE_ENV_REGISTRY`` at it. Neither set raises :class:`RegistryNotConfiguredError`.

Everything fails loudly: an unknown environment, an unknown role, an unknown
key anywhere in the document, a missing key, or a malformed value raises.
Nothing is guessed and nothing falls back to a literal.

CLI (what the private repo's CI runs)::

    python -m nousergon_lib.env check [--registry PATH]  # schema and isolation
    python -m nousergon_lib.env show [NAME]  # print the resolved environment
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypeVar, cast

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, model_validator

from nousergon_lib.yaml_strict import UnreadableError, load_private

__all__ = [
    "ALERT_ROUTING_DIGEST",
    "ALERT_ROUTING_PAGE",
    "ENV_VAR",
    "REGISTRY_VAR",
    "SCHEMA_VERSION",
    "EnvRegistryError",
    "RegistryNotConfiguredError",
    "RegistrySchemaError",
    "UnknownEnvironmentError",
    "UnknownRoleError",
    "RoutingNotAllowedError",
    "Environment",
    "load_registry",
    "validate_registry",
    "environment_names",
    "current_name",
    "registry_path",
    "resolve",
    "isolation_errors",
]

#: Selects the environment. Unset means the registry's ``default``.
ENV_VAR = "NE_ENV"
#: The path of the operator's private registry file. Required: there is no default.
REGISTRY_VAR = "NE_ENV_REGISTRY"
#: The only schema version this resolver reads.
SCHEMA_VERSION = 1

#: ``alert_routing`` values (S-20, alpha-engine-config-I12508). ``page``: the
#: normal alert path, which may reach a phone. ``digest``: the environment's
#: alerts are records for its daily digest and console pane, and never page.
ALERT_ROUTING_PAGE = "page"
ALERT_ROUTING_DIGEST = "digest"


class EnvRegistryError(Exception):
    """Base class for every environment-registry failure."""


class RegistryNotConfiguredError(EnvRegistryError):
    """No registry path was given and ``$NE_ENV_REGISTRY`` is unset."""


class RegistrySchemaError(EnvRegistryError, ValueError):
    """The registry document does not match the schema."""


class UnknownEnvironmentError(EnvRegistryError, KeyError):
    """The requested environment is not declared in the registry."""

    def __str__(self) -> str:  # KeyError's default repr-quotes the message
        return str(self.args[0]) if self.args else ""


class UnknownRoleError(EnvRegistryError, KeyError):
    """The requested role (bucket, stack, topic, ...) is not declared."""

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else ""


class RoutingNotAllowedError(EnvRegistryError, ValueError):
    """The trader asked for an order route its environment does not allow."""


# --------------------------------------------------------------------- schema

_ROLE = r"^[a-z][a-z0-9_]*$"
_ENV_NAME = re.compile(r"^[a-z][a-z0-9-]*$")
_ROLE_RE = re.compile(_ROLE)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class _Store(_Strict):
    bucket: str = Field(pattern=_ROLE)
    prefix: str = Field(pattern=r"^[A-Za-z0-9_.\-/]*[A-Za-z0-9_.\-]$|^$")


class _Universe(_Strict):
    scope: str = Field(pattern=r"^(full|subset)$")
    bucket: str = Field(pattern=_ROLE)
    key: str = Field(pattern=r"^[A-Za-z0-9_.\-/]+$")


class _Schedule(_Strict):
    days: str = Field(pattern=r"^(DAILY|(MON|TUE|WED|THU|FRI|SAT|SUN)(-(MON|TUE|WED|THU|FRI|SAT|SUN))?)$")
    time_et: str = Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")


class _Trader(_Strict):
    #: Order routes the trader may enable in this environment (the values of
    #: crucible-trader's ``CRUCIBLE_TRADER_ORDER_ROUTING``). REQUIRED, and an
    #: empty list is a statement: this environment never routes (staging,
    #: S-19, ``alpha-engine-config-I12685``). Deny is the only reading of a
    #: route that is not listed.
    routing_allowed: list[str]

    @model_validator(mode="after")
    def _check(self) -> _Trader:
        for route in self.routing_allowed:
            if not _ROLE_RE.match(route):
                raise ValueError(f"trader.routing_allowed: every route must match {_ROLE}")
        if len(set(self.routing_allowed)) != len(self.routing_allowed):
            raise ValueError("trader.routing_allowed repeats a route")
        return self


class _StateStore(_Strict):
    #: ``None`` declares the branch absent (not yet provisioned), which is a
    #: statement, not an omission: the key itself is still required.
    neon_branch: str | None = Field(pattern=r"^[a-z0-9][a-z0-9_\-]*$")


_BUCKET_NAME = r"^[a-z0-9][a-z0-9.\-]{1,61}[a-z0-9]$"


class _Environment(_Strict):
    account: str = Field(pattern=r"^[0-9]{12}$")
    region: str = Field(pattern=r"^[a-z]{2}(-gov)?-[a-z]+-[0-9]$")
    buckets: dict[str, str] = Field(min_length=1)
    stores: dict[str, _Store]
    stacks: dict[str, str]
    state_store: _StateStore
    topics: dict[str, str]
    instances: dict[str, str]
    ssm_prefixes: dict[str, str]
    llm_cap_usd: float = Field(ge=0)
    alert_routing: Literal["page", "digest"]
    trader: _Trader
    universe: _Universe
    schedules_et: dict[str, _Schedule]

    @model_validator(mode="after")
    def _check(self) -> _Environment:
        checks: list[tuple[str, Mapping[str, object], str | None]] = [
            ("buckets", self.buckets, _BUCKET_NAME),
            ("stores", self.stores, None),
            ("stacks", self.stacks, r"^[A-Za-z][A-Za-z0-9\-]{0,127}$"),
            ("topics", self.topics, r"^[A-Za-z0-9_\-]{1,256}$"),
            ("instances", self.instances, r"^i-[0-9a-f]{8,17}$"),
            ("ssm_prefixes", self.ssm_prefixes, r"^/[A-Za-z0-9_.\-/]*/$"),
            ("schedules_et", self.schedules_et, None),
        ]
        for section, mapping, value_re in checks:
            for role, value in mapping.items():
                if not _ROLE_RE.match(role):
                    raise ValueError(f"{section}: every role must match {_ROLE}")
                if value_re is not None and (not isinstance(value, str) or not re.match(value_re, value)):
                    raise ValueError(f"{section}: every value must match {value_re}")
        for store in self.stores.values():
            if store.bucket not in self.buckets:
                raise ValueError("stores: every bucket must be a declared bucket role")
        if self.universe.bucket not in self.buckets:
            raise ValueError("universe.bucket is not a declared bucket role")
        return self


class _Registry(_Strict):
    schema_version: int
    default: str
    environments: dict[str, _Environment] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> _Registry:
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(f"schema_version is not supported (this resolver reads {SCHEMA_VERSION})")
        for name in self.environments:
            if not _ENV_NAME.match(name):
                raise ValueError(f"environments: every name must match {_ENV_NAME.pattern}")
        if self.default not in self.environments:
            raise ValueError("default is not a declared environment")
        # A consumer that sets no NE_ENV gets the default, so the default must
        # page: a registry edit can make a declared environment digest-only, but
        # never the one every unconfigured process resolves (fails toward the
        # operator, as krepis.alerts' own defaults do; I12508).
        if self.environments[self.default].alert_routing != ALERT_ROUTING_PAGE:
            raise ValueError(f"the default environment must have alert_routing: {ALERT_ROUTING_PAGE}")
        return self


def schema_errors(model: type[BaseModel], document: object, exc: ValidationError) -> str:
    """One line per error in ``document``: the place in ``model`` and the rule broken.

    A place is made of the model's own field names, its union tags and list
    positions. A key that came from the file shows as ``<key>``, because a private
    value can be one.
    """
    schema = model.model_json_schema()
    objects = [schema, *cast(dict[str, dict[str, object]], schema.get("$defs", {})).values()]
    fields = [cast(dict[str, dict[str, object]], part.get("properties", {})) for part in objects]
    own = {str(word) for part in fields for name, rule in part.items() for word in (name, rule.get("const", name))}
    lines: list[str] = []
    for error in exc.errors(include_input=False, include_url=False):
        place, rule = list(error["loc"]), error["msg"]
        if error["type"] == "extra_forbidden":
            place, rule = place[:-1], "has a key the schema does not know"
        elif error["type"] == "union_tag_invalid":
            rule = f"must be one of {error.get('ctx', {}).get('expected_tags')}"
        shown: list[str] = []
        at = document
        for part in place:
            # A number is a list position only inside a list: YAML also allows it as a key.
            position = isinstance(at, list) and isinstance(part, int)
            shown.append(str(part) if position or part in own else "<key>")
            if position:
                at = cast(list[object], at)[cast(int, part)]
            elif isinstance(at, Mapping) and part in at:
                at = cast(Mapping[object, object], at)[part]
        lines.append(f"  {'.'.join(shown) or 'top level'}: {rule}")
    return "\n".join(lines)


def validate_registry(doc: object) -> _Registry:
    """Validate a parsed registry document; raise :class:`RegistrySchemaError`."""
    if not isinstance(doc, Mapping):
        raise RegistrySchemaError(f"registry must be a mapping, got {type(doc).__name__}")
    try:
        return _Registry.model_validate(dict(cast(Mapping[object, object], doc)))
    except ValidationError as exc:
        errors = schema_errors(_Registry, cast(object, doc), exc)
        raise RegistrySchemaError(f"environment registry does not match the schema:\n{errors}") from None


# ------------------------------------------------------------------- loading


def registry_path(path: str | os.PathLike[str] | None = None) -> Path:
    """``path`` if given, else ``$NE_ENV_REGISTRY``; raise when neither is set."""
    if path is not None:
        return Path(path)
    configured = os.environ.get(REGISTRY_VAR, "").strip()
    if not configured:
        raise RegistryNotConfiguredError(
            f"no environment registry: set ${REGISTRY_VAR} to the operator's private registry file "
            "(or pass registry=). nousergon-lib ships no deployment values."
        )
    return Path(configured)


def load_registry(path: str | os.PathLike[str] | None = None) -> _Registry:
    """Read and validate the registry (``path``, else ``$NE_ENV_REGISTRY``)."""
    try:
        document = load_private(registry_path(path))
    except UnreadableError as exc:
        raise EnvRegistryError(f"environment registry: {exc}") from None
    return validate_registry(document)


def environment_names(path: str | os.PathLike[str] | None = None) -> list[str]:
    """The declared environment names, in registry order."""
    return list(load_registry(path).environments)


def current_name(path: str | os.PathLike[str] | None = None) -> str:
    """``$NE_ENV`` if set, else the registry's ``default``."""
    name = os.environ.get(ENV_VAR, "").strip()
    return name or load_registry(path).default


# ------------------------------------------------------------------ resolving


_T = TypeVar("_T")


def _lookup(section: str, mapping: Mapping[str, _T], role: str, env: str) -> _T:
    try:
        return mapping[role]
    except KeyError:
        known = ", ".join(sorted(mapping)) or "(none)"
        raise UnknownRoleError(f"environment {env!r} declares no {section} role {role!r}; declared: {known}") from None


@dataclass(frozen=True)
class Environment:
    """One resolved environment. Every accessor raises on an unknown role."""

    name: str
    account: str
    region: str
    llm_cap_usd: float
    alert_routing: str
    neon_branch: str | None
    universe_scope: str
    _spec: _Environment

    def bucket(self, role: str) -> str:
        return _lookup("bucket", self._spec.buckets, role, self.name)

    def stack(self, role: str) -> str:
        return _lookup("stack", self._spec.stacks, role, self.name)

    def topic(self, role: str) -> str:
        return _lookup("topic", self._spec.topics, role, self.name)

    def topic_arn(self, role: str) -> str:
        return f"arn:aws:sns:{self.region}:{self.account}:{self.topic(role)}"

    def instance(self, role: str) -> str:
        return _lookup("instance", self._spec.instances, role, self.name)

    def ssm_prefix(self, role: str) -> str:
        return _lookup("ssm prefix", self._spec.ssm_prefixes, role, self.name)

    def s3_uri(self, store: str) -> str:
        """``s3://<bucket>/<prefix>`` of a declared store."""
        spec = _lookup("store", self._spec.stores, store, self.name)
        base = f"s3://{self.bucket(spec.bucket)}"
        return f"{base}/{spec.prefix}" if spec.prefix else base

    @property
    def universe_uri(self) -> str:
        u = self._spec.universe
        return f"s3://{self.bucket(u.bucket)}/{u.key}"

    @property
    def routing_allowed(self) -> tuple[str, ...]:
        """Order routes the trader may enable here; empty means it never routes."""
        return tuple(self._spec.trader.routing_allowed)

    def assert_routing_allowed(self, route: str) -> None:
        """Raise :class:`RoutingNotAllowedError` unless ``route`` is declared here.

        Deny by default: a route the registry does not list is refused, and an
        environment that lists none (staging) refuses every route.
        """
        if route not in self._spec.trader.routing_allowed:
            allowed = ", ".join(self._spec.trader.routing_allowed) or "(none: this environment never routes)"
            raise RoutingNotAllowedError(
                f"environment {self.name!r} does not allow order route {route!r}; allowed: {allowed}"
            )

    def schedule_et(self, role: str) -> tuple[str, str]:
        """``(days, "HH:MM")`` in America/New_York for a declared schedule."""
        s = _lookup("schedule", self._spec.schedules_et, role, self.name)
        return s.days, s.time_et

    def roles(self, section: str) -> list[str]:
        """Declared role names of one section (``buckets``, ``stacks``, ...)."""
        mapping = getattr(self._spec, section, None)
        if not isinstance(mapping, dict):
            raise UnknownRoleError(f"{section!r} is not a role section of the registry")
        return sorted(cast(dict[str, object], mapping))

    def as_dict(self) -> dict[str, JsonValue]:
        return {"name": self.name, **cast(dict[str, JsonValue], self._spec.model_dump())}


def resolve(name: str | None = None, *, registry: str | os.PathLike[str] | None = None) -> Environment:
    """Resolve one environment (``name``, else ``$NE_ENV``, else the default)."""
    reg = load_registry(registry)
    chosen = name or os.environ.get(ENV_VAR, "").strip() or reg.default
    spec = reg.environments.get(chosen)
    if spec is None:
        known = ", ".join(reg.environments)
        source = "argument" if name else (f"${ENV_VAR}" if os.environ.get(ENV_VAR, "").strip() else "default")
        raise UnknownEnvironmentError(
            f"environment {chosen!r} (from {source}) is not declared in the registry; declared: {known}"
        )
    return Environment(
        name=chosen,
        account=spec.account,
        region=spec.region,
        llm_cap_usd=spec.llm_cap_usd,
        alert_routing=spec.alert_routing,
        neon_branch=spec.state_store.neon_branch,
        universe_scope=spec.universe.scope,
        _spec=spec,
    )


# ----------------------------------------------------------------- isolation


def isolation_errors(
    registry: str | os.PathLike[str] | None = None,
    *,
    default_routes: Collection[str] = (),
    default_only: Collection[str] = (),
    shared_stores: Collection[str] = (),
    same_time: Collection[str] = (),
) -> list[str]:
    """How the non-default environments fail to be isolated from the default one.

    The default environment is production: it owns the data, routes orders and
    pages. Every other environment runs in its own account, writes only its own
    buckets, reads the default's data of record in place, never routes, never
    pages, holds no fixed instance, spends less on models, and starts its jobs
    at other times. The schema cannot say this, because each environment is
    valid on its own.

    Resources are compared by the name AWS sees, under whatever role either
    environment gives it: two roles can point at one bucket. An exception is
    therefore always named by the caller or by a role, never by a value.

    ``default_routes`` is exactly what the default environment may route to.
    ``default_only`` names ``section.role`` entries only the default may have.
    ``shared_stores`` names the stores the others read from the default's bucket.
    ``same_time`` names schedules allowed to start at the default's own time.
    """
    reg = load_registry(registry)
    default = reg.environments[reg.default]
    errors: list[str] = []
    if sorted(default.trader.routing_allowed) != sorted(default_routes):
        errors.append(f"{reg.default}: trader.routing_allowed is not exactly the expected {sorted(default_routes)}")
    others = {name: spec for name, spec in reg.environments.items() if name != reg.default}
    if not others:
        errors.append(f"no environment besides the default {reg.default!r} is declared")
    entries = [entry.partition(".")[::2] for entry in default_only]
    named = [*entries, *(("stores", role) for role in shared_stores), *(("schedules_et", role) for role in same_time)]
    errors += [
        f"{reg.default}: {section}.{role} is named as an exception but not declared"
        for section, role in named
        if role not in _roles(default, section)
    ]

    def uri(spec: _Environment, store: _Store | _Universe) -> tuple[str, str]:
        return spec.buckets[store.bucket], store.prefix if isinstance(store, _Store) else store.key

    for name, spec in others.items():
        expected = [
            (spec.account != default.account, "account is the default environment's"),
            (spec.region == default.region, "region differs from the default environment's"),
            (not spec.trader.routing_allowed, "trader.routing_allowed must be empty: only the default environment routes"),
            (spec.alert_routing == ALERT_ROUTING_DIGEST, f"alert_routing must be {ALERT_ROUTING_DIGEST}"),
            (not spec.instances, "instances must be empty: a fixed instance belongs to the default environment"),
            (0 < spec.llm_cap_usd < default.llm_cap_usd, "llm_cap_usd must be above 0 and below the default environment's"),
            (spec.state_store.neon_branch != default.state_store.neon_branch, "state_store is the default environment's"),
            (
                (spec.universe.scope, uri(spec, spec.universe)) == (default.universe.scope, uri(default, default.universe)),
                "universe must be the one the default environment reads",
            ),
        ]
        errors += [f"{name}: {message}" for holds, message in expected if not holds]

        muted = spec.topics.get("pages_muted", "")
        heard = {topic for role, topic in default.topics.items() if role != "pages_muted"}
        if not muted.endswith("-muted") or muted in heard:
            errors.append(f"{name}: topics.pages_muted must end in -muted and be no other topic of {reg.default}")
        errors += [f"{name}: topics.{role} is not the muted topic" for role, topic in spec.topics.items() if topic != muted]

        # The one shared pair is the bucket role both environments read the universe from.
        errors += [
            f"{name}: buckets.{role} is {reg.default}'s buckets.{theirs}"
            for role, bucket in spec.buckets.items()
            for theirs, taken in default.buckets.items()
            if bucket == taken and not (role == theirs == default.universe.bucket)
        ]
        for role, store in spec.stores.items():
            if role in shared_stores:
                if role in default.stores and uri(spec, store) != uri(default, default.stores[role]):
                    errors.append(f"{name}: stores.{role} must be exactly the default environment's data of record")
            elif spec.buckets[store.bucket] in default.buckets.values():
                errors.append(f"{name}: stores.{role} is in a bucket of {reg.default} and is not a shared store")

        for section in ("buckets", "stores", "stacks", "topics", "ssm_prefixes", "schedules_et"):
            for role in sorted(_roles(spec, section).keys() - _roles(default, section).keys()):
                errors.append(f"{name}: {section}.{role} has no counterpart in {reg.default}")
        for section, only in entries:
            value = _roles(default, section).get(only)
            errors += [
                f"{name}: {section}.{role} is {section}.{only}, which belongs to {reg.default} only"
                for role, theirs in _roles(spec, section).items()
                if role == only or theirs == value
            ]
        errors += [
            f"{name}: stacks.{role} is not the stack {reg.default} runs"
            for role, stack in spec.stacks.items()
            if stack != default.stacks.get(role, stack)
        ]
        errors += [
            f"{name}: schedules_et.{role} starts at the same time as {reg.default}"
            for role, schedule in spec.schedules_et.items()
            if role not in same_time
            and role in default.schedules_et
            and schedule.time_et == default.schedules_et[role].time_et
        ]
    return errors


def _roles(spec: _Environment, section: str) -> dict[str, object]:
    """One section's role -> value mapping; empty for a name that is not a role section."""
    mapping = cast(object, getattr(spec, section, None))
    return cast(dict[str, object], mapping) if isinstance(mapping, dict) else {}


# ----------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="python -m nousergon_lib.env", description="Fleet environment registry: validate, resolve."
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="validate a registry file and the isolation of its non-default environments")
    c.add_argument("--registry", help=f"the registry file (default: ${REGISTRY_VAR})")
    c.add_argument("--default-route", action="append", default=[], metavar="ROUTE",
                   help="an order route the default environment allows; it must allow exactly these, none if unset (repeatable)")
    c.add_argument("--default-only", action="append", default=[], metavar="SECTION.ROLE",
                   help="a role only the default environment may declare (repeatable)")
    c.add_argument("--shared-store", action="append", default=[], metavar="ROLE",
                   help="a store the others read from the default environment's bucket (repeatable)")
    c.add_argument("--same-time", action="append", default=[], metavar="ROLE",
                   help="a schedule that may start at the default environment's time (repeatable)")
    s = sub.add_parser("show", help="print one resolved environment as JSON")
    s.add_argument("name", nargs="?")
    args = p.parse_args(argv)
    try:
        if args.cmd == "check":
            path = registry_path(args.registry)
            errors = isolation_errors(
                path,
                default_routes=args.default_route,
                default_only=args.default_only,
                shared_stores=args.shared_store,
                same_time=args.same_time,
            )
            for error in errors:
                print(f"ERROR: {error}", file=sys.stderr)
            if errors:
                return 1
            reg = load_registry(path)
            print(f"OK: {path} declares {', '.join(reg.environments)} (default {reg.default}); isolation holds")
            return 0
        print(json.dumps(resolve(args.name).as_dict(), indent=2, sort_keys=True))
        return 0
    except EnvRegistryError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
