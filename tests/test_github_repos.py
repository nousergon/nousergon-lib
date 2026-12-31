"""Org-wide enumeration in ``nousergon_lib.github_repos``.

No network: every test injects ``rest_fn`` or patches the transport.
"""

from __future__ import annotations

import io
import json
import subprocess
from collections.abc import Callable

import pytest

from nousergon_lib import github_repos as gr

RestFake = Callable[..., object]


def _paged_rest(pages: list[list[dict[str, object]]]) -> tuple[RestFake, list[str]]:
    calls: list[str] = []

    def fake(path: str, *, token: str) -> object:
        calls.append(path)
        page = int(path.rsplit("page=", 1)[1])
        return pages[page - 1] if page <= len(pages) else []
    return fake, calls


# ── Repository enumeration ───────────────────────────────────────────────────


def test_an_org_past_one_page_is_enumerated_in_full() -> None:
    page1: list[dict[str, object]] = [{"full_name": f"o/repo{i}"} for i in range(100)]
    fake, calls = _paged_rest([page1, [{"full_name": "o/repo100"}]])
    assert len(gr.org_repos("o", "tok", rest_fn=fake)) == 101
    assert calls[0].startswith("/orgs/o/repos?")
    assert len(calls) == 2


def test_a_failed_enumeration_raises_instead_of_reading_as_an_empty_org() -> None:
    def raiser(path: str, *, token: str) -> object:
        raise RuntimeError("rate limited")
    with pytest.raises(RuntimeError):
        gr.org_repos("o", "tok", rest_fn=raiser)


def test_archived_flags_default_a_missing_field_to_not_archived() -> None:
    fake, _ = _paged_rest([[{"full_name": "o/a", "archived": True}, {"full_name": "o/b"}]])
    assert gr.list_org_repos_archived_flags("o", "tok", rest_fn=fake) == {"o/a": True, "o/b": False}


def test_rest_get_sends_the_bearer_token_and_decodes_json(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []

    class _Resp(io.BytesIO):
        status = 200

    def fake(req: object, **kwargs: object) -> _Resp:
        seen.append(req)
        return _Resp(b'[{"full_name": "o/a"}]')

    monkeypatch.setattr(gr.urllib.request, "urlopen", fake)
    assert gr.rest_get("/orgs/o/repos", token="tok") == [{"full_name": "o/a"}]
    assert seen[0].get_header("Authorization") == "Bearer tok"


# ── Org-wide PR search with a per-repository fallback ────────────────────────


# ── Open-issue reads that raise on truncation ────────────────────────────────


def test_gh_json_raises_on_a_failed_gh_rather_than_returning_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gr.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="not found"):
        gr.gh_json(["api", "x"])
    monkeypatch.setattr(gr.shutil, "which", lambda name: "/usr/bin/gh")
    results = iter([
        subprocess.CompletedProcess(["gh"], 1, "", "HTTP 502"),
        subprocess.CompletedProcess(["gh"], 0, json.dumps({"ok": 1}), ""),
        subprocess.CompletedProcess(["gh"], 0, "", ""),
    ])
    monkeypatch.setattr(gr.subprocess, "run", lambda *a, **k: next(results))
    with pytest.raises(RuntimeError, match="HTTP 502"):
        gr.gh_json(["api", "x"])
    assert gr.gh_json(["api", "x"]) == {"ok": 1}
    assert gr.gh_json(["api", "x"]) == []


# ── Search-filtered issue reads ──────────────────────────────────────────────
