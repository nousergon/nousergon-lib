"""Execute the reusable workflow's script with local API and Git stubs.

Regression coverage for I11431: branch-name coincidence must not create a
dependency; declared pairs must wait for an actual merge, including in queues.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "config-counterpart-guard.yml"
BASH = shutil.which("bash")
JQ = shutil.which("jq")
pytestmark = pytest.mark.skipif(BASH is None or JQ is None, reason="needs bash and jq")
REPO = "nousergon/crucible-research"
QUEUE_REF = "refs/heads/gh-readonly-queue/main/pr-42-0123456789abcdef0123456789abcdef01234567"
TRAILER = "Lockstep-with: nousergon/alpha-engine-config#1592"

GH_STUB = """#!/usr/bin/env bash
echo "$*" >> "$STUB_LOG_DIR/gh.calls"
case "$2" in
  repos/nousergon/alpha-engine-config/pulls/1592)
    [ "$GH_TOKEN" = "config-token" ] || exit 99
    [ "$STUB_CONFIG_RC" = 0 ] || exit "$STUB_CONFIG_RC"
    printf '%s\\n' "$STUB_CONFIG_JSON"
    ;;
  repos/nousergon/crucible-research/pulls/*)
    [ "$GH_TOKEN" = "caller-token" ] || exit 99
    [ "$STUB_PR_RC" = 0 ] || exit "$STUB_PR_RC"
    printf '%s\\n' "$STUB_PR_JSON"
    ;;
  *) exit 98 ;;
esac
"""

# A same-named config branch always exists. Any use of the old heuristic
# records a call, and would return success from git ls-remote.
GIT_STUB = """#!/usr/bin/env bash
echo "$*" >> "$STUB_LOG_DIR/git.calls"
exit 0
"""


def _wf() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _step() -> dict:
    runs = [step for step in _wf()["jobs"]["check"]["steps"] if "run" in step]
    assert len(runs) == 1
    return runs[0]


def _run(
    tmp_path: Path,
    *,
    event: str = "pull_request",
    body: str | None = "",
    queue_ref: str | None = QUEUE_REF,
    with_config_token: bool = True,
    pr_rc: int = 0,
    config_rc: int = 0,
    pr_json: str | None = None,
    config_json: str = '{"merged": false}',
) -> tuple[subprocess.CompletedProcess, list[str]]:
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, script in (("gh", GH_STUB), ("git", GIT_STUB)):
        path = stubs / name
        path.write_text(script, encoding="utf-8")
        path.chmod(0o755)
    logs = tmp_path / "logs"
    logs.mkdir()
    pr = {"body": body, "head": {"ref": "same-named-branch"}}
    payload = {"pull_request": pr}
    if queue_ref is not None:
        payload["merge_group"] = {"head_ref": queue_ref}
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(payload), encoding="utf-8")
    rendered = {
        "TOKEN": "config-token" if with_config_token else "",
        "EVENT_NAME": event,
        "GH_TOKEN": "caller-token",
        "REPO": REPO,
    }
    assert set(_step()["env"]) == set(rendered)
    env = {
        "PATH": f"{stubs}{os.pathsep}{os.environ.get('PATH', '')}",
        "GITHUB_EVENT_PATH": str(event_path),
        "STUB_LOG_DIR": str(logs),
        "STUB_PR_JSON": json.dumps(pr) if pr_json is None else pr_json,
        "STUB_CONFIG_JSON": config_json,
        "STUB_PR_RC": str(pr_rc),
        "STUB_CONFIG_RC": str(config_rc),
        **rendered,
    }
    proc = subprocess.run(
        [BASH, "--noprofile", "--norc", "-eo", "pipefail", "-c", _step()["run"]],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=env,
    )
    assert not (logs / "git.calls").exists(), "branch names must never determine a dependency"
    calls = logs / "gh.calls"
    return proc, calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []


def test_the_check_context_and_permissions_are_unchanged_for_sha_pinned_callers():
    wf = _wf()
    assert list(wf["jobs"]) == ["check"]
    assert wf["jobs"]["check"]["name"] == "config-counterpart-merged"
    assert "permissions" not in wf
    assert "permissions" not in wf["jobs"]["check"]


@pytest.mark.parametrize("event", ["pull_request", "pull_request_target", "merge_group"])
@pytest.mark.parametrize("body", [None, "", "Independent work; no config dependency."])
@pytest.mark.parametrize("with_config_token", [False, True])
def test_same_named_branch_without_declaration_passes(tmp_path, event, body, with_config_token):
    proc, calls = _run(tmp_path, event=event, body=body, with_config_token=with_config_token)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OK to merge" in proc.stdout
    assert calls == ([f"api repos/{REPO}/pulls/42"] if event == "merge_group" else [])


@pytest.mark.parametrize("event", ["pull_request", "pull_request_target", "merge_group"])
@pytest.mark.parametrize("state,merged", [("open", False), ("closed", False), ("closed", True)])
def test_declared_pair_blocks_until_config_pr_is_merged(tmp_path, event, state, merged):
    proc, calls = _run(
        tmp_path,
        event=event,
        body=f"Summary\n\n{TRAILER}\r\n",
        config_json=json.dumps({"state": state, "merged": merged}),
    )
    assert proc.returncode == (0 if merged else 1), proc.stdout + proc.stderr
    assert ("OK to merge" if merged else "Merge that PR FIRST") in proc.stdout
    expected = [f"api repos/{REPO}/pulls/42"] if event == "merge_group" else []
    assert calls == [*expected, "api repos/nousergon/alpha-engine-config/pulls/1592"]


@pytest.mark.parametrize(
    "body",
    [
        "Lockstep-with:",
        "Lockstep-with nousergon/alpha-engine-config#1592",
        "Lockstep-with: nousergon/wrong-repo#1592",
        "Lockstep-with: nousergon/alpha-engine-config#0",
        "Lockstep-with: nousergon/alpha-engine-config#-1",
        "Lockstep-with: nousergon/alpha-engine-config#abc",
        "Lockstep-with: nousergon/alpha-engine-config#1592 trailing text",
        "lockstep-with: nousergon/alpha-engine-config#1592",
        TRAILER + "\n" + TRAILER,
        TRAILER + "\nLockstep-with: invalid",
        "Lockstep-with: $(touch injected)",
    ],
)
def test_malformed_or_duplicate_declarations_fail_closed(tmp_path, body):
    proc, calls = _run(tmp_path, body=body)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "::error::Invalid Lockstep-with declaration" in proc.stdout
    assert "Use exactly one line" in proc.stdout
    assert calls == []
    assert not (tmp_path / "injected").exists()


def test_declared_pair_without_config_token_fails_closed(tmp_path):
    proc, calls = _run(tmp_path, body=TRAILER, with_config_token=False)
    assert proc.returncode == 1
    assert "ALPHA_ENGINE_CONFIG_TOKEN unavailable" in proc.stdout
    assert calls == []


def test_unresolvable_config_pr_fails_closed(tmp_path):
    proc, calls = _run(tmp_path, body=TRAILER, config_rc=1)
    assert proc.returncode == 1
    assert "Check the PR number and token access" in proc.stdout
    assert calls == ["api repos/nousergon/alpha-engine-config/pulls/1592"]


@pytest.mark.parametrize("response", ["{}", "null", "", "not JSON", '{"merged": null}', '{"merged": "true"}'])
def test_missing_or_invalid_config_merge_state_fails_closed(tmp_path, response):
    proc, _ = _run(tmp_path, body=TRAILER, config_json=response)
    assert proc.returncode == 1
    assert "Invalid merge state" in proc.stdout


def test_merge_group_on_a_base_branch_with_a_slash(tmp_path):
    proc, calls = _run(tmp_path, event="merge_group", queue_ref="refs/heads/gh-readonly-queue/release/v2/pr-7-abcdef0")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert calls == [f"api repos/{REPO}/pulls/7"]


@pytest.mark.parametrize(
    "queue_ref",
    [
        None,
        "",
        "refs/heads/feat-x",
        "refs/heads/gh-readonly-queue/main/pr-abc-0123abc",
        "refs/heads/gh-readonly-queue/main/pr-42-NOTHEX",
    ],
)
def test_merge_group_with_an_unparseable_queue_ref_fails_closed(tmp_path, queue_ref):
    proc, calls = _run(tmp_path, event="merge_group", queue_ref=queue_ref)
    assert proc.returncode == 1
    assert "Could not extract a PR number" in proc.stdout
    assert calls == []


def test_merge_group_pulls_api_failure_fails_closed_and_names_the_grant(tmp_path):
    proc, _ = _run(tmp_path, event="merge_group", pr_rc=1)
    assert proc.returncode == 1
    assert "pull-requests: read" in proc.stdout


@pytest.mark.parametrize("response", ["{}", "null", "", "invalid", '{"body": false}'])
def test_merge_group_missing_or_invalid_body_fails_closed(tmp_path, response):
    proc, calls = _run(tmp_path, event="merge_group", pr_json=response)
    assert proc.returncode == 1
    assert "Could not read a valid PR body" in proc.stdout
    assert calls == [f"api repos/{REPO}/pulls/42"]


@pytest.mark.parametrize("event", ["push", "workflow_dispatch", "schedule"])
def test_other_events_fail(tmp_path, event):
    proc, calls = _run(tmp_path, event=event)
    assert proc.returncode == 1
    assert "call it only from pull_request or merge_group" in proc.stdout
    assert calls == []
