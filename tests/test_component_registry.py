"""Each test is named for the failure it prevents."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
import yaml

from nousergon_lib.component_registry import RegistryError, check, load, main

EMITTED = {"status": "emitted", "reason": "one record per run"}
ROW: dict[str, object] = {
    "component_id": "example_deploy",
    "owning_repo": "example-ops",
    "substrate": "shared-box",
    "origin": "systemd:example-deploy.timer",
    "owner": "someone",
    "lifecycle": "in-service",
    "cadence_minutes": 5,
    "cadence_source": "the timer",
    "signals": dict.fromkeys(("execution", "cost", "resource", "data", "outcome"), EMITTED),
    "authority_tier": "observe-only",
    "log_location": "the journal",
    "alert_channel": "an alarm",
    "severity_source": "the record",
    "console_surface": "the checks page",
    "retention": "unknown",
    "retention_reason": "not audited",
}
OFF = {"cadence_minutes": None, "cadence_source": None, "lifecycle_reason": "r", "lifecycle_owner": "o"}
EVENT = {"cadence": "event_driven", "cadence_minutes": None}
PENDING = {**OFF, "lifecycle": "pending", "pending_since": date(2026, 12, 22), "promotes_when": "it is deployed"}


def write(folder: Path, name: str = "example_deploy", **changes: object) -> Path:
    folder.mkdir(exist_ok=True)
    row = {key: value for key, value in {**ROW, "component_id": name, **changes}.items() if value is not None}
    _ = (folder / f"{name}.yaml").write_text(yaml.safe_dump(row, sort_keys=False), encoding="utf-8")
    return folder


def test_a_valid_row_is_refused(tmp_path: Path) -> None:
    write(tmp_path, "every_minute", cadence="continuous", interval_minutes=1, cadence_minutes=None)
    write(tmp_path, "a_step", parent_component="example_deploy", onboarded_on=date(2026, 12, 22))
    write(tmp_path, "on_demand", **EVENT, event_trigger_anchor="example_deploy", event_trigger_anchor_reason="r")
    write(tmp_path, "not_yet", **PENDING, lifecycle_reexam=date(2027, 1, 5))
    write(tmp_path, "gone", **OFF, lifecycle="retired", lifecycle_reexam="never")
    write(tmp_path)
    assert check([tmp_path]) == []
    assert main([str(tmp_path)]) == 0
    row, file = load(tmp_path)["example_deploy"]
    assert (row["origin"], file) == ("systemd:example-deploy.timer", tmp_path / "example_deploy.yaml")


@pytest.mark.parametrize(
    "second",
    [{}, {"name": "other", "alias_ids": ["example_deploy"]}, {"name": "other", "alias_ids": "example_deploy"}],
)
def test_one_of_two_declarations_wins_silently(tmp_path: Path, second: dict[str, object]) -> None:
    old, new = write(tmp_path / "old"), write(tmp_path / "new", **second)  # pyright: ignore[reportArgumentType]
    with pytest.raises(RegistryError, match="also declared by"):
        _ = load(new, old)
    assert any("also declared by" in problem for problem in check([new], beside=[old]))


def test_old_rows_that_readers_accept_block_every_reader(tmp_path: Path) -> None:
    """The old home is frozen: some of its rows repeat a key or share an alias, and nobody can fix them."""
    old = write(tmp_path / "old", "first", alias_ids=["shared"])
    _ = write(old, "second", alias_ids=["shared"])
    with (old / "first.yaml").open("a", encoding="utf-8") as file:
        _ = file.write("retention: again\n")
    new = write(tmp_path / "new")
    assert set(load(new, old)) == {"example_deploy", "first", "second"}
    assert check([new], beside=[old]) == []
    problems = check([old])
    assert any("DuplicateKeyError" in problem for problem in problems)
    # One id in two files is no alias: one of the rows would be lost, also when a third row has that id as an alias.
    for name in ("x", "y"):
        _ = write(old, name, component_id="shared")
    with pytest.raises(RegistryError, match="y.yaml: its component_id"):
        _ = load(old)


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("broken.yaml", "a: [secret"),
        ("no_id.yaml", "owner: secret"),
        ("a_list.yaml", "- secret"),
        ("a_date.yaml", "component_id: x\nsince: 2026-13-45"),
        ("a_tag.yaml", "component_id: x\nowner: !!bool secret"),
        ("padded.yaml", "component_id: 'secret '"),
        ("skipped.yml.bak", "secret"),
    ],
)
def test_part_of_the_registry_reads_as_all_of_it(tmp_path: Path, name: str, text: str) -> None:
    folder = write(tmp_path / "rows")
    _ = (folder / name).write_text(text, encoding="utf-8")
    with pytest.raises(RegistryError) as raised:
        _ = load(folder)
    assert name in str(raised.value) and "secret" not in str(raised.value)
    assert len(check([folder])) == 1


def test_an_empty_or_missing_folder_reads_as_no_components(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "empty").mkdir()
    for folders in ([tmp_path / "empty"], [tmp_path / "missing"], []):
        with pytest.raises(RegistryError):
            _ = load(*folders)
        assert check(folders)
    assert main([str(tmp_path / "*" / "observability.d")]) == 1
    assert "unreadable: FileNotFoundError" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"cadence_minute": 5}, "row: a key the schema does not have"),
        ({"signals": {**dict.fromkeys(("execution", "cost", "resource", "data"), EMITTED)}}, "signals.outcome: "),
        (
            {
                "signals": {
                    **dict.fromkeys(("execution", "cost", "resource", "data"), EMITTED),
                    "outcome": {"status": "absent"},
                }
            },
            "needs a reason",
        ),
        (
            {
                "signals": {
                    **dict.fromkeys(("execution", "cost", "resource", "data"), EMITTED),
                    "outcome": {**EMITTED, "secret": None},
                }
            },
            "signals.outcome: a key",
        ),
        (
            {
                "signals": {
                    **dict.fromkeys(("execution", "cost", "resource", "data"), EMITTED),
                    "outcome": {**EMITTED, 123456789012: None},
                }
            },
            "signals.outcome: a key",
        ),
        ({"owner": "Unknown"}, "owner is unknown"),
        ({"owning_repo": "example/ops"}, "owning_repo: "),
        ({"alert_channel": "  "}, "alert_channel: "),
        ({"alert_channel": "unknown"}, "needs alert_channel_reason"),
        ({"substrate": "github-actions", "origin": "elsewhere/.github/workflows/x.yml"}, "starts with owning_repo"),
        ({"cadence_minutes": 0}, "cadence_minutes: "),
        ({"cadence_minutes": True}, "cadence_minutes: "),
        ({"cadence_minutes": float("nan")}, "cadence_minutes: "),
        ({"cadence_source": None}, "go together"),
        ({"cadence": "event_driven"}, "not both"),
        ({"cadence": "continuous", "cadence_minutes": None}, "interval_minutes go together"),
        ({"lifecycle": "disabled"}, "needs lifecycle_reason"),
        ({**OFF, "lifecycle": "disabled", "lifecycle_reexam": "later", "cadence_minutes": 5}, "has no cadence"),
        ({**PENDING, "lifecycle_reexam": date(2027, 1, 6)}, "within 14 days"),
        ({**PENDING, "lifecycle_reexam": "2027-01-05"}, "dates for pending_since"),
        ({"owner": b"secret"}, "owner: "),
        ({"alias_ids": {"secret"}}, "alias_ids: "),
        ({"parent_component": "nobody"}, "names no other declared component"),
        ({**EVENT, "event_trigger_anchor": "example_deploy"}, "names no other declared component"),
        ({"event_trigger_anchor": "example_deploy"}, "read only when cadence is event_driven"),
        ({"event_trigger_anchor_reason": "r"}, "read only when event_trigger_anchor is given"),
        ({"parent_component_reason": "r"}, "read only when parent_component is given"),
        ({"promotes_when": "it is deployed"}, "read only when lifecycle is pending"),
        ({"alias_ids": [" secret"]}, "alias_ids.0: "),
        ({"lifecycle_reexam": "never"}, "read only when lifecycle is not in-service"),
    ],
)
def test_a_row_reads_as_declared_and_is_not(tmp_path: Path, changes: dict[str, object], reason: str) -> None:
    problems = check([write(tmp_path / "rows", **changes)])  # pyright: ignore[reportArgumentType]
    assert len(problems) == 1 and reason in problems[0]
    assert "secret" not in problems[0] and "123456789012" not in problems[0]


def test_a_row_can_not_be_found_by_its_id(tmp_path: Path) -> None:
    folder = write(tmp_path / "rows")
    _ = (folder / "example_deploy.yaml").rename(folder / "example-deploy.yaml")
    assert check([folder]) == [
        f"{folder / 'example-deploy.yaml'}: the file is named after its component_id, with .yaml"
    ]


def test_a_row_is_credited_to_another_components_file(tmp_path: Path) -> None:
    folder = write(write(tmp_path / "rows", "alpha"), "beta")
    _ = (folder / "alpha.yaml").rename(folder / "swap")
    _ = (folder / "beta.yaml").rename(folder / "alpha.yaml")
    _ = (folder / "swap").rename(folder / "beta.yaml")
    assert {name: file.stem for name, (_, file) in load(folder).items()} == {"alpha": "beta", "beta": "alpha"}


def test_the_files_and_the_check_of_a_repair_are_given_together(tmp_path: Path) -> None:
    """Half a repair, or a path that names no file, reads as repairable and is not."""
    repair: dict[str, object] = {
        "source_paths": ["src/example.py", "src/parts"],
        "check": "pytest -q tests/test_example.py",
    }
    good = write(tmp_path / "good", "with_repair", **repair)
    _ = write(good, "without_repair")
    assert check([good]) == []
    row, _file = load(good)["with_repair"]
    assert {key: row[key] for key in repair} == repair
    halves: list[dict[str, object]] = [{"check": None}, {"source_paths": None}]
    paths: tuple[list[str], ...] = ([], ["/etc/x"], ["src/../x"], [".."], ["src/*.py"])
    for changes in (*halves, *({"source_paths": path} for path in paths)):
        bad = write(tmp_path / "bad", **{**repair, **changes})  # pyright: ignore[reportArgumentType]
        assert len(check([bad])) == 1, changes


def test_a_component_names_the_alerts_that_are_not_repaired_automatically(tmp_path: Path) -> None:
    """An exception that is misread sends an alert that needs a person to an automatic repair."""
    others = {"goes_to": "incident", "action": "Read the journal."}
    named = {"name": "mismatch", "goes_to": "person", "action": "Compare both ledgers."}
    good = write(tmp_path / "good", "first", alerts=[others, named])
    _ = write(good, "second", alerts=[named])
    assert check([good]) == []
    row, _file = load(good)["first"]
    assert row["alerts"] == [others, named]
    refused: list[list[dict[str, str]]] = [
        [],
        [{"name": "mismatch", "goes_to": "person"}],
        [{**named, "goes_to": "fix"}],
        [named, {**others, "name": "mismatch"}],
        [others, others],
    ]
    for alerts in refused:
        assert len(check([write(tmp_path / "bad", alerts=alerts)])) == 1, alerts


def test_a_send_field_mutes_an_alert_that_must_always_reach_a_person(tmp_path: Path) -> None:
    """A stored trading, box-down or alert-pipeline alarm would never reach anyone."""
    entry = {"name": "rate_limited", "goes_to": "incident", "action": "Read the journal.", "send": "stored"}
    timer = {**entry, "name": "box_health.timer_failed"}
    good = write(tmp_path / "good", "router_probe", alerts=[entry, timer, {**entry, "name": "fill", "send": "page"}])
    assert check([good]) == []
    refused: list[tuple[str, dict[str, str]]] = [
        ("router_probe", {**entry, "name": "trader_unit_failed"}),
        ("router_probe", {**entry, "name": "box_health.service_down"}),
        ("router_probe", {**entry, "name": "box_health.disk_critical"}),
        ("alert-sorter", entry),
        ("workflow-health", entry),
        ("router_probe", {**entry, "send": "loud"}),
    ]
    for index, (name, alert) in enumerate(refused):
        assert len(check([write(tmp_path / f"bad{index}", name, alerts=[alert])])) == 1, (name, alert)


def test_a_known_wait_is_refused_or_reads_as_routed(tmp_path: Path) -> None:
    """A wait the schema refuses blocks the row; one it misreads files the alert or mutes it without an end."""
    waits: list[dict[str, object]] = [
        {"name": "lag", "wait_until": "2027-01-10", "reason": "the vendor fixes it on the 10th"},
        {"wait_until": date(2027, 1, 10), "reason": "the vendor fixes it on the 10th"},
    ]
    for index, wait in enumerate(waits):
        assert check([write(tmp_path / f"good{index}", alerts=[wait])]) == [], wait
    refused: list[dict[str, object]] = [
        {"wait_until": "2027-01-10"},
        {"wait_until": "2027-01-10", "reason": " "},
        {"wait_until": "2027-02-30", "reason": "r"},
        {"wait_until": "soon", "reason": "r"},
        {"wait_until": "2027-01-10", "reason": "r", "goes_to": "person", "action": "a"},
        {"goes_to": "person", "action": "a", "reason": "r"},
        {"reason": "r"},
    ]
    for index, wait in enumerate(refused):
        assert check([write(tmp_path / f"bad{index}", alerts=[wait])]) != [], wait


def test_a_send_index_routes_a_class_by_an_accident_or_leaves_one_out(tmp_path: Path) -> None:
    """Two rows deciding one class, or a bad entry skipped, would send that class the old way without a word."""
    page = {"name": "service_down", "goes_to": "person", "action": "Restart it.", "send": "page"}
    stored = {"name": "timer_failed", "goes_to": "incident", "action": "Read the journal.", "send": "stored"}
    folder = write(tmp_path / "good", "box", alerts=[page, stored, {"goes_to": "person", "action": "Look."}])
    out = tmp_path / "index.json"
    assert main([str(folder), "--send-index", str(out), "--muted-topic", "alerts=alerts-muted"]) == 0
    assert json.loads(out.read_text())["muted_topics"] == {"alerts": "alerts-muted"}
    assert main([str(folder), "--send-index", str(tmp_path / "bad.json"), "--muted-topic", "alerts"]) == 1
    assert json.loads(out.read_text())["kinds"] == {
        "service_down": {"send": "page", "component_id": "box"},
        "timer_failed": {"send": "stored", "component_id": "box"},
    }
    _ = write(folder, "other", alerts=[page])
    assert main([str(folder), "--send-index", str(tmp_path / "twice.json")]) == 1
    gathered = write(tmp_path / "gathered", "trader", alerts=[{**stored, "name": "trader_unit_failed"}])
    assert main([str(gathered), "--send-index", str(tmp_path / "muted.json")]) == 1
    assert not any((tmp_path / name).exists() for name in ("twice.json", "muted.json", "bad.json"))
    nameless = write(tmp_path / "nameless", alerts=[{**page, "name": None}])
    assert check([nameless]) != []


def test_a_send_only_entry_reroutes_who_handles_the_alert_or_is_refused(tmp_path: Path) -> None:
    """A send decision that needed goes_to would move an alert from automatic repair to a person or an incident."""
    assert check([write(tmp_path / "good", alerts=[{"name": "timer_failed", "send": "stored"}])]) == []
    refused: list[dict[str, object]] = [
        {"name": "timer_failed"},
        {"send": "stored"},
        {"name": "timer_failed", "send": "stored", "goes_to": "incident"},
        {"name": "timer_failed", "send": "stored", "action": "Look."},
    ]
    for index, entry in enumerate(refused):
        assert check([write(tmp_path / f"bad{index}", alerts=[entry])]) != [], entry
