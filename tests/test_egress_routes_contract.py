"""The published route list is fetched from main by address, so a bad edit would reach its readers at once."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

jsonschema = pytest.importorskip("jsonschema")

EGRESS = Path(__file__).resolve().parents[1] / "src" / "nousergon_lib" / "egress"


def _routes() -> dict:
    return json.loads((EGRESS / "routes.v1.json").read_text(encoding="utf-8"))


def _rows(table: str) -> list[dict]:
    return _routes()["tables"][table]["routes"]


def _by_host(table: str) -> dict[str, dict]:
    return {row["upstream_host"]: row for row in _rows(table)}


def test_a_malformed_route_list_is_refused():
    schema = json.loads((EGRESS / "routes.schema.v1.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    jsonschema.validate(instance=_routes(), schema=schema)
    assert _routes()["schema_version"] == 1


def test_the_two_deployments_are_not_the_same_table():
    assert set(_routes()["tables"]) == {"box", "laptop"}
    box, laptop = _by_host("box"), _by_host("laptop")
    assert set(box) - set(laptop) == {"api.deepinfra.com", "api.openai.com"}
    assert box["api.anthropic.com"]["auth_mode"] == "keyed"
    assert laptop["api.anthropic.com"]["auth_mode"] == "passthrough"


def test_the_route_list_carries_no_credential_material():
    """The producer holds key names and paths; this fails if it stops leaving them out."""
    raw = json.dumps(_routes())
    for forbidden in ("_API_KEY", "api_key", "SSM", "/nous-ergon/", "/symposion/", "/alpha-engine/"):
        assert forbidden not in raw, f"published route contract leaks {forbidden!r}"
    for table in ("box", "laptop"):
        for row in _rows(table):
            assert set(row) - {"conditional"} == {"upstream_host", "auth_mode", "path_prefix"}


def test_only_the_box_startup_routes_are_marked_conditional():
    conditional = [
        (table, row["upstream_host"], row["conditional"])
        for table in ("box", "laptop")
        for row in _rows(table)
        if "conditional" in row
    ]
    assert sorted(conditional) == [
        ("box", "api.anthropic.com", True),
        ("box", "api.deepinfra.com", True),
        ("box", "api.openai.com", True),
    ]
