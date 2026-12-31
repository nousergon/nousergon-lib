"""Each test names the production failure it prevents. All names are invented."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import boto3
import pytest
import requests
from moto import mock_aws

from nousergon_lib import healthchecks
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV

BUCKET, KEY = "example-bucket", "secret-api-key"
HOURLY = {"slug": "hourly", "name": "hourly", "timeout": 3600, "grace": 600, "manual_resume": False}
DAILY = {**HOURLY, "slug": "daily", "name": "daily", "timeout": 90000}


class Vendor:
    """The API as its code behaves: an upsert by slug, new checks unpinged, no channels for a read-only key."""

    def __init__(self) -> None:
        self.checks: list[dict[str, Any]] = []
        self.channels = [{"id": "c-1", "kind": "telegram", "name": "private-text"}, {"id": "c-2", "kind": "email"}]
        self.writes: list[str] = []
        self.pings: list[str] = []
        self.refuse: dict[str, int] = {}
        self.ignores: str | None = None
        self.drops_pings = self.filters_pings = False
        self.meanwhile: dict[str, Any] = {}
        self.adds_twin = False

    def add(self, settings: dict[str, Any], **more: Any) -> dict[str, Any]:
        ping_url = f"https://hc-ping.com/{settings['slug']}"
        self.checks.append({"status": "up", "channels": "c-1", "ping_url": ping_url, "desc": "", **settings, **more})
        return self.checks[-1]

    def request(self, _session: object, method: str, url: str, *, headers: dict[str, str], json: Any, timeout: float,
                allow_redirects: bool) -> requests.Response:
        assert timeout and not allow_redirects
        status, answer = 200, dict[str, Any]()
        if url.startswith("https://hc-ping.com/"):
            assert not headers, "the API key went to the ping host"
            self.pings.append(url.rpartition("/")[2])
            if self.adds_twin:
                _ = self.add(HOURLY, ping_url="https://hc-ping.com/twin")
                self.adds_twin = False
            for check in self.checks:
                if check["ping_url"] == url and not (self.drops_pings or self.filters_pings):
                    check["status"] = "up"
        else:
            assert headers == {"X-Api-Key": KEY}
            what = url.removeprefix("https://healthchecks.io/api/v3/")
            if method == "GET":
                answer = {"checks/": {"checks": self.checks}, "channels/": {"channels": self.channels}}[what]
            else:
                assert (method, what, json.pop("unique")) == ("POST", "checks/", ["slug"])
                self.writes.append(json["slug"])
                status = self.refuse.get(json["slug"], 200)
                known = [check for check in self.checks if check["slug"] == json["slug"]]
                answer = known[0] if known else self.add(json, status="new")
                if self.meanwhile:
                    answer.update(self.meanwhile)
                    del answer["timeout"]
                if "timeout" in json:
                    _ = answer.pop("schedule", None)
                answer.update({field: value for field, value in json.items() if field != self.ignores})
        reply = requests.Response()
        content = globals()["json"].dumps(answer).encode()
        if url.startswith("https://hc-ping.com/"):
            content = b"OK (rate limited)" if self.drops_pings else b"OK"
        reply.status_code, reply._content = status, content  # pyright: ignore[reportPrivateUsage]
        return reply


@pytest.fixture
def vendor(monkeypatch: pytest.MonkeyPatch) -> Iterator[Vendor]:
    found = Vendor()
    monkeypatch.setattr(requests.Session, "request", lambda *args, **kw: found.request(*args, **kw))
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket=BUCKET)
        yield found


def run(tmp_path: Path, capsys: pytest.CaptureFixture[str], *declared: dict[str, Any], most: int = 20,
        publish: bool = True) -> dict[str, Any]:
    """The exit status under `exit`, the verdict, and each finding's text by its key."""
    _ = (tmp_path / "checks.json").write_text(json.dumps(declared or [HOURLY, DAILY]))
    _ = (tmp_path / "key").write_text(f"{KEY}\n")
    code = healthchecks.main([
        "--checks", str(tmp_path / "checks.json"), "--api-key-file", str(tmp_path / "key"), "--channel", "telegram",
        "--max-checks", str(most), "--bucket", BUCKET, "--cadence-minutes", "1440", "--grace-minutes", "60",
        *(["--publish"] if publish else [])])
    printed = "".join(capsys.readouterr())
    assert KEY not in printed and "private-text" not in printed
    if not publish:
        return {"exit": code}
    stored = boto3.client("s3").get_object(Bucket=BUCKET, Key="ops/checks/healthchecks-sync/latest.json")["Body"].read()
    record = json.loads(stored)
    return {"exit": code, "status": record["status"], **{one["key"]: one["detail"] for one in record["findings"]}}


def test_a_merged_check_waits_for_a_person_to_create_it_and_a_job_that_never_ran_alarms_nobody(
        vendor: Vendor, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _ = vendor.add(HOURLY)
    assert run(tmp_path, capsys) == {"exit": 0, "status": "ok"}
    assert (vendor.writes, vendor.pings) == (["daily"], ["daily"])
    assert vendor.checks[1].items() >= {**DAILY, "channels": "c-1"}.items()
    assert run(tmp_path, capsys) == {"exit": 0, "status": "ok"}
    assert (vendor.writes, vendor.pings) == (["daily"], ["daily"]), "a second run changes nothing"


@pytest.mark.parametrize("held", [{"timeout": 60}, {"grace": 601}, {"channels": ""}, {"channels": "c-1,c-2"}, {"manual_resume": True}])
def test_a_setting_changed_by_hand_at_the_vendor_stays(
        vendor: Vendor, tmp_path: Path, capsys: pytest.CaptureFixture[str], held: dict[str, Any]) -> None:
    check = vendor.add({**HOURLY, **held})
    assert run(tmp_path, capsys, HOURLY)["exit"] == 0
    assert check.items() >= {**HOURLY, "channels": "c-1"}.items() and vendor.pings == []


def test_only_the_vendors_channel_learns_that_a_job_is_silent(
        vendor: Vendor, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _ = vendor.add(HOURLY, status="down")
    assert run(tmp_path, capsys, HOURLY)["hourly"] == "the job failed or is silent"


def test_a_first_ping_that_the_vendor_dropped_counts_as_armed(
        vendor: Vendor, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    vendor.drops_pings = True
    assert run(tmp_path, capsys, HOURLY)["status"] == "error"
    vendor.drops_pings, vendor.filters_pings = False, True
    assert "did not arm it" in run(tmp_path, capsys, HOURLY)["hourly"]
    vendor.checks.clear()
    vendor.adds_twin = True  # a person gives another check the same slug during that run
    assert "did not arm it" in run(tmp_path, capsys, HOURLY)["hourly"], "in the run that creates it"
    _ = vendor.checks.pop()
    vendor.filters_pings = False
    assert run(tmp_path, capsys, HOURLY)["status"] == "ok", "the next run arms it"
    assert vendor.pings == ["hourly"] * 4


def test_a_cron_schedule_that_a_person_set_is_lost(
        vendor: Vendor, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    check = vendor.add({**HOURLY, "schedule": "0 4 * * 6", "tz": "UTC"})
    del check["timeout"]
    assert "cron schedule" in run(tmp_path, capsys, HOURLY)["hourly"] and vendor.writes == vendor.pings == []


def test_a_cron_schedule_set_while_the_name_is_updated_is_lost(
        vendor: Vendor, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    check = vendor.add({**HOURLY, "name": "an old name"})
    vendor.meanwhile = {"schedule": "0 4 * * 6"}
    assert "another timeout" in run(tmp_path, capsys, HOURLY)["hourly"]
    assert (check["name"], check["schedule"]) == ("hourly", "0 4 * * 6")


def test_a_job_that_went_silent_without_a_channel_is_told_to_nobody(
        vendor: Vendor, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _ = vendor.add(HOURLY, status="down", channels="")
    assert "did not go to this channel" in run(tmp_path, capsys, HOURLY)["hourly"]


def test_what_only_a_person_may_settle_is_changed_or_passes(
        vendor: Vendor, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _ = vendor.add(HOURLY, status="paused"), vendor.add(DAILY), vendor.add(DAILY), vendor.add({**DAILY, "slug": "private-text"})
    found = run(tmp_path, capsys)
    assert (found.pop("exit"), found.pop("status")) == (3, "attention")
    assert sorted(found) == ["daily", "hourly", "project"]
    assert "paused" in found["hourly"] and "2 checks have this slug" in found["daily"] and "1 checks are not in" in found["project"]
    assert vendor.writes == vendor.pings == []


@pytest.mark.parametrize("change", ["no channel", "two channels", "over the limit"])
def test_checks_are_created_that_alarm_nobody_or_that_are_not_allowed(
        vendor: Vendor, tmp_path: Path, capsys: pytest.CaptureFixture[str], change: str) -> None:
    if change == "no channel":
        vendor.channels.pop(0)
    elif change == "two channels":
        vendor.channels.append({"id": "c-3", "kind": "telegram"})
    found = run(tmp_path, capsys, most=1 if change == "over the limit" else 20)
    assert (found["exit"], vendor.writes) == (3, []) and "project" in found


def test_one_refused_write_stops_the_others_or_passes(
        vendor: Vendor, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    vendor.refuse["hourly"] = 403
    found = run(tmp_path, capsys)
    assert found["exit"] == 1 and "HTTP 403" in found["hourly"] and "daily" not in found
    assert vendor.pings == ["daily"]


def test_a_setting_that_the_vendor_does_not_take_passes(
        vendor: Vendor, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    vendor.ignores = "grace"
    _ = vendor.add({**HOURLY, "grace": 1})
    assert "holds another grace" in run(tmp_path, capsys, HOURLY)["hourly"]


def test_a_ping_address_elsewhere_gets_a_request(
        vendor: Vendor, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _ = vendor.add(HOURLY, status="new", ping_url="https://hc-ping.com.example/hourly")
    assert run(tmp_path, capsys, HOURLY)["exit"] == 1 and vendor.pings == []


@pytest.mark.parametrize("declared", [
    [HOURLY, HOURLY], [{**HOURLY, "slug": "project"}], [{**HOURLY, "timeout": "3600"}], [{"slug": "hourly"}]])
def test_a_list_that_cannot_be_right_is_applied_in_part(
        vendor: Vendor, tmp_path: Path, capsys: pytest.CaptureFixture[str], declared: list[dict[str, Any]]) -> None:
    found = run(tmp_path, capsys, *declared)
    assert (found["exit"], found["status"], vendor.writes) == (1, "error", []) and "can't be read" in found["project"]


def test_a_dry_run_writes(vendor: Vendor, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _ = vendor.add(HOURLY, status="new")
    assert run(tmp_path, capsys, publish=False) == {"exit": 1} and vendor.writes == vendor.pings == []


def test_a_redirect_or_a_vendor_that_is_down_passes_or_takes_the_key(
        vendor: Vendor, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    moved = requests.Response()
    moved.status_code = 302
    monkeypatch.setattr(requests.Session, "request", lambda *_args, **_kw: moved)
    found = run(tmp_path, capsys)
    assert found["exit"] == 1 and "HTTP 302" in found["hourly"]
