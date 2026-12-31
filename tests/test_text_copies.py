"""Copies may have their own headings, but the words come from one source."""

from __future__ import annotations

import base64
import json
from email.message import Message
from urllib.error import HTTPError

import pytest

from nousergon_lib import text_copies

SOURCE = "/repos/acme/docs/contents/shared/rules%20file.md"
COPY = "/repos/acme/agents/contents/AGENTS.md"
OTHER = "/repos/acme/ops/contents/context.md"


@pytest.fixture
def files(monkeypatch):
    files = {SOURCE: "## Core\n\nA\n\n## Card\n\nB\n", COPY: "## Other\nA\n", OTHER: "B\nA"}

    def read(method, path, token):
        assert method == "GET" and token == "test-token"
        value = files[path]
        if isinstance(value, int):
            raise HTTPError(path, value, "private error", Message(), None)
        return {"encoding": "base64", "content": base64.encodebytes(value.encode()).decode()}, ""

    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setattr(text_copies, "api_json", read)
    return files


@pytest.fixture
def check(tmp_path, capsys):
    config = tmp_path / "config.yaml"
    config.write_text("""\
check_id: text-copies
bucket: example-bucket
cadence_minutes: 1440
grace_minutes: 120
org: acme
texts:
  - source: {repo: docs, path: shared/rules file.md}
    copies:
      - {repo: agents, path: AGENTS.md, sections: [Core]}
      - {repo: ops, path: context.md, sections: [Core, Card]}
""")

    def run():
        assert text_copies.main(["--config", str(config)]) == 1  # dry run
        output = capsys.readouterr()
        assert "private" not in output.out + output.err
        record, _ = json.JSONDecoder().raw_decode(output.out)
        assert all(item["key"] == "copies" for item in record["findings"])
        return record["status"], record["summary"]

    return run


def test_each_copy_can_choose_its_sections_headings_and_order(files, check):
    assert check()[0] == "ok"


@pytest.mark.parametrize("copy", ["A.", "prefix A", "", "A\nA\n"])
def test_only_one_exact_occurrence_counts(files, check, copy):
    files[COPY] = copy
    status, detail = check()
    assert status == "attention"
    assert "agents/AGENTS.md" in detail and "Core" in detail
    assert "ops/context.md" not in detail


def test_all_differences_are_named_without_quoting_either_file(files, check):
    files[SOURCE] = "## Core\nprivate source\n## Card\nprivate card"
    files[COPY] = "private copy"
    status, detail = check()
    assert status == "attention"
    assert "agents/AGENTS.md (Core)" in detail
    assert "ops/context.md (Core)" in detail and "ops/context.md (Card)" in detail


def test_subheadings_and_internal_blank_lines_are_part_of_the_text(files, check):
    body = "A\n\n### More\nprivate words"
    files[SOURCE] = f"## Core\n  {body}  \n## Card\nB"
    files[COPY] = body
    files[OTHER] = f"{body}\nB"
    assert check()[0] == "ok"
    files[COPY] = body.replace("\n\n", "\n")
    assert check()[0] == "attention"


@pytest.mark.parametrize("heading", ["prefix ## Core", "### Core", "## Core extra", ""])
def test_only_a_whole_level_two_heading_starts_the_section(files, check, heading):
    files[SOURCE] = f"{heading}\nA\n## Card\nB"
    status, detail = check()
    assert status == "error"
    assert "docs/shared/rules file.md" in detail and "Core" in detail


def test_blank_source_section_is_unknown(files, check):
    files[SOURCE] = "## Core\n \n## Card\nB"
    assert check()[0] == "error"


@pytest.mark.parametrize("path", [SOURCE, COPY])
@pytest.mark.parametrize("code", [403, 404])
def test_unreadable_file_is_unknown_even_if_the_other_copy_matches(files, check, path, code):
    files[path] = code
    status, detail = check()
    assert status == "error"
    assert "could not be read" in detail
