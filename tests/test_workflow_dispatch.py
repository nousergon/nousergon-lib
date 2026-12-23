"""Each test names the production failure it prevents. All names are invented."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import cast

import pytest

from nousergon_lib import run_check as run_check_module
from nousergon_lib import workflow_dispatch
from nousergon_lib.github_app import GitHubAppTokenError

TOKEN = "ghs_ExampleTokenThatMustNeverBePrinted"
BODY = b'{"message": "a body that must never be printed"}'
CONFIG = """\
check_id: workflow-dispatch
bucket: example-bucket
cadence_minutes: 1440
grace_minutes: 120
targets:
  - {repo: acme/widgets, workflow: report.yml, ref: main, inputs: {source: relay}}
  - {repo: acme/gadgets, workflow: digest.yaml, ref: main}
"""


class _Response:
    def __init__(self, status: int) -> None:
        self.status = status
        self.headers = Message()

    def read(self) -> bytes:
        return b""

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_: object) -> None:
        return None


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path / "workflow-dispatch.yaml"
    _ = path.write_text(CONFIG, encoding="utf-8")
    return path


@pytest.fixture
def published(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []

    def emit(envelope: dict[str, object], **_: object) -> str:
        records.append(envelope)
        return "stored"

    monkeypatch.setattr(run_check_module, "emit", emit)
    def mint(**_: object) -> str:
        return TOKEN

    monkeypatch.setattr(workflow_dispatch, "installation_token", mint)
    return records


def _github(monkeypatch: pytest.MonkeyPatch, answers: dict[str, int]) -> list[urllib.request.Request]:
    """Answer each repository's dispatch with a status; an error status carries a body that names the token."""
    sent: list[urllib.request.Request] = []

    def urlopen(request: urllib.request.Request, **_: object) -> _Response:
        sent.append(request)
        status = next(code for repo, code in answers.items() if f"/repos/{repo}/" in request.full_url)
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, f"error {TOKEN}", Message(), io.BytesIO(BODY + TOKEN.encode()))
        return _Response(status)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return sent


def test_an_answer_other_than_204_is_reported_as_started(
    monkeypatch: pytest.MonkeyPatch, config: Path, published: list[dict[str, object]]
) -> None:
    sent = _github(monkeypatch, {"acme/widgets": 204, "acme/gadgets": 200})
    code = workflow_dispatch.main(["--config", str(config), "--publish"])
    assert code == run_check_module.ATTENTION_EXIT
    assert published[0]["status"] == "attention"
    assert [json.loads(cast(bytes, r.data)) for r in sent] == [
        {"ref": "main", "inputs": {"source": "relay"}}, {"ref": "main", "inputs": {}}]


def test_a_refused_dispatch_leaks_the_token_or_githubs_body_into_the_journal_or_record(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], config: Path,
    published: list[dict[str, object]],
) -> None:
    _ = _github(monkeypatch, {"acme/widgets": 422, "acme/gadgets": 204})
    code = workflow_dispatch.main(["--config", str(config), "--publish"])
    out = capsys.readouterr()
    text = out.out + out.err + json.dumps(published)
    assert code != 0
    assert TOKEN not in text
    assert "never be printed" not in text
    assert "HTTP 422" in text


def test_a_failed_token_mint_leaks_its_message_or_reads_as_started(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], config: Path,
    published: list[dict[str, object]],
) -> None:
    def refuse(**_: object) -> str:
        raise GitHubAppTokenError(f"mint failed: {BODY.decode()}")

    monkeypatch.setattr(workflow_dispatch, "installation_token", refuse)
    sent = _github(monkeypatch, {"acme/widgets": 204, "acme/gadgets": 204})
    assert workflow_dispatch.main(["--config", str(config), "--publish"]) == 1
    out = capsys.readouterr()
    assert published[0]["status"] == "error"
    assert not sent
    assert "never be printed" not in out.out + out.err + json.dumps(published)


def test_a_dry_run_starts_the_workflows(
    monkeypatch: pytest.MonkeyPatch, config: Path, published: list[dict[str, object]]
) -> None:
    sent = _github(monkeypatch, {"acme/widgets": 204, "acme/gadgets": 204})
    _ = workflow_dispatch.main(["--config", str(config)])
    assert not sent
    assert not published


@pytest.mark.parametrize("extra", ["  - {repo: acme/widgets, workflow: other.yml, ref: main, input: {a: b}}\n",
                                   "  - {repo: acme/widgets, workflow: report.yml, ref: main}\n",
                                   "dispatch_all: true\n"])
def test_a_mistyped_key_or_a_repeated_target_is_silently_accepted(
    tmp_path: Path, published: list[dict[str, object]], extra: str
) -> None:
    path = tmp_path / "bad.yaml"
    _ = path.write_text(CONFIG + extra, encoding="utf-8")
    assert workflow_dispatch.main(["--config", str(path), "--publish"]) == 1
    assert not published
