"""The capability budget coverage check: every capability that can spend names a budgeted service.

The load-bearing test is ``test_a_billing_read_is_not_treated_as_free``. The obvious implementation
("writes spend, reads are free") grades a per-request-billed ``Get`` as free, and every other test
can pass with that bug present. Fixtures are shaped like ``get-account-authorization-details``; every
name and amount is invented.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from unittest.mock import patch

import pytest
import yaml
from botocore.exceptions import ClientError

from nousergon_lib.costs import capability as mod
from nousergon_lib.run_check import ATTENTION_EXIT, derive

TODAY = date(2030, 4, 15)
ARN = "arn:aws:ec2:us-east-1:000000000000:"


def user_findings(config, users, *, today):
    """Grade each user's capabilities, given as an inventory principal or bare action names."""
    ctx, out = mod._ctx(config, today), []
    for name, held in users.items():
        principal = held if isinstance(held, mod.Principal) else None
        caps = principal.capabilities() if principal else mod._caps_from(held)[0]
        out += mod.grade_principal(ctx, "user", name, caps, principal=principal)[0]
    return out


def config_dict(**overrides: object) -> dict:
    base: dict = {
        "check_id": "example-capability",
        "checks_bucket": "example-checks",
        "cadence_minutes": 720,
        "grace_minutes": 60,
        "enforcement": {"loop_calls_per_day": 1000, "alert_cycle_days": 2},
        "breaker_services": ["Example Cost API"],
        "services": {
            "Example Compute": {"monthly_budget_usd": 5, "iam_prefixes": ["ec2"]},
            "Example Storage": {"monthly_budget_usd": 3, "iam_prefixes": ["s3"]},
            # 1000 calls x 2 days x $0.0001 = $0.20 < $2: alert.
            "Example Logs": {"monthly_budget_usd": 2, "unit_price_usd": 0.0001, "iam_prefixes": ["logs"]},
            # 1000 x 2 x $0.01 = $20 > $1: deny.
            "Example Cost API": {"monthly_budget_usd": 1, "unit_price_usd": 0.01, "iam_prefixes": ["ce"]},
            "Example Build": {"monthly_budget_usd": 0, "fallback_for": "hosted CI minutes",
                              "unit_price_usd": 0.01, "iam_prefixes": ["codebuild"]},
            "Example Scheduler": {"monthly_budget_usd": 0, "zero_because": "measured-zero",
                                  "iam_prefixes": ["scheduler"]},
        },
        "capability_gate": {
            "gated_roles": ["example-agent-role"],
            "free_prefixes": {"iam": "no charge", "sts": "no charge", "codebuild": "the reads only"},
            "free_actions": {"codebuild": ["codebuild:ListProjects", "codebuild:BatchGetProjects"]},
            "unbounded_actions": {
                "ce:GetCostAndUsage": "$1 per toy request",
                "ce:GetCostForecast": "$1 per toy request",
                "logs:StartQuery": "per unit scanned",
                "codebuild:StartBuild": "per build-minute",
            },
            "creation_actions": {"ec2:RunInstances": "launches compute", "ec2:CreateFleet": "launches a fleet"},
            "declared_principals": {
                "example-readonly-user": {
                    "scope": "read-only plus one archive write",
                    "scope_grants": {"policies": ["managed:ReadOnlyAccess", "inline:archive-write"]},
                    "tracked_in": "example-tracker-1",
                },
                "ExampleAdmin_*": {"scope": "*", "scope_grants": {"actions": ["*"]}},
            },
        },
    }
    for key, value in overrides.items():
        base[key] = value
    return base


def cfg(**overrides: object) -> mod.CapabilityConfig:
    return mod.CapabilityConfig.model_validate(config_dict(**overrides))


def gate(**fields: object) -> dict:
    out = config_dict()["capability_gate"]
    out.update(fields)
    return out


def services(**lines: dict) -> dict:
    out = config_dict()["services"]
    out.update(lines)
    return out


def _inline(name, statements):
    return [{"PolicyName": name, "PolicyDocument": {"Version": "2012-10-17", "Statement": statements}}]


def _user(name, statements=(), managed=(), groups=(), policy_name="p"):
    return {"UserName": name, "GroupList": list(groups),
            "UserPolicyList": _inline(policy_name, list(statements)) if statements else [],
            "AttachedManagedPolicies": list(managed)}


def _role(name, statements=(), managed=(), path="/", policy_name="p"):
    return {"RoleName": name, "Path": path,
            "RolePolicyList": _inline(policy_name, list(statements)) if statements else [],
            "AttachedManagedPolicies": list(managed)}


def _auth(users=(), groups=(), roles=(), policies=()):
    return {"UserDetailList": list(users), "GroupDetailList": list(groups),
            "RoleDetailList": list(roles), "Policies": list(policies)}


def _allow(action, resource="*", **extra):
    return {"Effect": "Allow", "Action": action, "Resource": resource, **extra}


class FakeIam:
    """A boto3-shaped IAM client: pages, or a ClientError with a real error code."""

    def __init__(self, pages=(), error=None):
        self.pages, self.error, self.calls = list(pages), error, []

    def get_paginator(self, name):
        self.calls.append(name)
        if self.error:
            raise ClientError({"Error": {"Code": self.error, "Message": "private message text"}}, "Op")
        return self

    def paginate(self, **kwargs):
        self.calls.append(kwargs)
        return iter(self.pages)


# ── rule 6: a billing read is not free, and the breaker set comes from config ──────────────────

def test_a_billing_read_is_not_treated_as_free():
    findings, graded = mod.evaluate(cfg(breaker_services=[]), {"example-agent-role": ["ce:GetCostAndUsage"]},
                                    today=TODAY)
    assert graded == 1
    assert any("PER-REQUEST BILLED" in f and "NO breaker exists" in f for f in findings)


def test_a_deny_line_with_a_configured_breaker_on_a_gated_role_is_not_flagged():
    findings, _ = mod.evaluate(cfg(), {"example-agent-role": ["ce:GetCostAndUsage"]}, today=TODAY)
    assert findings == []


def test_a_wildcard_billed_action_needs_a_breaker():
    findings, graded = mod.evaluate(cfg(breaker_services=[]), {"example-agent-role": ["ce:Get*"]}, today=TODAY)
    assert graded == 1
    assert any("ce:GetCostAndUsage" in f and "NO breaker exists" in f for f in findings)


def test_an_alert_line_is_not_flagged_for_lacking_a_breaker():
    findings, graded = mod.evaluate(cfg(breaker_services=[]), {"some-role": ["logs:StartQuery"]}, today=TODAY)
    assert graded == 1
    assert not any("PER-REQUEST BILLED" in f for f in findings), findings


def test_a_non_gated_role_holding_a_denied_biller_is_flagged_even_with_a_breaker():
    findings, _ = mod.evaluate(cfg(), {"some-new-ci-role": ["ce:GetCostAndUsage"]}, today=TODAY)
    assert any("never names it" in f for f in findings)


def test_an_exempt_role_is_not_flagged_for_the_breaker_not_naming_it():
    line = {"monthly_budget_usd": 1, "unit_price_usd": 0.01, "iam_prefixes": ["ce"],
            "breaker_exemptions": ["some-bounded-role"]}
    config = cfg(services=services(**{"Example Cost API": line}))
    findings, _ = mod.evaluate(config, {"some-bounded-role": ["ce:GetCostAndUsage"]}, today=TODAY)
    assert findings == []


def test_a_user_with_a_denied_biller_and_no_standing_deny_is_flagged():
    findings = user_findings(cfg(), {"example-readonly-user": ["ce:GetCostAndUsage"]},
                                                today=TODAY)
    assert any("ROLES only" in f for f in findings)


def test_a_biller_with_no_line_or_a_zero_line_is_flagged():
    no_line = cfg(capability_gate=gate(unbounded_actions={"braket:CreateQuantumTask": "per task"}))
    findings, _ = mod.evaluate(no_line, {"r": ["braket:CreateQuantumTask"]}, today=TODAY)
    assert any("maps to no budgeted service at all" in f for f in findings)
    findings, _ = mod.evaluate(cfg(), {"r": ["codebuild:StartBuild"]}, today=TODAY)
    assert any("is budgeted $0.00" in f for f in findings)


def test_a_role_behind_a_standing_deny_holds_nothing_billed():
    inv = mod.build_inventory(_auth(roles=[_role("r", [
        _allow("ce:GetCostAndUsage"), {"Effect": "Deny", "Action": "ce:*", "Resource": "*"}])]))
    report = mod.grade_inventory(cfg(breaker_services=[]), {"role:r": inv["role:r"]}, today=TODAY)
    assert not any("PER-REQUEST" in f for f in report.findings)


def test_a_conditional_deny_is_not_a_standing_deny():
    deny = {"Effect": "Deny", "Action": "ce:*", "Resource": "*",
            "Condition": {"StringEquals": {"aws:RequestedRegion": "xx-nowhere-1"}}}
    inv = mod.build_inventory(_auth(users=[_user("example-readonly-user", [_allow("ce:GetCostAndUsage"), deny])]))
    findings = user_findings(cfg(), {"example-readonly-user": inv["user:example-readonly-user"]},
                                                today=TODAY)
    assert any("ce:GetCostAndUsage" in f and "ROLES only" in f for f in findings)


# ── enforcement is computed from the line, never curated ──────────────────────────────────────

@pytest.mark.parametrize("line, budget, expected", [
    ({"monthly_budget_usd": 1, "unit_price_usd": 0.01}, 1.0, "deny"),       # $20 worst case
    ({"monthly_budget_usd": 50, "unit_price_usd": 0.01}, 50.0, "alert"),    # $20 < $50
    ({"monthly_budget_usd": 1}, 1.0, "alert"),                               # not billed per request
    ({"monthly_budget_usd": 1, "unit_price_usd": 0.01, "fallback_for": "x"}, 1.0, "alert"),  # never deny a fallback
])
def test_required_enforcement_is_arithmetic(line, budget, expected):
    enforcement = mod.Enforcement(loop_calls_per_day=1000, alert_cycle_days=2)
    assert mod.required_enforcement(mod.ServiceLine.model_validate(line), budget, enforcement) == expected


def test_a_temporary_allocation_applies_through_its_expiry_and_the_standing_amount_after():
    line = mod.ServiceLine.model_validate({"monthly_budget_usd": 0, "iam_prefixes": ["codebuild"],
                                           "temporary_allocation": {"monthly_budget_usd": 2, "expires": "2030-04-30"}})
    assert mod.effective_budget(line, date(2030, 4, 30)) == 2.0
    assert mod.effective_budget(line, date(2030, 5, 1)) == 0.0
    config = cfg(services=services(**{"Example Build": line.model_dump()}))
    assert mod.evaluate(config, {"example-agent-role": ["codebuild:StartBuild"]}, today=date(2030, 4, 30))[0] == []
    assert mod.evaluate(config, {"example-agent-role": ["codebuild:StartBuild"]}, today=date(2030, 5, 1))[0]


# ── rules 2-4: prefixes and $0 lines ─────────────────────────────────────────────────────────

def test_unbudgeted_prefix_fails():
    findings, graded = mod.evaluate(cfg(), {"example-agent-role": ["sagemaker:CreateEndpoint"]}, today=TODAY)
    assert graded == 1
    assert any("maps to NO budgeted service" in f for f in findings)


def test_free_prefix_passes():
    assert mod.evaluate(cfg(), {"example-agent-role": ["iam:ListRoles"]}, today=TODAY) == ([], 1)


def test_codebuild_startbuild_fails_on_a_zero_line_even_though_the_prefix_is_free():
    findings, _ = mod.evaluate(cfg(), {"example-agent-role": ["codebuild:StartBuild"]}, today=TODAY)
    assert findings
    funded = cfg(services=services(**{"Example Build": {"monthly_budget_usd": 1, "iam_prefixes": ["codebuild"]}}))
    assert mod.evaluate(funded, {"example-agent-role": ["codebuild:StartBuild"]}, today=TODAY)[0] == []


def test_a_codebuild_prefix_wildcard_is_not_free():
    findings, graded = mod.evaluate(cfg(), {"example-agent-role": ["codebuild:*"]}, today=TODAY)
    assert graded == 1
    assert any("$0 means unapproved" in f for f in findings)
    assert any("codebuild:StartBuild" in f and "PER-REQUEST BILLED" in f for f in findings)


def test_free_actions_pass_and_other_reads_under_the_prefix_are_graded_against_the_line():
    ok = ["codebuild:ListProjects", "codebuild:BatchGetProjects"]
    assert mod.evaluate(cfg(), {"example-agent-role": ok}, today=TODAY)[0] == []
    findings, _ = mod.evaluate(cfg(), {"example-agent-role": ["codebuild:BatchGetBuilds"]}, today=TODAY)
    assert any("$0 means unapproved" in f for f in findings)


@pytest.mark.parametrize("line, approved", [
    ({"monthly_budget_usd": 0, "zero_because": "measured-zero", "iam_prefixes": ["probe"]}, True),
    ({"monthly_budget_usd": 0, "fallback_for": "something else", "iam_prefixes": ["probe"]}, False),
    ({"monthly_budget_usd": 0, "zero_because": "because-i-said-so", "iam_prefixes": ["probe"]}, False),
])
def test_only_a_measured_zero_line_approves_a_zero_budget(line, approved):
    findings, graded = mod.evaluate(cfg(services=services(**{"Probe Service": line})),
                                    {"some-role": ["probe:GetThing"]}, today=TODAY)
    assert graded == 1
    assert (findings == []) is approved
    if not approved:
        assert any("$0 means unapproved" in f for f in findings)


def test_a_per_request_biller_on_a_measured_zero_line_is_still_a_finding():
    config = cfg(services=services(**{"Probe Service": {"monthly_budget_usd": 0, "zero_because": "measured-zero",
                                                        "iam_prefixes": ["probe"]}}),
                 capability_gate=gate(unbounded_actions={"probe:BillMe": "per request"}))
    findings, _ = mod.evaluate(config, {"some-role": ["probe:BillMe"]}, today=TODAY)
    assert any("PER-REQUEST BILLED" in f for f in findings)


# ── rule 1: wildcards and NotAction ──────────────────────────────────────────────────────────

def test_a_bare_star_action_on_a_role_is_a_wildcard_finding():
    findings, _ = mod.evaluate(cfg(), {"some-role": ["*"]}, today=TODAY)
    assert any("WILDCARD" in f for f in findings)


def test_notaction_does_not_disappear_from_a_user():
    auth = _auth(users=[_user("new-user", [{"Effect": "Allow", "NotAction": "iam:*", "Resource": "*"}])])
    findings = user_findings(cfg(), {"new-user": mod.build_inventory(auth)["user:new-user"]}, today=TODAY)
    text = "\n".join(findings)
    assert "new-user" in text and "NotAction" in text and "[wildcard]" in text
    assert "ce:GetCostAndUsage" in text  # the complement includes the per-request biller


def test_notaction_on_a_role_is_a_wildcard_grant_and_reaches_the_creation_class():
    inv = mod.build_inventory(_auth(roles=[_role("r", [{"Effect": "Allow", "NotAction": ["iam:*"], "Resource": "*"}])]))
    report = mod.grade_inventory(cfg(), inv, today=TODAY)
    assert any(f.startswith("r: Allow+NotAction") and "WILDCARD" in f for f in report.findings)
    assert any("r:" in f and "ec2:RunInstances" in f for f in report.findings)


def test_notaction_that_excludes_the_billed_action_does_not_cover_it():
    cap = mod.Capability("*", "x", ("ce:*",))
    assert not cap.covers("ce:GetCostAndUsage")
    assert cap.covers("s3:GetObject")
    assert cap.display() == "Allow+NotAction['ce:*']"


def test_a_wildcard_in_the_service_part_is_graded_as_star():
    assert mod.is_wildcard_pattern("*:Get*")
    assert mod.is_wildcard_pattern("c?:GetCostAndUsage")
    assert mod.is_wildcard_pattern("nocolon")
    assert not mod.is_wildcard_pattern("ce:Get*")


def test_a_declared_admin_glob_approves_a_wildcard():
    findings, _ = mod.evaluate(cfg(), {"ExampleAdmin_abc123": ["*"]}, today=TODAY)
    assert findings == []


# ── glob semantics ───────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("pattern, action, expected", [
    ("ce:Get*", "ce:GetCostAndUsage", True),
    ("CE:get*", "ce:GetCostAndUsage", True),  # IAM matching is case-insensitive
    ("ce:Get?ostAndUsage", "ce:GetCostAndUsage", True),
    ("ce:List*", "ce:GetCostAndUsage", False),
    ("*", "anything:AtAll", True),
    ("ce:[G]et*", "ce:GetCostAndUsage", False),  # `[` is literal in IAM
])
def test_action_matches(pattern, action, expected):
    assert mod.action_matches(pattern, action) is expected


def test_globs_overlap_and_containment():
    assert mod.globs_overlap("ec2:Run*", "ec2:*Instances")
    assert mod.globs_overlap("ec2:Run?nstances", "ec2:RunInstances")
    assert not mod.globs_overlap("ec2:Describe*", "ec2:RunInstances")
    assert mod.pattern_within("codebuild:List*", "codebuild:*")
    assert not mod.pattern_within("codebuild:*", "codebuild:ListProjects")
    assert not mod.pattern_within("codebuild:*", "codebuild:?*")  # unprovable -> not within
    assert mod.pattern_within("codebuild:List?", "codebuild:List?")


# ── inventory: managed policies, groups, pagination ──────────────────────────────────────────

def test_an_unknown_aws_managed_policy_is_ungraded_never_free():
    auth = _auth(roles=[_role("r", managed=[{"PolicyName": "SomeNewAwsPolicy",
                                             "PolicyArn": "arn:aws:iam::aws:policy/SomeNewAwsPolicy"}])])
    report = mod.grade_inventory(cfg(), mod.build_inventory(auth), today=TODAY)
    assert any("UNGRADED grant `managed:SomeNewAwsPolicy`" in f for f in report.findings)


def test_an_aws_managed_policy_document_in_the_payload_is_resolved():
    arn = "arn:aws:iam::aws:policy/SomeAwsPolicy"
    auth = _auth(roles=[_role("r", managed=[{"PolicyName": "SomeAwsPolicy", "PolicyArn": arn}])],
                 policies=[{"Arn": arn, "PolicyName": "SomeAwsPolicy", "PolicyVersionList": [
                     {"IsDefaultVersion": False, "Document": {"Statement": [_allow("*")]}},
                     {"IsDefaultVersion": True, "Document": {"Statement": [_allow("braket:CreateQuantumTask")]}},
                 ]}])
    inv = mod.build_inventory(auth)
    assert [c.pattern for c in inv["role:r"].capabilities()] == ["braket:CreateQuantumTask"]
    report = mod.grade_inventory(cfg(), inv, today=TODAY)
    assert any("prefix `braket`" in f and "1 principal(s) hold it: r" in f for f in report.findings)


def test_one_unknown_prefix_on_many_roles_is_one_finding_with_every_holder():
    roles = [_role(n, [_allow("braket:CreateQuantumTask")]) for n in ("a", "b")]
    report = mod.grade_inventory(cfg(), mod.build_inventory(_auth(roles=roles)), today=TODAY)
    assert sum("prefix `braket`" in f for f in report.findings) == 1
    assert any("2 principal(s) hold it: a, b" in f for f in report.findings)


def test_a_zero_line_on_many_roles_is_aggregated_too():
    roles = [_role(n, [_allow("codebuild:BatchGetBuilds")]) for n in ("a", "b")]
    report = mod.grade_inventory(cfg(), mod.build_inventory(_auth(roles=roles)), today=TODAY)
    assert any(f.startswith("`Example Build` has no positive budget") and "a, b" in f for f in report.findings)


def test_a_url_encoded_policy_document_is_parsed():
    enc = ("%7B%22Statement%22%3A%5B%7B%22Effect%22%3A%22Allow%22%2C%22Action%22%3A%22s3%3AGetObject"
           "%22%2C%22Resource%22%3A%22%2A%22%7D%5D%7D")
    inv = mod.build_inventory({"RoleDetailList": [{
        "RoleName": "r", "Path": "/", "RolePolicyList": [{"PolicyName": "p", "PolicyDocument": enc}]}]})
    assert [c.pattern for c in inv["role:r"].capabilities()] == ["s3:GetObject"]


def test_an_empty_group_is_graded_in_its_own_right():
    auth = _auth(groups=[{"GroupName": "admins", "GroupPolicyList": [],
                          "AttachedManagedPolicies": [{"PolicyName": "AdministratorAccess",
                                                       "PolicyArn": "arn:aws:iam::aws:policy/AdministratorAccess"}]}])
    report = mod.grade_inventory(cfg(), mod.build_inventory(auth), today=TODAY)
    assert any(f.startswith("group admins: holds") for f in report.findings)
    assert any(f.startswith("group admins:") and "ec2:RunInstances" in f for f in report.findings)


def test_group_grants_reach_members_with_provenance_and_a_missing_group_is_unresolved():
    auth = _auth(users=[_user("u", groups=["g", "gone"])],
                 groups=[{"GroupName": "g", "GroupPolicyList": _inline("gp", [_allow("s3:GetObject")]),
                          "AttachedManagedPolicies": []}])
    user = mod.build_inventory(auth)["user:u"]
    assert [(c.pattern, c.source) for c in user.capabilities()] == [("s3:GetObject", "group:g/inline:gp")]
    assert user.unresolved == ["group:gone"]


def test_group_admin_policy_resolves_onto_a_member_user():
    auth = _auth(users=[_user("admin", groups=["system-admins"])],
                 groups=[{"GroupName": "system-admins", "GroupPolicyList": [],
                          "AttachedManagedPolicies": [{"PolicyName": "AdministratorAccess",
                                                       "PolicyArn": "arn:aws:iam::aws:policy/AdministratorAccess"}]}])
    assert [c.display() for c in mod.build_inventory(auth)["user:admin"].capabilities()] == ["*"]


def test_service_linked_roles_are_excluded_entirely():
    auth = _auth(roles=[_role("AWSServiceRoleForExample", [_allow("ec2:RunInstances")],
                              path="/aws-service-role/example.amazonaws.com/")])
    assert mod.build_inventory(auth) == {}


def test_fetch_is_paginated_and_asks_for_managed_documents():
    iam = FakeIam(pages=[{"RoleDetailList": [{"RoleName": "a"}], "Policies": [{"Arn": "x"}]},
                         {"RoleDetailList": [{"RoleName": "b"}], "UserDetailList": [{"UserName": "u"}]}])
    out = mod.fetch_account_authorization_details(iam)
    assert [r["RoleName"] for r in out["RoleDetailList"]] == ["a", "b"]
    assert out["UserDetailList"] == [{"UserName": "u"}]
    assert iam.calls[0] == "get_account_authorization_details"
    assert "AWSManagedPolicy" in iam.calls[1]["Filter"] and "LocalManagedPolicy" in iam.calls[1]["Filter"]


def test_static_iam_serves_only_the_auth_details_document():
    with pytest.raises(ValueError, match="only get_account_authorization_details"):
        mod.StaticIam({}).get_paginator("list_roles")


# ── rule 5 and rule 8: declarations are graded against what is held ──────────────────────────

def _readonly_user(extra_managed=()):
    return _user("example-readonly-user",
                 managed=[{"PolicyName": "ReadOnlyAccess", "PolicyArn": "arn:aws:iam::aws:policy/ReadOnlyAccess"},
                          *extra_managed],
                 statements=[{"Effect": "Deny", "Action": ["ce:GetCostAndUsage", "ce:GetCostForecast"],
                              "Resource": "*"}],
                 policy_name="deny-billed-reads")


def _readonly_policy():
    return {"Arn": "arn:aws:iam::aws:policy/ReadOnlyAccess", "PolicyName": "ReadOnlyAccess",
            "PolicyVersionList": [{"IsDefaultVersion": True, "Document": {"Statement": [
                _allow(["ce:Get*", "s3:Get*", "logs:StartQuery"])]}}]}


def test_a_declared_user_within_scope_and_behind_its_standing_deny_passes():
    auth = _auth(users=[_readonly_user()], policies=[_readonly_policy()])
    auth["UserDetailList"][0]["UserPolicyList"] += _inline("archive-write", [_allow("s3:PutObject", "arn:aws:s3:::b/x/*")])
    report = mod.grade_inventory(cfg(), mod.build_inventory(auth), today=TODAY)
    mine = [f for f in report.findings if "example-readonly-user" in f]
    assert mine == []


def test_a_declared_user_gaining_a_policy_outside_its_scope_is_flagged():
    admin = {"PolicyName": "AdministratorAccess", "PolicyArn": "arn:aws:iam::aws:policy/AdministratorAccess"}
    inv = mod.build_inventory(_auth(users=[_readonly_user([admin])], policies=[_readonly_policy()]))
    findings = user_findings(cfg(), {"example-readonly-user": inv["user:example-readonly-user"]},
                                                today=TODAY)
    assert any("OUTSIDE its declared scope_grants" in f and "managed:AdministratorAccess" in f for f in findings)


def test_a_declared_user_with_an_unknown_prefix_outside_its_scope_is_flagged():
    findings = user_findings(cfg(), {"example-readonly-user": ["braket:CreateQuantumTask"]},
                                                today=TODAY)
    assert any("braket:CreateQuantumTask" in f and "OUTSIDE its declared scope_grants" in f for f in findings)


def test_an_undeclared_user_with_an_unknown_prefix_is_flagged():
    findings = user_findings(cfg(), {"new-user": ["braket:CreateQuantumTask"]}, today=TODAY)
    assert findings and "new-user" in findings[0] and "no declaration" in findings[0]


def test_a_user_on_a_free_prefix_needs_no_declaration():
    assert user_findings(cfg(), {"bystander": ["sts:GetCallerIdentity"]}, today=TODAY) == []


def test_many_uncovered_grants_are_shortened():
    actions = [f"s3:Get{n}" for n in range(8)]
    findings = user_findings(cfg(), {"new-user": actions}, today=TODAY)
    assert findings[0].endswith("; +2 more.")


def test_a_declaration_naming_a_policy_or_action_no_longer_held_is_stale():
    gates = gate(declared_principals={
        "example-readonly-user": {"scope_grants": {"policies": ["managed:ReadOnlyAccess", "inline:archive-write"],
                                                   "actions": ["s3:GetObject", "ec2:RunInstances"]}}})
    inv = mod.build_inventory(_auth(users=[_readonly_user()], policies=[_readonly_policy()]))
    report = mod.grade_inventory(cfg(capability_gate=gates), inv, today=TODAY)
    assert any("inline:archive-write" in f and "stale" in f for f in report.findings)
    assert any("`ec2:RunInstances`" in f and "stale" in f for f in report.findings)
    assert not any("`s3:GetObject`" in f and "stale" in f for f in report.findings)


def test_a_prose_only_declaration_cannot_be_graded():
    config = cfg(capability_gate=gate(declared_principals={"u": {"scope": "read-only things"}}))
    findings = user_findings(config, {"u": ["s3:GetObject"]}, today=TODAY)
    assert any("no `scope_grants`" in f for f in findings)
    report = mod.grade_inventory(config, {}, today=TODAY)
    assert any("declared principal u: `scope` is prose only" in f for f in report.findings)


@pytest.mark.parametrize("retire_by, today, expired", [
    ("2030-04-01", date(2030, 4, 15), True),
    ("2030-04-30", date(2030, 4, 15), False),
    (None, date(2099, 1, 1), False),
])
def test_a_declaration_expires_at_its_retire_by(retire_by, today, expired):
    entry = {"scope": "*", "tracked_in": "example-tracker-2", **({"retire_by": retire_by} if retire_by else {})}
    config = cfg(capability_gate=gate(declared_principals={"admin": entry}))
    findings = user_findings(config, {"admin": ["*"]}, today=today)
    assert bool(findings) is expired
    if expired:
        assert "expired at retire_by 2030-04-01" in findings[0] and "example-tracker-2" in findings[0]


def test_an_expired_declaration_with_an_unresolved_grant_is_reported():
    config = cfg(capability_gate=gate(declared_principals={"r": {"scope": "*", "retire_by": "2030-01-01"}}))
    findings, graded = mod.evaluate(config, {"r": ["UNRESOLVED:managed:Gone"]}, today=TODAY)
    assert graded == 1
    assert any("UNGRADED grant `managed:Gone`" in f for f in findings)
    assert any("declaration expired" in f for f in findings)


def test_a_star_declaration_absorbs_an_unresolved_grant():
    findings, _ = mod.evaluate(cfg(), {"ExampleAdmin_x": ["UNRESOLVED:managed:Gone"]}, today=TODAY)
    assert findings == []


# ── rule 7: creation bounds are graded semantically ──────────────────────────────────────────

def _creation(stmt, action="ec2:RunInstances", declared=None, today=TODAY):
    config = cfg(capability_gate=gate(creation_actions={action: "x"}, declared_principals=declared or {}))
    return mod.evaluate_creation_actions(config, {"r": [stmt]}, today=today)


@pytest.mark.parametrize("condition", [
    {"StringLike": {"ec2:InstanceType": "*"}},
    {"StringLike": {"ec2:InstanceType": ["c5.large", "*"]}},
    {"StringNotEquals": {"ec2:InstanceType": ["p5.48xlarge"]}},
    {"StringNotLike": {"ec2:InstanceType": "p*"}},
    {"StringEqualsIfExists": {"ec2:InstanceType": "c5.large"}},
    {"ForAllValues:StringEquals": {"ec2:InstanceType": "c5.large"}},
    {"Null": {"ec2:InstanceType": "false"}},
    {"ArnLike": {"ec2:LaunchTemplate": ARN + "launch-template/*"}, "Bool": {"ec2:IsLaunchTemplateResource": "true"}},
    {"ArnLike": {"ec2:LaunchTemplate": ARN + "launch-template/lt-0"}},  # no IsLaunchTemplateResource
])
def test_a_wildcard_negated_or_presence_only_condition_is_not_a_bound(condition):
    assert _creation(_allow("ec2:RunInstances", ARN + "instance/*", Condition=condition))


@pytest.mark.parametrize("condition", [
    {"StringEquals": {"ec2:InstanceType": ["c5.large", "m5.large"]}},
    {"ForAnyValue:StringEquals": {"ec2:InstanceType": "c5.large"}},
    {"StringLike": {"ec2:InstanceType": ["c5.*", "m5.large"]}},
    {"ArnEquals": {"ec2:LaunchTemplate": ARN + "launch-template/lt-0abc"},
     "Bool": {"ec2:IsLaunchTemplateResource": "true"}},
])
def test_an_allow_list_condition_is_a_bound(condition):
    assert _creation(_allow("ec2:RunInstances", ARN + "instance/*", Condition=condition)) == []


@pytest.mark.parametrize("stmt, action", [
    (_allow("rds:CreateDBInstance", "arn:aws:rds:us-east-1:000000000000:db:*"), "rds:CreateDBInstance"),
    (_allow("rds:CreateDBInstance"), "rds:CreateDBInstance"),
    ({"Effect": "Allow", "Action": "rds:CreateDBInstance", "NotResource": "arn:aws:rds:::db:x"}, "rds:CreateDBInstance"),
    ({"Effect": "Allow", "NotAction": "iam:*", "Resource": "*"}, "ec2:RunInstances"),
    (_allow("ec2:Run*"), "ec2:RunInstances"),
    (_allow("*"), "ec2:RunInstances"),
    (_allow("ec2:RunInstances", ARN + "instance/*"), "ec2:RunInstances"),
    (_allow("ec2:RunInstances", ARN + "*"), "ec2:RunInstances"),
    (_allow("ec2:RunInstances", "arn:aws:ec2:*:*:*/*"), "ec2:RunInstances"),
    (_allow("ec2:CreateFleet", [ARN + "fleet/*", ARN + "instance/*", ARN + "launch-template/lt-0"]), "ec2:CreateFleet"),
])
def test_an_unbounded_creation_grant_is_a_finding(stmt, action):
    findings = _creation(stmt, action)
    assert findings and "creation action(s) granted with no semantic bound" in findings[0]


def test_a_literal_resource_bounds_a_non_ec2_creation():
    assert _creation(_allow("rds:CreateDBInstance", "arn:aws:rds:us-east-1:000000000000:db:my-db"),
                     "rds:CreateDBInstance") == []


def test_the_reference_split_shape_passes():
    instance = _allow("ec2:RunInstances", ARN + "instance/*",
                      Condition={"StringEquals": {"ec2:InstanceType": ["c5.large"]}})
    deps = _allow("ec2:RunInstances", [ARN + "subnet/*", ARN + "security-group/*", ARN + "volume/*",
                                       "arn:aws:ec2:us-east-1::image/*"])
    config = cfg()
    assert mod.evaluate_creation_actions(config, {"r": [instance, deps]}, today=TODAY) == []


def test_a_declaration_approves_a_creation_grant_only_by_naming_it():
    stmt = _allow("ec2:RunInstances")
    by_policy = {"r": {"scope": "x", "scope_grants": {"policies": ["inline:p"]}}}
    by_action = {"r": {"scope": "x", "scope_grants": {"actions": ["ec2:RunInstances"]}}}
    prose = {"r": {"scope": "x"}}
    assert "does not name it" in _creation(stmt, declared=by_policy)[0]
    assert _creation(stmt, declared=by_action) == []
    assert "nothing machine-gradable" in _creation(stmt, declared=prose)[0]


def test_an_expired_creation_declaration_is_a_finding():
    declared = {"r": {"scope_grants": {"actions": ["ec2:RunInstances"]}, "retire_by": "2030-01-01"}}
    findings = _creation(_allow("ec2:RunInstances"), declared=declared)
    assert findings == ["r: `ec2:RunInstances` declaration expired at retire_by 2030-01-01 (declared via no tracked_in)."]


def test_users_go_through_the_creation_check_too():
    inv = mod.build_inventory(_auth(users=[_user("u", [_allow("ec2:RunInstances")])]))
    report = mod.grade_inventory(cfg(), {"user:u": inv["user:u"]}, today=TODAY)
    assert any(f.startswith("user u:") and "creation action" in f for f in report.findings)


# ── rule 8 and rule 9 ────────────────────────────────────────────────────────────────────────

def test_a_missing_gated_role_is_a_finding_not_a_crash():
    report = mod.grade_inventory(cfg(), {}, today=TODAY)
    assert any("gated role example-agent-role does not exist" in f for f in report.findings)


def test_grading_nothing_is_not_a_pass():
    assert mod.evaluate(cfg(), {"example-agent-role": []}, today=TODAY) == ([], 0)


def test_the_missing_boundary_is_a_non_failing_notice():
    stmt = _allow("ec2:RunInstances", ARN + "instance/*", Condition={"StringEquals": {"ec2:InstanceType": "c5.large"}})
    inv = mod.build_inventory(_auth(roles=[_role("bounded-launcher", [stmt])]))
    report = mod.grade_inventory(cfg(), inv, today=TODAY)
    assert "role bounded-launcher" in report.notices
    assert not any("bounded-launcher" in f for f in report.findings)
    inv["role:bounded-launcher"].boundary = "example-boundary"
    assert mod.boundary_notices(inv) == []


# ── one run: grade_account, measure, and the CLI ─────────────────────────────────────────────

def _gated_auth(*extra_roles):
    return _auth(roles=[_role("example-agent-role", [_allow("iam:ListRoles")]), *extra_roles],
                 policies=[_readonly_policy(), {"Arn": "arn:aws:iam::000000000000:policy/local"}])


def test_a_clean_account_is_ok_and_names_what_was_graded():
    outcome = mod.grade_account(cfg(), FakeIam(pages=[_gated_auth()]), today=TODAY)
    assert outcome.exit_code == 0, outcome.lines
    assert outcome.lines[0].startswith("OK: 1 granted action pattern(s) graded across 1 non-service-linked role(s)")
    assert "0 user(s) and 0 group(s)" in outcome.lines[0]
    assert "(1 customer-managed + 1 AWS-managed" in outcome.lines[0]


def test_findings_exit_1_and_list_every_finding():
    outcome = mod.grade_account(cfg(), FakeIam(pages=[_gated_auth(_role("r", [_allow("braket:X")]))]), today=TODAY)
    assert outcome.exit_code == 1
    assert outcome.lines[0].startswith("CAPABILITY/BUDGET MISMATCH — 1 finding(s).")
    assert outcome.lines[2].startswith("  - prefix `braket`")


def test_an_unreadable_account_is_ungraded_and_names_the_grant_without_the_message():
    outcome = mod.grade_account(cfg(), FakeIam(error="AccessDenied"), today=TODAY)
    assert outcome.exit_code == 2
    assert outcome.lines[0].startswith("UNGRADED: could not enumerate IAM users/groups/roles (AccessDenied)")
    assert "iam:GetAccountAuthorizationDetails" in outcome.lines[0]
    assert "private message text" not in outcome.lines[0]


def test_a_client_that_cannot_be_built_is_ungraded_by_type_only():
    def factory():
        raise RuntimeError("private detail")

    outcome = mod.grade_account(cfg(), factory, today=TODAY)
    assert outcome.exit_code == 2 and "(RuntimeError)" in outcome.lines[0]
    assert "private detail" not in outcome.lines[0]


def test_no_gated_role_or_no_gated_action_is_ungraded():
    outcome = mod.grade_account(cfg(capability_gate=gate(gated_roles=[])), FakeIam(pages=[_gated_auth()]))
    assert outcome.exit_code == 2 and "gated_roles is empty" in outcome.lines[0]
    outcome = mod.grade_account(cfg(), FakeIam(pages=[_auth(roles=[_role("other", [_allow("iam:ListRoles")])])]))
    assert outcome.exit_code == 2 and "resolved zero actions across 1 gated role(s)" in outcome.lines[0]
    assert outcome.iam_read is not None


def test_measure_maps_the_outcome_onto_three_keys():
    now = datetime(2030, 4, 15, tzinfo=timezone.utc)
    clean = mod.measure(cfg(), FakeIam(pages=[_gated_auth()]), now)
    assert [m.key for m in clean] == list(mod.EXPECTED)
    assert derive(clean, mod.EXPECTED, now, now)[0] == "ok"
    launcher = _role("launcher", [_allow("ec2:RunInstances", ARN + "instance/*",
                                         Condition={"StringEquals": {"ec2:InstanceType": "c5.large"}}),
                                  _allow("braket:X")])
    found = mod.measure(cfg(), FakeIam(pages=[_gated_auth(launcher)]), now)
    status, _, findings = derive(found, mod.EXPECTED, now, now)
    assert status == "attention"
    assert findings[0]["key"] == "coverage" and "prefix `braket`" in findings[0]["detail"]
    assert found[2].state == "ok" and "role launcher" in found[2].detail
    broken = mod.measure(cfg(), FakeIam(error="AccessDenied"), now)
    assert derive(broken, mod.EXPECTED, now, now)[0] == "error"
    assert [m.state for m in broken] == ["unknown", "unknown", "unknown"]


def _write_config(tmp_path, **overrides):
    path = tmp_path / "capability.yaml"
    path.write_text(json.dumps(config_dict(**overrides)))  # JSON is YAML
    return path


def test_the_report_mode_prints_the_text_report_and_exits_with_its_code(tmp_path, capsys):
    fixture = tmp_path / "auth.json"
    fixture.write_text(json.dumps(_gated_auth(_role("r", [_allow("braket:X")]))))
    code = mod.main(["--config", str(_write_config(tmp_path)), "--report", "--auth-details-fixture", str(fixture)])
    assert code == 1
    assert capsys.readouterr().out.startswith("CAPABILITY/BUDGET MISMATCH")


def test_the_cli_publishes_through_run_check(tmp_path):
    fixture = tmp_path / "auth.json"
    fixture.write_text(json.dumps(_gated_auth(_role("r", [_allow("braket:X")]))))
    with patch("nousergon_lib.run_check.emit", return_value="s3://example-checks/x") as emit:
        code = mod.main(["--config", str(_write_config(tmp_path)), "--publish", "--auth-details-fixture", str(fixture)])
    assert code == ATTENTION_EXIT
    envelope = emit.call_args.args[0]
    assert envelope["check_id"] == "example-capability" and envelope["status"] == "attention"
    assert emit.call_args.kwargs["bucket"] == "example-checks"
    assert "prefix `braket`" in envelope["findings"][0]["detail"]


def test_the_cli_builds_a_boto3_iam_client_without_a_fixture(tmp_path, capsys):
    with patch("boto3.client", return_value=FakeIam(pages=[_gated_auth()])) as client:
        code = mod.main(["--config", str(_write_config(tmp_path)), "--report"])
    assert code == 0
    client.assert_called_once_with("iam")
    assert capsys.readouterr().out.startswith("OK: ")


# ── config ───────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("overrides, where", [
    ({"breaker_services": ["Not A Line"]}, "top level"),
    ({"capability_gate": gate(free_actions={"ec2": ["ec2:DescribeInstances"]})}, "capability_gate"),
    ({"capability_gate": gate(free_actions={"codebuild": ["s3:GetObject"]})}, "capability_gate"),
    ({"private-key": "private-value"}, "private-key"),
    ({"cadence_minutes": "720"}, "cadence_minutes"),
])
def test_an_invalid_config_is_refused_without_echoing_input(tmp_path, capsys, overrides, where):
    path = _write_config(tmp_path, **overrides)
    with patch.object(mod, "run_check") as run:
        assert mod.main(["--config", str(path)]) == 1
    run.assert_not_called()
    log = json.loads(capsys.readouterr().out)
    assert log["step"] == "config"
    assert "private-value" not in log["error"]
    assert ("top level" in log["error"]) or (where in log["error"])


@pytest.mark.parametrize("prefix", ["ec2", "EC2", "Ec2"])
def test_a_prefix_claimed_by_two_service_lines_in_any_case_is_refused(prefix):
    two_lines = services(**{"Example Old Compute": {"monthly_budget_usd": 0, "iam_prefixes": [prefix]}})
    with pytest.raises(ValueError, match="iam_prefixes names a prefix on two service lines"):
        mod.CapabilityConfig.model_validate(config_dict(services=two_lines))
    # Swapping which line comes last changes nothing: the order of `services` never decides a verdict.
    swapped = {name: two_lines[name] for name in reversed(list(two_lines))}
    with pytest.raises(ValueError, match="iam_prefixes names a prefix on two service lines"):
        mod.CapabilityConfig.model_validate(config_dict(services=swapped))


def test_a_repeated_prefix_within_one_line_is_refused_too():
    line = {"monthly_budget_usd": 5, "iam_prefixes": ["ec2", "EC2"]}
    with pytest.raises(ValueError, match="iam_prefixes names a prefix on two service lines"):
        mod.CapabilityConfig.model_validate(config_dict(services=services(**{"Example Compute": line})))


def test_distinct_prefixes_across_lines_still_load():
    config = mod.CapabilityConfig.model_validate(config_dict())
    assert config.services["Example Compute"].iam_prefixes == ["ec2"]


def test_the_refusal_names_no_config_value(tmp_path, capsys):
    path = _write_config(tmp_path, services=services(**{
        "Example Old Compute": {"monthly_budget_usd": 0, "iam_prefixes": ["ec2"]}}))
    with patch.object(mod, "run_check") as run:
        assert mod.main(["--config", str(path)]) == 1
    run.assert_not_called()
    log = json.loads(capsys.readouterr().out)
    assert "Example Old Compute" not in log["error"] and "ec2" not in log["error"]


def test_duplicate_config_keys_are_refused(tmp_path, capsys):
    path = tmp_path / "capability.yaml"
    path.write_text("check_id: a\ncheck_id: private-value\n")
    assert mod.main(["--config", str(path)]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "DuplicateKeyError at line 1"


@pytest.mark.parametrize("written", ["2030-01-01", "'2030-01-01'"])
def test_retire_by_may_be_quoted_or_bare(tmp_path, written):
    doc = config_dict()
    doc["capability_gate"]["declared_principals"] = {"r": {"retire_by": "RETIRE_BY"}}
    path = tmp_path / "capability.yaml"
    path.write_text(yaml.safe_dump(doc).replace("RETIRE_BY", written))
    entry = mod.load_config(path).capability_gate.declared_principals["r"]
    assert entry.retire_by == date(2030, 1, 1)


# ── rule 6, verified live: an optional Budgets reader ────────────────────────────────────────

class FakeBudgets:
    """A boto3-shaped Budgets client: budgets with their actions, or a ClientError."""

    def __init__(self, budgets=(), actions=None, error=None):
        self.budgets, self.actions, self.error, self.asked = list(budgets), actions or {}, error, []

    def get_paginator(self, name):
        assert name == "describe_budgets"
        if self.error:
            raise ClientError({"Error": {"Code": self.error, "Message": "private message text"}}, "DescribeBudgets")
        return self

    def paginate(self, **kwargs):
        assert kwargs == {"AccountId": "000000000000"}
        return [{"Budgets": self.budgets}]

    def describe_budget_actions_for_budget(self, *, AccountId, BudgetName):
        self.asked.append(BudgetName)
        if BudgetName == "daily":
            raise ClientError({"Error": {"Code": "InvalidParameterException", "Message": "x"}}, "Op")
        return {"Actions": self.actions.get(BudgetName, [])}


def _budget(name, service, unit="MONTHLY"):
    return {"BudgetName": name, "TimeUnit": unit, "CostFilters": {"Service": [service]}}


def _ce_auth():
    return _gated_auth(_role("example-agent-role-2", [_allow("ce:GetCostAndUsage")]))


def _ce_config():
    return cfg(capability_gate=gate(gated_roles=["example-agent-role", "example-agent-role-2"]))


def test_a_live_action_keeps_the_declared_breaker():
    client = FakeBudgets([_budget("daily", "Example Cost API", "DAILY"), _budget("ce", "Example Cost API")],
                         {"ce": [{"Status": "STANDBY"}]})
    reader = mod.Boto3Budgets(client, "000000000000")
    assert reader.services_with_a_live_breaker() == {"Example Cost API"}
    assert client.asked == ["ce"]  # a daily budget is never asked for actions
    outcome = mod.grade_account(_ce_config(), FakeIam(pages=[_ce_auth()]), today=TODAY, budgets=reader)
    assert outcome.exit_code == 0, outcome.lines
    assert outcome.lines[-1] == "BREAKERS: breakers verified live: 1 of 1 declared service(s)."


def test_an_action_in_execution_failure_is_no_breaker():
    client = FakeBudgets([_budget("ce", "Example Cost API")], {"ce": [{"Status": "EXECUTION_FAILURE"}]})
    outcome = mod.grade_account(_ce_config(), FakeIam(pages=[_ce_auth()]), today=TODAY,
                                budgets=mod.Boto3Budgets(client, "000000000000"))
    assert outcome.exit_code == 1
    assert any("NO breaker exists" in line for line in outcome.lines)
    assert outcome.breakers == "breakers verified live: 0 of 1 declared service(s) (no live action: Example Cost API)"


def test_a_live_action_on_an_undeclared_service_adds_nothing():
    client = FakeBudgets([_budget("logs", "Example Logs")], {"logs": [{"Status": "STANDBY"}]})
    breakers = mod.resolve_breakers(cfg(breaker_services=[]), mod.Boto3Budgets(client, "000000000000"))
    assert breakers.live == frozenset()


def test_a_failed_budgets_read_counts_no_breaker_and_says_the_live_state_is_unknown():
    def factory():
        return mod.Boto3Budgets(FakeBudgets(error="AccessDeniedException"), "000000000000")

    outcome = mod.grade_account(_ce_config(), FakeIam(pages=[_ce_auth()]), today=TODAY, budgets=factory)
    assert outcome.exit_code == 1  # still a finding: no breaker is counted
    text = "\n".join(outcome.lines)
    assert ("`Example Cost API` computes to `deny`, but breaker live state unknown "
            "(Budgets read failed: AccessDeniedException).") in text
    assert "NO breaker exists" not in text
    assert outcome.lines[-1].startswith("BREAKERS: breaker live state unknown (Budgets read failed: AccessDeniedException)")
    assert "private message text" not in text
    now = datetime(2030, 4, 15, tzinfo=timezone.utc)
    coverage = mod.measure(_ce_config(), FakeIam(pages=[_ce_auth()]), now, budgets=factory)[1]
    assert coverage.state == "attention"
    assert "breaker live state unknown (Budgets read failed: AccessDeniedException)" in coverage.detail
    assert "NO breaker exists" not in coverage.detail and "live breaker" not in coverage.detail


def test_an_unknown_read_still_says_no_breaker_for_a_service_never_declared():
    breakers = mod.resolve_breakers(cfg(breaker_services=[]), lambda: (_ for _ in ()).throw(RuntimeError("x")))
    assert breakers.state == "unknown" and breakers.failure == "RuntimeError"
    findings, _ = mod.evaluate(cfg(breaker_services=[]), {"example-agent-role": ["ce:GetCostAndUsage"]},
                               today=TODAY, breakers=breakers)
    assert "NO breaker exists for it among the declared breaker_services." in findings[0]


def test_an_unknown_read_with_nothing_needing_a_breaker_is_ok_and_says_so():
    breakers = mod.resolve_breakers(cfg(), mod.Boto3Budgets(FakeBudgets(error="Throttling"), "000000000000"))
    outcome = mod.grade_account(cfg(), FakeIam(pages=[_gated_auth()]), today=TODAY,
                                budgets=mod.Boto3Budgets(FakeBudgets(error="Throttling"), "000000000000"))
    assert breakers.live == frozenset() and breakers.declared == frozenset({"Example Cost API"})
    assert outcome.exit_code == 0
    assert "behind a breaker (live state unknown: Budgets read failed: Throttling)" in outcome.lines[0]


def test_no_reader_keeps_the_declared_set_and_says_it_is_not_verified():
    outcome = mod.grade_account(_ce_config(), FakeIam(pages=[_ce_auth()]), today=TODAY)
    assert outcome.exit_code == 0
    assert outcome.lines[-1] == "BREAKERS: breakers declared, not verified live: 1 service(s)."
    now = datetime(2030, 4, 15, tzinfo=timezone.utc)
    coverage = mod.measure(_ce_config(), FakeIam(pages=[_ce_auth()]), now)[1]
    assert coverage.state == "ok" and coverage.detail.endswith("breakers declared, not verified live: 1 service(s).")


def test_the_record_names_the_breaker_state_and_caps_the_findings():
    roles = [_role(f"r{n:02d}", [_allow(f"svc{n:02d}:Thing")]) for n in range(30)]
    now = datetime(2030, 4, 15, tzinfo=timezone.utc)
    coverage = mod.measure(cfg(), FakeIam(pages=[_gated_auth(*roles)]), now)[1]
    assert coverage.state == "attention"
    assert coverage.detail.startswith("30 finding(s); breakers declared, not verified live: 1 service(s): ")
    assert coverage.detail.endswith(" | +5 more")


def test_the_verify_flag_reads_budgets_for_the_callers_account(tmp_path, capsys):
    fixture = tmp_path / "auth.json"
    fixture.write_text(json.dumps(_gated_auth()))
    budgets = FakeBudgets([_budget("ce", "Example Cost API")], {"ce": [{"Status": "STANDBY"}]})

    class Sts:
        def get_caller_identity(self):
            return {"Account": "000000000000"}

    clients = {"sts": Sts(), "budgets": budgets}
    with patch("boto3.client", side_effect=lambda name, **kw: clients[name]) as client:
        code = mod.main(["--config", str(_write_config(tmp_path)), "--report", "--verify-breakers",
                         "--auth-details-fixture", str(fixture)])
    assert code == 0
    assert "BREAKERS: breakers verified live: 1 of 1" in capsys.readouterr().out
    assert client.call_args_list[-1].kwargs == {"region_name": "us-east-1"}


def test_a_reader_needs_an_account():
    with pytest.raises(ValueError, match="account_id"):
        mod.Boto3Budgets(FakeBudgets(), "")


# ── an unreadable policy document fails closed ───────────────────────────────────────────────

@pytest.mark.parametrize("document", ["%5B%22not%22%2C%22an%22%2C%22object%22%5D", "not json at all", ["a", "list"], 7])
def test_an_inline_document_that_is_not_an_object_is_ungraded(document):
    auth = _auth(roles=[_role("example-agent-role", [_allow("iam:ListRoles")]),
                        {"RoleName": "r", "Path": "/", "AttachedManagedPolicies": [],
                         "RolePolicyList": [{"PolicyName": "bad", "PolicyDocument": document}]}])
    inv = mod.build_inventory(auth)
    assert inv["role:r"].unresolved == ["inline:bad"]
    report = mod.grade_inventory(cfg(), inv, today=TODAY)
    assert any("r: UNGRADED grant `inline:bad`" in f for f in report.findings)


def test_a_managed_document_that_is_not_an_object_is_ungraded_not_the_fallback_table():
    arn = "arn:aws:iam::aws:policy/AdministratorAccess"
    auth = _auth(roles=[_role("r", managed=[{"PolicyName": "AdministratorAccess", "PolicyArn": arn}])],
                 policies=[{"Arn": arn, "PolicyVersionList": [{"IsDefaultVersion": True, "Document": "%5B%5D"}]}])
    principal = mod.build_inventory(auth)["role:r"]
    assert principal.unresolved == ["managed:AdministratorAccess"]
    assert principal.capabilities() == []


def test_an_absent_inline_document_is_ungraded():
    auth = _auth(roles=[{"RoleName": "r", "Path": "/", "AttachedManagedPolicies": [],
                         "RolePolicyList": [{"PolicyName": "empty"}, {"PolicyName": "null", "PolicyDocument": None}]}])
    inv = mod.build_inventory(auth)
    assert inv["role:r"].unresolved == ["inline:empty", "inline:null"]
    assert inv["role:r"].capabilities() == []
    report = mod.grade_inventory(cfg(), inv, today=TODAY)
    assert any("r: UNGRADED grant `inline:empty`" in f for f in report.findings)


@pytest.mark.parametrize("versions", [
    [{"IsDefaultVersion": True}],                                   # default version, no document
    [{"IsDefaultVersion": False, "Document": {"Statement": []}}],   # no default version
    [],
])
def test_a_managed_policy_without_its_default_document_is_ungraded(versions):
    arn = "arn:aws:iam::000000000000:policy/example-policy"
    auth = _auth(roles=[_role("r", managed=[{"PolicyName": "example-policy", "PolicyArn": arn}])],
                 policies=[{"Arn": arn, "PolicyVersionList": versions}])
    inv = mod.build_inventory(auth)
    assert inv["role:r"].unresolved == ["managed:example-policy"]
    report = mod.grade_inventory(cfg(), inv, today=TODAY)
    assert any("r: UNGRADED grant `managed:example-policy`" in f for f in report.findings)


def test_the_auth_details_fixture_path_still_grades_inline_and_managed_documents(tmp_path, capsys):
    arn = "arn:aws:iam::000000000000:policy/example-policy"
    auth = _auth(roles=[_role("example-agent-role", [_allow("iam:ListRoles")],
                              managed=[{"PolicyName": "example-policy", "PolicyArn": arn}])],
                 policies=[{"Arn": arn, "PolicyVersionList": [
                     {"IsDefaultVersion": True, "Document": {"Statement": [_allow("s3:GetObject")]}}]}])
    fixture = tmp_path / "auth.json"
    fixture.write_text(json.dumps(auth))
    code = mod.main(["--config", str(_write_config(tmp_path)), "--report", "--auth-details-fixture", str(fixture)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert out.startswith("OK: 2 granted action pattern(s) graded")


# ── every line says what the breaker evidence is ─────────────────────────────────────────────

def test_the_default_run_calls_breakers_declared_on_every_line():
    outcome = mod.grade_account(_ce_config(), FakeIam(pages=[_ce_auth()]), today=TODAY)
    text = "\n".join(outcome.lines)
    assert "behind a declared breaker (not verified live)" in outcome.lines[0]
    assert "live breaker" not in text
    now = datetime(2030, 4, 15, tzinfo=timezone.utc)
    detail = mod.measure(_ce_config(), FakeIam(pages=[_ce_auth()]), now)[1].detail
    assert detail.endswith("breakers declared, not verified live: 1 service(s).") and "breakers verified live" not in detail
    findings = mod.grade_account(cfg(breaker_services=[]), FakeIam(pages=[_ce_auth()]), today=TODAY).lines
    assert any("NO breaker exists for it among the declared breaker_services (not verified live)" in x for x in findings)
    stray = mod.evaluate(cfg(), {"some-new-ci-role": ["ce:GetCostAndUsage"]}, today=TODAY)[0]
    assert "a declared breaker exists (not verified live)" in stray[0]


def test_a_verified_run_calls_breakers_live():
    client = FakeBudgets([_budget("ce", "Example Cost API")], {"ce": [{"Status": "STANDBY"}]})
    reader = mod.Boto3Budgets(client, "000000000000")
    outcome = mod.grade_account(_ce_config(), FakeIam(pages=[_ce_auth()]), today=TODAY, budgets=reader)
    assert "behind a live breaker, an exemption" in outcome.lines[0]
    assert "declared breaker" not in "\n".join(outcome.lines)
    now = datetime(2030, 4, 15, tzinfo=timezone.utc)
    extra = _role("some-new-ci-role", [_allow("ce:GetCostAndUsage")])
    found = mod.measure(_ce_config(), FakeIam(pages=[_gated_auth(extra, _role("example-agent-role-2",
                                                    [_allow("ce:GetCostAndUsage")]))]), now, budgets=reader)[1]
    assert found.state == "attention"
    assert "breakers verified live: 1 of 1" in found.detail
    assert "computes to `deny` and a breaker exists, but" in found.detail
    assert "declared breaker" not in found.detail


@pytest.mark.parametrize("document", [
    {"Version": "2012-10-17"},                                  # no Statement
    {"Statement": "Allow everything"},                          # a string
    {"Statement": 7},
    {"Statement": [{"Effect": "Allow", "Action": "s3:GetObject", "Resource": "*"}, "not an object"]},
    {"Statement": [None]},
])
def test_a_malformed_statement_is_ungraded_not_an_empty_grant(document):
    auth = _auth(roles=[_role("example-agent-role", [_allow("iam:ListRoles")]),
                        {"RoleName": "r", "Path": "/", "AttachedManagedPolicies": [],
                         "RolePolicyList": [{"PolicyName": "bad", "PolicyDocument": document}]}])
    inv = mod.build_inventory(auth)
    assert inv["role:r"].unresolved == ["inline:bad"]
    assert inv["role:r"].capabilities() == []
    report = mod.grade_inventory(cfg(), inv, today=TODAY)
    assert any("r: UNGRADED grant `inline:bad`" in f for f in report.findings)


def test_a_single_statement_object_is_still_read():
    doc = {"Statement": {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "*"}}
    inv = mod.build_inventory(_auth(roles=[{"RoleName": "r", "Path": "/", "AttachedManagedPolicies": [],
                                            "RolePolicyList": [{"PolicyName": "one", "PolicyDocument": doc}]}]))
    assert [c.pattern for c in inv["role:r"].capabilities()] == ["s3:GetObject"]
    assert inv["role:r"].unresolved == []
