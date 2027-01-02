"""Whole-file holds on units and settings, independent of what the patch says."""

import pytest

from nousergon_lib import redline as rl

POLICY = rl.RedLinePolicy(schema_version=1, generated=["generated/"])


@pytest.mark.parametrize("path", ["app.service", "app.container", "app.socket.d/override.conf",
                                  "app.pod.d/notes.md", "generated/app.timer"])
def test_a_unit_change_waits_even_when_only_a_comment_changes(path: str) -> None:
    change = rl.Change(path, "modified", "-# old\n+# new")
    (finding,) = rl.classify("app", [change], POLICY)
    assert finding.line == 3 and f"[settings-file] {path}" in finding.text() and "unit" in finding.detail
    assert not rl.classify_paths("app", [path], POLICY)


@pytest.mark.parametrize(("old", "new"), [
    ("# HOSTS: private", "x: 2"), ("x: 1", '{"repositories": ["private"]}'),
    ("tools: []\nx: 1", "tools: []\nx: 2"), (None, "x: 2"), ("x: 1", None),
])
def test_a_patch_that_shows_no_access_setting_can_still_change_one(old: str | None, new: str | None) -> None:
    change = rl.Change("app.yaml", "modified", "-x: 1\n+x: 2", read=lambda side: old if side == "old" else new)
    (finding,) = rl.classify("app", [change], POLICY)
    assert (finding.line, finding.path, finding.rule) == (3, change.path, "settings-file")
    assert "private" not in finding.text()


@pytest.mark.parametrize(("old", "new"), [
    ("app.service", "notes.md"), ("tests/x", "app.network"), ("app.ini", "generated/x"),
    ("app.json", "tests/x.json"), ("notes.md", "app.sh"),
])
def test_a_rename_cannot_hide_a_unit_or_settings(old: str, new: str) -> None:
    change = rl.Change(new, "renamed", "", old, read=lambda side: "# local.sock")
    assert [f.rule for f in rl.classify("app", [change], POLICY)] == ["settings-file"]


@pytest.mark.parametrize("status", ["added", "removed"])
def test_only_an_existing_side_can_hold_settings(status: str) -> None:
    def findings(text: str) -> list[rl.Finding]:
        sides = {"new" if status == "added" else "old": text}
        change = rl.Change("app.toml", status, "", read=sides.get)
        return rl.classify("app", [change], POLICY)

    assert not findings("x = 1")
    assert [f.rule for f in findings("port = 1")] == ["settings-file"]


@pytest.mark.parametrize("path", ["tests/app.service", ".github/workflows/x.yml", "app.example.container",
                                  "app.example.yaml", "pyproject.toml", "web/package.json", "Cargo.toml",
                                  "package-lock.json", "pnpm-lock.yaml", "app.py"])
def test_excluded_files_do_not_wait_for_naming_hosts(path: str) -> None:
    assert not rl.classify("app", [rl.Change(path, "added", "+# hosts: []")], POLICY)


@pytest.mark.parametrize(("path", "held"), [("rust-toolchain.toml", False), ("web/rust-toolchain.toml", False), ("app.toml", True)])
def test_a_new_compiler_version_waits_for_the_owner_as_if_it_named_a_chat_channel(path: str, held: bool) -> None:
    change = rl.Change(path, "modified", '-channel = "1.1.0"\n+channel = "1.2.0"', read=lambda side: 'channel = "1.2.0"')
    assert bool(rl.classify("app", [change], POLICY)) is held


def test_opting_out_keeps_other_holds_on_the_same_file() -> None:
    change = rl.Change("app.service", "added", "+budget = 1")
    policy = rl.RedLinePolicy(schema_version=1, settings_by_whole_file=False)
    assert rl.lines_of(rl.classify("app", [change], POLICY)) == [3, 5]
    assert rl.lines_of(rl.classify("app", [change], policy)) == [5]
