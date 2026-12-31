"""A change to the rights, the failures or the times of a systemd unit waits for the owner."""

from __future__ import annotations

import pytest

from nousergon_lib.redline.diff import Change, classify
from nousergon_lib.redline.policy import RedLinePolicy

UNIT = "[Unit]\nDescription=a\nOnFailure=tell@%n.service\n[Service]\nUser=worker\nProtectSystem=strict\nExecStart=/bin/a\nMemoryMax=1G\n"
TIMER = "[Timer]\nOnCalendar=hourly\n"


def _said(old: str | None, new: str | None, path: str = "box/a.service", old_path: str = "") -> set[tuple[int, str]]:
    status = "added" if old is None else "removed" if new is None else "renamed" if old_path else "modified"
    patch = "".join(["@@ -1 +1 @@\n", *(f"-{x}\n" for x in (old or "").splitlines()), *(f"+{x}\n" for x in (new or "").splitlines())])
    change = Change(path, status, patch, old_path=old_path, read=lambda side: old if side == "old" else new)
    return {(f.line, f.detail) for f in classify("any", [change], RedLinePolicy(schema_version=1)) if f.rule == "unit-changed"}


@pytest.mark.parametrize(("new", "names"), [
    (UNIT.replace("User=worker\n", ""), "User"),  # it runs as root
    (UNIT.replace("User=worker\n", "").replace("[Unit]\n", "[Unit]\nUser=worker\n"), "User"),  # there it means nothing
    (UNIT + "ProtectSystem=no\n", "ProtectSystem"),  # systemd takes the last one
    (UNIT.replace("OnFailure=tell@%n.service\n", ""), "OnFailure"),
    (UNIT + "SuccessExitStatus=1\n", "SuccessExitStatus"),
    (UNIT + "BindPaths=\\\n# a comment\n/run/engine.sock\n", "BindPaths"),
    (UNIT.replace("=/bin/a", "=+/bin/a"), "ExecStart"),
    (UNIT + "BrandNewDirective=yes\n", "BrandNewDirective"),
])
def test_rights_or_failures_that_change_unnoticed(new: str, names: str) -> None:
    assert _said(UNIT, new) == {(3, names)}


@pytest.mark.parametrize(("old", "new", "path", "old_path"), [
    (TIMER, TIMER.replace("hourly", "weekly"), "a-check.timer", ""),
    (TIMER, TIMER + "Unit=other.service\n", "a-check.timer", ""),
    (TIMER, None, "a-check@.timer", ""),
    (TIMER, TIMER, "a-check.timer.off", "a-check.timer"),
    (TIMER, TIMER, "tests/a-check.timer", "a-check.timer"),
    (None, "[Timer]\nOnCalendar=\nOnCalendar=weekly\n", "a-check.timer.d/x.conf", ""),
    ("[Service]\nProtectSystem=strict\n", None, "a.service.d/x.conf", ""),
])
def test_a_check_that_quietly_stops_or_a_drop_in_that_loosens(old: str | None, new: str | None, path: str, old_path: str) -> None:
    assert len(_said(old, new, path, old_path)) == 1


@pytest.mark.parametrize(("old", "new", "path"), [
    (UNIT, UNIT.replace("Description=a", "Description=b").replace("/bin/a", "/bin/a -v").replace("1G", "2G"), "a.service"),
    (UNIT, "# why\n" + UNIT, "a.service"),
    (TIMER, TIMER.replace("hourly", "daily"), "a-backup.timer"),
    (None, UNIT, "a.service"),
    (UNIT, None, "a.service"),
    (UNIT, UNIT + "User=root\n", "tests/a.service"),
])
def test_the_owner_is_not_asked_about_everyday_changes(old: str | None, new: str | None, path: str) -> None:
    assert not _said(old, new, path)
