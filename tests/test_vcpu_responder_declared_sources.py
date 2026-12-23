"""Tests for nousergon_lib.vcpu_responder.declared_sources.

Ported from the ops Lambda's declared-sources cases. The ops tests read the
live declaring files; here an invented tree of the same shapes stands in, and
the deploy workflow runs the CLI against the real files. Each test names the
production failure it prevents.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nousergon_lib.vcpu_responder import declared_sources as ds

TRADING_BOX = "i-0123456789abcdef0"
DASHBOARD_BOX = "i-0fedcba9876543210"


def _write(path: Path, doc: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _policy(*types: str, key: str = "ec2:InstanceType") -> dict[str, object]:
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": "ec2:RunInstances",
                "Resource": "*",
                "Condition": {"StringEquals": {key: list(types)}},
            },
        ],
    }


@pytest.fixture
def tree(tmp_path: Path) -> dict[str, Path]:
    allowlist = _write(tmp_path / "iam" / "launch-types.json", {"instance_types": ["t3.medium", "c5.large"]})
    lambdas = tmp_path / "data" / "lambdas"
    for n in range(10):
        _write(lambdas / f"job{n}-dispatcher" / "iam-policy.json", _policy(f"m5.{n + 1}xlarge"))
    _write(lambdas / "unconstrained-dispatcher" / "iam-policy.json", {"Statement": {"Effect": "Allow"}})
    _write(lambdas / "other-lambda" / "iam-policy.json", _policy("x2gd.16xlarge"))
    (lambdas / "readme-dispatcher").mkdir()
    boxes = _write(
        tmp_path / "gov" / "box-targets.json",
        {"targets": [{"name": "trading", "instance_id": TRADING_BOX}, {"name": "x", "instance_id": None}]},
    )
    console = _write(tmp_path / "gov" / "console-target.json", {"target": {"instance_id": DASHBOARD_BOX}})
    return {"allowlist": allowlist, "lambdas": lambdas, "boxes": boxes, "console": console}


def _types(tree: dict[str, Path], min_policies: int = 10) -> tuple[list[str], dict[str, list[str]]]:
    return ds.instance_type_allowlist(
        [tree["allowlist"]], [tree["lambdas"]], policy_suffix="-dispatcher", min_policies=min_policies
    )


def test_the_declared_sources_protect_both_long_lived_boxes(tree: dict[str, Path]) -> None:
    ids, provenance = ds.protected_instance_ids([tree["boxes"], tree["console"]])
    assert ids == sorted([TRADING_BOX, DASHBOARD_BOX])
    assert provenance == {"box-targets.json": [TRADING_BOX], "console-target.json": [DASHBOARD_BOX]}


def test_the_allowlist_union_is_assembled_not_empty(tree: dict[str, Path]) -> None:
    types, provenance = _types(tree)
    assert len(types) == 12
    assert "x2gd.16xlarge" not in types, "a non-matching subdirectory leaked into the union"
    assert provenance["launch-types.json"] == ["c5.large", "t3.medium"]
    assert sum(1 for k in provenance if k.startswith(str(tree["lambdas"]))) == 11
    # A dispatcher with no type condition is RECORDED, so a condition that
    # disappears shows in the provenance rather than just shrinking the union.
    assert provenance[str(tree["lambdas"] / "unconstrained-dispatcher")] == []


def test_two_policy_dirs_with_the_same_base_name_do_not_collide(tmp_path: Path) -> None:
    # Keyed on base name, the second directory's policy would overwrite the
    # first's and silently drop its types from the union.
    allow = _write(tmp_path / "a.json", {"instance_types": ["c5.large"]})
    one = tmp_path / "repo-a" / "lambdas"
    two = tmp_path / "repo-b" / "lambdas"
    _write(one / "x-dispatcher" / "iam-policy.json", _policy("m5.large"))
    _write(two / "x-dispatcher" / "iam-policy.json", _policy("r5.large"))
    types, provenance = ds.instance_type_allowlist([allow], [one, two], min_policies=2)
    assert types == ["c5.large", "m5.large", "r5.large"]
    assert len(provenance) == 3


def test_a_missing_declared_source_raises_rather_than_narrowing(tree: dict[str, Path], tmp_path: Path) -> None:
    with pytest.raises(ds.SourceUnreadable, match="nope.json is absent"):
        ds.instance_type_allowlist([tmp_path / "nope.json"])
    with pytest.raises(ds.SourceUnreadable, match="no --allowlist"):
        ds.instance_type_allowlist([])


def test_an_empty_allowlist_file_raises(tmp_path: Path) -> None:
    for doc in ({"instance_types": []}, {"other": 1}, ["c5.large"]):
        with pytest.raises(ds.SourceUnreadable, match="declares no `instance_types`"):
            ds.instance_type_allowlist([_write(tmp_path / "a.json", doc)])


def test_a_short_dispatcher_read_raises(tree: dict[str, Path]) -> None:
    with pytest.raises(ds.SourceUnreadable, match="the floor is 20"):
        _types(tree, min_policies=20)
    with pytest.raises(ds.SourceUnreadable, match="the floor is 1"):
        ds.instance_type_allowlist([tree["allowlist"]], [tree["lambdas"]], policy_suffix="-nothing")
    with pytest.raises(ds.SourceUnreadable, match="not a directory"):
        ds.instance_type_allowlist([tree["allowlist"]], [tree["lambdas"] / "absent"])


def test_an_unparseable_policy_raises_without_echoing_its_content(tree: dict[str, Path]) -> None:
    (tree["lambdas"] / "job0-dispatcher" / "iam-policy.json").write_text("{secretish", encoding="utf-8")
    with pytest.raises(ds.SourceUnreadable) as e:
        _types(tree)
    assert "JSONDecodeError" in str(e.value) and "secretish" not in str(e.value)


def test_a_value_that_is_not_an_instance_type_raises(tree: dict[str, Path]) -> None:
    _write(tree["lambdas"] / "job0-dispatcher" / "iam-policy.json", _policy("m5.*"))
    with pytest.raises(ds.SourceUnreadable, match="not EC2 instance types"):
        _types(tree)


def test_instance_type_conditions_are_read_case_insensitively() -> None:
    assert ds.types_from_policy(_policy("c5.large", key="ec2:instancetype")) == {"c5.large"}
    scalar = {"Statement": [{"Condition": {"StringEquals": {"EC2:InstanceType": "m5.large"}}}]}
    assert ds.types_from_policy(scalar) == {"m5.large"}
    for junk in ([], {"Statement": "x"}, {"Statement": [1, {"Condition": 2}, {"Condition": {"A": 3}}]}):
        assert ds.types_from_policy(junk) == set()


def test_a_protected_source_with_no_ids_raises(tmp_path: Path) -> None:
    with pytest.raises(ds.SourceUnreadable, match="declares no `instance_id`"):
        ds.protected_instance_ids([_write(tmp_path / "moved.json", {"targets": []})])
    with pytest.raises(ds.SourceUnreadable, match="no --protected"):
        ds.protected_instance_ids([])
    with pytest.raises(ds.SourceUnreadable, match="is absent"):
        ds.protected_instance_ids([tmp_path / "absent.json"])


def test_a_malformed_protected_id_raises(tmp_path: Path) -> None:
    with pytest.raises(ds.SourceUnreadable, match="not EC2 instance ids"):
        ds.protected_instance_ids([_write(tmp_path / "bad.json", {"instance_id": "box-1"})])


# ── the CLI the deploy runs ─────────────────────────────────────────────────


def _cli_args(tree: dict[str, Path]) -> list[str]:
    return [
        "--allowlist",
        str(tree["allowlist"]),
        "--policies-dir",
        str(tree["lambdas"]),
        "--policy-suffix=-dispatcher",
        "--min-policies",
        "10",
        "--protected",
        str(tree["boxes"]),
        "--protected",
        str(tree["console"]),
    ]


def test_cli_prints_comma_joined_lists_the_responder_reads(
    tree: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    from nousergon_lib.vcpu_responder.responder import Config

    assert ds.main(["types", *_cli_args(tree)]) == 0
    types = capsys.readouterr().out.strip()
    assert ds.main(["protected", *_cli_args(tree)]) == 0
    protected = capsys.readouterr().out.strip()
    cfg = Config.from_env({"DECLARED_INSTANCE_TYPES": types, "PROTECTED_INSTANCE_IDS": protected})
    assert cfg.allowed_types == frozenset(_types(tree)[0])
    assert cfg.protected_ids == frozenset({TRADING_BOX, DASHBOARD_BOX})


def test_cli_report_carries_provenance(tree: dict[str, Path], capsys: pytest.CaptureFixture[str]) -> None:
    assert ds.main(["report", *_cli_args(tree)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert set(report) == {
        "instance_types",
        "instance_types_provenance",
        "protected_instance_ids",
        "protected_instance_ids_provenance",
    }


def test_cli_fails_the_deploy_on_a_broken_source(tree: dict[str, Path], capsys: pytest.CaptureFixture[str]) -> None:
    assert ds.main(["types", *_cli_args(tree), "--min-policies", "99"]) == 1
    assert capsys.readouterr().err.startswith("ERROR: read only 11 policy document(s)")
    assert ds.main(["protected"]) == 1


def test_cli_requires_a_floor_with_a_policies_dir(tree: dict[str, Path], capsys: pytest.CaptureFixture[str]) -> None:
    # Without a floor, a checkout that lost most of its policies reads as a
    # smaller fleet instead of a broken source.
    with pytest.raises(SystemExit) as e:
        ds.main(["types", "--allowlist", str(tree["allowlist"]), "--policies-dir", str(tree["lambdas"])])
    assert e.value.code == 2
    assert "--min-policies is required" in capsys.readouterr().err
