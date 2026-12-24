"""nousergon_lib.env — the environment registry resolver (alpha-engine-config-I12491).

The library ships no registry values: they are the operator's private file. These tests
run the resolver against a synthetic registry with placeholder values.
"""

from __future__ import annotations

import copy
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from nousergon_lib import env

_SPEC = {
    "region": "us-east-1",
    "buckets": {"research": "example-research", "crucible": "example-crucible"},
    "stores": {"crucible": {"bucket": "crucible", "prefix": "crucible"}},
    "stacks": {"crucible": "example-stack"},
    "state_store": {"neon_branch": "main"},
    "topics": {"pages": "example-pages", "pages_muted": "example-pages-muted"},
    "instances": {"dashboard": "i-0123456789abcdef0"},
    "ssm_prefixes": {"example": "/example/"},
    "llm_cap_usd": 5.0,
    "alert_routing": "page",
    "trader": {"routing_allowed": ["ib_paper"]},
    "universe": {"scope": "full", "bucket": "research", "key": "universe/latest.json"},
    "schedules_et": {"weekly": {"days": "SAT", "time_et": "07:00"}},
}


def registry_document() -> dict:
    staging = copy.deepcopy(_SPEC)
    staging.update(account="111111111111", alert_routing="digest", trader={"routing_allowed": []}, instances={})
    return {
        "schema_version": 1,
        "default": "prod",
        "environments": {"prod": {"account": "000000000000", **copy.deepcopy(_SPEC)}, "staging": staging},
    }


def _write(tmp_path: Path, doc: dict) -> Path:
    p = tmp_path / "environments.yaml"
    p.write_text(yaml.safe_dump(doc))
    return p


@pytest.fixture(autouse=True)
def _registry(monkeypatch, tmp_path):
    monkeypatch.delenv(env.ENV_VAR, raising=False)
    monkeypatch.setenv(env.REGISTRY_VAR, str(_write(tmp_path, registry_document())))


# ------------------------------------------------------------ no registry


def test_unconfigured_registry_fails_closed(monkeypatch):
    monkeypatch.delenv(env.REGISTRY_VAR)
    with pytest.raises(env.RegistryNotConfiguredError, match=env.REGISTRY_VAR):
        env.resolve()


# ----------------------------------------------------------------- resolve


def test_resolve_defaults_to_prod():
    e = env.resolve()
    assert (e.name, e.account, e.region) == ("prod", "000000000000", "us-east-1")
    assert env.environment_names() == ["prod", "staging"]
    assert env.current_name() == "prod"


def test_derived_values_compose_from_declared_parts():
    e = env.resolve("prod")
    assert e.topic_arn("pages") == f"arn:aws:sns:{e.region}:{e.account}:{e.topic('pages')}"
    assert e.s3_uri("crucible") == f"s3://{e.bucket('crucible')}/crucible"
    assert e.universe_uri == f"s3://{e.bucket('research')}/universe/latest.json"
    assert e.schedule_et("weekly") == ("SAT", "07:00")
    assert e.neon_branch == "main"
    assert e.llm_cap_usd == 5.0
    assert e.universe_scope == "full"
    assert "research" in e.roles("buckets")


# ------------------------------------------------------------ fails loudly


def test_unknown_environment_from_argument_raises():
    with pytest.raises(env.UnknownEnvironmentError, match=r"'qa' \(from argument\)"):
        env.resolve("qa")


def test_routing_is_denied_unless_declared():
    staging = env.resolve("staging")
    assert staging.routing_allowed == ()
    with pytest.raises(env.RoutingNotAllowedError, match="does not allow order route 'ib_paper'$"):
        staging.assert_routing_allowed("ib_paper")
    prod = env.resolve("prod")
    prod.assert_routing_allowed("ib_paper")
    with pytest.raises(env.RoutingNotAllowedError, match="ib_live"):
        prod.assert_routing_allowed("ib_live")


def test_unknown_environment_from_ne_env_raises(monkeypatch):
    monkeypatch.setenv(env.ENV_VAR, "qa")
    with pytest.raises(env.UnknownEnvironmentError, match=r"\$NE_ENV"):
        env.resolve()


def test_the_default_environment_must_page():
    """A process that sets no NE_ENV resolves the default; making the default
    digest-only would silence every unconfigured consumer, so it is refused."""
    doc = registry_document()
    doc["environments"][doc["default"]]["alert_routing"] = "digest"
    with pytest.raises(env.RegistrySchemaError, match="default_must_page"):
        env.validate_registry(doc)


def test_ne_env_selects_the_environment(monkeypatch, tmp_path):
    doc = registry_document()
    staging = copy.deepcopy(doc["environments"]["prod"])
    staging["account"] = "000000000000"
    doc["environments"]["staging"] = staging
    monkeypatch.setenv(env.REGISTRY_VAR, str(_write(tmp_path, doc)))
    monkeypatch.setenv(env.ENV_VAR, "staging")
    assert env.current_name() == "staging"
    e = env.resolve()
    assert (e.name, e.account) == ("staging", "000000000000")
    # an explicit argument wins over NE_ENV
    assert env.resolve("prod").name == "prod"


@pytest.mark.parametrize(
    "accessor", ["bucket", "stack", "topic", "topic_arn", "instance", "ssm_prefix", "s3_uri", "schedule_et"]
)
def test_unknown_role_raises(accessor):
    e = env.resolve()
    with pytest.raises(env.UnknownRoleError, match="declares no") as raised:
        getattr(e, accessor)("no_such_role")
    assert not any(role in str(raised.value) for role in ("research", "pages", "weekly")), "lists the registry's own roles"


def test_unknown_role_section_raises():
    with pytest.raises(env.UnknownRoleError):
        env.resolve().roles("account")


# ------------------------------------------------------------------- schema


def _mutated(mutate) -> dict:
    doc = registry_document()
    mutate(doc)
    return doc


@pytest.mark.parametrize(
    "mutate, needle",
    [
        (lambda d: d.update(surprise=1), "<key>: extra_forbidden"),
        (lambda d: d["environments"]["prod"].update(colour="blue"), "environments.<key>.<key>: extra_forbidden"),
        (lambda d: d["environments"]["prod"]["state_store"].update(extra="x"), "state_store.<key>: extra_forbidden"),
        (lambda d: d["environments"]["prod"].pop("region"), "region"),
        (lambda d: d["environments"]["prod"]["state_store"].pop("neon_branch"), "neon_branch"),
        (lambda d: d["environments"]["prod"].update(account="12345"), "account"),
        (lambda d: d["environments"]["prod"].update(account=123456789012), "account"),
        (lambda d: d["environments"]["prod"].update(region="US-EAST-1"), "region"),
        (lambda d: d["environments"]["prod"]["buckets"].update(bad="Not_A_Bucket"), "environments.<key>.buckets.<key>: string_pattern_mismatch"),
        (lambda d: d["environments"]["prod"]["buckets"].update({"Bad-Role": "ok-bucket"}), "environments.<key>.buckets.<key>.<key>: string_pattern_mismatch"),
        (lambda d: d["environments"]["prod"]["instances"].update(box="vm-1"), "instances.<key>: string_pattern_mismatch"),
        (lambda d: d["environments"]["prod"]["ssm_prefixes"].update(x="no-slash"), "ssm_prefixes.<key>: string_pattern_mismatch"),
        (lambda d: d["environments"]["prod"]["stores"]["crucible"].update(bucket="nope"), "environments.<key>: unknown_store_bucket"),
        (lambda d: d["environments"]["prod"]["universe"].update(bucket="nope"), "environments.<key>: unknown_universe_bucket"),
        (lambda d: d["environments"]["prod"]["universe"].update(scope="most"), "scope"),
        (lambda d: d["environments"]["prod"]["schedules_et"]["weekly"].update(time_et="7:00"), "time_et"),
        (lambda d: d["environments"]["prod"]["schedules_et"]["weekly"].update(days="SATURDAY"), "days"),
        (lambda d: d["environments"]["prod"].update(llm_cap_usd=-1), "llm_cap_usd"),
        (lambda d: d["environments"]["prod"].update(llm_cap_usd=float("nan")), "llm_cap_usd: finite_number"),
        (lambda d: d["environments"]["prod"].pop("alert_routing"), "alert_routing"),
        (lambda d: d["environments"]["prod"].update(alert_routing="telegram"), "alert_routing"),
        (lambda d: d["environments"]["prod"].pop("trader"), "trader"),
        (lambda d: d["environments"]["prod"]["trader"].pop("routing_allowed"), "routing_allowed"),
        (lambda d: d["environments"]["prod"]["trader"].update(routing_allowed=["IB-Paper"]), "routing_allowed.<key>: string_pattern_mismatch"),
        (lambda d: d["environments"]["prod"]["trader"].update(routing_allowed=["ib_paper", "ib_paper"]), "trader: repeated_route"),
        (lambda d: d["environments"]["prod"]["trader"].update(routing_allowed="ib_paper"), "routing_allowed"),
        (lambda d: d["environments"]["prod"]["trader"].update(extra="x"), "trader.<key>: extra_forbidden"),
        (lambda d: d.update(default="qa"), "unknown_default_environment"),
        (lambda d: d.update(schema_version=2), "unsupported_schema_version"),
        (lambda d: d.update(environments={}), "environments"),
        (lambda d: d["environments"].update({"Prod": d["environments"]["prod"]}), "environments.<key>.<key>: string_pattern_mismatch"),
    ],
)
def test_schema_rejects(mutate, needle, tmp_path):
    path = _write(tmp_path, _mutated(mutate))
    with pytest.raises(env.RegistrySchemaError, match=re.escape(needle)):
        env.load_registry(path)


def test_non_mapping_registry_is_rejected(tmp_path):
    p = tmp_path / "r.yaml"
    p.write_text("- just\n- a list\n")
    with pytest.raises(env.RegistrySchemaError, match="mapping"):
        env.load_registry(p)


def test_invalid_yaml_and_missing_file_raise(tmp_path):
    p = tmp_path / "r.yaml"
    p.write_text("a: [unclosed\n")
    with pytest.raises(env.EnvRegistryError, match="ParserError at line"):
        env.load_registry(p)
    with pytest.raises(env.EnvRegistryError, match="cannot read"):
        env.load_registry(tmp_path / "missing.yaml")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update({"secret-key": 1}),
        lambda d: d.update(default="secret"),
        lambda d: d["environments"].update({"Secret": d["environments"]["prod"]}),
        lambda d: d["environments"].update({"secret-env": {}}),
        lambda d: d["environments"]["prod"].update(account="secret"),
        lambda d: d["environments"]["prod"].update(alert_routing="secret"),
        lambda d: d["environments"]["prod"]["buckets"].update(research="Secret_Bucket"),
        lambda d: d["environments"]["prod"]["buckets"].update({"Secret-Role": "ok-bucket"}),
        lambda d: d["environments"]["prod"]["buckets"].update({"secret-role": 1}),
        lambda d: d["environments"]["prod"]["buckets"].update({"secret_role": 1}),
        lambda d: d["environments"]["prod"]["buckets"].update({"secret_role": "Bad"}),
        lambda d: d["environments"]["prod"]["stores"].update(secret={"bucket": "nope", "prefix": ""}),
        lambda d: d["environments"]["prod"]["stores"]["crucible"].update(bucket="secret"),
        lambda d: d["environments"]["prod"]["universe"].update(bucket="secret"),
        lambda d: d["environments"]["prod"]["trader"].update(routing_allowed=["Secret"]),
        lambda d: d["environments"]["prod"]["trader"].update(routing_allowed=["secret", "secret"]),
    ],
)
def test_a_rejected_registry_never_prints_its_values(mutate, tmp_path):
    """The registry is private and these messages reach CI logs."""
    with pytest.raises(env.RegistrySchemaError) as raised:
        env.load_registry(_write(tmp_path, _mutated(mutate)))
    assert "secret" not in str(raised.value).lower()
    assert raised.value.__suppress_context__, "a traceback would print pydantic's own message, values included"


def test_an_account_id_used_as_a_key_is_not_printed(tmp_path):
    doc = registry_document()
    doc["environments"]["prod"]["buckets"][987654321098] = "example-bucket"
    doc["environments"]["987654321098"] = {}
    with pytest.raises(env.RegistrySchemaError, match="environments.<key>") as raised:
        env.load_registry(_write(tmp_path, doc))
    assert "987654321098" not in str(raised.value)


@pytest.mark.parametrize(
    "content",
    [b"account: secret-account: x\n", b"secret: 1\nsecret: 2\n", b"secret: \xff\n", b"secret: 2026-02-31\n"],
)
def test_a_registry_that_cannot_be_parsed_never_prints_its_text(content, tmp_path):
    broken = tmp_path / "broken.yaml"
    broken.write_bytes(content)
    with pytest.raises(env.EnvRegistryError, match="cannot read") as raised:
        env.load_registry(broken)
    assert "secret" not in str(raised.value)


def test_registry_override_path_must_exist(monkeypatch, tmp_path):
    monkeypatch.setenv(env.REGISTRY_VAR, str(tmp_path / "missing.yaml"))
    with pytest.raises(env.EnvRegistryError):
        env.resolve()


# --------------------------------------------------------------- isolation


def _isolated() -> dict:
    """A production environment and one that is isolated from it."""
    doc = registry_document()
    prod, staging = doc["environments"]["prod"], doc["environments"]["staging"]
    data = {"bucket": "research", "prefix": "library"}
    prod["stores"]["library"] = dict(data)
    prod["stacks"]["orchestration"] = "example-orchestration"
    prod["schedules_et"]["session"] = {"days": "MON-FRI", "time_et": "09:30"}
    staging["stores"]["library"] = dict(data)
    staging["buckets"]["crucible"] = "example-crucible-staging"
    staging["state_store"]["neon_branch"] = "staging"
    staging["topics"]["pages"] = staging["topics"]["pages_muted"]
    staging["llm_cap_usd"] = 0.5
    staging["schedules_et"] = {
        "weekly": {"days": "SAT", "time_et": "15:00"},
        "session": {"days": "MON-FRI", "time_et": "09:30"},
    }
    return doc


_ISOLATION = {
    "default_routes": ["ib_paper"],
    "default_only": ["stacks.orchestration", "instances.dashboard"],
    "shared_stores": ["library"],
    "same_time": ["session"],
}


def test_an_isolated_environment_passes(tmp_path):
    assert env.isolation_errors(_write(tmp_path, _isolated()), **_ISOLATION) == []


def test_an_isolated_environment_resolves_its_own_resources_and_no_production_only_one(tmp_path):
    path = _write(tmp_path, _isolated())
    prod, staging = env.resolve("prod", registry=path), env.resolve("staging", registry=path)
    assert staging.topic_arn("pages") == f"arn:aws:sns:{staging.region}:{staging.account}:example-pages-muted"
    assert staging.s3_uri("crucible").startswith("s3://example-crucible-staging/")
    assert (staging.s3_uri("library"), staging.universe_uri) == (prod.s3_uri("library"), prod.universe_uri)
    for accessor, role in ((staging.stack, "orchestration"), (staging.instance, "dashboard")):
        with pytest.raises(env.UnknownRoleError):
            accessor(role)


@pytest.mark.parametrize("name", ["prod", "staging"])
def test_no_role_can_go_from_one_environment_unnoticed(name, tmp_path):
    """Deleting staging's pages role, or its copy of a shared store, once left the check green."""
    sections = ("buckets", "stores", "stacks", "topics", "instances", "ssm_prefixes", "schedules_et")
    removals = [(section, role) for section in sections for role in _isolated()["environments"][name][section]]
    assert len(removals) >= 9
    for section, role in removals:
        doc = _isolated()
        del doc["environments"][name][section][role]
        try:
            errors = env.isolation_errors(_write(tmp_path, doc), **_ISOLATION)
        except env.RegistrySchemaError:
            continue  # another entry of the same environment still names it
        assert errors, f"{name} lost {section}.{role}"


@pytest.mark.parametrize(
    "mutate, needle",
    [
        (lambda p, s: s.update(account=p["account"]), "account is the default"),
        (lambda p, s: s.update(region="eu-west-1"), "region differs"),
        (lambda p, s: s["trader"].update(routing_allowed=["ib_paper"]), "only the default environment routes"),
        (lambda p, s: p["trader"].update(routing_allowed=["ib_paper", "ib_live"]), "is not exactly the expected ['ib_paper']"),
        (lambda p, s: s.update(alert_routing="page"), "alert_routing must be digest"),
        (lambda p, s: s["topics"].update(pages=p["topics"]["pages"]), "topics.pages is not the muted topic"),
        (lambda p, s: s["topics"].pop("pages_muted"), "pages_muted must end in -muted"),
        (lambda p, s: s["topics"].update(pages="loud", pages_muted="loud"), "must end in -muted"),
        (lambda p, s: s.update(instances=dict(p["instances"])), "instances must be empty"),
        (lambda p, s: s.update(llm_cap_usd=5.0), "llm_cap_usd"),
        (lambda p, s: s.update(llm_cap_usd=0.0), "llm_cap_usd"),
        (lambda p, s: s["state_store"].update(neon_branch="main"), "state_store"),
        (lambda p, s: s["buckets"].update(crucible=p["buckets"]["crucible"]), "buckets.crucible is prod's buckets.crucible"),
        (lambda p, s: s["buckets"].update(research="example-copy"), "universe must be the one"),
        (lambda p, s: s["universe"].update(scope="subset"), "universe must be the one"),
        (lambda p, s: s["stores"]["library"].update(bucket="crucible"), "stores.library must be exactly"),
        (lambda p, s: s["stores"]["library"].update(prefix="scratch"), "stores.library must be exactly"),
        (lambda p, s: s["stores"]["crucible"].update(bucket="research"), "stores.crucible is in a bucket of prod"),
        (lambda p, s: s["stacks"].update(orchestration="example-orchestration"), "belongs to prod only"),
        (lambda p, s: p["stacks"].pop("orchestration"), "stacks.orchestration is named as an exception but not declared"),
        # The same physical resource under another role, in either environment.
        (lambda p, s: (p["stores"]["crucible"].update(bucket="research"), s["stores"]["crucible"].update(bucket="research")),
         "stores.crucible is in a bucket of prod"),
        (lambda p, s: p["buckets"].update(logs="example-research"), "buckets.research is prod's buckets.logs"),
        (lambda p, s: s["buckets"].update(crucible="example-research"), "buckets.crucible is prod's buckets.research"),
        (lambda p, s: p["topics"].update(pages="example-pages-muted"), "be no other topic of prod"),
        (lambda p, s: (p["stacks"].update(crucible="example-orchestration"), s["stacks"].update(crucible="example-orchestration")),
         "stacks.crucible is stacks.orchestration, which belongs to prod only"),
        (lambda p, s: p["stores"].pop("library"), "stores.library is named as an exception but not declared"),
        (lambda p, s: p["schedules_et"].pop("session"), "schedules_et.session is named as an exception"),
        (lambda p, s: s["stacks"].update(extra="example-extra"), "stacks.extra has no counterpart"),
        (lambda p, s: s["stacks"].update(crucible="example-other"), "is not the stack prod runs"),
        (lambda p, s: s["schedules_et"]["weekly"].update(time_et="07:00"), "weekly starts at the same time"),
        (lambda p, s: s["schedules_et"]["session"].update(time_et="10:00"), "session is named as an exception but starts at another time"),
        (lambda p, s: s["topics"].pop("pages"), "topics.pages is missing"),
        (lambda p, s: s["stores"].pop("library"), "stores.library must be exactly"),
        (lambda p, s: p["stacks"].update(extra="example-extra"), "stacks.extra is missing"),
        (lambda p, s: p["instances"].pop("dashboard"), "instances.dashboard is named as an exception but not declared"),
    ],
)
def test_each_lost_isolation_is_reported(mutate, needle, tmp_path):
    doc = _isolated()
    mutate(doc["environments"]["prod"], doc["environments"]["staging"])
    assert any(needle in error for error in env.isolation_errors(_write(tmp_path, doc), **_ISOLATION))


def test_a_registry_that_lost_its_isolated_environment_does_not_pass(tmp_path):
    doc = _isolated()
    doc["environments"].pop("staging")
    assert env.isolation_errors(_write(tmp_path, doc), **_ISOLATION) == ["no environment besides the default 'prod' is declared"]


# ----------------------------------------------------------------------- CLI


def _cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "nousergon_lib.env", *args], capture_output=True, text=True, check=False
    )


def test_cli_check_exits_nonzero_when_isolation_is_lost(tmp_path):
    flags = ["--default-route", "ib_paper", "--default-only", "stacks.orchestration"]
    flags += ["--default-only", "instances.dashboard", "--shared-store", "library", "--same-time", "session"]
    path = _write(tmp_path, _isolated())
    assert _cli("check", "--registry", str(path), *flags).returncode == 0
    without_exception = _cli("check", "--registry", str(path), *flags[:-2])
    assert without_exception.returncode == 1 and "schedules_et.session" in without_exception.stderr
    assert _cli("check", "--registry", str(tmp_path / "missing.yaml")).returncode == 2
    unlimited = _isolated()
    unlimited["environments"]["prod"]["llm_cap_usd"] = float("inf")
    refused = _cli("check", "--registry", str(_write(tmp_path, unlimited)), *flags)
    assert refused.returncode == 2 and "llm_cap_usd: finite_number" in refused.stderr, "an infinite cap is no cap"


def test_cli_check_and_show(tmp_path):
    good = _write(tmp_path, registry_document())
    assert _cli("check", "--registry", str(good)).returncode == 1, "the fixture's environments share buckets"
    shown = _cli("show")
    assert shown.returncode == 0 and '"name": "prod"' in shown.stdout
    assert _cli("show", "nope").returncode == 2
