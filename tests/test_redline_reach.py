"""A settings file that gives somebody more to use or reach waits for the owner."""

from __future__ import annotations

import pytest

from nousergon_lib.redline.diff import Change, classify
from nousergon_lib.redline.policy import RedLinePolicy

AGENTS = "agents:\n  - name: one\n    repos: [a]\n  - name: two\n    repos: [b]\n"
RUNS = "docker run -v /run/docker.sock:/s \\\n  one\ndocker run \\\n  two\n"
RULES = 'resource "a" {\n  cidr_blocks = ["10.0.0.0/8"]\n}\nresource "b" {\n  cidr_blocks = ["10.0.0.0/16"]\n}\n'
NESTED = 'resource "a" {\n  ingress {\n    cidr = "10.0.0.0/8"\n  }\n}\nresource "b" {\n  ingress {\n    x = 1\n  }\n}\n'


def _said(path: str, old: str | None, new: str) -> str:
    patch = "".join(["@@ -1 +1 @@\n", *(f"-{x}\n" for x in (old or "").splitlines()), *(f"+{x}\n" for x in new.splitlines())])
    change = Change(path, "added" if old is None else "modified", patch, read=lambda side: old if side == "old" else new)
    return "".join(f.text() for f in classify("any", [change], RedLinePolicy(schema_version=1)) if f.rule == "opened")


@pytest.mark.parametrize(("path", "old", "new"), [
    ("checkout.yaml", "tools: [Read]\n", "tools: [Read, Write]\n"),
    ("a.yaml", AGENTS, AGENTS.replace("[b]", "[b, a]")),  # one that another agent has already
    ("a.yaml", "x: [{tools: [a]}, {tools: [b]}]\n", "x: [{tools: [a]}, {tools: [b, a]}]\n"),
    ("a.yaml", "hosts: [10.0.0.1]\n", "hosts: [10.0.0.2]\n"),
    ("a.yaml", "repos: [{repo: a, rev: v1}]\n", "repos: [{repo: a, rev: v1}, {repo: b, rev: v1}]\n"),
    ("a.yaml", "ports: [{target: 80, host_ip: 127.0.0.1}]\n", "ports: [{target: 80}]\n"),
    ("a.json", '{"allow_write": {"a": false}}', '{"allow_write": {"a": true}}'),
    ("a.conf", "[install]\nhosts = ['a']\n", "[install]\nhosts = ['a', 'b']\n"),
    ("a.conf", "tools = \\\n  a\nx = {\n", "tools = \\\n  a \\\n  b\nx = {\n"),  # no TOML
    ("a.yaml", "repos:\n  - repo: a\n    rev: 1\n{% if x %}\n", "repos:\n  - repo: a\n    rev: 1\n  - repo: b\n{% if x %}\n"),
    ("a.tf", 'cidr_blocks = ["0.0.0.0/24"]\n', 'cidr_blocks = ["0.0.0.0/0"]\n'),
    ("a.tf", RULES, RULES.replace("/16", "/8")),
    ("a.sh", RUNS, "docker run \\\n  one\ndocker run -v /run/docker.sock:/s \\\n  two\n"),
    ("a.template", "x: 1\n", "x: 1\ntools: [Write]\n"),
    ("a.yaml", "hosts: [{{ inside }}]\n", "hosts: [{{ outside }}]\n"),
    ("a.conf", "[tools]\na = 1\nx {\n", "[tools]\na = 1\nb = 1\nx {\n"),
    ("a.yaml", "agent: {tools: [Read]}\n", "agent: {tools: [Read, Write]}\n"),
    ("a.yaml", "tools: [Read]\n---\nx: 1\n", "x: 1\n---\ntools: [Read]\n"),
    ("a.yaml", "- user: a\n  tools: [Read]\n", "- user: b\n  tools: [Read]\n"),
    ("a.json", '[\n  {\n    "user": "a",\n    "tools": ["x"]\n  }\n]', '[\n  {\n    "user": "b",\n    "tools": ["x"]\n  }\n]'),
    ("a.tf", NESTED, NESTED.replace('"a"', '"c"').replace('"b"', '"a"')),
    ("a.tf", "x = 1\n", 'x = "2001:db8:0:0:0:0:0:0/64"\n'),
    ("a.sh", None, "serve --bind ::\n"),
    ("a.yaml", "tools:\n- Read\n", "tools:\n- Read\n- off\n"),
    ("a.yaml", "volumes:\n  a:\n", "volumes:\n  a:\n  version:\n"),
    ("a.sh", None, "serve --bind 0.0.0.0:80\n"),
])
def test_more_to_reach_that_nobody_was_asked_about(path: str, old: str | None, new: str) -> None:
    assert _said(path, old, new)


@pytest.mark.parametrize(("path", "old", "new"), [
    ("a.yaml", AGENTS, AGENTS.replace("[a]", "[]").replace("name: two", "name: two\n    note: x")),
    ("a.yaml", "known_hosts: [a]\n", "known_hosts: [a, b]\n"),
    ("health-check.yaml", "repositories: [a]\n", "repositories: [a, b]\n"),
    ("a.conf", "[tools.a]\nversion = '1.2'\nchecksum = 'sha256:" + "a" * 64 + "'\n", "[tools.a]\nversion = '1.3'\nchecksum = 'sha256:" + "b" * 64 + "'\n"),
    ("a.template", "tools: [Read]\nrepos: [a]\n{% x %}\n", "repos: [a]\n{% x %}\n"),
    ("a.yaml", "x:\n  - tools: [Read]\n  - tools: [Write]\n", "x:\n  - tools: [Write]\n"),
    ("a.tf", RULES, "# 10.0.0.0/7\n" + RULES),
    ("a.yaml", "steps:\n  - a\nx: {y} z\n", "steps:\n  - a\n  - b\nx: {y} z\n"),
])
def test_the_owner_is_not_asked_about_less_to_reach(path: str, old: str, new: str) -> None:
    assert not _said(path, old, new)


def test_a_file_that_nobody_could_read_or_that_another_service_gets() -> None:
    lines = Change("a.yaml", "modified", "@@ -2,1 +2,2 @@\n   - Read\n+  - Write\n", read=lambda _side: None)
    moved = Change("b/a.yaml", "renamed", "", old_path="a/a.yaml", read=lambda _side: "tools: [Read]\n")
    for change in (lines, moved):
        assert "opened" in {f.rule for f in classify("any", [change], RedLinePolicy(schema_version=1))}


def test_a_finding_gives_away_nothing_from_the_file() -> None:
    new = '{"agents": [{"name": "https://sesame@host", "tools": ["sesame"], "sesame-hosts": {"sesame": 1}}], "b": "0.0.0.0 sesame"}'
    said = _said("a.json", "{}", new)
    assert "tools" in said
    assert "sesame" not in said
