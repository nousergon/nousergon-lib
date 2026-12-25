"""Every capability that can spend must name a budgeted service.

Run with ``python -m nousergon_lib.costs.capability --config FILE [--publish | --report] [--verify-breakers]``.

THE RULE. For every principal in the account (each non-service-linked role, each user, each group),
every ``Allow`` it holds (inline, attached managed, and for users every group it belongs to) resolves
to a service. That service must carry a line in ``services`` with ``monthly_budget_usd > 0`` (or
``zero_because: measured-zero``), or its prefix must be declared free, and free only for the actions
``free_actions`` names where it names any. A wildcard (``*``, ``Allow`` + ``NotAction``), an unknown
prefix or an unresolvable policy is never free: it is a finding unless a declaration covers it. An
unbudgeted capability is one the budget owner has not approved, and approval is adding the line.

Users and groups are the exception, roles the norm: a user or group holding any spend-bearing
capability needs a declaration whose ``scope_grants`` covers it. Every per-request biller any
principal can call must be under the control its line computes to, and every creation grant must be
semantically bounded or named by a declaration.

The rules, numbered as the fleet's coverage plan numbers them:

1. A wildcard (``*``, ``Allow`` + ``NotAction``) is a finding unless a declaration's
   ``scope_grants.actions`` names ``*``.
2. A prefix with no ``iam_prefixes`` line that is not declared free is a finding.
3. A $0 line that is not ``zero_because: measured-zero`` is a finding.
4. A free prefix is free only for its ``free_actions``, and never for an unbounded action.
5. A user or group holding any spend-bearing grant needs an in-date declaration covering it.
6. An unbounded (per-request-billed) action needs a line above $0. If that line computes to ``deny``,
   its service must be in ``breaker_services`` and the role gated or exempt; a user or group needs an
   unconditional ``Deny`` on ``Resource: "*"``.
7. A creation action needs a semantic bound (an instance-type allow-list or a pinned launch template
   for EC2 launches, fully literal resources otherwise) or an in-date declaration naming it.
8. Hygiene: a gated role missing in IAM; a declaration with no ``scope_grants``; a declared policy or
   action no longer held; a passed ``retire_by``; an unresolvable policy (UNGRADED); zero graded is
   UNGRADED.
9. A launch-capable principal with no permissions boundary is a non-failing notice.

WHY NOT A VERB HEURISTIC. "Writes spend, reads are free" is the obvious rule and it is wrong: a Cost
Explorer ``Get`` bills per request. A verb-keyed checker grades the most expensive action on a role as
free, so the prefix map is explicit and reviewed.

WHAT ITS SILENCE LOOKS LIKE. The check reports how many action patterns it graded, not only its
verdict. A run that resolves zero actions on the gated roles is UNGRADED, never a pass.

THE BREAKER SET. Rule 6 needs to know which services carry a live breaker. ``breaker_services`` in
the config declares them. With a :class:`BudgetsReader` (``--verify-breakers``), the live set is the
declared set intersected with the services whose budget has an action not in
``EXECUTION_FAILURE``. A failed Budgets read makes the live state unknown: no breaker is counted,
so a ``deny`` service still grades as a finding, worded "breaker live state unknown (Budgets read
failed: <code>)" rather than as a missing breaker. Without a reader the declared set is used
as it stands, and the report and the record say "breakers declared, not verified live". IAM is read
through one action, ``iam:GetAccountAuthorizationDetails``, which carries no charge.

``--report`` prints the text report and exits 0 (pass), 1 (findings) or 2 (UNGRADED), publishing
nothing. Otherwise :func:`nousergon_lib.run_check.run_check` derives the verdict and, with
``--publish``, writes the fleet check record: exit 0 for ok, 3 for findings, 1 for an error.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import sys
import urllib.parse
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal, Protocol, cast
from uuid import uuid4

from botocore.exceptions import ClientError  # pyright: ignore[reportMissingTypeStubs] - untyped SDK
from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing_extensions import Self

from nousergon_lib.config_refusal import config_refusal
from nousergon_lib.cost_gate.grade import (  # the glob semantics the pre-merge cost gate already uses
    action_matches,
    globs_overlap,
    is_wildcard_pattern,
    pattern_within,
)
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.yaml_strict import safe_load_unique

Statement = Mapping[str, object]

#: The one IAM read action this check needs. It has no resource-level permissions, so it needs
#: ``Resource: "*"``. Named so an UNGRADED line can quote it.
REQUIRED_IAM_ACTION = "iam:GetAccountAuthorizationDetails"

#: The four EC2 launch actions whose bound is ``ec2:InstanceType`` or a pinned launch template.
#: Every other creation action is bounded by a fully literal granted Resource.
EC2_LAUNCH_ACTIONS = frozenset({
    "ec2:RunInstances", "ec2:CreateFleet",
    "ec2:RequestSpotInstances", "ec2:RequestSpotFleet",
})

#: The record's keys, fixed before measuring.
EXPECTED = ("iam", "coverage", "boundary")
MAX_AGE = timedelta(hours=1)

_AWS_MANAGED_PREFIX = "arn:aws:iam::aws:policy/"


# ─────────────────────────────────────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────────────────────────────────────

Usd = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]
#: A date written in YAML either bare or quoted.
Day = Annotated[date, Field(strict=False)]


class _Model(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class TemporaryAllocation(_Model):
    """A line's amount until ``expires`` (inclusive); after it the standing amount applies again."""

    monthly_budget_usd: Usd
    expires: Day


class ServiceLine(_Model):
    """One budgeted service. Its key is the service name the breaker set and findings use."""

    monthly_budget_usd: Usd
    #: The IAM prefixes (``ec2``, ``logs``) whose actions bill to this service.
    iam_prefixes: list[str] = []
    #: ``measured-zero`` marks an approved $0 line; any other value approves nothing.
    zero_because: str | None = None
    #: Price of one request, for a per-request-billed service. Absent: not billed per request.
    unit_price_usd: Positive | None = None
    #: What this line is a retained fallback for. A fallback always computes to ``alert``.
    fallback_for: str | None = None
    #: Roles that may hold this service's unbounded actions without the breaker naming them.
    breaker_exemptions: list[str] = []
    temporary_allocation: TemporaryAllocation | None = None


class ScopeGrants(_Model):
    #: Grant sources approved: ``inline:<name>``, ``managed:<name>``, ``group:<g>/managed:<name>``.
    policies: list[str] = []
    #: IAM action globs approved by name; ``*`` approves everything.
    actions: list[str] = []


class Declaration(_Model):
    """The budget owner's approval of a principal's exposure, for a window when ``retire_by`` is set."""

    #: Prose. A bare ``*`` is read as ``scope_grants.actions: ['*']``.
    scope: str | None = None
    scope_grants: ScopeGrants | None = None
    retire_by: Day | None = None
    tracked_in: str | None = None
    why: str | None = None


class Enforcement(_Model):
    """The arithmetic behind ``deny``: what a retry loop spends before an alert can report it."""

    #: Requests a loop issues in one day against a per-request-billed API.
    loop_calls_per_day: Annotated[int, Field(gt=0)]
    #: Days from the start of a breach until the alert path reports it.
    alert_cycle_days: Positive


class CapabilityGate(_Model):
    gated_roles: list[str] = []
    #: Prefix to the reason it carries no charge.
    free_prefixes: dict[str, str] = {}
    #: A free prefix listed here is free only for these action patterns.
    free_actions: dict[str, list[str]] = {}
    #: Per-request-billed action to why it is unbounded.
    unbounded_actions: dict[str, str] = {}
    #: Action that creates a billed resource, to what it creates.
    creation_actions: dict[str, str] = {}
    declared_principals: dict[str, Declaration] = {}

    @model_validator(mode="after")
    def _free_actions_narrow_free_prefixes(self) -> Self:
        free = {prefix.lower() for prefix in self.free_prefixes}
        for prefix, actions in self.free_actions.items():
            if prefix.lower() not in free:
                raise ValueError("free_actions names a prefix that is not in free_prefixes")
            if any(not action.lower().startswith(prefix.lower() + ":") for action in actions):
                raise ValueError("a free_actions entry is outside its prefix")
        return self


class CapabilityConfig(_Model):
    #: The fleet check this publishes, and the bucket of the fleet check records.
    check_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]+$")]
    checks_bucket: Annotated[str, Field(min_length=1)]
    cadence_minutes: Annotated[int, Field(gt=0)]
    grace_minutes: Annotated[int, Field(gt=0)]
    enforcement: Enforcement
    #: Services declared to carry a breaker (a budget action that denies the service's actions).
    #: Verified live only when the check is given a :class:`BudgetsReader`.
    breaker_services: list[str] = []
    services: dict[str, ServiceLine]
    capability_gate: CapabilityGate

    @model_validator(mode="after")
    def _breakers_name_lines(self) -> Self:
        if any(service not in self.services for service in self.breaker_services):
            raise ValueError("breaker_services names a service with no line")
        return self

    @model_validator(mode="after")
    def _no_prefix_claims_two_lines(self) -> Self:
        seen: set[str] = set()
        for line in self.services.values():
            for prefix in line.iam_prefixes:
                key = prefix.lower()
                if key in seen:
                    raise ValueError("iam_prefixes names a prefix on two service lines")
                seen.add(key)
        return self


def load_config(path: Path) -> CapabilityConfig:
    """Validate the config file. Duplicate keys are refused."""
    return CapabilityConfig.model_validate(safe_load_unique(path.read_text(encoding="utf-8")))


def effective_budget(line: ServiceLine, on: date) -> float:
    """The amount a line carries on ``on``: its temporary allocation through its expiry, else standing."""
    alloc = line.temporary_allocation
    if alloc is not None and on <= alloc.expires:
        return float(alloc.monthly_budget_usd)
    return float(line.monthly_budget_usd)


def worst_case_per_alert_cycle(unit_price_usd: float, enforcement: Enforcement) -> float:
    """What a loop against this API can spend before any alert reports it."""
    return enforcement.loop_calls_per_day * enforcement.alert_cycle_days * unit_price_usd


def required_enforcement(line: ServiceLine, budget_usd: float, enforcement: Enforcement) -> Literal["deny", "alert"]:
    """``deny`` when alerting cannot catch a loop before it outspends the line, otherwise ``alert``.

    A line with no ``unit_price_usd`` does not bill per request, so it is ``alert``. A fallback is
    always ``alert``: a denied fallback fails exactly when the thing it backs up has already failed.
    """
    if line.fallback_for:
        return "alert"
    if not line.unit_price_usd:
        return "alert"
    return "deny" if worst_case_per_alert_cycle(line.unit_price_usd, enforcement) > budget_usd else "alert"


# ─────────────────────────────────────────────────────────────────────────────
# THE IAM SEMANTIC RESOLVER
#
# One model of "what can this principal do", for roles, users and groups alike.
#   - `Action` entries are IAM globs (`*`, `svc:*`, `svc:Get*`), matched case-insensitively.
#     `[` is a literal, as in IAM, never a character class.
#   - `Allow` + `NotAction` grants everything except the listed actions: a spend-bearing wildcard.
#   - A `Deny` subtracts only when it is unconditional and on `Resource: "*"`.
#   - Every managed policy resolves to its default-version document. One that cannot be resolved
#     is UNGRADED, never an empty grant.
#   - A wildcard in the service half of an action (`*:Get*`) is graded as `*`.
# The glob functions are the pre-merge cost gate's (`nousergon_lib.cost_gate.grade`), so the gate on
# a change and this check on the account answer the same question the same way.
# ─────────────────────────────────────────────────────────────────────────────


def _as_list(value: object) -> list[object]:
    if value is None:
        return []
    if isinstance(value, (str, dict)):
        return [value]
    if isinstance(value, (list, tuple, set, frozenset)):
        return list(cast("Iterable[object]", value))
    return [value]


def _strs(value: object) -> list[str]:
    return [str(item) for item in _as_list(value)]


def _mapping(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


class PolicyUnreadable(ValueError):
    """A policy document that does not decode to a JSON object. Its policy is UNRESOLVED, never empty."""


def _parse_policy_document(doc: object) -> dict[str, object]:
    """Documents arrive as dicts through boto3, but as URL-encoded JSON through the raw API.

    An absent document, or anything that does not decode to an object, raises
    :class:`PolicyUnreadable`, so its caller marks the policy unresolved (UNGRADED) instead of
    reading it as a grant of nothing.
    """
    if doc is None:
        raise PolicyUnreadable("policy document is absent")
    if isinstance(doc, str):
        try:
            doc = json.loads(urllib.parse.unquote(doc))
        except ValueError:
            raise PolicyUnreadable("policy document is not JSON") from None
    if not isinstance(doc, dict):
        raise PolicyUnreadable("policy document is not a JSON object")
    return cast("dict[str, object]", doc)


def _service_part(pattern: str) -> str:
    return str(pattern).split(":", 1)[0].lower()


@dataclass(frozen=True)
class Capability:
    """One granted action pattern and its source. ``not_action`` is set for ``Allow`` + ``NotAction``:
    the capability is everything except those patterns."""

    pattern: str
    source: str = "unattributed"
    not_action: tuple[str, ...] | None = None

    @property
    def is_wildcard(self) -> bool:
        return self.not_action is not None or is_wildcard_pattern(self.pattern)

    def covers(self, action: str) -> bool:
        if self.not_action is not None:
            return not any(action_matches(p, action) for p in self.not_action)
        return action_matches(self.pattern, action)

    def overlaps(self, pattern: str) -> bool:
        if self.not_action is not None:
            return not any(pattern_within(pattern, p) for p in self.not_action)
        return globs_overlap(self.pattern, pattern)

    def display(self) -> str:
        if self.not_action is not None:
            return f"Allow+NotAction{sorted(self.not_action)}"
        return self.pattern


def statement_covers(statement: Statement, action: str) -> bool:
    if "NotAction" in statement:
        return not any(action_matches(p, action) for p in _strs(statement["NotAction"]))
    return any(action_matches(p, action) for p in _strs(statement.get("Action")))


def statement_overlaps(statement: Statement, pattern: str) -> bool:
    if "NotAction" in statement:
        return not any(pattern_within(pattern, p) for p in _strs(statement["NotAction"]))
    return any(globs_overlap(p, pattern) for p in _strs(statement.get("Action")))


def is_standing_deny(statement: Statement) -> bool:
    """A Deny with no Condition, no NotResource, and ``Resource: "*"``."""
    if statement.get("Effect") != "Deny":
        return False
    if statement.get("Condition") or "NotResource" in statement:
        return False
    return "*" in _strs(statement.get("Resource"))


@dataclass(frozen=True)
class Grant:
    source: str
    statement: Statement


@dataclass
class Principal:
    kind: str  # "role" | "user" | "group"
    name: str
    allows: list[Grant] = field(default_factory=list["Grant"])
    denies: list[Grant] = field(default_factory=list["Grant"])
    unresolved: list[str] = field(default_factory=list[str])
    boundary: str | None = None
    groups: list[str] = field(default_factory=list[str])

    def capabilities(self) -> list[Capability]:
        out: list[Capability] = []
        for g in self.allows:
            st = g.statement
            if "NotAction" in st:
                out.append(Capability("*", g.source, tuple(_strs(st["NotAction"]))))
                continue
            out.extend(Capability(act, g.source) for act in _strs(st.get("Action")))
        return out

    def statements(self) -> list[Statement]:
        return [g.statement for g in self.allows]

    def standing_denies(self, action: str) -> bool:
        return any(is_standing_deny(g.statement) and statement_covers(g.statement, action) for g in self.denies)

    def sources(self) -> set[str]:
        return {g.source for g in self.allows} | set(self.unresolved)


#: AWS-managed policies resolved by name when their document is not in the payload. The live read
#: asks for AWS-managed documents too, so this is a small fallback. A name not here and not in the
#: payload is UNRESOLVED, which is a finding.
_KNOWN_MANAGED_POLICY_STATEMENTS: Mapping[str, list[Statement]] = {
    "AdministratorAccess": [{"Effect": "Allow", "Action": "*", "Resource": "*"}],
    "AWSLambdaBasicExecutionRole": [{
        "Effect": "Allow",
        "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
        "Resource": "*",
    }],
}


def _default_version_document(policy_detail: Mapping[str, object]) -> dict[str, object] | None:
    for v in _as_list(policy_detail.get("PolicyVersionList")):
        version = _mapping(v)
        if version.get("IsDefaultVersion"):
            return _parse_policy_document(version.get("Document"))
    return None


def _policies_by_arn(auth_details: Mapping[str, object]) -> dict[str, dict[str, object] | None]:
    """Each policy's default-version document; ``None`` for one whose document is absent or unreadable."""
    out: dict[str, dict[str, object] | None] = {}
    for p in _as_list(auth_details.get("Policies")):
        policy = _mapping(p)
        arn = policy.get("Arn")
        if not arn:
            continue
        try:
            doc = _default_version_document(policy)
        except PolicyUnreadable:
            out[str(arn)] = None
            continue
        # A policy in the payload with no default-version document was never graded: unresolved,
        # never the name table's guess.
        out[str(arn)] = doc
    return out


def _statements_of(doc: object) -> list[Statement]:
    """The document's statements. A missing or malformed ``Statement``, or a statement that is not an
    object, raises :class:`PolicyUnreadable`: what such a policy grants is unknown, never nothing."""
    raw = _parse_policy_document(doc).get("Statement")
    if isinstance(raw, dict):
        raw = [cast("dict[str, object]", raw)]
    if not isinstance(raw, list):
        raise PolicyUnreadable("policy Statement is missing or not a list or object")
    statements: list[Statement] = []
    for st in cast("list[object]", raw):
        if not isinstance(st, dict):
            raise PolicyUnreadable("a policy statement is not an object")
        statements.append(cast("dict[str, object]", st))
    return statements


def _collect(principal: Principal, source: str, doc: object) -> None:
    try:
        statements = _statements_of(doc)
    except PolicyUnreadable:
        principal.unresolved.append(source)
        return
    for st in statements:
        grant = Grant(source, st)
        if st.get("Effect") == "Allow":
            principal.allows.append(grant)
        elif st.get("Effect") == "Deny":
            principal.denies.append(grant)


def _attach(principal: Principal, entity: Mapping[str, object], inline_key: str,
            policies_by_arn: Mapping[str, dict[str, object] | None]) -> None:
    for item in _as_list(entity.get(inline_key)):
        entry = _mapping(item)
        _collect(principal, f"inline:{entry.get('PolicyName')}", entry.get("PolicyDocument"))
    for item in _as_list(entity.get("AttachedManagedPolicies")):
        ap = _mapping(item)
        arn = str(ap.get("PolicyArn") or "")
        name = str(ap.get("PolicyName") or "")
        source = f"managed:{name or arn}"
        if arn in policies_by_arn and policies_by_arn[arn] is None:
            principal.unresolved.append(source)  # in the payload, but absent or unreadable: never the fallback table
            continue
        doc: object = policies_by_arn.get(arn) if arn else None
        if doc is None and arn.startswith(_AWS_MANAGED_PREFIX):
            known = _KNOWN_MANAGED_POLICY_STATEMENTS.get(name)
            doc = {"Statement": known} if known is not None else None
        if doc is None:
            principal.unresolved.append(source)
            continue
        _collect(principal, source, doc)


def _is_service_linked(role_detail: Mapping[str, object]) -> bool:
    return str(role_detail.get("Path", "")).startswith("/aws-service-role/")


def _boundary(entity: Mapping[str, object]) -> str | None:
    arn = _mapping(entity.get("PermissionsBoundary")).get("PermissionsBoundaryArn")
    return None if arn is None else str(arn)


def build_inventory(auth_details: Mapping[str, object]) -> dict[str, Principal]:
    """Every principal, keyed ``role:NAME`` / ``user:NAME`` / ``group:NAME``.

    Groups are principals in their own right: an empty group carrying an admin policy is one
    add-user-to-group away from exposure, and grading it only through members never sees it.
    """
    policies_by_arn = _policies_by_arn(auth_details)
    out: dict[str, Principal] = {}

    groups: dict[str, Principal] = {}
    for item in _as_list(auth_details.get("GroupDetailList")):
        g = _mapping(item)
        p = Principal("group", str(g["GroupName"]))
        _attach(p, g, "GroupPolicyList", policies_by_arn)
        groups[p.name] = p
        out[f"group:{p.name}"] = p

    for item in _as_list(auth_details.get("UserDetailList")):
        u = _mapping(item)
        p = Principal("user", str(u["UserName"]), boundary=_boundary(u), groups=_strs(u.get("GroupList")))
        _attach(p, u, "UserPolicyList", policies_by_arn)
        for gname in p.groups:
            group = groups.get(gname)
            if group is None:
                p.unresolved.append(f"group:{gname}")
                continue
            p.allows.extend(Grant(f"group:{gname}/{x.source}", x.statement) for x in group.allows)
            p.denies.extend(Grant(f"group:{gname}/{x.source}", x.statement) for x in group.denies)
            p.unresolved.extend(f"group:{gname}/{x}" for x in group.unresolved)
        out[f"user:{p.name}"] = p

    for item in _as_list(auth_details.get("RoleDetailList")):
        r = _mapping(item)
        if _is_service_linked(r):
            continue
        p = Principal("role", str(r["RoleName"]), boundary=_boundary(r))
        _attach(p, r, "RolePolicyList", policies_by_arn)
        out[f"role:{p.name}"] = p
    return out


class _Paginator(Protocol):
    def paginate(self, **kwargs: object) -> Iterable[Mapping[str, object]]: ...


class IamClient(Protocol):
    """The part of a boto3 IAM client this check uses."""

    def get_paginator(self, operation_name: str) -> _Paginator: ...


_AUTH_KEYS = ("UserDetailList", "GroupDetailList", "RoleDetailList", "Policies")


def fetch_account_authorization_details(iam: IamClient) -> dict[str, list[object]]:
    """Every page of ``get_account_authorization_details``, unioned.

    One action covers users, groups, roles and the documents of every managed policy attached to any
    of them, AWS-managed included, so no hand-kept name table stands in for a real document.
    """
    out: dict[str, list[object]] = {key: [] for key in _AUTH_KEYS}
    paginator = iam.get_paginator("get_account_authorization_details")
    for page in paginator.paginate(Filter=["User", "Group", "Role", "LocalManagedPolicy", "AWSManagedPolicy"]):
        for key in _AUTH_KEYS:
            out[key].extend(_as_list(page.get(key)))
    return out


class _BudgetsPaginator(Protocol):
    def paginate(self, **kwargs: object) -> Iterable[Mapping[str, object]]: ...


class BudgetsClient(Protocol):
    """The part of a boto3 Budgets client the live breaker read uses."""

    def get_paginator(self, operation_name: str) -> _BudgetsPaginator: ...

    def describe_budget_actions_for_budget(self, *, AccountId: str, BudgetName: str) -> Mapping[str, object]: ...


class BudgetsReader(Protocol):
    """Which services have a budget with a live action. Raises when it cannot tell."""

    def services_with_a_live_breaker(self) -> set[str]: ...


class Boto3Budgets:
    """A :class:`BudgetsReader` over a boto3 Budgets client and the account it reads.

    A service counts when a budget filtered to it carries an action whose status is not
    ``EXECUTION_FAILURE``. A DAILY budget is skipped: Budgets refuses actions on one, and asking
    would fail the whole read.
    """

    def __init__(self, client: BudgetsClient, account_id: str) -> None:
        if not account_id:
            raise ValueError("account_id must be named")
        self._client, self._account = client, account_id

    def services_with_a_live_breaker(self) -> set[str]:
        out: set[str] = set()
        for page in self._client.get_paginator("describe_budgets").paginate(AccountId=self._account):
            for item in _as_list(page.get("Budgets")):
                budget = _mapping(item)
                if budget.get("TimeUnit") == "DAILY":
                    continue
                actions = _as_list(self._client.describe_budget_actions_for_budget(
                    AccountId=self._account, BudgetName=str(budget["BudgetName"])).get("Actions"))
                live = [a for a in actions if _mapping(a).get("Status") != "EXECUTION_FAILURE"]
                services = _strs(_mapping(budget.get("CostFilters")).get("Service"))
                if services and live:
                    out.add(services[0])
        return out


def _boto3_budgets() -> BudgetsReader:
    import boto3  # pyright: ignore[reportMissingTypeStubs] - untyped SDK

    sts = cast("_Sts", boto3.client("sts"))  # pyright: ignore[reportUnknownMemberType] - SDK boundary
    account = str(sts.get_caller_identity()["Account"])
    client = cast(BudgetsClient, boto3.client("budgets", region_name="us-east-1"))  # pyright: ignore[reportUnknownMemberType] - SDK boundary
    return Boto3Budgets(client, account)


class _Sts(Protocol):
    def get_caller_identity(self) -> Mapping[str, object]: ...


#: How the breaker set was established: ``declared`` (config only, Budgets not read), ``live`` (the
#: Budgets read succeeded) or ``unknown`` (the read failed, so no breaker is counted).
BreakerState = Literal["declared", "live", "unknown"]


@dataclass(frozen=True)
class Breakers:
    """The breaker set rule 6 grades with, and how it was established."""

    #: The services counted as carrying a breaker. Empty when ``state`` is ``unknown``.
    live: frozenset[str]
    note: str
    state: BreakerState = "declared"
    #: The configured services, whatever the read found.
    declared: frozenset[str] = frozenset()
    #: The Budgets error code or exception type, when ``state`` is ``unknown``.
    failure: str | None = None

    @classmethod
    def from_config(cls, config: CapabilityConfig) -> Breakers:
        declared = frozenset(config.breaker_services)
        return cls(declared, f"breakers declared, not verified live: {len(declared)} service(s)",
                   "declared", declared)

    def lead(self) -> str:
        """How the OK line names the breaker an unbounded action sits behind."""
        return {"declared": "declared breaker (not verified live)", "live": "live breaker",
                "unknown": f"breaker (live state unknown: Budgets read failed: {self.failure})"}[self.state]


def resolve_breakers(config: CapabilityConfig,
                     budgets: BudgetsReader | Callable[[], BudgetsReader] | None) -> Breakers:
    """Declared breakers, intersected with the live read when a reader is given.

    A failed read counts as no live breaker: every ``deny`` service then grades as unenforced.
    """
    declared = frozenset(config.breaker_services)
    if budgets is None:
        return Breakers.from_config(config)
    try:
        reader = budgets() if callable(budgets) else budgets
        live = reader.services_with_a_live_breaker()
    except Exception as exc:  # noqa: BLE001 - fails toward findings, reported without its text
        code = _unreadable(exc)
        return Breakers(frozenset(), f"breaker live state unknown (Budgets read failed: {code}): no breaker "
                                     f"is counted, so every deny service grades as unenforced",
                        "unknown", declared, code)
    kept = declared & live
    missing = sorted(declared - live)
    note = f"breakers verified live: {len(kept)} of {len(declared)} declared service(s)"
    if missing:
        note += " (no live action: " + ", ".join(missing) + ")"
    return Breakers(kept, note, "live", declared)


class StaticIam:
    """An :class:`IamClient` that serves one saved ``get-account-authorization-details`` document."""

    def __init__(self, auth_details: Mapping[str, object]) -> None:
        self._page = auth_details

    def get_paginator(self, operation_name: str) -> _Paginator:
        if operation_name != "get_account_authorization_details":
            raise ValueError("only get_account_authorization_details is served")
        return self

    def paginate(self, **kwargs: object) -> Iterable[Mapping[str, object]]:
        del kwargs
        return [self._page]


def user_actions_from_auth_details(auth_details: Mapping[str, object]) -> dict[str, list[str]]:
    """Every user's granted patterns (own and group-inherited); an unresolvable one is ``UNRESOLVED:<source>``."""
    return {p.name: [c.display() for c in p.capabilities()] + [f"UNRESOLVED:{u}" for u in p.unresolved]
            for p in build_inventory(auth_details).values() if p.kind == "user"}


def user_principals_from_auth_details(auth_details: Mapping[str, object]) -> dict[str, Principal]:
    """Every user as a resolved Principal, grants keeping their provenance."""
    return {p.name: p for p in build_inventory(auth_details).values() if p.kind == "user"}


def role_statements_from_auth_details(auth_details: Mapping[str, object]) -> dict[str, list[Statement]]:
    """Every non-service-linked role's ``Allow`` statements, inline and attached."""
    return {p.name: p.statements() for p in build_inventory(auth_details).values() if p.kind == "role"}


# ─────────────────────────────────────────────────────────────────────────────
# GRADING
# ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Scope:
    policies: tuple[str, ...]
    actions: tuple[str, ...]

    def text(self) -> str:
        return str({"policies": list(self.policies), "actions": list(self.actions)})


def declared_scope(entry: Declaration) -> _Scope | None:
    """The gradable half of a declaration: its ``scope_grants``, or ``actions: ['*']`` for ``scope: '*'``.

    Any other prose-only scope cannot be graded, and an ungradable scope is a finding.
    """
    if entry.scope_grants is not None:
        return _Scope(tuple(entry.scope_grants.policies), tuple(entry.scope_grants.actions))
    if (entry.scope or "").strip() == "*":
        return _Scope((), ("*",))
    return None


def scope_covers(scope: _Scope | None, cap: Capability, *, explicit_only: bool = False) -> bool:
    """Does a declaration's scope approve this capability?

    ``explicit_only`` is for what a policy-level approval never carries alone: per-request billers,
    creation grants and wildcards. Approving a read-only policy approves reading, not the billed
    ``Get`` that policy happens to include.
    """
    if not scope:
        return False
    if "*" in scope.actions:
        return True
    if cap.is_wildcard:
        return False
    if any(pattern_within(cap.pattern, a) for a in scope.actions):
        return True
    return not explicit_only and cap.source in scope.policies


def _source_label(cap: Capability) -> str:
    return "" if cap.source == "unattributed" else f" (via {cap.source})"


def _find_declaration(declared: Mapping[str, Declaration], name: str) -> Declaration | None:
    """Exact name first, then a ``*`` glob key (a dynamic role-name suffix)."""
    if name in declared:
        return declared[name]
    for pattern, entry in declared.items():
        if "*" in pattern and fnmatch.fnmatchcase(name, pattern):
            return entry
    return None


@dataclass(frozen=True)
class _Ctx:
    config: CapabilityConfig
    today: date
    mapping: Mapping[str, str]
    budgets: Mapping[str, float]
    breakers: Breakers
    gated: frozenset[str]
    free: frozenset[str]
    free_actions: Mapping[str, list[str]]

    def budget(self, service: str | None) -> float:
        return self.budgets.get(service or "", 0.0)

    def measured_zero(self, service: str | None) -> bool:
        """A $0 line is approved only as ``zero_because: measured-zero``; a bare $0 line is unapproved."""
        line = self.config.services.get(service or "")
        return line is not None and line.zero_because == "measured-zero"


def _ctx(config: CapabilityConfig, today: date | None, breakers: Breakers | None = None) -> _Ctx:
    day = today or datetime.now(timezone.utc).date()
    gate = config.capability_gate
    mapping = {pref: name for name, line in config.services.items() for pref in line.iam_prefixes}
    return _Ctx(
        config, day, mapping,
        {name: effective_budget(line, day) for name, line in config.services.items()},
        breakers or Breakers.from_config(config), frozenset(gate.gated_roles),
        frozenset(prefix.lower() for prefix in gate.free_prefixes),
        {prefix.lower(): list(actions) for prefix, actions in gate.free_actions.items()},
    )


Issue = Literal["wildcard", "unknown", "unapproved-zero"]


def _classify(ctx: _Ctx, cap: Capability) -> tuple[Issue | None, list[str]]:
    """``(issue, per-request-billed actions the capability covers)``."""
    hits = sorted(u for u in ctx.config.capability_gate.unbounded_actions if cap.covers(u))
    if cap.is_wildcard:
        return "wildcard", hits
    prefix = _service_part(cap.pattern)
    # A free prefix never exempts an unbounded action, nor an action its own free_actions exclude.
    if prefix in ctx.free and not hits:
        allowed = ctx.free_actions.get(prefix)
        if allowed is None or any(pattern_within(cap.pattern, a) for a in allowed):
            return None, hits
    service = ctx.mapping.get(prefix)
    if service is None:
        return "unknown", hits
    if ctx.budget(service) <= 0 and not ctx.measured_zero(service):
        return "unapproved-zero", hits
    return None, hits


def _is_spend_bearing(ctx: _Ctx, cap: Capability, issue: str | None, hits: list[str]) -> bool:
    if issue is not None or hits:
        return True
    service = ctx.mapping.get(_service_part(cap.pattern))
    return service is not None and ctx.budget(service) > 0


def _unbounded_findings(ctx: _Ctx, kind: str, name: str, action: str, via: list[Capability],
                        principal: Principal | None, scope: _Scope | None) -> list[str]:
    """Is this per-request-billed action under the control its line requires? (rule 6)"""
    if principal is not None and principal.standing_denies(action):
        return []  # an unconditional deny on Resource * removes it
    if any(scope_covers(scope, c, explicit_only=True) for c in via):
        return []  # approved by name, or by a `*` declaration
    who = name if kind == "role" else f"{kind} {name}"
    how = ", ".join(sorted({c.display() + _source_label(c) for c in via}))
    service = ctx.mapping.get(_service_part(action))
    line = ctx.config.services.get(service or "")
    why = ctx.config.capability_gate.unbounded_actions[action]
    if line is None:
        return [f"{who}: `{action}` is PER-REQUEST BILLED ({why}), granted by {how}, "
                f"and maps to no budgeted service at all — it cannot be enforced "
                f"because there is nothing to enforce against."]
    budget = ctx.budget(service)
    if budget <= 0:
        return [f"{who}: `{action}` is PER-REQUEST BILLED ({why}), granted by {how}, "
                f"and `{service}` is budgeted $0.00 — there is no amount of this "
                f"that is approved. Give the service a budget line, or do not "
                f"grant the action."]
    if required_enforcement(line, budget, ctx.config.enforcement) != "deny":
        return []  # `alert` is the computed outcome for this line
    breakers = ctx.breakers
    if service not in breakers.live:
        if breakers.state == "unknown" and service in breakers.declared:
            missing = f"breaker live state unknown (Budgets read failed: {breakers.failure})"
        elif breakers.state == "live":
            missing = "NO breaker exists for it"
        else:
            missing = "NO breaker exists for it among the declared breaker_services"
            if breakers.state == "declared":
                missing += " (not verified live)"
        return [f"{who}: `{action}` is PER-REQUEST BILLED ({why}), granted by {how}, "
                f"and its service `{service}` computes to `deny`, but {missing}. "
                f"A budget line bounds the month, never the loop."]
    if kind != "role":
        return [f"{who}: `{action}` is PER-REQUEST BILLED ({why}), granted by {how}. "
                f"`{service}` computes to `deny`, but its breaker attaches to ROLES "
                f"only, and no unconditional Deny on Resource * removes the action "
                f"from this {kind}. Put a standing deny on it or remove the grant."]
    if name in ctx.gated or name in line.breaker_exemptions:
        return []  # the breaker names it, or it is exempt
    return [f"{who}: `{action}` is PER-REQUEST BILLED ({why}), granted by {how}. "
            f"`{service}` computes to `deny` and a "
            f"{'breaker exists' if breakers.state == 'live' else 'declared breaker exists (not verified live)'}, "
            f"but this role is "
            f"not in capability_gate.gated_roles or the line's breaker_exemptions, "
            f"so the breaker never names it — it is unbounded when the breaker fires."]


_Collected = dict[tuple[str, str], list[tuple[str, list[Capability]]]]


def _shown(items: list[str], limit: int = 6, sep: str = "; ") -> str:
    return sep.join(items[:limit]) + (f"{sep}+{len(items) - limit} more" if len(items) > limit else "")


def _expiry_note(entry: Declaration, today: date) -> str | None:
    """The text about an expired declaration, or ``None`` while the declaration is in date."""
    if entry.retire_by is not None and entry.retire_by < today:
        return (f"declaration expired at retire_by {entry.retire_by} — "
                f"re-rule or retire the principal (declared via "
                f"{entry.tracked_in or 'no tracked_in'}).")
    return None


def _sort_capabilities(ctx: _Ctx, kind: str, caps: list[Capability],
                       scope: _Scope | None) -> tuple[list[str], dict[tuple[str, str], list[Capability]],
                                                      dict[str, list[Capability]], int]:
    """Sort every capability one principal holds into the findings it needs. Returns the uncovered
    ones, those grouped by issue, those that are billed per request, and how many were graded."""
    uncovered: list[str] = []
    unbounded_via: dict[str, list[Capability]] = {}
    by_issue: dict[tuple[str, str], list[Capability]] = {}
    graded = 0

    for cap in sorted(set(caps), key=lambda c: (c.display(), c.source)):
        graded += 1
        issue, hits = _classify(ctx, cap)
        for h in hits:
            unbounded_via.setdefault(h, []).append(cap)
        label: str
        if issue == "wildcard":
            if scope_covers(scope, cap, explicit_only=True):
                continue
            label = issue
        elif issue is not None:
            if scope_covers(scope, cap):
                continue
            label = issue
        elif kind != "role" and _is_spend_bearing(ctx, cap, issue, hits):
            # Its per-request billers are also graded below: a declaration approves exposure,
            # never an unbounded loop.
            if scope_covers(scope, cap):
                continue
            label = "spend-bearing"
        else:
            continue
        if kind == "role" and label != "spend-bearing":
            key = (label, "*" if cap.is_wildcard else _service_part(cap.pattern))
            by_issue.setdefault(key, []).append(cap)
        else:
            uncovered.append(f"`{cap.display()}`{_source_label(cap)} [{label}]")
    return uncovered, by_issue, unbounded_via, graded


def _issue_finding(ctx: _Ctx, who: str, issue: str, prefix: str, group: list[Capability]) -> str:
    """The finding for one issue a role's capabilities share: a wildcard, an unknown prefix or a
    service without a budget."""
    acts = ", ".join(sorted({c.display() + _source_label(c) for c in group}))
    if issue == "wildcard":
        return (f"{who}: {acts} is a WILDCARD grant — it covers every service, "
                f"including ones with no budget line. Only a declaration whose "
                f"scope_grants.actions names `*` approves it.")
    if issue == "unknown":
        return (f"{who}: {acts} — prefix `{prefix}` maps to NO budgeted service "
                f"and is not declared free. Budget is $0, so this capability is "
                f"unapproved. Add an iam_prefixes entry to a service line in "
                f"the budget config, or declare `{prefix}` under "
                f"capability_gate.free_prefixes with a reason.")
    return (f"{who}: {acts} resolves to service `{ctx.mapping.get(prefix)}`, which has "
            f"no positive budget and is not declared `zero_because: "
            f"measured-zero`. $0 means unapproved.")


def _uncovered_finding(who: str, uncovered: list[str], entry: Declaration | None,
                       expired_note: str | None, scope: _Scope | None) -> str:
    """The finding for a principal's capabilities that no declaration covers."""
    shown = _shown(uncovered)
    if entry is None:
        return (f"{who}: holds a spend-bearing or wildcard IAM capability with "
                f"no declaration in capability_gate.declared_principals — the budget "
                f"owner has not approved this exposure: {shown}.")
    if expired_note:
        return f"{who}: {expired_note}"
    if scope is None:
        return (f"{who}: declared, but its declaration has no `scope_grants`, so "
                f"what it approves cannot be graded against what it holds: {shown}.")
    return (f"{who}: holds capability OUTSIDE its declared scope_grants — the "
            f"declaration approves {scope.text()}, not: {shown}.")


def grade_principal(ctx: _Ctx, kind: str, name: str, caps: list[Capability], *,
                    principal: Principal | None = None,
                    collect: _Collected | None = None) -> tuple[list[str], int]:
    """Grade every capability one principal holds. Returns ``(findings, graded)``.

    Roles: each capability must map to an approved line or a free prefix within its declared
    actions; a wildcard, an unknown prefix, a bare $0 line or an unresolvable policy needs a
    declaration covering it. Users and groups: any spend-bearing capability also needs a current
    declaration covering it. Every principal: each per-request biller must be controlled.
    """
    declared = ctx.config.capability_gate.declared_principals
    entry = _find_declaration(declared, name)
    findings: list[str] = []
    who = name if kind == "role" else f"{kind} {name}"

    scope: _Scope | None = None
    expired_note: str | None = None
    if entry is not None:
        scope = declared_scope(entry)
        expired_note = _expiry_note(entry, ctx.today)
        if expired_note is not None:
            scope = None

    uncovered, by_issue, unbounded_via, graded = _sort_capabilities(ctx, kind, caps, scope)

    unresolved = list(principal.unresolved) if principal is not None else []
    for src in unresolved:
        graded += 1
        if scope and "*" in scope.actions:
            continue
        findings.append(
            f"{who}: UNGRADED grant `{src}` — the policy could not be resolved to a "
            f"document, so what it grants is unknown. An unresolvable grant is "
            f"never free: resolve it or detach it."
        )

    for (issue, prefix), group in sorted(by_issue.items()):
        if collect is not None and issue != "wildcard":
            # Aggregated by the caller: one policy on eight roles is one finding with eight holders.
            collect.setdefault((issue, prefix), []).append((who, group))
            continue
        findings.append(_issue_finding(ctx, who, issue, prefix, group))

    if uncovered:
        findings.append(_uncovered_finding(who, uncovered, entry, expired_note, scope))
    elif expired_note and (by_issue or unresolved):
        findings.append(f"{who}: {expired_note}")

    for action, via in sorted(unbounded_via.items()):
        findings.extend(_unbounded_findings(ctx, kind, name, action, via, principal, scope))

    return findings, graded


def _caps_from(actions: Iterable[Capability | str]) -> tuple[list[Capability], list[str]]:
    caps: list[Capability] = []
    unresolved: list[str] = []
    for a in actions:
        if isinstance(a, Capability):
            caps.append(a)
        elif a.startswith("UNRESOLVED:"):
            unresolved.append(a[len("UNRESOLVED:"):])
        else:
            caps.append(Capability(a))
    return caps, unresolved


def evaluate(config: CapabilityConfig, role_actions: Mapping[str, Sequence[Capability | str]], *,
             today: date | None = None, breakers: Breakers | None = None) -> tuple[list[str], int]:
    """Grade roles given as ``{role: [action patterns or Capability]}``. Returns ``(findings, graded)``.

    ``breakers`` (from :func:`resolve_breakers`) replaces ``config.breaker_services``; without it the
    configured list counts, worded as declared, not verified live.
    """
    ctx = _ctx(config, today, breakers)
    findings: list[str] = []
    graded = 0
    for role, actions in sorted(role_actions.items()):
        caps, unresolved = _caps_from(actions)
        p = Principal("role", role, unresolved=unresolved) if unresolved else None
        f, g = grade_principal(ctx, "role", role, caps, principal=p)
        findings += f
        graded += g
    return findings, graded


def evaluate_declared_principals(config: CapabilityConfig,
                                 principal_actions: Mapping[str, Principal | Sequence[Capability | str]], *,
                                 today: date | None = None, kind: str = "user",
                                 breakers: Breakers | None = None) -> list[str]:
    """Grade users or groups. A spend-bearing, wildcard, unknown or unresolvable capability needs a
    current declaration covering it, and each per-request biller must be controlled. Pass is ``[]``."""
    ctx = _ctx(config, today, breakers)
    findings: list[str] = []
    for name, actions in sorted(principal_actions.items()):
        if isinstance(actions, Principal):
            findings += grade_principal(ctx, actions.kind, name, actions.capabilities(), principal=actions)[0]
            continue
        caps, unresolved = _caps_from(actions)
        p = Principal(kind, name, unresolved=unresolved) if unresolved else None
        findings += grade_principal(ctx, kind, name, caps, principal=p)[0]
    return findings


#: Operators under which an ``ec2:InstanceType`` value list is an allow-list. ``...IfExists`` (a
#: missing key passes), negated forms, ``ForAllValues:`` (vacuously true) and ``Null`` are not.
_ALLOWLIST_OPERATORS = frozenset({
    "stringequals", "stringequalsignorecase",
    "foranyvalue:stringequals", "foranyvalue:stringequalsignorecase",
    "stringlike", "foranyvalue:stringlike",
    "arnequals", "arnlike", "foranyvalue:arnequals", "foranyvalue:arnlike",
})


def _allowlist_values(condition: Mapping[str, object], key: str) -> list[list[str]]:
    """Every value list bound to ``key`` under an allow-list operator."""
    out: list[list[str]] = []
    for op, kv in condition.items():
        if not isinstance(kv, dict) or op.lower() not in _ALLOWLIST_OPERATORS:
            continue
        for k, v in cast("dict[str, object]", kv).items():
            if k.lower() == key.lower():
                out.append(_strs(v))
    return out


def _instance_type_is_bounded(condition: Mapping[str, object]) -> bool:
    """An ``ec2:InstanceType`` allow-list with no value that admits every type."""
    for values in _allowlist_values(condition, "ec2:InstanceType"):
        if values and not any(v.strip() in ("*", "") or set(v) <= {"*", "?"} for v in values):
            return True
    return False


def _launch_template_is_pinned(condition: Mapping[str, object]) -> bool:
    """``ec2:IsLaunchTemplateResource`` true and ``ec2:LaunchTemplate`` pinned to specific ids.
    ``launch-template/*`` pins nothing: any template in the account satisfies it."""
    is_lt = False
    for op, kv in condition.items():
        if op.lower() == "bool" and isinstance(kv, dict):
            for k, v in cast("dict[str, object]", kv).items():
                if k.lower() == "ec2:islaunchtemplateresource" and [x.lower() for x in _strs(v)] == ["true"]:
                    is_lt = True
    if not is_lt:
        return False
    for values in _allowlist_values(condition, "ec2:LaunchTemplate"):
        if values and all(
            "launch-template/" in v and not any(ch in v.split("launch-template/", 1)[1] for ch in "*?")
            for v in values
        ):
            return True
    return False


def _resource_can_match_instance(resource: str) -> bool:
    """Could this Resource match an EC2 instance ARN? Anything not provably another type counts."""
    if resource == "*":
        return True
    tail = resource.split(":", 5)[-1] if resource.count(":") >= 5 else resource
    resource_type = tail.split("/", 1)[0]
    return "*" in resource_type or "?" in resource_type or resource_type == "instance"


def _creation_statement_is_bounded(creation_action: str, statement: Statement) -> bool:
    """Does the granting statement semantically bound what ``creation_action`` can create?

    EC2 launches: an ``ec2:InstanceType`` allow-list, or a launch template pinned to specific ids. A
    wildcard or negated operator, or mere presence of the key, is not a bound. A statement whose
    resources cannot match an instance (the launch-dependency half of a split grant) bounds nothing
    and needs nothing. Everything else: only a Resource list of fully literal ARNs pins what is
    created; ``Resource != "*"`` alone does not.
    """
    resources = _strs(statement.get("Resource"))
    if "NotResource" in statement:
        return False
    if creation_action in EC2_LAUNCH_ACTIONS or (
        _service_part(creation_action) == "ec2"
        and any(globs_overlap(creation_action, a) for a in EC2_LAUNCH_ACTIONS)
    ):
        condition = _mapping(statement.get("Condition"))
        if _instance_type_is_bounded(condition) or _launch_template_is_pinned(condition):
            return True
        return bool(resources) and not any(_resource_can_match_instance(r) for r in resources)
    return bool(resources) and all("*" not in r and "?" not in r for r in resources)


def _creation_flags(creation: Collection[str], statements: Sequence[Statement]) -> set[str]:
    flagged: set[str] = set()
    for st in statements:
        if st.get("Effect", "Allow") != "Allow":
            continue
        for creation_action in creation:
            if statement_overlaps(st, creation_action) and not _creation_statement_is_bounded(creation_action, st):
                flagged.add(creation_action)
    return flagged


def evaluate_creation_actions(config: CapabilityConfig, statements_by_name: Mapping[str, Sequence[Statement]], *,
                              today: date | None = None, kind: str = "role") -> list[str]:
    """Rule 7: a principal holding a creation action needs a semantic bound on the granting statement,
    or a current declaration whose ``scope_grants.actions`` names it. Grades every principal given."""
    day = today or datetime.now(timezone.utc).date()
    gate = config.capability_gate
    findings: list[str] = []
    for name, statements in sorted(statements_by_name.items()):
        flagged = _creation_flags(gate.creation_actions, statements)
        if not flagged:
            continue
        who = name if kind == "role" else f"{kind} {name}"
        entry = _find_declaration(gate.declared_principals, name)
        if entry is None:
            findings.append(
                f"{who}: {', '.join(f'`{ca}`' for ca in sorted(flagged))} — "
                f"creation action(s) granted with no semantic bound on the granting "
                f"statement, and the {kind} is not declared in "
                f"capability_gate.declared_principals."
            )
            continue
        if entry.retire_by is not None and entry.retire_by < day:
            findings.extend(
                f"{who}: `{ca}` declaration expired at retire_by {entry.retire_by} "
                f"(declared via {entry.tracked_in or 'no tracked_in'})."
                for ca in sorted(flagged)
            )
            continue
        scope = declared_scope(entry)
        for ca in sorted(flagged):
            if scope_covers(scope, Capability(ca), explicit_only=True):
                continue
            findings.append(
                f"{who}: `{ca}` grants a creation action with no semantic bound, "
                f"and the {kind}'s declaration does not name it in "
                f"scope_grants.actions — the declaration approves "
                f"{scope.text() if scope else 'nothing machine-gradable'}."
            )
    return findings


def boundary_notices(inventory: Mapping[str, Principal]) -> list[str]:
    """Rule 9, non-failing: principals that can launch EC2 with no permissions boundary."""
    out: list[str] = []
    for _key, p in sorted(inventory.items()):
        if p.boundary:
            continue
        if any(statement_overlaps(st, a) for st in p.statements() for a in EC2_LAUNCH_ACTIONS):
            out.append(f"{p.kind} {p.name}")
    return out


@dataclass(frozen=True)
class Report:
    findings: list[str]
    notices: list[str]
    graded: int
    counts: dict[str, int]


def grade_inventory(config: CapabilityConfig, inventory: Mapping[str, Principal], *,
                    today: date | None = None, breakers: Breakers | None = None) -> Report:
    """Grade every principal in the inventory with one rule set.

    ``breakers`` (from :func:`resolve_breakers`) replaces ``config.breaker_services``; without it the
    configured list counts, worded as declared, not verified live.
    """
    ctx = _ctx(config, today, breakers)
    gate = config.capability_gate
    findings: list[str] = []
    graded = 0

    names = {(p.kind, p.name) for p in inventory.values()}
    findings.extend(
        f"gated role {role} does not exist in IAM (renamed or deleted?) — the "
        f"gate graded nothing for it. Fix capability_gate.gated_roles."
        for role in gate.gated_roles if ("role", role) not in names
    )

    by_kind: dict[str, dict[str, list[Statement]]] = {"role": {}, "user": {}, "group": {}}
    collected: _Collected = {}
    for p in sorted(inventory.values(), key=lambda x: (x.kind, x.name)):
        f, g = grade_principal(ctx, p.kind, p.name, p.capabilities(), principal=p, collect=collected)
        findings += f
        graded += g
        by_kind.setdefault(p.kind, {})[p.name] = p.statements()

    for (issue, prefix), holders in sorted(collected.items()):
        actions = ", ".join(sorted({c.display() for _, grp in holders for c in grp}))
        srcs = ", ".join(sorted({c.source for _, grp in holders for c in grp}))
        who = ", ".join(sorted(w for w, _ in holders))
        if issue == "unknown":
            findings.append(
                f"prefix `{prefix}` maps to NO budgeted service and is not declared "
                f"free, and {len(holders)} principal(s) hold it: {who}. Actions: "
                f"{actions} (via {srcs}). Budget is $0, so this "
                f"capability is unapproved. Add an iam_prefixes entry to a service "
                f"line in the budget config, or declare `{prefix}` under "
                f"capability_gate.free_prefixes with a reason."
            )
        else:
            findings.append(
                f"`{ctx.mapping.get(prefix)}` has no positive budget and is not "
                f"declared `zero_because: measured-zero` — $0 means unapproved — "
                f"and {len(holders)} principal(s) hold capability on it: {who}. "
                f"Actions: {actions} (via {srcs})."
            )

    for kind, stmts in by_kind.items():
        findings += evaluate_creation_actions(config, stmts, today=ctx.today, kind=kind)

    for dname, entry in sorted(gate.declared_principals.items()):
        scope = declared_scope(entry)
        if scope is None:
            findings.append(
                f"declared principal {dname}: `scope` is prose only and has no "
                f"`scope_grants` — the gate cannot grade the declaration against "
                f"what the principal holds."
            )
            continue
        matched = [p for p in inventory.values()
                   if p.name == dname or ("*" in dname and fnmatch.fnmatchcase(p.name, dname))]
        for p in matched:
            held = p.sources()
            findings.extend(
                f"declared principal {dname}: scope_grants names policy "
                f"`{pol}`, which {p.kind} {p.name} no longer holds — the "
                f"declaration is stale; narrow it to what is held."
                for pol in scope.policies if pol not in held
            )
            for act in scope.actions:
                if act == "*":
                    continue
                if not any(Capability(act).overlaps(c.pattern) if c.not_action is None else c.overlaps(act)
                           for c in p.capabilities()):
                    findings.append(
                        f"declared principal {dname}: scope_grants names action "
                        f"`{act}`, which {p.kind} {p.name} no longer holds — the "
                        f"declaration is stale; narrow it to what is held."
                    )

    counts = {
        "roles": len(by_kind["role"]), "users": len(by_kind["user"]),
        "groups": len(by_kind["group"]), "gated": len(ctx.gated),
        "unbounded": len(gate.unbounded_actions),
        "creation": len(gate.creation_actions),
        "declared": len(gate.declared_principals),
        "grants": sum(len(p.allows) for p in inventory.values()),
    }
    return Report(findings, boundary_notices(inventory), graded, counts)


# ─────────────────────────────────────────────────────────────────────────────
# ONE RUN
# ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Outcome:
    """One graded run. ``exit_code`` is the text report's: 0 pass, 1 findings, 2 UNGRADED."""

    exit_code: int
    lines: list[str]
    #: Set when IAM was read: what was read, for the record's ``iam`` key.
    iam_read: str | None
    report: Report | None
    #: Set when nothing could be graded: why, without exception text.
    ungraded: str | None
    scope_line: str | None = None
    #: How the breaker set was established; set once grading ran.
    breakers: str | None = None


def _unreadable(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        response = cast("dict[str, dict[str, str]]", exc.response)
        return response.get("Error", {}).get("Code", "an unnamed error")
    return type(exc).__name__


def _ungraded(reason: str, iam_read: str | None = None) -> Outcome:
    return Outcome(2, [f"UNGRADED: {reason}"], iam_read, None, reason)


def grade_account(config: CapabilityConfig, iam: IamClient | Callable[[], IamClient], *,
                  today: date | None = None,
                  budgets: BudgetsReader | Callable[[], BudgetsReader] | None = None) -> Outcome:
    """Read IAM through ``iam`` (a client, or a factory called once) and grade the whole account.

    ``budgets``, when given, verifies the declared breakers live (:func:`resolve_breakers`).
    """
    gate = config.capability_gate
    roles = gate.gated_roles
    if not roles:
        return _ungraded("capability_gate.gated_roles is empty — nothing was checked.")
    try:
        client = iam() if callable(iam) else iam
        auth_details = fetch_account_authorization_details(client)
    except Exception as exc:  # noqa: BLE001 - an unread account is UNGRADED, reported without its text
        return _ungraded(
            f"could not enumerate IAM users/groups/roles ({_unreadable(exc)}). The reading "
            f"role needs `{REQUIRED_IAM_ACTION}` (Resource: \"*\" — this API has no "
            f"resource-level permissions)."
        )

    inventory = build_inventory(auth_details)
    policies = [_mapping(p) for p in auth_details["Policies"]]
    n_aws = sum(1 for p in policies if str(p.get("Arn", "")).startswith(_AWS_MANAGED_PREFIX))
    n_local = len(policies) - n_aws
    kinds = [p.kind for p in inventory.values()]
    iam_read = (f"read {kinds.count('role')} non-service-linked role(s), {kinds.count('user')} user(s), "
                f"{kinds.count('group')} group(s) and {len(policies)} managed policy document(s)")

    gated_graded = sum(len(inventory[f"role:{r}"].capabilities()) for r in roles if f"role:{r}" in inventory)
    if gated_graded == 0:
        return _ungraded(
            f"resolved zero actions across {len(roles)} gated role(s) {roles}. A gate that grades "
            f"nothing is not a passing gate — check the role names and the IAM read permission.",
            iam_read,
        )

    breakers = resolve_breakers(config, budgets)
    report = grade_inventory(config, inventory, today=today, breakers=breakers)
    c = report.counts
    scope_line = (
        f"{report.graded} granted action pattern(s) graded across {c['roles']} "
        f"non-service-linked role(s) ({c['gated']} gated), {c['users']} user(s) and "
        f"{c['groups']} group(s) — inline, attached managed ({n_local} customer-managed "
        f"+ {n_aws} AWS-managed resolved to their default-version documents) and "
        f"group-inherited grants, with Action wildcards and Allow+NotAction matched "
        f"against {c['unbounded']} per-request-billed and {c['creation']} creation "
        f"action pattern(s); {c['declared']} declaration scope(s) graded against what "
        f"the principal holds."
    )
    if not report.findings:
        lines = [f"OK: {scope_line} Every graded grant maps to an approved service line, "
                 f"a free prefix within its declared actions, or a declaration covering "
                 f"it; every per-request biller is behind a "
                 f"{breakers.lead()}, an exemption or "
                 f"a standing deny; every creation grant is semantically bounded or "
                 f"declared."]
        code = 0
    else:
        lines = [f"CAPABILITY/BUDGET MISMATCH — {len(report.findings)} finding(s). {scope_line}", ""]
        lines += [f"  - {f}" for f in report.findings]
        lines += ["", "Each is a capability that can spend against a $0 or missing budget "
                  "line, a wildcard or unresolvable grant, a per-request biller with no "
                  "control, an undeclared or out-of-scope spend-bearing principal, a "
                  "creation grant with no semantic bound, or a declaration past its "
                  "retire_by. The budget owner approves one by adding or raising a line "
                  "or a declaration in the budget config."]
        code = 1
    if report.notices:
        lines += ["", f"RECORDED POLICY DELTA (non-failing): {len(report.notices)} "
                  f"launch-capable principal(s) carry no permissions boundary — their "
                  f"bound is per-statement conditions only (graded above): "
                  + ", ".join(report.notices)]
    lines += ["", f"BREAKERS: {breakers.note}."]
    return Outcome(code, lines, iam_read, report, None, scope_line, breakers.note)


#: Findings written into the record's ``coverage`` detail; the rest are counted.
DETAIL_FINDINGS = 25


def measure(config: CapabilityConfig, iam: IamClient | Callable[[], IamClient], now: datetime, *,
            budgets: BudgetsReader | Callable[[], BudgetsReader] | None = None) -> list[Measurement]:
    """The record's three keys: ``iam`` (read), ``coverage`` (rules 1-8) and ``boundary`` (rule 9)."""
    outcome = grade_account(config, iam, today=now.astimezone(timezone.utc).date(), budgets=budgets)

    def item(key: str, state: Literal["ok", "attention", "unknown"], detail: str) -> Measurement:
        return Measurement(key=key, state=state, detail=detail, observed_at=now, final_at=now, max_age=MAX_AGE)

    iam_item = item("iam", "ok", outcome.iam_read) if outcome.iam_read else item(
        "iam", "unknown", outcome.ungraded or "not read")
    report = outcome.report
    if report is None:
        return [iam_item, item("coverage", "unknown", f"UNGRADED: {outcome.ungraded}"),
                item("boundary", "unknown", "not graded")]
    if report.findings:
        coverage = item("coverage", "attention",
                        f"{len(report.findings)} finding(s); {outcome.breakers}: "
                        + _shown(report.findings, DETAIL_FINDINGS, " | "))
    else:
        coverage = item("coverage", "ok", f"{outcome.scope_line} {outcome.breakers}.")
    boundary = item("boundary", "ok",
                    f"{len(report.notices)} launch-capable principal(s) with no permissions boundary "
                    f"(non-failing): {', '.join(report.notices)}" if report.notices
                    else "every launch-capable principal has a permissions boundary")
    return [iam_item, coverage, boundary]


def _iam_client() -> IamClient:
    import boto3  # pyright: ignore[reportMissingTypeStubs] - untyped SDK

    return cast(IamClient, boto3.client("iam"))  # pyright: ignore[reportUnknownMemberType] - SDK boundary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.costs.capability", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--publish", action="store_true", help="publish the fleet check record")
    mode.add_argument("--report", action="store_true",
                      help="print the text report and exit 0, 1 or 2; publishes nothing")
    parser.add_argument("--verify-breakers", action="store_true",
                        help="read AWS Budgets and keep only declared breakers with a live action")
    parser.add_argument("--auth-details-fixture", type=Path,
                        help="a saved get-account-authorization-details JSON document instead of a live IAM read")
    args = parser.parse_args(argv)
    run_id = os.environ.get("INVOCATION_ID") or str(uuid4())
    try:
        config = load_config(args.config)
    except Exception as exc:  # noqa: BLE001 - parser messages can expose config values
        reason = config_refusal(
            exc, CapabilityConfig, CapabilityGate, Enforcement, ServiceLine,
            TemporaryAllocation, Declaration, ScopeGrants,
        )
        print(json.dumps({"step": "config", "run_id": run_id, "error": reason}), flush=True)
        return 1
    fixture: Path | None = args.auth_details_fixture

    def iam() -> IamClient:
        if fixture is not None:
            return StaticIam(_mapping(json.loads(fixture.read_text(encoding="utf-8"))))
        return _iam_client()

    budgets = _boto3_budgets if args.verify_breakers else None
    now = datetime.now(timezone.utc)
    if args.report:
        outcome = grade_account(config, iam, today=now.date(), budgets=budgets)
        print("\n".join(outcome.lines), flush=True)
        return outcome.exit_code
    return run_check(
        config.check_id, lambda: measure(config, iam, now, budgets=budgets), label="Capability budget coverage",
        expected=EXPECTED, bucket=config.checks_bucket, cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes, publish=args.publish,
    )


if __name__ == "__main__":
    sys.exit(main())
