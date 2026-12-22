"""Failure prevented: a deployment's private configuration ships as a data file in this public package.

The environment registry and the transparency inventory both reached PyPI that way. ``DATA_FILES`` is
a closed list: a new data file fails until someone adds it with the reason it holds no deployment
setting. The list does not read the files; the operator searches releases for private values.
"""

from pathlib import Path

import nousergon_lib

PACKAGE = Path(nousergon_lib.__file__).resolve().parent

_SCHEMA = "a JSON Schema: field names and types of a record, not a record"
_SQL = "table and index definitions"
DATA_FILES = {
    "contracts/apply_audit.schema.json": _SCHEMA,
    "contracts/arena_cycle.schema.json": _SCHEMA,
    "contracts/attractiveness_eval.schema.json": _SCHEMA,
    "contracts/data_run_manifest.schema.json": _SCHEMA,
    "contracts/experiment.schema.json": _SCHEMA,
    "contracts/experiment_record.schema.json": _SCHEMA,
    "contracts/outcome_record.schema.json": _SCHEMA,
    "contracts/predictions.schema.json": _SCHEMA,
    "contracts/producer_champion_audit.schema.json": _SCHEMA,
    "contracts/report_card.schema.json": _SCHEMA,
    "contracts/research_intel.schema.json": _SCHEMA,
    "contracts/signals.schema.json": _SCHEMA,
    "cost_gate/data/README.md": "says how the files beside it are generated",
    "cost_gate/data/aws_iam_prefixes.txt": "AWS's own list of service prefixes",
    "cost_gate/data/budget_prefixes.yaml": "provider service names; test_cost_gate_no_leak.py closes its keys",
    "cost_gate/data/resource_map.yaml": "CloudFormation type names; test_cost_gate_no_leak.py closes its keys",
    "egress/gitleaks-custom.toml": "credential shapes",
    "egress/gitleaks-egress.toml": "credential shapes",
    "egress/routes.schema.v1.json": _SCHEMA,
    "egress/routes.v1.json": "public API hosts of model providers",
    "gates/schemas/phase_ladder.v1.json": _SCHEMA,
    "principles/config.yaml": "rule settings for any repository",
    "principles/rules.semgrep.yaml": "source patterns for any repository",
    "rag/migrations/0001_content_tsv.sql": _SQL,
    "rag/migrations/0002_news_external_id.sql": _SQL,
    "rag/schema.sql": _SQL,
    "review-rubric.md": "the review rubric, written for any repository",
}


def test_the_package_ships_only_the_data_files_on_the_closed_list() -> None:
    shipped = {
        path.relative_to(PACKAGE).as_posix()
        for path in PACKAGE.rglob("*")
        if path.is_file() and path.suffix not in {".py", ".pyi"} and path.name != "py.typed" and "__pycache__" not in path.parts
    }
    assert shipped == DATA_FILES.keys(), (
        "a packaged data file is published to everyone: list a new one in DATA_FILES with the reason it holds no "
        "deployment setting, or let the caller supply it; remove a deleted one"
    )
