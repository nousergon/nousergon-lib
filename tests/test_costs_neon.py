"""The Neon usage and controls check. All ids, names and figures are invented."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import requests
import yaml
from botocore.exceptions import ClientError

from nousergon_lib.costs import neon
from nousergon_lib.run_check import derive

NOW = datetime(2031, 3, 14, 12, 5, tzinfo=timezone.utc)
DAY = timedelta(days=1)
PERIOD = "2031-03-01T00:00:00Z"
A, B = "example-alpha-11111111", "example-beta-22222222"


def config(**change: Any) -> neon.NeonConfig:
    projects = {
        A: {
            "label": "alpha",
            "compute_cu_hours": 100.0,
            "transfer_gb": 10.0,
            "storage_gb": 5.0,
            "limits": "hard_quota",
            "quota_compute_time_seconds": 360000,
            "max_cu": 1.0,
            "awake_max_percent": 40.0,
        },
        B: {
            "label": "beta",
            "compute_cu_hours": 50.0,
            "transfer_gb": 10.0,
            "storage_gb": 5.0,
            "limits": "alert_only",
            "max_cu": 2.0,
        },
    }
    raw = {
        "check_id": "example-neon",
        "checks_bucket": "example-checks",
        "cadence_minutes": 1440,
        "grace_minutes": 120,
        "secret": "/example/NEON_API_KEY",
        "org_id": "org-example-1",
        "plan": "launch",
        "alert_at_percent": 80.0,
        "awake_days": 2,
        "snapshot_bucket": "example-bucket",
        "snapshot_key": "ops/example_neon/{day}.json",
        "projects": projects,
        **change,
    }
    return neon.NeonConfig.model_validate(raw)


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail_put = False

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, object]:  # noqa: N803
        if f"{Bucket}/{Key}" not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

        class Body:
            def read(inner) -> bytes:  # noqa: N805
                return self.objects[f"{Bucket}/{Key}"]

        return {"Body": Body()}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object:  # noqa: N803
        if self.fail_put:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject")
        self.objects[f"{Bucket}/{Key}"] = Body
        return {}

    def snapshot(self, day: str) -> dict[str, Any]:
        return json.loads(self.objects[f"example-bucket/ops/example_neon/{day}.json"])

    def store(self, at: datetime, active: dict[str, float], period: str = PERIOD, **entry: Any) -> None:
        body = {
            "checked_at": at.isoformat(),
            "projects": {
                pid: {"consumption_period_start": period, "raw": {"active_time_seconds": seconds}, **entry}
                for pid, seconds in active.items()
            },
        }
        self.objects[f"example-bucket/ops/example_neon/{at.date().isoformat()}.json"] = json.dumps(body).encode()


def project(pid: str, **change: Any) -> dict[str, Any]:
    return {
        "id": pid,
        "name": pid.split("-")[1],
        "org_id": "org-example-1",
        "consumption_period_start": PERIOD,
        "consumption_period_end": "2031-04-01T00:00:00Z",
        "data_transfer_bytes": 1e9,
        "synthetic_storage_size": 1e9,
        "compute_time_seconds": 36000,
        "active_time_seconds": 7200,
        "settings": {},
        **change,
    }


class FakeNeon:
    """Neon's read API: answers by path, and a record of every call."""

    def __init__(self) -> None:
        self.projects = {
            A: project(A, settings={"quota": {"compute_time_seconds": 360000}}, active_time_seconds=17280),
            B: project(B),
        }
        self.endpoints: dict[str, list[dict[str, Any]]] = {
            A: [{"id": "ep-alpha-1", "type": "read_write", "current_state": "idle", "autoscaling_limit_max_cu": 1}],
            B: [{"id": "ep-beta-1", "autoscaling_limit_max_cu": 2}, {"id": "ep-beta-2", "autoscaling_limit_max_cu": 2}],
        }
        self.plan: Any = "launch"
        #: Per project, v2 compute CU-seconds and transfer bytes for the month.
        self.v2: dict[str, tuple[float, float]] = {A: (36000.0, 1e9), B: (3600.0, 1e9)}
        self.v2_periods: dict[str, list[dict[str, Any]]] = {}  # replaces a project's periods, per query
        self.status: dict[str, int] = {}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def __call__(
        self, url: str, *, method: str = "GET", params: Any = None, session: requests.Session, **_: Any
    ) -> requests.Response:
        path = urlsplit(url).path.removeprefix("/api/v2")
        self.calls.append((method, path, dict(params or {})))
        assert session.headers["Authorization"] == "Bearer example-key"
        response = requests.Response()
        response.status_code = next((code for prefix, code in self.status.items() if path.startswith(prefix)), 200)
        response._content = (
            json.dumps(self.answer(path, params or {})).encode() if response.status_code == 200 else b"x"
        )
        return response

    def answer(self, path: str, params: dict[str, Any]) -> object:
        if path == "/projects":
            return {"projects": [{"id": pid} for pid in self.projects]}
        if path == "/organizations/org-example-1":
            return {} if self.plan is None else {"id": "org-example-1", "plan": self.plan}
        if path == "/consumption_history/v2/projects":
            half = 0.5  # the month splits between the daily and the hourly query
            return {
                "projects": [
                    {
                        "project_id": pid,
                        "periods": [
                            {
                                "period_start": PERIOD,
                                "consumption": [
                                    {
                                        "metrics": [
                                            {"metric_name": "compute_unit_seconds", "value": compute * half},
                                            {"metric_name": "public_network_transfer_bytes", "value": transfer * half},
                                        ]
                                    }
                                ],
                            }
                        ],
                    }
                    for pid, (compute, transfer) in self.v2.items()
                    if pid not in self.v2_periods
                ]
                + [{"project_id": pid, "periods": periods} for pid, periods in self.v2_periods.items()]
            }
        pid = path.split("/")[2]
        if path.endswith("/endpoints"):
            return {"endpoints": self.endpoints[pid]}
        return {"project": self.projects[pid]}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeNeon, FakeS3]:
    fake = FakeNeon()
    monkeypatch.setattr(neon, "request_with_retry", fake)
    return fake, FakeS3()


def run(
    world: tuple[FakeNeon, FakeS3], cfg: neon.NeonConfig | None = None, *, now: datetime = NOW, publish: bool = True
) -> dict[str, neon.Measurement]:
    cfg = cfg or config()
    measured = neon.measure(cfg, now, "example-run", secret=lambda name: "example-key", s3=world[1], publish=publish)
    keys = [m.key for m in measured]
    assert sorted(keys) == sorted(neon.expected(cfg))
    return {m.key: m for m in measured}


def status(measured: dict[str, neon.Measurement], cfg: neon.NeonConfig | None = None) -> str:
    return derive(list(measured.values()), neon.expected(cfg or config()), NOW, NOW)[0]


def healthy_history(s3: FakeS3) -> None:
    """Two earlier days each 10% awake, so the awake key is ok."""
    s3.store(NOW - 2 * DAY, {A: 0})
    s3.store(NOW - DAY, {A: 8640})


def test_every_listed_project_is_read_and_a_healthy_org_is_ok(world):
    fake, s3 = world
    healthy_history(s3)
    measured = run(world)
    assert status(measured) == "ok", [m.detail for m in measured.values() if m.state != "ok"]
    listing = [call for call in fake.calls if call[1] == "/projects"]
    assert listing == [("GET", "/projects", {"org_id": "org-example-1", "limit": neon.PAGE_LIMIT})]
    assert all(call[0] == "GET" for call in fake.calls)
    assert {call[1] for call in fake.calls} >= {f"/projects/{A}", f"/projects/{B}/endpoints"}
    assert measured[f"{A}:compute"].detail == "alpha (example-alpha-11111111): 10.00 of 100 CU-h, 10%, billed figure"


def test_the_snapshot_keeps_the_fields_its_readers_use(world):
    _, s3 = world
    healthy_history(s3)
    run(world)
    dated, latest = s3.snapshot("2031-03-14"), s3.snapshot("latest")
    assert dated == latest
    assert latest["checked_at"] == NOW.isoformat()
    assert (latest["plan"], latest["level"]) == ("launch", "OK")
    alpha = latest["projects"][A]
    assert alpha["name"] == "alpha"
    assert alpha["consumption_period_start"] == PERIOD
    assert alpha["axes"]["compute"] == {"used": 10.0, "unit": "CU-h", "quota": 100.0, "level": "OK", "source": "consumption_history_v2"}
    assert alpha["axes"]["storage"] == {"used": 1.0, "unit": "GB", "quota": 5.0, "level": "OK", "source": "project_counters"}
    assert alpha["raw"]["active_time_seconds"] == 17280
    assert alpha["endpoints"]["ep-alpha-1"]["autoscaling_limit_max_cu"] == 1
    assert alpha["awake_share"] == pytest.approx(0.1)


def test_a_dry_run_writes_nothing(world):
    _, s3 = world
    measured = run(world, publish=False)
    assert s3.objects == {}
    assert measured["snapshot"].state == "ok"


def test_a_failed_snapshot_write_is_unknown(world):
    _, s3 = world
    healthy_history(s3)
    s3.fail_put = True
    measured = run(world)
    assert measured["snapshot"].state == "unknown"
    assert status(measured) == "error"


@pytest.mark.parametrize(
    "axis, change, expected_state",
    [
        ("compute", {"v2": (79.9 * 3600, 1e9)}, "ok"),
        ("compute", {"v2": (80 * 3600, 1e9)}, "attention"),
        ("transfer", {"v2": (3600.0, 8e9)}, "attention"),
        ("transfer", {"v2": (3600.0, 7.9e9)}, "ok"),
        ("storage", {"storage": 4e9}, "attention"),
        ("storage", {"storage": 3.9e9}, "ok"),
    ],
)
def test_each_axis_is_graded_against_its_line(world, axis, change, expected_state):
    fake, s3 = world
    healthy_history(s3)
    if "v2" in change:
        fake.v2[A] = change["v2"]
    if "storage" in change:
        fake.projects[A]["synthetic_storage_size"] = change["storage"]
    measured = run(world)
    assert measured[f"{A}:{axis}"].state == expected_state
    assert status(measured) == ("ok" if expected_state == "ok" else "attention")


def test_an_axis_past_its_line_is_critical_in_the_snapshot(world):
    fake, s3 = world
    fake.v2[A] = (101 * 3600, 1e9)
    run(world)
    snap = s3.snapshot("latest")
    assert snap["projects"][A]["axes"]["compute"]["level"] == "CRITICAL"
    assert snap["level"] == "CRITICAL"


def test_without_a_v2_row_the_project_counters_are_graded_and_named(world):
    fake, s3 = world
    healthy_history(s3)
    del fake.v2[A]
    measured = run(world)
    assert measured[f"{A}:compute"].detail.endswith(
        "10.00 of 100 CU-h, 10%, project counter: consumption history has no figure"
    )
    assert s3.snapshot("latest")["projects"][A]["axes"]["compute"]["source"] == "project_counters"


def test_an_unreadable_consumption_history_falls_back_to_the_counters_for_compute_only(world):
    fake, s3 = world
    healthy_history(s3)
    fake.status["/consumption_history"] = 500
    measured = run(world)
    assert measured[f"{A}:compute"].state == "ok"
    assert "project counter" in measured[f"{A}:compute"].detail
    # the project counter counts private transfer too, so it only bounds the public line from above:
    # 1 of 10 GB is under the alert level, so the line is safe, and the snapshot still shows no figure
    assert measured[f"{A}:transfer"].state == "ok"
    assert measured[f"{A}:transfer"].detail.endswith(
        "at most 1.00 of 10 GB, 10%, project counter (public and private transfer): consumption history has no figure"
    )
    assert "transfer" not in s3.snapshot("latest")["projects"][A]["axes"]


def test_without_a_v2_row_a_counter_at_the_alert_level_leaves_transfer_unknown(world):
    fake, s3 = world
    healthy_history(s3)
    fake.status["/consumption_history"] = 500
    fake.projects[A]["data_transfer_bytes"] = 8e9
    measured = run(world)
    assert measured[f"{A}:transfer"].state == "unknown"
    assert "8.00 of 10 GB" in measured[f"{A}:transfer"].detail
    assert "private transfer" in measured[f"{A}:transfer"].detail


def _period(start: str, compute: float | None, transfer: float | None) -> dict[str, Any]:
    metrics = [
        {"metric_name": name, "value": value}
        for name, value in (("compute_unit_seconds", compute), ("public_network_transfer_bytes", transfer))
        if value is not None
    ]
    return {"period_start": start, "consumption": [{"metrics": metrics}]}


def test_a_period_begun_mid_month_counts_only_from_its_start(world):
    fake, s3 = world
    healthy_history(s3)
    mid = (NOW.replace(day=1, hour=0, minute=0, second=0, microsecond=0) + timedelta(days=2)).isoformat()
    # each query answers both periods; only the latest counts: 2 x 3600 CU-s = 2 CU-h, 2 x 1 GB
    fake.v2_periods[A] = [_period(PERIOD, 999999.0, 9e12), _period(mid, 3600.0, 1e9)]
    measured = run(world)
    assert measured[f"{A}:compute"].state == "ok"
    assert measured[f"{A}:compute"].detail.startswith(f"alpha ({A}): 2.00 of 100 CU-h")
    assert measured[f"{A}:transfer"].state == "ok"
    assert s3.snapshot("latest")["projects"][A]["usage_period_start"] == mid.replace("+00:00", "Z")


def test_a_period_begun_before_the_month_is_unknown_not_a_partial_figure(world):
    fake, s3 = world
    healthy_history(s3)
    earlier = (NOW.replace(day=1, hour=0, minute=0, second=0, microsecond=0) - timedelta(days=10)).isoformat()
    fake.v2_periods[A] = [_period(earlier, 3600.0, 1e9)]
    measured = run(world)
    for axis in ("compute", "transfer"):
        assert measured[f"{A}:{axis}"].state == "unknown"
        assert "only partly read" in measured[f"{A}:{axis}"].detail
    assert measured[f"{A}:storage"].state == "ok"
    assert measured[f"{B}:compute"].state == "ok"  # one project's period never hides another's usage


def test_a_metric_that_v2_omits_comes_from_the_project_counter_never_zero(world):
    fake, s3 = world
    healthy_history(s3)
    fake.v2_periods[A] = [_period(PERIOD, None, None)]
    fake.projects[A] |= {"compute_time_seconds": 90 * 3600.0, "data_transfer_bytes": 1e9}
    measured = run(world)
    assert measured[f"{A}:compute"].state == "attention"
    assert "90.00 of 100 CU-h" in measured[f"{A}:compute"].detail
    assert measured[f"{A}:transfer"].state == "ok"
    assert "at most 1.00 of 10 GB" in measured[f"{A}:transfer"].detail
    assert s3.snapshot("latest")["projects"][A]["axes"]["compute"]["source"] == "project_counters"


def test_an_omitted_metric_of_a_partly_read_period_stays_unknown(world):
    fake, s3 = world
    healthy_history(s3)
    earlier = (NOW.replace(day=1, hour=0, minute=0, second=0, microsecond=0) - timedelta(days=10)).isoformat()
    fake.v2_periods[A] = [_period(earlier, None, None)]
    measured = run(world)
    for axis in ("compute", "transfer"):
        assert measured[f"{A}:{axis}"].state == "unknown"
        assert "only partly read" in measured[f"{A}:{axis}"].detail


@pytest.mark.parametrize(
    "days, awake_hours, compute, expected_state",
    [
        (0, 21, 150.0, {"awake": "ok", "compute": "ok"}),
        (0, 21, 170.0, {"awake": "ok", "compute": "attention"}),  # use above the known cause's line
        (-1, 21, 150.0, {"awake": "attention", "compute": "attention"}),  # the day after its end
    ],
)
def test_a_known_cause_quiets_only_itself_and_only_until_its_date(
    world, monkeypatch, days, awake_hours, compute, expected_state
):
    monkeypatch.setattr(neon, "MAX_ACCEPTED", timedelta(days=9999))
    fake, s3 = world
    hour = 3600.0
    s3.store(NOW - 2 * DAY, {A: 0.0})
    s3.store(NOW - DAY, {A: awake_hours * hour})
    fake.projects[A]["active_time_seconds"] = 2 * awake_hours * hour
    fake.v2_periods[A] = [_period(PERIOD, compute / 2 * hour, 1e9)]  # both queries answer it
    projects = {pid: spec.model_dump() for pid, spec in config().projects.items()}
    projects[A] |= {"limits": "alert_only", "quota_compute_time_seconds": None, "known_awake": {
        "until": (NOW + days * DAY).date(), "why": "an old program leaves soon", "compute_cu_hours": 200.0}}
    fake.projects[A].pop("settings", None)
    measured = run(world, config(projects=projects))
    assert {axis: measured[f"{A}:{axis}"].state for axis in expected_state} == expected_state
    assert ("an old program leaves soon" in measured[f"{A}:awake"].detail) == (days == 0)


def test_a_known_cause_cannot_be_set_for_good():
    with pytest.raises(ValueError, match="too far ahead"):
        neon.KnownCause(
            until=datetime.now(timezone.utc).date() + timedelta(days=61), why="old program", compute_cu_hours=1.0
        )


def test_a_reset_day_that_could_be_under_the_limit_is_unknown_never_ok():
    # awake the 12 hours before midnight, idle the 12 after: really 50%, read as 0% to 50%
    assert neon.grade_awake(40, [(0.9, 0.9), (0.0, 0.5)])[0] == "unknown"
    assert neon.grade_awake(40, [(0.9, 0.9), (0.45, 0.95)])[0] == "attention"
    assert neon.grade_awake(40, [(0.9, 0.9), (0.1, 0.3)])[0] == "ok"
    assert "0.0% to 50.0%" in neon.grade_awake(40, [(0.9, 0.9), (0.0, 0.5)])[1]


@pytest.mark.parametrize(
    "today_active, expected_state",
    [
        (0.40, "ok"),  # at the threshold is not above it
        (0.4001, "attention"),
    ],
)
def test_the_awake_alarm_at_its_edge(world, today_active, expected_state):
    fake, s3 = world
    day = DAY.total_seconds()
    s3.store(NOW - 2 * DAY, {A: 1000.0})
    s3.store(NOW - DAY, {A: 1000.0 + 0.5 * day})
    fake.projects[A]["active_time_seconds"] = 1000.0 + 0.5 * day + today_active * day
    measured = run(world)
    assert measured[f"{A}:awake"].state == expected_state
    assert measured[f"{A}:awake"].value == pytest.approx(100 * today_active, abs=0.01)


def test_one_day_under_the_limit_clears_the_awake_alarm(world):
    fake, s3 = world
    day = DAY.total_seconds()
    s3.store(NOW - 2 * DAY, {A: 0.0})
    s3.store(NOW - DAY, {A: 0.1 * day})
    fake.projects[A]["active_time_seconds"] = 0.1 * day + 0.9 * day
    assert run(world)[f"{A}:awake"].state == "ok"


def test_a_missing_day_that_could_decide_the_awake_alarm_is_unknown(world):
    fake, s3 = world
    s3.store(NOW - DAY, {A: 0.0})
    fake.projects[A]["active_time_seconds"] = 0.9 * DAY.total_seconds()
    measured = run(world)
    assert measured[f"{A}:awake"].state == "unknown"
    assert status(measured) == "error"


def test_a_reading_outside_the_cadence_window_is_not_compared(world):
    fake, s3 = world
    s3.store(NOW - 2 * DAY, {A: 0.0})
    s3.store(NOW - DAY + timedelta(hours=3), {A: 0.0})  # 21 hours before this run
    fake.projects[A]["active_time_seconds"] = 0.9 * DAY.total_seconds()
    assert run(world)[f"{A}:awake"].state == "unknown"


def test_a_stale_marked_reading_from_the_earlier_monitor_is_not_used(world):
    fake, s3 = world
    s3.store(NOW - 2 * DAY, {A: 0.0})
    s3.store(NOW - DAY, {A: 0.0}, reading_freshness={"level": "STALE_READING"})
    fake.projects[A]["active_time_seconds"] = 0.9 * DAY.total_seconds()
    assert run(world)[f"{A}:awake"].state == "unknown"


def test_a_new_billing_period_reads_the_awake_share_from_its_start():
    cfg = config()
    before = neon.AwakeReading(
        at=datetime(2031, 3, 31, 12, tzinfo=timezone.utc), period="2031-03-01T00:00:00Z", seconds=900000.0
    )
    after = neon.AwakeReading(
        at=datetime(2031, 4, 1, 12, tzinfo=timezone.utc), period="2031-04-01T00:00:00Z", seconds=0.5 * 12 * 3600
    )
    # 6 awake hours after the reset are read; the 12 hours before it are not, so they count as 0 to 12
    assert neon.awake_share(before, after, cfg) == pytest.approx((0.25, 0.75))
    backwards = after.model_copy(update={"period": "2031-03-01T00:00:00Z"})
    assert neon.awake_share(before, backwards, cfg) is None  # a counter that went down is not a reading


def test_a_quota_other_than_declared_is_a_finding(world):
    fake, s3 = world
    healthy_history(s3)
    fake.projects[A]["settings"] = {"quota": {"compute_time_seconds": 720000}}
    measured = run(world)
    assert measured[f"{A}:quota"].state == "attention"
    assert measured[f"{A}:quota"].detail.endswith("compute quota is 720000s, declared 360000s")


@pytest.mark.parametrize("settings", [{}, {"quota": {}}, {"quota": {"compute_time_seconds": 0}}])
def test_a_missing_quota_on_a_hard_quota_project_is_a_finding(world, settings):
    fake, s3 = world
    healthy_history(s3)
    fake.projects[A]["settings"] = settings
    measured = run(world)
    assert measured[f"{A}:quota"].detail.endswith("compute quota is none, declared 360000s")


@pytest.mark.parametrize(
    "settings, expected_state",
    [
        ({}, "ok"),
        ({"quota": {"compute_time_seconds": 0}}, "ok"),
        ({"quota": {"compute_time_seconds": 5}}, "attention"),
    ],
)
def test_an_alert_only_project_must_carry_no_quota(world, settings, expected_state):
    fake, s3 = world
    healthy_history(s3)
    fake.projects[B]["settings"] = settings
    assert run(world)[f"{B}:quota"].state == expected_state


@pytest.mark.parametrize(
    "max_cu, words", [(4, "ep-beta-2 4 (above)"), (1, "ep-beta-2 1"), (None, "ep-beta-2 unreadable")]
)
def test_every_endpoint_max_cu_is_compared(world, max_cu, words):
    fake, s3 = world
    healthy_history(s3)
    fake.endpoints[B][1]["autoscaling_limit_max_cu"] = max_cu
    measured = run(world)
    assert measured[f"{B}:max_cu"].state == "attention"
    assert measured[f"{B}:max_cu"].detail.endswith(f"max_cu declared 2; live {words}")


def test_an_undeclared_project_is_a_finding_and_still_in_the_snapshot(world):
    fake, s3 = world
    healthy_history(s3)
    fake.projects["example-gamma-33333333"] = project("example-gamma-33333333")
    fake.endpoints["example-gamma-33333333"] = []
    measured = run(world)
    assert measured["projects"].state == "attention"
    assert "not declared: example-gamma-33333333" in measured["projects"].detail
    gamma = s3.snapshot("latest")["projects"]["example-gamma-33333333"]
    assert gamma["axes"]["compute"]["level"] == "UNCONFIGURED"
    assert s3.snapshot("latest")["level"] == "UNCONFIGURED"


def test_a_declared_project_missing_from_the_org_is_a_finding(world):
    fake, s3 = world
    healthy_history(s3)
    del fake.projects[B]
    measured = run(world)
    assert measured[f"{B}:quota"].state == "attention"
    assert "declared but not in the organisation" in measured[f"{B}:quota"].detail


@pytest.mark.parametrize("plan", [None, 503])
def test_an_unreadable_plan_is_unknown(world, plan):
    fake, s3 = world
    healthy_history(s3)
    if plan is None:
        fake.plan = None
    else:
        fake.status["/organizations"] = plan
    measured = run(world)
    assert measured["plan"].state == "unknown"
    assert status(measured) == "error"
    assert s3.snapshot("latest")["plan"] is None
    assert measured[f"{A}:compute"].state == "ok"  # the usage is still graded


def test_a_plan_other_than_declared_is_a_finding(world):
    fake, s3 = world
    healthy_history(s3)
    fake.plan = "scale"
    measured = run(world)
    assert measured["plan"].state == "attention"
    assert status(measured) == "attention"


@pytest.mark.parametrize("code", [401, 500])
def test_an_api_error_is_an_error_record_not_a_crash(world, code):
    fake, s3 = world
    fake.status["/projects"] = code
    measured = run(world)
    assert {m.state for m in measured.values()} == {"unknown"}
    assert status(measured) == "error"
    assert measured["plan"].detail.startswith(f"Neon could not be read: Neon answered HTTP {code} for projects")
    assert s3.objects == {}


def test_one_unreadable_project_is_unknown_and_the_snapshot_is_not_written(world):
    fake, s3 = world
    healthy_history(s3)
    fake.status[f"/projects/{B}/endpoints"] = 500
    measured = run(world)
    assert measured[f"{B}:max_cu"].state == "unknown"
    assert measured[f"{A}:compute"].state == "ok"
    assert measured["snapshot"].state == "unknown"
    assert "example-bucket/ops/example_neon/latest.json" not in s3.objects


def test_a_secret_that_cannot_be_read_is_an_error_without_its_text(world):
    _, s3 = world

    def secret(name: str) -> str:
        raise RuntimeError("private text")

    measured = neon.measure(config(), NOW, "example-run", secret=secret, s3=s3, publish=True)
    assert {m.state for m in measured} == {"unknown"}
    assert all("private text" not in m.detail for m in measured)


def test_the_config_refuses_a_quota_on_an_alert_only_project():
    with pytest.raises(ValueError):
        config(
            projects={
                A: {
                    "label": "a",
                    "compute_cu_hours": 1.0,
                    "transfer_gb": 1.0,
                    "storage_gb": 1.0,
                    "limits": "alert_only",
                    "quota_compute_time_seconds": 10,
                    "max_cu": 1.0,
                }
            }
        )
    with pytest.raises(ValueError):
        config(unknown_field=1)


def test_main_runs_the_check_and_refuses_a_bad_config(tmp_path: Path, monkeypatch, capsys):
    good = tmp_path / "neon.yaml"
    good.write_text(yaml.safe_dump(json.loads(config().model_dump_json())))
    bad = tmp_path / "bad.yaml"
    bad.write_text("check_id: x\nsecret: private-value\n")
    assert neon.main(["--config", str(bad)]) == 1
    assert "private-value" not in capsys.readouterr().out
    monkeypatch.setattr(
        neon,
        "measure",
        lambda cfg, now, run_id, **_: [
            neon.Measurement(key=key, state="ok", detail="fine", observed_at=now, max_age=neon.MAX_AGE, final_at=now)
            for key in neon.expected(cfg)
        ],
    )
    monkeypatch.setitem(__import__("sys").modules, "boto3", type("B", (), {"client": staticmethod(lambda name: None)}))
    assert neon.main(["--config", str(good)]) == 1  # a dry run exits 1 by run_check's rule


def store_frozen(s3: FakeS3, fake: FakeNeon, pids: list[str], *, period: str = PERIOD, state: str = "active") -> None:
    """Yesterday's snapshot holds today's counters for ``pids``, and one endpoint in ``state`` at that check."""
    s3.store(NOW - 2 * DAY, {A: 0})
    body = {
        "checked_at": (NOW - DAY).isoformat(),
        "projects": {
            pid: {
                "consumption_period_start": period,
                "raw": {name: fake.projects[pid][name] for name in neon.FROZEN_COUNTERS},
                "endpoints": {"ep-idle-1": {"current_state": "idle"}, "ep-x-1": {"current_state": state}},
            }
            for pid in pids
        },
    }
    s3.objects["example-bucket/ops/example_neon/2031-03-13.json"] = json.dumps(body).encode()


def test_a_frozen_day_is_an_unknown_awake_share_never_ok(world):
    fake, s3 = world
    store_frozen(s3, fake, [A])  # the day before yesterday's share would be low enough to pass
    measured = run(world)
    assert measured[f"{A}:awake"].state == "unknown"
    assert "frozen" in measured[f"{A}:awake"].detail
    alpha = s3.snapshot("latest")["projects"][A]
    assert alpha["reading_freshness"] == {"level": "STALE_READING", "counters_unchanged_since": (NOW - DAY).isoformat()}
    assert alpha["awake_share"] is None
    assert s3.snapshot("latest")["projects"][B]["reading_freshness"] == {"level": "OK"}
    assert measured["snapshot"].state == "ok"  # one project frozen is stated by its awake key


def test_a_stored_frozen_day_is_not_used_by_the_next_run(world):
    fake, s3 = world
    store_frozen(s3, fake, [A])
    run(world)
    later = neon.awake_from(
        neon._Previous.model_validate_json(s3.objects["example-bucket/ops/example_neon/latest.json"]), A, NOW.date()
    )
    assert later is None


def test_one_moved_counter_or_a_new_period_is_not_frozen(world):
    fake, s3 = world
    store_frozen(s3, fake, [A], period="2031-02-01T00:00:00Z")
    assert s3.snapshot("2031-03-13")  # stored
    run(world)
    assert s3.snapshot("latest")["projects"][A]["reading_freshness"] == {"level": "OK"}
    store_frozen(s3, fake, [A])
    fake.projects[A]["data_transfer_bytes"] += 1
    run(world)
    assert s3.snapshot("latest")["projects"][A]["reading_freshness"] == {"level": "OK"}


@pytest.mark.parametrize("publish", [True, False])
def test_every_declared_project_frozen_makes_the_snapshot_attention(world, publish):
    fake, s3 = world
    store_frozen(s3, fake, [A, B])
    measured = run(world, publish=publish)
    assert measured["snapshot"].state == "attention"
    assert "frozen" in measured["snapshot"].detail


def test_an_axis_without_a_reading_is_left_out_of_the_snapshot(world):
    fake, s3 = world
    healthy_history(s3)
    fake.projects[B]["synthetic_storage_size"] = None
    measured = run(world)
    assert measured[f"{B}:storage"].state == "unknown"
    beta = s3.snapshot("latest")["projects"][B]
    assert set(beta["axes"]) == {"compute", "transfer"}
    for entry in s3.snapshot("latest")["projects"].values():  # what aws_spend_monitor's Neon line formats
        for axis in entry["axes"].values():
            assert f"{axis.get('used', 0):.2f}"


def test_the_awake_alarm_needs_a_daily_cadence():
    with pytest.raises(ValueError, match="cadence_minutes must be 1440"):
        config(cadence_minutes=60, grace_minutes=10)
    projects = {B: config().projects[B].model_dump()}
    assert config(cadence_minutes=60, grace_minutes=10, projects=projects).cadence_minutes == 60


@pytest.mark.parametrize("start", ["not-a-date", "2031-03-01T00:00:00"])
def test_a_malformed_period_start_makes_that_project_unknown(world, start):
    fake, s3 = world
    healthy_history(s3)
    fake.projects[A]["consumption_period_start"] = start
    measured = run(world)
    assert {measured[f"{A}:{key}"].state for key in ("compute", "awake", "quota", "max_cu")} == {"unknown"}
    assert "consumption_period_start" in measured[f"{A}:compute"].detail
    assert measured[f"{B}:compute"].state == "ok"


def test_flat_counters_after_an_active_endpoint_are_frozen(world):
    fake, s3 = world
    store_frozen(s3, fake, [A], state="active")
    measured = run(world)
    assert measured[f"{A}:awake"].state == "unknown"
    assert s3.snapshot("latest")["projects"][A]["reading_freshness"]["level"] == "STALE_READING"


def test_flat_counters_after_every_endpoint_was_idle_are_an_idle_day(world):
    fake, s3 = world
    store_frozen(s3, fake, [A, B], state="idle")
    measured = run(world)
    assert measured[f"{A}:awake"].state == "ok"
    assert measured[f"{A}:awake"].value == 0.0
    alpha = s3.snapshot("latest")["projects"][A]
    assert alpha["reading_freshness"] == {"level": "OK"}
    assert alpha["awake_share"] == 0.0
    assert measured["snapshot"].state == "ok"  # every project idle is not a frozen snapshot
