"""A component that stopped, never ran or cannot be read is counted, and its message is not lost."""

import io
import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import create_autospec

import pytest
from botocore.exceptions import ClientError
from krepis import alerts

from nousergon_lib import components, fleet_check_result, rehearsal

BUCKET = "example-bucket"
WRITER = "ExecStopPost=-/opt/venv/bin/python -I -m nousergon_lib.unit_outcome"
FLAGS = f"--unit %n --region eu-west-1 --bucket {BUCKET}"
ROWS = {
    "components_status": "origin: systemd:components-status.service\ncadence_minutes: 10",
    "nightly": "origin: systemd:nightly.service\ncadence_minutes: 1500\nrunbook: Rerun it by hand.",
    "shop": "origin: systemd:shop.service\nproven_by: nightly",
    "bench-blue": "origin: systemd:bench@blue.service\ncadence_minutes: 60",
    "swap": "origin: systemd:swap.service\ncadence_minutes: null",
}
UNITS = {
    "components-status.service": "[Service]\nType=oneshot\nExecStart=/bin/status",
    "components-status.timer": "[Timer]\nOnCalendar=*:0/10",
    "nightly.service": f"[Service]\nType=oneshot\nExecStart=/bin/x\n{WRITER} nightly {FLAGS} --cadence-minutes 1500",
    "nightly.timer": "[Timer]\nOnCalendar=daily",
    "shop.service": "[Service]\nExecStart=/bin/shop",
    "bench@.service": f"[Service]\nType=oneshot\nExecStart=/bin/x %i\n{WRITER} bench-%i {FLAGS} --cadence-minutes 60",
    "bench@.timer": "[Timer]\nUnit=bench@%i.service",
    "swap.service": f"[Service]\nType=oneshot\nExecStart=/bin/swap\n{WRITER} swap {FLAGS}",
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    files = {f"rows/{name}.yaml": f"component_id: {name}\nowning_repo: shop\n{row}\n" for name, row in ROWS.items()}
    for name, body in (files | {f"units/{name}": body for name, body in UNITS.items()}).items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(body)
    return tmp_path


def edit(repo: Path, file: str, old: str, new: str) -> None:
    body = (repo / file).read_text()
    assert old in body
    (repo / file).write_text(body.replace(old, new, 1))


# ── check ──────────────────────────────────────────────────────────────────────────────────────


def check(repo: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, list[str]]:
    code = components.main(["check", str(repo / "rows"), "--units", str(repo / "units"), "--bucket", BUCKET])
    return code, capsys.readouterr().err.splitlines()


def test_agreeing_rows_and_units_pass(repo, capsys):
    assert check(repo, capsys) == (0, [])


NIGHTLY, BENCH, SHOP, BENCH_UNIT = "rows/nightly.yaml", "rows/bench-blue.yaml", "rows/shop.yaml", "units/bench@.service"


@pytest.mark.parametrize(
    ("file", "old", "new", "said"),
    [
        (NIGHTLY, "owning_repo", "alert: x\nowning_repo", "alert: Extra inputs"),
        (NIGHTLY, "component_id: nightly", "component_id: other", "belongs in other.yaml"),
        (NIGHTLY, "nightly.service", "nightly.timer", "origin: String should match"),
        (NIGHTLY, "nightly.service", "shop.service", "already declared by"),
        (NIGHTLY, "cadence_minutes: 1500\n", "", "exactly one of"),
        (NIGHTLY, "1500", "1500\nproven_by: swap", "exactly one of"),
        (NIGHTLY, "1500", "0", "greater than 0"),
        (SHOP, "nightly", "gone", "proven_by gone has no graded row"),
        (SHOP, "nightly", "swap", "proven_by swap has no graded row"),
        (SHOP, "nightly", "components_status", "proven_by components_status has no graded row"),
        (SHOP, "nightly", "nightly\npaused_until: 2027-01-15", "pause nightly"),
        (SHOP, "proven_by: nightly", "cadence_minutes: 5", "any other service proven_by"),
        (BENCH, "bench@blue", "bench2@blue", "no rendered unit bench2@.service"),
        (BENCH, "cadence_minutes: 60", "cadence_minutes: null", "null would hide that it stopped"),
        (BENCH_UNIT, "bench-%i", "bench-other", "(--bucket: this check's) component id"),
        (BENCH_UNIT, "minutes 60", "minutes 5", "this check's) --cadence-minutes"),
        (BENCH_UNIT, BUCKET, "other-bucket", "this check's) --bucket"),
        (BENCH_UNIT, "--unit %n ", "", "this check's) --unit"),
        (BENCH_UNIT, "/opt/venv/bin/python", "/bin/echo", "does not run `python -m"),
        (BENCH_UNIT, "ExecStopPost=", "ExecStopPost=/bin/rm \\\nExecStopPost=", "does not run `python -m"),
        (BENCH_UNIT, "minutes 60", "minutes 60\nExecStopPost=", "0 ExecStopPost= lines run"),
        (BENCH_UNIT, "minutes 60", "minutes 60'", "unbalanced quotes"),
        (BENCH_UNIT, "oneshot", "oneshot\nRemainAfterExit=yes", "any other service proven_by"),
        (BENCH_UNIT, "oneshot", "oneshot\nTimeoutStopSec=30", "TimeoutStopSec= may cut off"),
        (BENCH_UNIT, "oneshot", "oneshot\nTimeoutSec=1min 5s", "TimeoutSec= may cut off"),
        ("units/bench@.timer", "bench@%i", "gone@%i", "starts gone@.service, which is not rendered"),
        ("units/components-status.service", "oneshot", f"oneshot\n{WRITER} components_status {FLAGS}", "would replace"),
    ],
)
def test_a_component_that_could_not_be_graded_is_refused(repo, capsys, file, old, new, said):
    edit(repo, file, old, new)
    code, problems = check(repo, capsys)
    assert code == 1 and any(said in line for line in problems), problems


@pytest.mark.parametrize("line", ["TimeoutStopSec=3min", "TimeoutStopSec=5\nTimeoutStopSec=infinity", "TimeoutSec=60"])
def test_a_stop_timeout_that_outlasts_the_writer_passes(repo, capsys, line):
    edit(repo, BENCH_UNIT, "oneshot", f"oneshot\n{line}")
    assert check(repo, capsys) == (0, [])


def test_a_drop_in_that_removes_the_writer_is_seen_and_one_for_an_instance_is_refused(repo, capsys):
    for unit in ("bench@.service", "bench@blue.service"):
        (repo / f"units/{unit}.d").mkdir()
    (repo / "units/bench@.service.d/10-quiet.conf").write_text("[Service]\nExecStopPost=")
    (repo / "units/bench@blue.service.d/10-quiet.conf").write_text("[Service]\nExecStopPost=")
    code, problems = check(repo, capsys)
    assert code == 1 and any("0 ExecStopPost= lines run" in line for line in problems)
    assert any("only drop-ins of a rendered service are read" in line for line in problems)


def test_a_rendered_unit_with_no_component_file_is_refused(repo, capsys):
    (repo / "units/stray.service").write_text("[Service]\nExecStart=/bin/stray")
    assert check(repo, capsys) == (
        1,
        ["stray.service: rendered, but no component file has origin systemd:stray.service"],
    )


@pytest.mark.parametrize(("folder", "said"), [("rows", "no component files"), ("units", "no rendered units")])
def test_an_empty_directory_never_passes(repo, capsys, folder, said):
    for path in (repo / folder).iterdir():
        path.unlink()
    code, problems = check(repo, capsys)
    assert code == 1 and any(said in line for line in problems)


# ── status ─────────────────────────────────────────────────────────────────────────────────────

#: S3's clock, set far from this host's so that using the host's would show.
S3_NOW = datetime(2031, 5, 1, 12, 0, tzinfo=timezone.utc)


class Aws:
    """S3 and CloudWatch, with every write in order in `calls`."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, datetime]] = {}
        self.denied: set[str] = set()
        self.puts_left = 99
        self.calls: list = []

    def record(self, name, status="ok", age=1, body=None, **more):
        made = fleet_check_result.build(
            check_id=name, label=name, status=status, summary=f"{name} says {status}", cadence_minutes=None
        )
        body = json.dumps(made | more).encode() if body is None else body
        self.objects[fleet_check_result.key_for(name)] = (body, S3_NOW - timedelta(minutes=age))

    def get_object(self, *, Bucket, Key):
        assert Bucket == BUCKET
        code = "AccessDenied" if Key in self.denied else None if Key in self.objects else "NoSuchKey"
        if code:
            raise ClientError({"Error": {"Code": code, "Message": "token=hunter2"}}, "GetObject")
        body, modified = self.objects[Key]
        headers = {"date": format_datetime(S3_NOW, usegmt=True)}
        return {"Body": io.BytesIO(body), "LastModified": modified, "ResponseMetadata": {"HTTPHeaders": headers}}

    def put_object(self, *, Bucket, Key, Body, ContentType):
        if self.puts_left == 0:
            raise ClientError({"Error": {"Code": "SlowDown", "Message": ""}}, "PutObject")
        self.puts_left -= 1
        self.objects[Key] = (Body, S3_NOW)
        self.calls.append("record")

    def put_metric_data(self, *, Namespace, MetricData):
        (point,) = MetricData
        assert (Namespace, point["MetricName"]) == ("Example/Ops", "components_bad")
        self.calls.append(point["Value"])

    def own(self):
        return json.loads(self.objects[fleet_check_result.key_for("components_status")][0])


def delivery(ok=True, **fields) -> alerts.PublishResult:
    """What krepis returns: a chat send names its destination, a tracked-only hold is `ok` without one."""
    fields.setdefault("telegram_destination", alerts.DESTINATION_OPERATOR_CHAT)
    return alerts.PublishResult(telegram=alerts.ChannelResult(ok=ok), **fields)


@pytest.fixture
def aws(monkeypatch):
    fake = Aws()
    for name in ("nightly", "bench-blue", "swap"):
        fake.record(name)
    monkeypatch.setattr(components, "aws_client", lambda service, region: fake)
    # The real alarm would outlive the call and end the test run.
    monkeypatch.setattr(components, "die_after", lambda seconds: None)
    monkeypatch.setenv(fleet_check_result.ALLOW_TEST_WRITES_ENV, "1")
    return fake


@pytest.fixture
def publish(monkeypatch, aws):
    def sent(message, **_):
        aws.calls.append(message.split(" is ")[0])
        return delivery()

    fake = create_autospec(alerts.publish, side_effect=sent)
    monkeypatch.setattr(components.alerts, "publish", fake)
    return fake


def status(repo) -> int:
    target = ["--bucket", BUCKET, "--namespace", "Example/Ops", "--region", "eu-west-1"]
    return components.main(["status", "--rows", str(repo / "rows"), *target])


def messages(publish) -> list[str]:
    said = [call.args[0] for call in publish.call_args_list]
    publish.reset_mock()
    return said


def test_healthy_components_publish_zero_and_no_message(repo, aws, publish):
    assert status(repo) == 0
    assert aws.calls == ["record", 0]
    assert aws.own()["status"] == "ok" and aws.own()["findings"] == []


@pytest.mark.parametrize(
    ("change", "state"),
    [
        (lambda aws: aws.objects.pop(fleet_check_result.key_for("nightly")), "missing"),
        (lambda aws: aws.denied.add(fleet_check_result.key_for("nightly")), "unreadable"),
        (lambda aws: aws.record("nightly", body=b"[1, "), "unreadable"),
        (lambda aws: aws.record("nightly", status="ok", body=b'{"check_id": "nightly"}'), "unreadable"),
        (lambda aws: aws.record("nightly", status="attention", body=b'{"status": "great"}'), "unreadable"),
        (lambda aws: aws.record("nightly", check_id="swap"), "misplaced"),
        (lambda aws: aws.record("nightly", age=1506), "stale"),
        (lambda aws: aws.record("nightly", status="attention"), "attention"),
        (lambda aws: aws.record("nightly", status="error"), "error"),
    ],
)
def test_every_way_a_component_is_not_proven_healthy_is_counted_and_told_once(repo, aws, publish, change, state):
    change(aws)
    assert status(repo) == 0
    assert aws.calls == ["record", 1, "nightly", "record"]
    assert [(item["key"], item["state"]) for item in aws.own()["findings"]] == [("nightly", state)]
    call = publish.call_args
    assert call.args[0].startswith(f"nightly is {state}")
    assert call.kwargs["action"] == "journalctl -u nightly.service; Rerun it by hand."
    assert call.kwargs["dedup_bucket"] == BUCKET
    assert "hunter2" not in str(publish.call_args_list) + str(aws.objects)
    assert status(repo) == 0
    assert aws.calls[4:] == ["record", 1]


def test_age_has_a_grace_and_an_event_driven_component_has_no_age_limit(repo, aws, publish):
    aws.record("nightly", age=1504)
    aws.record("swap", age=999_999)
    assert status(repo) == 0 and aws.calls == ["record", 0]


def test_a_message_carries_what_the_check_found_so_it_names_the_action(repo, aws, publish):
    aws.record("nightly", status="attention", findings=[{"key": "a", "detail": "Raise the cap."}, {"key": "b"}])
    status(repo)
    assert messages(publish) == ["nightly is attention: nightly says attention\n- Raise the cap."]


@pytest.mark.parametrize(
    "held",
    [
        delivery(telegram_destination=None),  # kept off the chat: tracked-only
        delivery(ok=False, telegram_destination=None, chat_cooldown_held=True),
        delivery(ok=False),
        delivery(streak_held=True),
        alerts.AlertDeliveryError("no channel"),
    ],
)
def test_a_message_that_did_not_reach_the_chat_is_sent_again(repo, aws, publish, held):
    aws.record("nightly", status="error")
    sent, publish.side_effect = publish.side_effect, [held]
    assert status(repo) == 0
    publish.side_effect = sent
    first = publish.call_args.kwargs["dedup_key"]
    assert status(repo) == 0
    assert publish.call_args.kwargs["dedup_key"] == first
    messages(publish)
    status(repo)
    assert messages(publish) == []


def test_a_sent_message_that_could_not_be_marked_repeats_with_the_key_the_chat_cooldown_holds(repo, aws, publish):
    aws.record("nightly", status="error")
    aws.puts_left = 1
    assert status(repo) == 1
    first = publish.call_args.kwargs
    aws.puts_left = 99
    assert status(repo) == 0
    again = publish.call_args.kwargs
    assert first["dedup_key"] == again["dedup_key"]
    assert (again["chat_cooldown"], again["dedup_window_min"]) == ("key", 0)


def test_a_recovery_clears_the_message_once_and_a_relapse_is_told_again(repo, aws, publish):
    aws.record("nightly", status="error")
    status(repo)
    opened = publish.call_args.kwargs
    aws.record("nightly")
    status(repo)
    cleared = publish.call_args.kwargs
    assert (cleared["state"], cleared["identity_key"]) == ("cleared", opened["identity_key"])
    assert cleared["dedup_key"] != opened["dedup_key"]
    assert messages(publish) == ["nightly is error: nightly says error", "nightly is ok"]
    status(repo)
    assert messages(publish) == [] and aws.own()["findings"] == []
    aws.record("nightly", status="error")
    status(repo)
    assert publish.call_args.kwargs["dedup_key"] != opened["dedup_key"]


def test_a_recovery_nobody_was_told_about_the_start_of_is_silent(repo, aws, publish):
    aws.record("nightly", status="error")
    publish.side_effect = [delivery(ok=False)]
    status(repo)
    aws.record("nightly")
    status(repo)
    assert publish.call_count == 1 and aws.own()["findings"] == []


@pytest.mark.parametrize("end", ["pause", "retire"])
def test_a_pause_or_retirement_stops_the_grading_and_clears_the_message(repo, aws, publish, end):
    aws.record("nightly", status="error")
    status(repo)
    if end == "pause":
        edit(repo, NIGHTLY, "runbook", "paused_until: 2999-01-01\nrunbook")
    else:
        (repo / NIGHTLY).unlink()
        (repo / SHOP).unlink()
    status(repo)
    assert aws.calls[-3:] == [0, "nightly", "record"]
    assert messages(publish)[1].startswith(f"nightly is {'paused: ' if end == 'pause' else 'removed: '}")


def test_an_expired_pause_is_graded_again(repo, aws, publish):
    edit(repo, NIGHTLY, "runbook", "paused_until: 2020-01-01\nrunbook")
    aws.record("nightly", status="error")
    status(repo)
    assert aws.calls[1] == 1


def test_a_pass_that_measured_or_saved_nothing_publishes_no_number(repo, aws, publish, monkeypatch, capsys):
    own = fleet_check_result.key_for("components_status")
    aws.denied.add(own)  # what was already told is unknown
    assert status(repo) == 1
    aws.denied.clear()
    aws.puts_left = 0
    assert status(repo) == 1
    aws.puts_left = 99
    with monkeypatch.context() as rehearsed:
        rehearsed.setenv(rehearsal.PIPELINE_ROLE_ENV, "rehearsal")
        assert status(repo) == 1
    for name in ("nightly", "bench-blue", "swap"):
        edit(repo, f"rows/{name}.yaml", "owning_repo", "paused_until: 2999-01-01\nowning_repo")
    assert status(repo) == 1
    (repo / "rows/components_status.yaml").unlink()
    assert status(repo) == 1
    for path in (repo / "rows").iterdir():
        path.unlink()
    assert status(repo) == 1
    assert aws.calls == [] and messages(publish) == []
    assert "hunter2" not in "".join(capsys.readouterr())


def test_a_malformed_own_record_repeats_the_message_instead_of_stopping(repo, aws, publish):
    aws.record("nightly", status="error")
    status(repo)
    aws.record("components_status", body=b"{}")
    assert status(repo) == 0
    assert len(messages(publish)) == 2
