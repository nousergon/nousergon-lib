"""The spend monitor. Each test names the production failure it catches. All names and figures are invented."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import boto3
import pytest
import requests
import yaml
from botocore.client import BaseClient
from botocore.exceptions import ClientError
from hypothesis import given
from hypothesis import strategies as st
from moto import mock_aws

from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV
from nousergon_lib.run_check import ATTENTION_EXIT, PAGING_EXIT, derive
from nousergon_lib.spend import monitor
from nousergon_lib.spend.meters import DEEPINFRA_USAGE_URL
from nousergon_lib.spend.models import DeepInfraSource, Document, LastRead, Row, SpendConfig, SpendError
from nousergon_lib.spend.store import DocumentStore

NOW = datetime(2031, 12, 14, 15, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)


def line(name: str, **change: object) -> dict[str, object]:
    return {"meter": "deepinfra", "line": name, "label": name.title(), "secret": f"/example/{name}",
            "budget_usd": 20.0, "alert_at_percent": [80.0, 100.0], "max_unread_hours": 3.0, **change}


CONFIG = {
    "check_id": "example-spend", "checks_bucket": "example-bucket", "cadence_minutes": 60, "grace_minutes": 30,
    "document": "s3://example-bucket/spend/", "sources": [line("models"), line("images")],
}


class World:
    """DeepInfra's answers and a real S3 API (moto), which enforces conditional writes."""

    def __init__(self) -> None:
        self.s3 = boto3.client("s3", "us-east-1")
        self.s3.create_bucket(Bucket="example-bucket")
        self.answers: dict[str, tuple[int, bytes]] = {}
        self.urls: list[str | None] = []
        self.config = SpendConfig.model_validate(CONFIG)

    def send(self, _session: requests.Session, request: requests.PreparedRequest, **_: object) -> requests.Response:
        self.urls.append(request.url)
        response = requests.Response()
        response.status_code, response._content = self.answers[request.headers["Authorization"]]
        return response

    def bill(self, now: datetime, **cents: object) -> None:
        """What DeepInfra bills each line; ``None`` refuses its key, bytes are a raw answer."""
        for name, value in {"models": 100, "images": 100, **cents}.items():
            month = {"period": now.strftime("%Y.%m"), "total_cost": value, "items": []}
            body = value if isinstance(value, bytes) else json.dumps({"months": [month]}).encode()
            self.answers[f"Bearer value-of-/example/{name}"] = (401 if value is None else 200, body)

    def run(self, now: datetime, *, publish: bool = True, store: DocumentStore | None = None,
            daily: tuple[str, ...] = (), **cents: object) -> tuple[str, dict[str, str]]:
        """One run: the verdict and its findings."""
        self.bill(now, **cents)
        store = store or DocumentStore(self.config, self.s3)
        measured, reported = monitor.measure(self.config, store, now, "run-1", lambda name: f"value-of-{name}",
                                             publish=publish)
        status, _, findings = derive(measured, ("line:models", "line:images", "document", *daily), now, now)
        if reported and status != "error":  # as run_check does
            store.save(reported)
        assert "value-of" not in str(measured)
        return status, {finding["key"]: finding["detail"] for finding in findings}

    def raw(self, period: str = "2031-12") -> bytes:
        return self.s3.get_object(Bucket="example-bucket", Key=f"spend/{period}.json")["Body"].read()

    def put(self, document: dict[str, object], period: str = "2031-12") -> bytes:
        body = json.dumps(document).encode()
        self.s3.put_object(Bucket="example-bucket", Key=f"spend/{period}.json", Body=body)
        return body


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch):
    for name, value in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_REGION": "us-east-1"}.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        world = World()
        monkeypatch.setattr(requests.Session, "send", lambda session, request, **k: world.send(session, request, **k))
        yield world


def praxis_spend(document: bytes, provider: str, now: datetime) -> tuple[float, str] | None:
    """The admission rule of the document's reader, praxis ``budget.rollup_meter``: the row's spend and
    its age stamp, or ``None`` for unknown, which admits nothing."""
    doc = json.loads(document)
    row = next((r for r in doc["providers"] if r["key"] == provider), None)
    if doc["period"] != now.strftime("%Y-%m") or row is None or row["status"] != "ok":
        return None
    return row["mtd_cost_usd"], doc["as_of"]


def test_deepinfra_cents_reach_the_reader_as_dollars_with_the_run_time(world: World) -> None:
    assert world.run(NOW, models=283) == ("ok", {})
    assert praxis_spend(world.raw(), "models", NOW) == (2.83, "2031-12-14T15:00:00Z")
    assert world.urls[0] == f"{DEEPINFRA_USAGE_URL}?from=2031.12"


@pytest.mark.parametrize("answer", [
    None, "283", 2.5, True, -1, b"", b"{}", b'{"months": []}', b'{"months": [{"period": "2031.12"}]}',
    b'{"months": [{"total_cost": 283}]}', b'{"months": [{"period": "2031.11", "total_cost": 283}]}',
    b'{"months": [{"period": "2031.12", "total_cost": 283}, {"period": "2031.12", "total_cost": 1}]}',
    b'{"months": [{"period": "2031.12", "total_co',
])
def test_a_failed_read_is_unknown_to_the_reader_not_zero_and_not_the_old_figure(world: World, answer: object) -> None:
    world.run(NOW, models=283)
    world.run(NOW + HOUR, models=answer)
    assert praxis_spend(world.raw(), "models", NOW) is None
    assert praxis_spend(world.raw(), "images", NOW) == (1.0, "2031-12-14T16:00:00Z")


def test_a_line_over_budget_does_not_stay_red_and_hide_the_next_one(world: World) -> None:
    assert world.run(NOW, models=1500) == ("ok", {})
    status, findings = world.run(NOW + HOUR, models=2100)
    assert (status, list(findings)) == ("attention", ["line:models"])
    assert "$21.00 of $20.00, 105% of the month's budget. It passed 80%, 100%" in findings["line:models"]
    assert world.run(NOW + 2 * HOUR, models=2150) == ("ok", {})
    status, findings = world.run(NOW + 3 * HOUR, models=2200, images=1600)
    assert (status, list(findings)) == ("attention", ["line:images"])


def test_two_lines_that_cross_in_one_run_are_both_reported(world: World) -> None:
    world.run(NOW)
    assert list(world.run(NOW + HOUR, models=1600, images=2000)[1]) == ["line:images", "line:models"]


def test_a_crossing_that_was_not_reported_yet_is_reported_even_when_the_line_is_now_unread(world: World) -> None:
    world.bill(NOW, models=2100)
    monitor.measure(world.config, DocumentStore(world.config, world.s3), NOW, "run-1", lambda name: f"value-of-{name}",
                    publish=True)  # killed here, before the record
    status, findings = world.run(NOW + HOUR, models=None)
    assert status == "attention" and "not read (HTTP 401" in findings["line:models"]
    assert "It passed 80%, 100%" in findings["line:models"]
    assert world.run(NOW + 2 * HOUR, models=2100) == ("ok", {})


def test_a_dip_to_zero_is_not_stored_and_does_not_repeat_the_crossing(world: World) -> None:
    world.run(NOW, models=2100)
    assert world.run(NOW + HOUR, models=0)[0] == "ok"  # unread, and stated from the last good reading
    assert praxis_spend(world.raw(), "models", NOW) is None
    assert world.run(NOW + 2 * HOUR, models=2100) == ("ok", {})


def test_a_raised_budget_can_be_passed_again(world: World) -> None:
    world.run(NOW, models=2100)
    world.config = SpendConfig.model_validate({**CONFIG, "sources": [line("models", budget_usd=100.0), line("images")]})
    assert world.run(NOW + HOUR, models=2100) == ("ok", {})
    assert "It passed 80%:" in world.run(NOW + 2 * HOUR, models=8100)[1]["line:models"]


def test_a_first_reading_of_the_month_that_is_already_over_is_reported(world: World) -> None:
    assert world.run(NOW, models=2100)[0] == "attention"  # a new install: no document at all
    january = datetime(2032, 1, 2, tzinfo=timezone.utc)
    assert "It passed 80%, 100%" in world.run(january, models=2100)[1]["line:models"]
    assert world.run(january + HOUR, models=2100) == ("ok", {})


def test_a_document_the_caller_may_not_read_is_not_taken_for_a_first_run(world: World) -> None:
    world.run(NOW, models=2100)
    stored = world.raw()
    store = DocumentStore(world.config, world.s3)
    denied = ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
    with patch.object(world.s3, "get_object", side_effect=denied):
        status, findings = world.run(NOW + HOUR, store=store, models=2100)
    assert status == "error" and "S3 answered AccessDenied" in findings["document"]
    with pytest.raises(SpendError, match="is not known"):
        store.save(Document.model_validate_json(stored))
    assert world.raw() == stored


def test_a_lost_document_repeats_a_crossing_and_never_hides_one(world: World) -> None:
    world.run(NOW, models=2100)
    world.s3.delete_object(Bucket="example-bucket", Key="spend/2031-12.json")
    assert world.run(NOW + HOUR, models=2100)[0] == "attention"


def test_a_budget_lowered_below_what_is_spent_is_reported(world: World) -> None:
    world.run(NOW, models=1500)
    world.config = SpendConfig.model_validate({**CONFIG, "sources": [line("models", budget_usd=10.0), line("images")]})
    assert "It passed 80%, 100%" in world.run(NOW + HOUR, models=1500)[1]["line:models"]


@given(st.lists(st.floats(0, 500), min_size=1, max_size=12), st.lists(st.floats(0.1, 400), min_size=1, max_size=4))
def test_however_many_runs_are_missed_each_threshold_is_reported_once(costs: list[float], thresholds: list[float]) -> None:
    source = DeepInfraSource.model_validate(line("models", alert_at_percent=thresholds))
    upto, reported = 0.0, []
    for cost in sorted(costs):
        read = LastRead(at=NOW, mtd_cost_usd=cost, budget_usd=100.0)
        row = Row(key="models", label="Models", status="ok", mtd_cost_usd=cost, budget_usd=100.0, error=None,
                  last_read=read, reported_percent=upto)
        if found := monitor.passed(source, row, NOW):
            reported, upto = reported + found, read.percent
    assert reported == [percent for percent in sorted(thresholds) if percent <= read.percent]


@pytest.mark.parametrize("damage", [
    {"period": "2031-10"}, {"check_id": "another"}, {"providers": None}, {"as_of": "2031-12-14T15:00:00"},
    {"unheard_of": 1}, {"providers": [{"key": "models"}]},
])
def test_an_unreadable_document_is_an_error_and_never_no_previous_reading(world: World, damage: dict[str, object]) -> None:
    world.run(NOW, models=2100)
    stored = world.put({**json.loads(world.raw()), **damage})
    status, findings = world.run(NOW + HOUR, models=2100)
    assert (status, sorted(findings)) == ("error", ["document", "line:images", "line:models"])
    assert "$21.00 of $20.00" in findings["line:models"] and "passed" not in findings["line:models"]
    assert world.raw() == stored


def test_an_overtaken_run_does_not_put_its_older_figures_back(world: World) -> None:
    world.run(NOW)
    old = DocumentStore(world.config, world.s3)
    slow_load = old.load

    def load_then_wait(now: datetime) -> Document | None:
        found = slow_load(now)
        world.run(NOW + HOUR, models=1500)
        return found

    old.load = load_then_wait  # type: ignore[method-assign]
    status, findings = world.run(NOW + timedelta(minutes=1), store=old, models=200)
    assert status == "error" and "S3 answered PreconditionFailed" in findings["document"]
    assert praxis_spend(world.raw(), "models", NOW) == (15.0, "2031-12-14T16:00:00Z")


def test_two_first_runs_do_not_overwrite_each_other(world: World) -> None:
    late = DocumentStore(world.config, world.s3)
    assert late.load(NOW) is None
    world.run(NOW)
    document = Document.model_validate_json(world.raw())
    with pytest.raises(SpendError, match="PreconditionFailed"):
        late.save(document)


def test_a_crossing_that_could_not_be_stored_is_reported_again(world: World) -> None:
    store = DocumentStore(world.config, world.s3)

    def fail(document: Document) -> None:
        raise ConnectionError("secret-host refused")

    store.save = fail  # type: ignore[method-assign]
    status, findings = world.run(NOW, store=store, models=2100)
    assert status == "error" and "It passed" in findings["line:models"]
    assert "ConnectionError at" in findings["document"] and "secret-host" not in findings["document"]
    assert world.run(NOW + HOUR, models=2100)[0] == "attention"


def test_a_blip_is_not_an_alarm_but_a_blind_meter_is_even_across_a_month_end(world: World) -> None:
    start = datetime(2031, 12, 31, 22, tzinfo=timezone.utc)
    seen = [world.run(start + hour * HOUR, models=100 if hour == 0 else None)[0] for hour in range(6)]
    assert seen == ["ok", "ok", "ok", "ok", "error", "error"]


def test_a_line_that_was_never_read_is_an_error_at_once(world: World) -> None:
    status, findings = world.run(NOW, models=None)
    assert status == "error" and "no good reading (HTTP 401" in findings["line:models"]


def test_a_line_without_a_daily_warning_keeps_the_published_row_shape(world: World) -> None:
    assert world.run(NOW) == ("ok", {})
    assert json.loads(world.raw())["providers"][0] == {
        "key": "models", "label": "Models", "status": "ok", "mtd_cost_usd": 1.0, "budget_usd": 20.0,
        "error": None, "reported_percent": 0.0,
        "last_read": {"at": "2031-12-14T15:00:00Z", "mtd_cost_usd": 1.0, "budget_usd": 20.0},
    }


def test_daily_warning_uses_the_latest_reading_before_utc_midnight_and_prunes_history(world: World) -> None:
    world.config = SpendConfig.model_validate({
        **CONFIG, "sources": [line("models", budget_usd=1000, daily_alert_usd=10), line("images")],
    })
    daily = ("daily_models",)
    midnight = NOW.replace(hour=0)
    old = NOW - timedelta(days=4)
    morning, evening = midnight - 16 * HOUR, midnight - timedelta(minutes=40)
    for at, cents in [(old, 2000), (morning, 3000), (evening, 4000)]:
        world.run(at, daily=daily, models=cents)
    assert world.run(midnight, daily=daily, models=4999) == ("ok", {})
    for at, cents, dollars in [(NOW, 5000, "10.00"), (NOW + HOUR, 6100, "21.00")]:
        assert world.run(at, daily=daily, models=cents) == (
            "attention", {"daily_models": f"Models: ${dollars} spent today (UTC), over the $10.00 daily warning"},
        )
    models, images = json.loads(world.raw())["providers"]
    assert models["readings"] == [
        {"at": at.isoformat().replace("+00:00", "Z"), "mtd_cost_usd": usd}
        for at, usd in [(morning, 30), (evening, 40), (midnight, 49.99), (NOW, 50), (NOW + HOUR, 61)]
    ]
    assert "readings" not in images


def test_daily_warning_fails_closed_without_a_fresh_read_or_a_recent_day_start(world: World) -> None:
    world.config = SpendConfig.model_validate({**CONFIG, "sources": [line("models", daily_alert_usd=10), line("images")]})
    daily = ("daily_models",)
    world.run(NOW - timedelta(days=4), daily=daily, models=100)
    status, findings = world.run(NOW, daily=daily, models=100)
    assert status == "error" and "no reading before today's UTC start" in findings["daily_models"]
    assert world.run(NOW + HOUR, daily=daily, models=100)[0] == "error"  # today's own reads cannot seed today
    tomorrow = NOW + timedelta(days=1) - HOUR
    status, findings = world.run(tomorrow, daily=daily, models=None)
    assert status == "error" and "current month-to-date spend could not be read" in findings["daily_models"]
    assert world.run(tomorrow + HOUR, daily=daily, models=1100)[0] == "attention"


def test_daily_warning_keeps_its_day_identity_and_resets_even_if_the_next_day_is_already_over(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    monkeypatch.setattr(monitor, "ssm_secret", lambda name, region: f"value-of-{name}")
    path = tmp_path / "config.yaml"
    path.write_text(json.dumps({
        **CONFIG, "sources": [line("models", budget_usd=1000, daily_alert_usd=10), line("images")],
    }))
    first = NOW.replace(day=1, hour=23)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz)

    monkeypatch.setattr(monitor, "datetime", Clock)
    monkeypatch.setattr("nousergon_lib.run_check.datetime", Clock)
    for at, cents, spent in [(first, 1200, 12), (first + timedelta(minutes=30), 1300, 13), (first + HOUR, 2300, 10)]:
        world.bill(at, models=cents)
        assert monitor.main(["--config", str(path), "--publish"]) == ATTENTION_EXIT
        record = world.s3.get_object(Bucket="example-bucket", Key="ops/checks/example-spend/latest.json")
        finding, = json.loads(record["Body"].read())["findings"]
        assert finding["key"] == "daily_models" and finding["condition"] == f"daily_models_{at.date()}"
        assert f"${spent}.00 spent today" in finding["detail"]


def test_a_failed_last_save_before_midnight_does_not_prevent_a_daily_warning(world: World) -> None:
    world.config = SpendConfig.model_validate({
        **CONFIG, "sources": [line("models", budget_usd=1000, daily_alert_usd=10), line("images")],
    })
    daily = ("daily_models",)
    midnight = NOW.replace(hour=0)
    world.run(midnight - 2 * HOUR, daily=daily, models=3000)
    stored = world.raw()
    store = DocumentStore(world.config, world.s3)
    denied = ClientError({"Error": {"Code": "SlowDown"}}, "PutObject")
    with patch.object(world.s3, "put_object", side_effect=denied):
        status, findings = world.run(midnight - HOUR, daily=daily, store=store, models=4000)
    assert status == "error" and "SlowDown" in findings["document"]
    assert world.raw() == stored
    assert world.run(midnight, daily=daily, models=5000) == (
        "attention", {"daily_models": "Models: $20.00 spent today (UTC), over the $10.00 daily warning"},
    )


def test_an_older_run_loading_after_a_newer_save_does_not_drop_that_daily_reading(world: World) -> None:
    world.config = SpendConfig.model_validate({**CONFIG, "sources": [line("models", daily_alert_usd=10), line("images")]})
    daily = ("daily_models",)
    world.run(NOW, daily=daily, models=100)
    stored = world.raw()
    status, findings = world.run(NOW - HOUR, daily=daily, models=100)
    assert status == "error" and "a newer run" in findings["document"]
    assert world.raw() == stored


def test_a_dry_run_writes_nothing(world: World) -> None:
    assert world.run(NOW, publish=False)[0] == "ok"
    assert "Contents" not in world.s3.list_objects_v2(Bucket="example-bucket")


def test_the_command_reads_the_key_by_its_full_name_and_publishes_only_when_told(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    path = tmp_path / "config.yaml"
    path.write_text(json.dumps(CONFIG))
    for name in ("models", "images"):
        boto3.client("ssm", "us-east-1").put_parameter(
            Name=f"/example/{name}", Value=f"value-of-/example/{name}", Type="SecureString")
    world.bill(datetime.now(timezone.utc))
    assert monitor.main(["--config", str(path)]) == 1
    assert "Contents" not in world.s3.list_objects_v2(Bucket="example-bucket")
    assert monitor.main(["--config", str(path), "--publish"]) == 0
    record = world.s3.get_object(Bucket="example-bucket", Key="ops/checks/example-spend/latest.json")
    assert json.loads(record["Body"].read())["status"] == "ok"


class Killed(BaseException):
    pass


@pytest.mark.parametrize("fault", [ClientError({"Error": {"Code": "SlowDown"}}, "PutObject"), Killed()])
@pytest.mark.parametrize("applied", [False, True])
@pytest.mark.parametrize("put", [1, 2, 3])
def test_a_crossing_is_never_lost_when_a_run_fails_or_is_killed_at_any_write(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, put: int, applied: bool, fault: BaseException
) -> None:
    """The writes of a crossing run are the document, the record, the mark. ``applied``: S3 stored it anyway."""
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    monkeypatch.setattr(monitor, "ssm_secret", lambda name, region: f"value-of-{name}")
    (path := tmp_path / "config.yaml").write_text(json.dumps(CONFIG))
    now = datetime.now(timezone.utc)
    real, puts, dead = BaseClient._make_api_call, [], []

    def call(client: BaseClient, operation: str, params: dict[str, object]) -> object:
        if dead:
            raise fault
        puts.extend([operation] if operation == "PutObject" else [])
        faulty = operation == "PutObject" and len(puts) == put
        answer = real(client, operation, params) if applied or not faulty else None
        if faulty:
            dead.extend([True] if isinstance(fault, Killed) else [])  # a killed process writes nothing more
            raise fault
        return answer

    def run(cents: int) -> tuple[int, bool]:
        """The exit status, and whether the record now names the crossing."""
        world.bill(now, models=cents)
        code = monitor.main(["--config", str(path), "--publish"])
        record = world.s3.get_object(Bucket="example-bucket", Key="ops/checks/example-spend/latest.json")
        return code, b"It passed 80%, 100%" in record["Body"].read()

    assert run(100) == (0, False)
    with patch.object(BaseClient, "_make_api_call", call):
        world.bill(now, models=2100)
        assert monitor.main(["--config", str(path), "--publish"]) == 1
    assert len(puts) >= put
    assert praxis_spend(world.raw(now.strftime("%Y-%m")), "models", now)[0] in (1.0, 21.0)
    if (put, applied) != (3, True):  # there the record was published and the mark stored: nothing to repeat
        assert run(2100) == (PAGING_EXIT, True)
    assert run(2100) == (0, False)


@pytest.mark.parametrize("fault", [KeyboardInterrupt(), RuntimeError()])
def test_a_crossing_is_reported_by_the_next_run_when_the_verdict_fails_after_measuring(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fault: BaseException
) -> None:
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    monkeypatch.setattr(monitor, "ssm_secret", lambda name, region: f"value-of-{name}")
    (path := tmp_path / "config.yaml").write_text(json.dumps(CONFIG))
    world.bill(datetime.now(timezone.utc), models=2100)

    def run() -> tuple[int, str, bool]:
        code = monitor.main(["--config", str(path), "--publish"])
        record = world.s3.get_object(Bucket="example-bucket", Key="ops/checks/example-spend/latest.json")
        body = record["Body"].read()
        return code, json.loads(body)["status"], b"It passed 80%, 100%" in body

    def broken(*_args: object) -> None:
        raise fault

    with monkeypatch.context() as patched:
        patched.setattr("nousergon_lib.run_check.derive", broken)
        code, status, named = run()
    assert (code != 0, status, named) == (True, "error", False)
    assert run() == (PAGING_EXIT, "attention", True)
    assert run() == (0, "ok", False)


@pytest.mark.parametrize(("change", "reason"), [
    ({12345678: "x"}, "top level: invalid_key"),
    ({"sources": [{12345678: "x"}]}, "sources.0: invalid_key"),
    ({"sources": {"hidden-value": 1}}, "sources: list_type"),
    ({"check_id": ["hidden-value"]}, "check_id: string_type"),
    ({"hidden-value": 1}, "extra_forbidden"),
    ({"sources": []}, "sources: too_short"),
    ({"sources": [line("models"), line("models")]}, "value_error"),
    ({"sources": [line("models", budget_usd=float("inf"))]}, "sources.0.budget_usd: finite_number"),
    ({"sources": [line("models", daily_alert_usd=0)]}, "sources.0.daily_alert_usd: greater_than"),
    ({"sources": [line("models", daily_alert_usd=-1)]}, "sources.0.daily_alert_usd: greater_than"),
    ({"sources": [line("models", alert_at_percent=[])]}, "sources.0.alert_at_percent: too_short"),
])
def test_a_refused_config_names_the_place_and_never_the_value(
    change: dict[object, object], reason: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({**CONFIG, **change}))
    assert monitor.main(["--config", str(path), "--publish"]) == 1
    output = "".join(capsys.readouterr())
    assert reason in output and "hidden-value" not in output and "12345678" not in output


@pytest.mark.parametrize(("text", "reason"), [
    ("a: 'hidden-value", "ScannerError at line"), ("a: 1\na: hidden-value", "DuplicateKeyError at line"),
    ("a: " + "[" * 5000, "RecursionError at"),
])
def test_a_config_that_is_not_yaml_is_refused_without_its_text(
    text: str, reason: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    assert monitor.main(["--config", str(path), "--publish"]) == 1
    output = "".join(capsys.readouterr())
    assert reason in output and "hidden-value" not in output
