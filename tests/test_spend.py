"""The spend monitor. Each test names the production failure it catches. All names and figures are invented."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import boto3
import pytest
import requests
from botocore.exceptions import ClientError
from hypothesis import given
from hypothesis import strategies as st
from moto import mock_aws

from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV
from nousergon_lib.run_check import derive
from nousergon_lib.spend import monitor
from nousergon_lib.spend.meters import DEEPINFRA_USAGE_URL
from nousergon_lib.spend.models import Document, LastRead, SpendConfig, SpendError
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
            **cents: object) -> tuple[str, dict[str, str]]:
        """One run: the verdict and its findings."""
        self.bill(now, **cents)
        measured = monitor.measure(self.config, store or DocumentStore(self.config, self.s3), now, "run-1",
                                   lambda name: f"value-of-{name}", publish=publish)
        status, _, findings = derive(measured, ("line:models", "line:images", "document"), now)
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
    with pytest.raises(SpendError, match="was not read first"):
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
    before, reported = None, []
    for cost in sorted(costs):
        current = LastRead(at=NOW, mtd_cost_usd=cost, budget_usd=100.0)
        reported += monitor.passed(thresholds, before, current)
        before = current
    assert before is not None and reported == [percent for percent in sorted(thresholds) if percent <= before.percent]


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
        world.run(NOW + HOUR, models=1900)
        return found

    old.load = load_then_wait  # type: ignore[method-assign]
    status, findings = world.run(NOW + timedelta(minutes=1), store=old, models=200)
    assert status == "error" and "S3 answered PreconditionFailed" in findings["document"]
    assert praxis_spend(world.raw(), "models", NOW) == (19.0, "2031-12-14T16:00:00Z")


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


@pytest.mark.parametrize(("change", "reason"), [
    ({"check_id": ["hidden-value"]}, "check_id: string_type"),
    ({"hidden-value": 1}, "extra_forbidden"),
    ({"sources": []}, "sources: too_short"),
    ({"sources": [line("models"), line("models")]}, "value_error"),
    ({"sources": [line("models", budget_usd=float("inf"))]}, "sources.0.budget_usd: finite_number"),
    ({"sources": [line("models", alert_at_percent=[])]}, "sources.0.alert_at_percent: too_short"),
])
def test_a_refused_config_names_the_place_and_never_the_value(
    change: dict[str, object], reason: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(json.dumps({**CONFIG, **change}).replace("Infinity", ".inf"))
    assert monitor.main(["--config", str(path), "--publish"]) == 1
    output = "".join(capsys.readouterr())
    assert reason in output and "hidden-value" not in output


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
