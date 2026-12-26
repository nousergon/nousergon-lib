"""Each test names the production failure it prevents. All names are invented."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any

import boto3
import pytest
from moto import mock_aws

from nousergon_lib import alert_delivery
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV
from nousergon_lib.run_check import PAGING_EXIT

BUCKET = "example-bucket"
ARGS = ["--bus", "example-bus", "--log", f"s3://{BUCKET}/alerts/", "--identity", "example-host", "--bucket", BUCKET,
        "--cadence-minutes", "180", "--grace-minutes", "30", "--wait-seconds", "45"]
Deliver = Callable[[str], None]


@pytest.fixture
def bus(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """A bus whose ``deliver`` decides what lands in the log for each sent event; time passes only in sleeps."""
    state: dict[str, Any] = {"sent": [], "answer": {"FailedEntryCount": 0}, "deliver": lambda _detail: None}
    clock = [alert_delivery._now()]  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setattr(alert_delivery, "_now", lambda: clock[0])

    def sleep(seconds: float) -> None:
        clock[0] += alert_delivery.timedelta(seconds=seconds)

    monkeypatch.setattr(alert_delivery.time, "sleep", sleep)
    with mock_aws():
        real = boto3.client
        real("s3").create_bucket(Bucket=BUCKET)

        class Events:
            def put_events(self, *, Entries: list[dict[str, str]]) -> dict[str, object]:  # noqa: N803
                state["sent"] += Entries
                state["deliver"](Entries[0]["Detail"])
                return state["answer"]

        monkeypatch.setattr(boto3, "client", lambda name: Events() if name == "events" else real(name))
        yield state


def land(day: str, name: str) -> Deliver:
    return lambda detail: boto3.client("s3").put_object(
        Bucket=BUCKET, Key=f"alerts/dt={day}/{name}", Body=b'{"detail": {}}\n{"detail": ' + detail.encode() + b"}\n") and None


def today() -> str:
    return f"{alert_delivery._now():%Y-%m-%d}"  # pyright: ignore[reportPrivateUsage]


def record() -> dict[str, Any]:
    return json.loads(boto3.client("s3").get_object(Bucket=BUCKET, Key="ops/checks/alert-delivery/latest.json")["Body"].read())


def test_a_delivered_alert_reads_as_lost_or_is_not_a_coverage_marker(bus: dict[str, Any]) -> None:
    bus["deliver"] = land(today(), "a")
    assert (alert_delivery.main([*ARGS, "--publish"]), record()["status"]) == (0, "ok")
    [event] = bus["sent"]
    detail = json.loads(event["Detail"])
    assert (event["EventBusName"], event["DetailType"], detail["origin"], detail["severity"], detail["state"]) == (
        "example-bus", "nousergon.alert.v1", "alert-transport-liveness", "info", None)


def test_a_delivered_alert_reads_as_lost_just_after_midnight(bus: dict[str, Any]) -> None:
    midnight = alert_delivery._now().replace(hour=0, minute=0, second=10)  # pyright: ignore[reportPrivateUsage]
    land(f"{midnight - timedelta(days=1):%Y-%m-%d}", "a")("nonce")
    assert alert_delivery.Log(boto3.client("s3"), BUCKET, "alerts/", midnight).holds(b"nonce")


def test_another_alert_in_the_log_passes_for_the_probe(bus: dict[str, Any]) -> None:
    bus["deliver"] = lambda _detail: land(today(), "other")('{"body": "nonce=000000000000"}')
    assert (alert_delivery.main([*ARGS, "--publish"]), record()["status"]) == (PAGING_EXIT, "attention")


def test_a_bus_that_refuses_the_event_reads_as_healthy(bus: dict[str, Any]) -> None:
    bus["answer"], bus["deliver"] = {"FailedEntryCount": 1}, land(today(), "a")
    assert (alert_delivery.main([*ARGS, "--publish"]), record()["status"]) == (PAGING_EXIT, "attention")


def test_an_unreadable_log_reads_as_a_lost_alert(bus: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    args = [part.replace(f"s3://{BUCKET}", "s3://no-such-bucket") for part in ARGS]
    assert (alert_delivery.main([*args, "--publish"]), record()["status"]) == (1, "error")
    assert "NoSuchBucket" in capsys.readouterr().out


def test_looking_without_publish_sends_an_alert(bus: dict[str, Any]) -> None:
    assert alert_delivery.main(ARGS) == 1
    assert bus["sent"] == []
