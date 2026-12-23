"""Contract tests for the published LLM egress-proxy route table.

At birth, per the M0 contract discipline: a cross-repo artifact gets a versioned
schema and a producer/consumer contract test in the same change that creates it.

The producer-side half lives in the private producer repo
(``claude-code-config/llm-routing/test_published_egress_routes.py``, which
re-derives this file from the proxy launchers and fails on divergence). The
consumer-side half lives in ``alpha-engine-config/scripts/test_egress_proxy_routes.py``.
This module owns the artifact's own invariants: it validates, it says what
version it is, and it carries nothing it must not carry.

alpha-engine-config-I8337.
"""

from __future__ import annotations

import json

import pytest

from nousergon_lib.egress import routes

jsonschema = pytest.importorskip("jsonschema")


def test_the_published_contract_validates_against_its_own_schema():
    jsonschema.validate(instance=routes.load_contract(), schema=routes.load_schema())


def test_schema_is_itself_a_valid_json_schema():
    schema = routes.load_schema()
    jsonschema.Draft202012Validator.check_schema(schema)


def test_version_is_declared_and_matches_the_reader():
    assert routes.load_contract()["schema_version"] == routes.SCHEMA_VERSION


def test_an_unknown_version_raises_rather_than_being_read_partially(monkeypatch):
    doc = routes.load_contract()
    doc["schema_version"] = 99
    monkeypatch.setattr(routes, "_read", lambda _n: doc)
    with pytest.raises(routes.UnsupportedContractVersion):
        routes.load_contract()


def test_both_deployments_are_published_and_are_not_the_same_table():
    contract = routes.load_contract()
    assert set(contract["tables"]) == {"box", "laptop"}
    assert routes.box_upstream_hosts() - routes.laptop_upstream_hosts() == {"api.deepinfra.com", "api.openai.com"}
    box = {row["upstream_host"]: row for row in routes.table("box")}
    laptop = {row["upstream_host"]: row for row in routes.table("laptop")}
    assert box["api.anthropic.com"]["auth_mode"] == "keyed"
    assert laptop["api.anthropic.com"]["auth_mode"] == "passthrough"


def test_an_unknown_table_raises_rather_than_reading_as_empty():
    with pytest.raises(KeyError, match="published tables"):
        routes.table("nope")


def test_hosts_are_returned_as_a_set_of_names():
    box = routes.box_upstream_hosts()
    assert box, "an empty table would make every consumer check pass vacuously"
    assert all(isinstance(h, str) and h for h in box)
    assert box == {r["upstream_host"] for r in routes.table("box")}


def test_the_contract_carries_no_credential_material():
    """Rule 1 and rule 2 of repository-tiering-policy, asserted rather than assumed.

    This artifact is PUBLIC and is regenerated from a private launcher that does
    hold key-environment names, an SSM path map and a listen port. The generator
    projects those away; this is what fails if a future generator change stops
    projecting them away.
    """
    raw = json.dumps(routes.load_contract())
    for forbidden in ("_API_KEY", "api_key", "SSM", "/nous-ergon/", "/symposion/", "/alpha-engine/"):
        assert forbidden not in raw, f"published route contract leaks {forbidden!r}"
    for record in routes.table("box") + routes.table("laptop"):
        assert set(record) - {"conditional"} == {"upstream_host", "auth_mode", "path_prefix"}


def test_only_the_box_startup_routes_are_marked_conditional() -> None:
    conditional = {
        (table, row["upstream_host"])
        for table in ("box", "laptop")
        for row in routes.table(table)
        if "conditional" in row
    }
    assert conditional == {("box", "api.anthropic.com"), ("box", "api.deepinfra.com"), ("box", "api.openai.com")}
    for row in routes.table("box"):
        if ("box", row["upstream_host"]) in conditional:
            assert row["conditional"] is True
