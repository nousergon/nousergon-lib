"""An OIDC role assumption without ``id-token: write`` fails late and looks like
an IAM problem; these fixtures pin each shape the guard must catch or allow."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from nousergon_lib import workflow_oidc_permissions as cop

_PINNED = "aws-actions/configure-aws-credentials@" + "a" * 40


def _write(tmp_path: Path, body: str, name: str = "wf.yml") -> Path:
    p = tmp_path / name
    p.write_text(textwrap.dedent(body))
    return p


def _job(
    permissions: dict[str, str] | None = None,
    uses: str = _PINNED,
    top: dict[str, str] | str | None = None,
) -> str:
    """A one-job workflow as YAML text (JSON is YAML; key order is kept)."""
    job: dict[str, object] = {"runs-on": "ubuntu-latest"}
    if permissions is not None:
        job["permissions"] = permissions
    job["steps"] = [{"uses": uses}]
    doc = {"name": "sweep", "permissions": top or {"contents": "read"}, "jobs": {"sweep": job}}
    return json.dumps(doc, indent=2)


def test_a_missing_id_token_grant_is_flagged(tmp_path: Path) -> None:
    problems = cop.check_workflow(_write(tmp_path, _job()))
    assert len(problems) == 1
    assert "id-token: write" in problems[0]


def test_a_job_level_block_replaces_a_workflow_level_grant(tmp_path: Path) -> None:
    """A guard that reads only the top level passes this, and the job fails live."""
    body = _job(permissions={"contents": "read"}, top={"contents": "read", "id-token": "write"})
    problems = cop.check_workflow(_write(tmp_path, body))
    assert len(problems) == 1
    assert "job-level" in problems[0]


@pytest.mark.parametrize(
    ("top", "job"),
    [
        ({"contents": "read", "id-token": "write"}, None),
        ({"contents": "read"}, {"contents": "read", "id-token": "write"}),
    ],
    ids=["workflow-level", "job-level"],
)
def test_a_grant_at_either_level_is_accepted(tmp_path: Path, top: dict[str, str], job: dict[str, str] | None) -> None:
    assert cop.check_workflow(_write(tmp_path, _job(permissions=job, top=top))) == []


@pytest.mark.parametrize(("perms", "ok"), [("write-all", True), ("read-all", False)])
def test_only_write_all_grants_id_token_as_a_string(tmp_path: Path, perms: str, ok: bool) -> None:
    body = _job(top=perms)
    assert (cop.check_workflow(_write(tmp_path, body)) == []) is ok


def test_a_workflow_without_the_action_is_not_flagged(tmp_path: Path) -> None:
    body = _job(uses="actions/checkout@v7")
    assert cop.check_workflow(_write(tmp_path, body)) == []


def test_a_tag_pinned_action_is_still_matched(tmp_path: Path) -> None:
    """Matching is on the pre-``@`` path, so neither a SHA nor a tag pin hides it."""
    body = _job(uses="aws-actions/configure-aws-credentials@v4")
    assert cop.check_workflow(_write(tmp_path, body)) != []


def test_an_inline_exemption_is_honoured(tmp_path: Path) -> None:
    body = f"""
        name: sweep
        permissions:
          contents: read
        jobs:
          sweep:
            runs-on: ubuntu-latest
            steps:
              - uses: {_PINNED}  # oidc-permissions: exempt -- static keys from secrets
    """
    assert cop.check_workflow(_write(tmp_path, body)) == []


def test_unparseable_yaml_is_a_violation_not_a_pass(tmp_path: Path) -> None:
    p = tmp_path / "wf.yml"
    p.write_text("name: [unclosed\n  - broken: :\n")
    assert cop.check_workflow(p) != []


def test_main_exits_nonzero_on_a_violation_and_names_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, _job(), name="bad.yml")
    _write(tmp_path, _job(top={"id-token": "write"}), name="good.yml")
    assert cop.main(["--dir", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "::error::bad.yml" in out
    assert "good.yml" not in out


def test_main_changed_limits_the_check_to_the_named_files(tmp_path: Path) -> None:
    _write(tmp_path, _job(), name="bad.yml")
    _write(tmp_path, _job(top={"id-token": "write"}), name="good.yml")
    assert cop.main(["--dir", str(tmp_path), "--changed", "sub/good.yml"]) == 0
