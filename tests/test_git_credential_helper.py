"""Git credential helper over the App (``git-credential-github-app``).

Each test names the failure it prevents. No network: the mint is faked at
``installation_token``; every config value is generated per test.
"""

from __future__ import annotations

import io
import json
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from nousergon_lib import github_app

TOKEN = "ghs_" + secrets.token_hex(8)
OWNER, REPO, PREFIX = (secrets.token_hex(4) for _ in range(3))
PUSH = {"contents": "write", "workflows": "write", "pull_requests": "write", "checks": "read"}
CONFIG = f"""\
github_app:
  owner: o{OWNER}
  ssm_prefix: /{PREFIX}/
  modes:
    push:
      permissions: {{contents: write, workflows: write, pull_requests: write, checks: read}}
      repositories: [r{REPO}]
"""


@pytest.fixture
def config_path(tmp_path: Path) -> str:
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG)
    return str(path)


@pytest.fixture
def mints(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake(**kwargs: Any) -> str:
        calls.append(kwargs)
        return TOKEN

    monkeypatch.setattr(github_app, "installation_token", fake)
    return calls


def _get(config_path: str, path: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    request = f"protocol=https\nhost=github.com\npath={path}\n"
    code = github_app.git_credential_main(["--config", config_path, "--mode", "push", "get"], io.StringIO(request))
    out, err = capsys.readouterr()
    return code, out, err


def test_refuses_repo_outside_allow_list_without_minting(config_path, mints, capsys) -> None:
    code, out, err = _get(config_path, f"o{OWNER}/other.git", capsys)
    assert (code, out, mints) == (1, "", [])
    assert "outcome=refused reason=repo_not_allowed" in err


def test_refuses_other_owner_and_hostless_request(config_path, mints, capsys) -> None:
    for path in (f"someone/r{REPO}", ""):
        code, out, err = _get(config_path, path, capsys)
        assert (code, out) == (1, "") and "reason=path_not_owner_repo" in err
    assert mints == []


def test_issues_mode_token_with_exact_scope_and_never_logs_it(config_path, mints, capsys, caplog) -> None:
    code, out, err = _get(config_path, f"o{OWNER}/r{REPO}.git//", capsys)
    assert code == 0
    assert out == f"username=x-access-token\npassword={TOKEN}\n"
    assert mints == [{"ssm_prefix": f"/{PREFIX}/", "region": None, "permissions": PUSH, "repositories": [f"r{REPO}"]}]
    assert "outcome=issued" in err and TOKEN not in err and TOKEN not in caplog.text


def test_mint_failure_logs_status_not_provider_body(config_path, monkeypatch, capsys) -> None:
    def fail(**_: Any) -> str:
        raise github_app.GitHubAppTokenError("HTTP 422: body-with-detail", status=422)

    monkeypatch.setattr(github_app, "installation_token", fail)
    code = github_app.git_credential_main(["--config", config_path, "--mode", "push", "token", f"r{REPO}"])
    out, err = capsys.readouterr()
    assert (code, out) == (1, "")
    assert "outcome=mint_failed reason=mint status=422" in err and "body-with-detail" not in err


SECRET = "ghs_" + secrets.token_hex(8)


def _unavailable(**_: Any) -> str:
    raise TimeoutError(f"read timed out after sending {SECRET}")


def _bad_json(**_: Any) -> str:
    raise json.JSONDecodeError(f"Expecting value near {SECRET}", "", 0)


@pytest.mark.parametrize(
    ("provider", "reason"),
    [(_unavailable, "mint"), (_bad_json, "malformed"), (lambda **_: f"{SECRET} trailing", "malformed")],
    ids=["unavailable", "bad-json", "malformed-token"],
)
@pytest.mark.parametrize("entry", ["helper", "mode_token"])
def test_provider_failure_is_one_typed_pair_at_both_entry_points_without_provider_text(
    config_path, monkeypatch, capsys, provider, reason, entry
) -> None:
    """An untyped provider failure used to escape mode_token (paging nothing) or become an ad hoc CLI event."""
    monkeypatch.setattr(github_app, "installation_token", provider)
    if entry == "helper":
        code = github_app.git_credential_main(["--config", config_path, "--mode", "push", "token", f"r{REPO}"])
        out, err = capsys.readouterr()
        assert (code, out) == (1, "") and f"outcome=mint_failed reason={reason}\n" in err
        assert SECRET not in err
        return
    with pytest.raises(github_app.CredentialError) as raised:
        github_app.mode_token(github_app.CredentialConfig.load(config_path), "push", f"r{REPO}")
    assert (raised.value.outcome, raised.value.reason) == ("mint_failed", reason)
    assert raised.value.__cause__ is None and SECRET not in str(raised.value)


@pytest.mark.parametrize(
    ("config", "reason"),
    [
        (None, "config_unreadable"),
        ("github_app: [unclosed", "config_not_yaml"),
        (CONFIG.replace("checks: read", "checks: admin"), "config_invalid"),
        (CONFIG.replace("checks: read", "organization_secrets: read"), "config_invalid"),
        (CONFIG.replace("checks: read", "chekcs: read"), "config_invalid"),
        (CONFIG + "  owner: someone-else\n", "config_duplicate_key"),
    ],
    ids=["missing-file", "bad-yaml", "admin-level", "org-permission", "unknown-permission", "repeated-key"],
)
def test_bad_config_is_one_refused_event_before_any_mint(tmp_path, mints, capsys, config, reason) -> None:
    path = tmp_path / "config.yaml"
    if config is not None:
        path.write_text(config)
    code = github_app.git_credential_main(["--config", str(path), "--mode", "push", "token", f"r{REPO}"])
    out, err = capsys.readouterr()
    assert (code, out, mints) == (1, "", [])
    assert err.count("\n") == 1 and f"outcome=refused reason={reason}" in err


GIT = shutil.which("git")


@pytest.mark.skipif(GIT is None, reason="needs git")
@pytest.mark.parametrize(
    ("repo", "outcome"), [("other", "outcome=refused"), (f"r{REPO}", "outcome=mint_failed")], ids=["refused", "mint"]
)
def test_failed_request_fails_git_with_event_and_no_key_material(tmp_path: Path, repo: str, outcome: str) -> None:
    """A credential failure must fail the Git command (so the calling unit fails and pages), not pass silently."""
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG)
    key, app_id = "KEY" + secrets.token_hex(16), secrets.token_hex(6)
    program = "import sys; from nousergon_lib.github_app import git_credential_main as m; sys.exit(m())"
    helper = f"!'{sys.executable}' -c '{program}' --config '{config}' --mode push"
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GROOM_GH_APP_ID": app_id,
        "GROOM_GH_APP_INSTALLATION_ID": "1",
        "GROOM_GH_APP_PRIVATE_KEY": key,  # not a PEM: signing fails before any network call
    }
    for name, value in (("helper", helper), ("useHttpPath", "true")):
        subprocess.run(
            [str(GIT), "config", "--global", f"credential.https://github.com.{name}", value], env=env, check=True
        )
    result = subprocess.run(
        [str(GIT), "credential", "fill"],
        input=f"url=https://github.com/o{OWNER}/{repo}.git\n\n",
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0 and "password=" not in result.stdout
    assert outcome in result.stderr
    assert key not in result.stderr and app_id not in result.stderr
