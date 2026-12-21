"""Git credential helper over the App (``git-credential-github-app``).

Each test names the failure it prevents. No network: the mint is faked at
``installation_token``; the config is a generic example, not a real deployment.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from nousergon_lib import github_app

TOKEN = "ghs_exampletoken0123"  # noqa: S105 -- fake fixture value
PUSH = {"contents": "write", "workflows": "write", "pull_requests": "write", "checks": "read"}
CONFIG = """\
github_app:
  owner: example-org
  ssm_prefix: /example/github-app/
  region: us-east-1
  modes:
    push:
      permissions: {contents: write, workflows: write, pull_requests: write, checks: read}
      repositories: [widget]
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


def _get(config_path: str, request: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = github_app.git_credential_main(["--config", config_path, "--mode", "push", "get"], io.StringIO(request))
    out, err = capsys.readouterr()
    return code, out, err


def test_refuses_repo_outside_allow_list_without_minting(config_path, mints, capsys) -> None:
    code, out, err = _get(config_path, "protocol=https\nhost=github.com\npath=example-org/other.git\n", capsys)
    assert (code, out, mints) == (1, "", [])
    assert "outcome=refused" in err


def test_refuses_other_owner_and_hostless_request(config_path, mints, capsys) -> None:
    for request in ("protocol=https\nhost=github.com\npath=someone/widget\n", "protocol=https\nhost=github.com\n"):
        code, out, _ = _get(config_path, request, capsys)
        assert (code, out) == (1, "")
    assert mints == []


def test_issues_mode_token_with_exact_scope_and_never_logs_it(config_path, mints, capsys, caplog) -> None:
    code, out, err = _get(config_path, "protocol=https\nhost=github.com\npath=example-org/widget.git\n", capsys)
    assert code == 0
    assert out == f"username=x-access-token\npassword={TOKEN}\n"
    assert mints == [
        {"ssm_prefix": "/example/github-app/", "region": "us-east-1", "permissions": PUSH, "repositories": ["widget"]}
    ]
    assert "outcome=issued" in err and TOKEN not in err and TOKEN not in caplog.text


def test_mint_failure_logs_status_not_provider_body(config_path, monkeypatch, capsys) -> None:
    def fail(**_: Any) -> str:
        raise github_app.GitHubAppTokenError("HTTP 422: body-with-detail", status=422)

    monkeypatch.setattr(github_app, "installation_token", fail)
    code = github_app.git_credential_main(["--config", config_path, "--mode", "push", "token", "widget"])
    out, err = capsys.readouterr()
    assert (code, out) == (1, "")
    assert "outcome=mint_failed status=422" in err and "body-with-detail" not in err


def test_config_refuses_admin_permission_level(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG.replace("checks: read", "administration: admin"))
    with pytest.raises(ValidationError):
        github_app.CredentialConfig.load(str(path))
