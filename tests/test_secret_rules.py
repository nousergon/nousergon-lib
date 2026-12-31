"""The rules for keys and passwords, and the hook that applies them to a commit, with the real Kingfisher and git.

Every key is put together when the test runs: the model router refuses a request that holds a complete one.
"""

import json
import os
import shutil
import subprocess
import sysconfig
import tomllib
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "src/nousergon_lib"
RULES = PACKAGE / "secret-rules.toml"
SCRIPTS = sysconfig.get_path("scripts")
HEX = "a1b2c3d4e5f60718"
MIXED = "aB3dE5fG7hJ9kL2mN4pQ6rS8tU1vW0xY"
FOUND = {
    "nousergon-telegram-bot-token": "7204918365" + ":" + MIXED + "zZ9",
    "nousergon-openrouter-api-key": "sk-or-" + "v1-" + HEX * 4,
    "nousergon-anthropic-api-key": "sk-ant-" + "api03-" + MIXED,
    "nousergon-anthropic-oauth-token": "sk-ant-" + "oat01-" + MIXED,
    "nousergon-deepseek-api-key": "sk-" + HEX * 2,
    "nousergon-aws-session-token": "IQoJb3Jp" + "Z2luX2Vj" + MIXED * 4,
    "nousergon-ibkr-config-credential-line": "IbPass" + "word=" + MIXED[:12],
    "nousergon-ssm-secure-string-response": '"Name": "/a/b", "Type": "Secure' + 'String", "Value": "' + MIXED + '"',
    "nousergon-aws-access-key-id": "AKIA" + "Q7RZ3MXW2NVB5KJT",
    "jwt-base64": "ZXlK" + "aGJHY2lPaU" + MIXED * 2,
    "microsoft-teams-webhook": "https://acme.webhook."
    + "office.com/webhookb2/a1b2c3d4-"
    + "a1b2-" * 3
    + "a1b2c3d4e5f6@a1b2c3d4-"
    + "a1b2-" * 3
    + "a1b2c3d4e5f6/IncomingWebhook/"
    + HEX * 2
    + "/a1b2c3d4-"
    + "a1b2-" * 3
    + "a1b2c3d4e5f6",
    "generic-api-key": "api_" + 'key = "' + MIXED + '"',
    "nousergon-router-key": "sk-" + HEX * 4,
}


def test_each_rule_finds_its_key(tmp_path: Path) -> None:
    ids = {rule["id"] for rule in tomllib.loads(RULES.read_text(encoding="utf-8"))["rules"]}
    assert ids == FOUND.keys(), "every rule has a key here that it finds"
    for name, text in FOUND.items():
        (tmp_path / name).write_text(text + "\n")
    (tmp_path / "checksum").write_text("sha256:" + HEX * 4 + "\n")
    done = subprocess.run(
        [f"{SCRIPTS}/kingfisher", "scan", tmp_path, "--rules-path", RULES, "--git-history", "none", "--no-dedup",
         "--no-validate", "--no-update-check", "--quiet", "--format", "json"],
        capture_output=True, text=True, check=False)  # fmt: skip
    found = {
        (Path(f["finding"]["path"]).name, f["rule"]["id"])
        for f in json.JSONDecoder().raw_decode(done.stdout)[0]["findings"]
    }
    assert {(name, f"custom.{name}") for name in FOUND} <= found
    assert "checksum" not in {path for path, _ in found}


class Repo:
    def __init__(self, folder: Path) -> None:
        self.folder = folder / "work"
        self.folder.mkdir()
        self.env = {
            "KF_RULE_CACHE_DIR": str(
                folder.parent / "rules"
            ),  # Kingfisher prepares its rules once, in some 20 seconds.
            "PATH": f"{SCRIPTS}:{os.environ['PATH']}",
            "HOME": str(folder),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        (folder / "template/hooks").mkdir(parents=True)
        (folder / "template/hooks/commit-msg").symlink_to(PACKAGE / "commit-msg")
        self.git("init", "--quiet", f"--template={folder}/template")
        for key, value in {"user.name": "a", "user.email": "a@example.com"}.items():
            self.git("config", key, value)

    def git(self, *args: str, ok: bool = True) -> str:
        git = shutil.which("git") or pytest.fail("git is needed")
        done = subprocess.run([git, *args], cwd=self.folder, env=self.env, capture_output=True, text=True, check=False)
        assert (done.returncode == 0) is ok, done.stderr
        return done.stdout + done.stderr

    def commit(self, name: str, text: str, *, ok: bool = True) -> str:
        (self.folder / name).write_text(text + "\n")
        self.git("add", "--all")
        return self.git("commit", "--quiet", "--message", name, ok=ok)


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def test_a_key_does_not_get_into_a_commit(repo: Repo) -> None:
    key = FOUND["nousergon-router-key"]
    said = repo.commit(".env", key, ok=False)
    assert ".env" in said
    assert key not in said
    repo.commit(".env", key + "  # kingfisher:ignore")


def test_a_commit_that_was_not_scanned_is_refused(repo: Repo) -> None:
    repo.env["PATH"] = os.environ["PATH"].replace(SCRIPTS, "")
    assert "kingfisher" in repo.commit("clean", "y", ok=False)


def test_what_another_hook_stages_is_scanned_too(repo: Repo) -> None:
    other = repo.folder / ".git/hooks/pre-commit"
    other.write_text(f"#!/bin/sh\necho '{FOUND['nousergon-router-key']}' > made\ngit add made\n")
    other.chmod(0o755)
    assert "made" in repo.commit("clean", "y", ok=False)
