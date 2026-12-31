"""A change to a settings file that lets somebody reach more, or takes a protection away, waits for the owner."""

from __future__ import annotations

import pytest

from nousergon_lib.redline.diff import Change, classify
from nousergon_lib.redline.policy import RedLinePolicy

UNIT = "[Service]\nNoNewPrivileges=yes\nProtectSystem=full\nCapabilityBoundingSet=CAP_CHOWN CAP_KILL\nReadWritePaths=/a\n"
REPOS = "agents:\n  - name: one\n    repos: [a]\n  - name: two\n    repos: [b]\n"


def _rules(path: str, old: str | None, new: str) -> set[tuple[int, str]]:
    patch = "".join(["@@ -1 +1 @@\n", *(f"-{x}\n" for x in (old or "").splitlines()), *(f"+{x}\n" for x in new.splitlines())])
    change = Change(path, "added" if old is None else "modified", patch, read=lambda side: old if side == "old" else new)
    found = classify("any", [change], RedLinePolicy(schema_version=1))
    return {(f.line, f.rule) for f in found if f.rule in ("opened", "protection-removed", "check-times-changed")}


@pytest.mark.parametrize(("path", "old", "new"), [
    ("tools.yaml", "tools: [Read]\n", "tools: [Read, Write]\n"),
    ("agents.yaml", REPOS, REPOS.replace("[b]", "[b, a]")),  # one that another agent has already
    ("agents.conf", "[repo.install]\nhosts = ['a.example']\n", "[repo.install]\nhosts = ['a.example', 'b.example']\n"),
    ("app.json", '{"allow_write": {"a": false}}', '{"allow_write": {"a": true}}'),
    ("compose.yaml", 'services: {a: {ports: ["127.0.0.1:80:80"]}}\n', 'services: {a: {ports: ["80:80"]}}\n'),
    ("compose.yaml", 'services: {a: {ports: ["127.0.0.1:80:80"]}}\n', 'services: {a: {ports: ["0.0.0.0:80:80"]}}\n'),
    ("rules.tf", 'cidr_blocks = ["10.0.0.0/16"]\n', 'cidr_blocks = ["10.0.0.0/8"]\n'),
    ("rules.tf", 'cidr_blocks = ["10.0.0.0/16"]\n', 'ipv6_cidr_blocks = ["::/0"]\n'),
    ("a.service", UNIT, UNIT + "BindPaths=/run/docker.sock\n"),
    ("a.service", None, UNIT + "ExecStart=/usr/bin/run -v /run/docker.sock:/s\n"),
    ("a.service", UNIT, UNIT + "User=root\n"),
    ("a.service", UNIT, UNIT.replace("Paths=/a", "Paths=/a /b")),
    ("a.container", "PublishPort=127.0.0.1:80:80\n", "PublishPort=80:80\n"),
])
def test_more_reach_that_nobody_was_asked_about(path: str, old: str | None, new: str) -> None:
    assert (1, "opened") in _rules(path, old, new)


@pytest.mark.parametrize("new", [
    UNIT.replace("NoNewPrivileges=yes\n", ""),
    UNIT.replace("NoNewPrivileges=yes", "NoNewPrivileges=no"),
    UNIT.replace("full", "yes"),
    UNIT.replace("CAP_KILL", "CAP_KILL CAP_SYS_ADMIN"),
])
def test_a_protection_of_a_unit_that_goes_unnoticed(new: str) -> None:
    assert _rules("a.service", UNIT, new) == {(3, "protection-removed")}


def test_a_check_that_quietly_runs_less_often() -> None:
    assert _rules("a-check.timer", "[Timer]\nOnCalendar=daily\n", "[Timer]\nOnCalendar=weekly\n") == {(3, "check-times-changed")}


@pytest.mark.parametrize(("path", "old", "new"), [
    ("a.service", UNIT, UNIT.replace("full", "strict").replace("CAP_CHOWN CAP_KILL", "CAP_KILL").replace("=/a\n", "=\n")),
    ("agents.yaml", REPOS, REPOS.replace("[a]", "[]").replace("two", "two\n    note: x")),
    ("ssh.yaml", "known_hosts: [a]\n", "known_hosts: [a, b]\n"),
    ("health-check.yaml", "repositories: [a]\n", "repositories: [a, b]\n"),
    ("rules.tf", 'cidr_blocks = ["10.0.0.0/16"]\n', '# 10.0.0.0/8\ncidr_blocks = ["10.0.0.0/16"]\n'),
    ("compose.yaml", 'services: {a: {ports: ["127.0.0.1:80:80"]}}\n', 'services: {a: {ports: ["127.0.0.1:81:80"]}}\n'),
])
def test_the_owner_is_not_asked_about_less_reach(path: str, old: str, new: str) -> None:
    assert not _rules(path, old, new)
