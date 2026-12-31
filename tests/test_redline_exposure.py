"""A change to a settings file that lets somebody reach more, or takes a protection away, waits for the owner."""

from __future__ import annotations

import pytest

from nousergon_lib.redline.diff import Change, classify
from nousergon_lib.redline.policy import RedLinePolicy

UNIT = "[Service]\nUser=worker\nNoNewPrivileges=yes\nProtectSystem=full\nCapabilityBoundingSet=CAP_CHOWN CAP_KILL\nReadWritePaths=/a\n"
REPOS = "agents:\n  - name: one\n    repos: [a]\n  - name: two\n    repos: [b]\n"


def _change(path: str, old: str | None, new: str | None) -> Change:
    patch = "".join(["@@ -1 +1 @@\n", *(f"-{x}\n" for x in (old or "").splitlines()), *(f"+{x}\n" for x in (new or "").splitlines())])
    status = "added" if old is None else "removed" if new is None else "modified"
    return Change(path, status, patch, read=lambda side: old if side == "old" else new)


def _rules(path: str, old: str | None, new: str | None) -> set[tuple[int, str]]:
    found = classify("any", [_change(path, old, new)], RedLinePolicy(schema_version=1))
    return {(f.line, f.rule) for f in found if f.rule in ("opened", "unit-rights-changed", "check-times-changed")}


@pytest.mark.parametrize(("path", "old", "new"), [
    ("tools.yaml", "tools: [Read]\n", "tools: [Read, Write]\n"),
    ("agents.yaml", REPOS, REPOS.replace("[b]", "[b, a]")),  # one that another agent has already
    ("agents.conf", "[repo.install]\nhosts = ['a.example']\n", "[repo.install]\nhosts = ['a.example', 'b.example']\n"),
    ("app.json", '{"allow_write": {"a": false}}', '{"allow_write": {"a": true}}'),
    ("compose.yaml", 'services: {a: {ports: ["127.0.0.1:80:80"]}}\n', 'services: {a: {ports: ["80:80"]}}\n'),
    ("compose.yaml", 'services: {a: {ports: ["127.0.0.1:80:80"]}}\n', 'services: {a: {ports: ["0.0.0.0:80:80"]}}\n'),
    ("compose.yaml", "services: {a: {ports: [{target: 80, host_ip: 127.0.0.1}]}}\n", "services: {a: {ports: [{target: 80}]}}\n"),
    ("hooks.yaml", "repos: [{repo: a, rev: v1}]\n", "repos: [{repo: a, rev: v1}, {repo: b, rev: v1}]\n"),
    ("checkout.yaml", "tools: [Read]\n", "tools: [Read, Write]\n"),
    ("a.yaml", "tools:\n  - Read\nx: {{ y }} z\n", "tools:\n  - Read\n  - Write\nx: {{ y }} z\n"),
    ("a.yaml", "tools:\n  - Read\n{% if x %}\n", "tools:\n  - Read\n  - Write\n{% if x %}\n"),  # no data at all
    ("rules.tf", 'a = ["10.0.0.0/16"]\nb = ["10.0.0.0/8"]\n', 'a = ["10.0.0.0/8"]\nb = ["10.0.0.0/8"]\n'),
    ("rules.tf", 'cidr_blocks = ["10.0.0.0/16"]\n', 'ipv6_cidr_blocks = ["::/0"]\n'),
    ("a.service", None, UNIT + "ExecStart=/usr/bin/run -v /run/docker.sock:/s\n"),
    ("a.sh", "run\n", "run -v /run/docker.sock:/s\n"),
])
def test_more_reach_that_nobody_was_asked_about(path: str, old: str | None, new: str) -> None:
    assert (1, "opened") in _rules(path, old, new)


@pytest.mark.parametrize("new", [
    UNIT.replace("NoNewPrivileges=yes\n", ""),
    UNIT.replace("full", "yes"),
    UNIT + "ProtectSystem=no\n",  # systemd takes the last one
    UNIT + "CapabilityBoundingSet=\n",  # and an empty one takes back what came before
    UNIT.replace("User=worker\n", ""),  # so it runs as root
    UNIT.replace("Paths=/a", "Paths=/a /b"),
    UNIT + "BindPaths=/run/x\n",
])
def test_a_unit_whose_rights_change_unnoticed(new: str) -> None:
    assert _rules("a.service", UNIT, new) == {(3, "unit-rights-changed")}


def test_a_drop_in_that_loosens_the_unit_it_belongs_to() -> None:
    loose, tight = "[Service]\nProtectSystem=no\n", "[Service]\nProtectSystem=strict\n"
    assert _rules("a.service.d/x.conf", None, loose) == _rules("a.service.d/x.conf", tight, None) == {(3, "unit-rights-changed")}


def test_an_entry_that_is_known_only_from_the_changed_lines() -> None:
    change = Change("a.yaml", "modified", "@@ -2,1 +2,2 @@\n   - Read\n+  - Write\n")
    assert "opened" in {f.rule for f in classify("any", [change], RedLinePolicy(schema_version=1))}


@pytest.mark.parametrize("new", ["[Timer]\nOnCalendar=weekly\n", "[Timer]\nOnCalendar=daily\nOnCalendar=\n", None])
def test_a_check_that_quietly_runs_less_often_or_never(new: str | None) -> None:
    assert _rules("a-check.timer", "[Timer]\nOnCalendar=daily\n", new) == {(3, "check-times-changed")}


def test_a_finding_gives_away_no_value_of_the_file() -> None:
    new = '{"password": "open-sesame", "bind": "0.0.0.0", "repos": ["https://open-sesame@host/a"]}'
    found = classify("any", [_change("a.json", "{}", new)], RedLinePolicy(schema_version=1))
    assert [f.rule for f in found if f.rule == "opened"]
    assert "sesame" not in " ".join(f.text() for f in found)


@pytest.mark.parametrize(("path", "old", "new"), [
    ("a.service", UNIT, UNIT.replace("[Service]\n", "[Service]\nRestart=always\n")),
    ("agents.yaml", REPOS, REPOS.replace("[a]", "[]").replace("two", "two\n    note: x")),
    ("tools.toml", "[tools]\na = {version = '1.2.3', sha = 'aaaaaaaaaaaaaaaa'}\n", "[tools]\na = {version = '1.2.4', sha = 'bbbbbbbbbbbbbbbb'}\n"),
    ("a.yaml", "steps:\n  - a\nx: {y} z\n", "steps:\n  - a\n  - b\nx: {y} z\n"),
    ("ssh.yaml", "known_hosts: [a]\n", "known_hosts: [a, b]\n"),
    ("health-check.yaml", "repositories: [a]\n", "repositories: [a, b]\n"),
    ("rules.tf", 'cidr_blocks = ["10.0.0.0/16"]\n', '# 10.0.0.0/8\ncidr_blocks = ["10.0.0.0/16"]\n'),
    ("compose.yaml", 'services: {a: {ports: ["127.0.0.1:80:80"]}}\n', 'services: {a: {ports: ["127.0.0.1:81:80"]}}\n'),
])
def test_the_owner_is_not_asked_about_less_reach(path: str, old: str, new: str) -> None:
    assert not _rules(path, old, new)
