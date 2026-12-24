"""Each test names the production failure it prevents. All names and figures are invented."""

from __future__ import annotations

import json
import sys
import types
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
from email.message import Message

import boto3
import pytest
from moto import mock_aws

from nousergon_lib import actions_workflows as aw

NOW = datetime(2030, 3, 4, 12, tzinfo=timezone.utc)
YESTERDAY = datetime(2030, 3, 3, tzinfo=timezone.utc)
BASE = [
    "--org",
    "example",
    "--daily-cap",
    "100",
    "--bucket",
    "example-bucket",
    "--cadence-minutes",
    "120",
    "--grace-minutes",
    "30",
]


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def job(
    key: int,
    start: datetime | None,
    seconds: float | None,
    *,
    labels=("ubuntu-latest",),
    runner_group: str | None = "GitHub Actions",
    runner: str | None = "GitHub Actions 1",
) -> dict:
    """A job; ``seconds`` None leaves it running."""
    done = None if start is None or seconds is None else stamp(start + timedelta(seconds=seconds))
    return {
        "id": key,
        "status": "completed" if done or start is None else "in_progress",
        "started_at": stamp(start) if start else None,
        "completed_at": done,
        "labels": list(labels),
        "runner_name": runner,
        "runner_group_name": runner_group,
    }


class FakeGitHub:
    """GitHub's REST API as the module reads it: repositories, runs filtered by ``created`` and paged
    newest first, and jobs paged. ``fail`` maps a path fragment to an HTTP status."""

    def __init__(self) -> None:
        self.repos = [
            {"name": "private-a", "private": True, "visibility": "private"},
            {"name": "public-b", "private": False, "visibility": "public"},
            {"name": "internal-c", "private": True, "visibility": "internal"},
        ]
        self.runs: dict[str, list[dict]] = {}
        self.jobs: dict[int, list[dict]] = {}
        self.fail: dict[str, int] = {}
        self.asked: list[str] = []
        self.next_id = 1

    def run(
        self,
        repo: str,
        created: datetime,
        jobs: list[dict],
        *,
        path: str = ".github/workflows/ci.yml",
        name: str = "CI",
    ) -> int:
        key, self.next_id = self.next_id, self.next_id + 1
        self.runs.setdefault(repo, []).append({"id": key, "name": name, "path": path, "created_at": stamp(created)})
        self.jobs[key] = jobs
        return key

    def __call__(self, _method: str, path: str, _token: str) -> tuple[object, str]:
        self.asked.append(path)
        for fragment, code in self.fail.items():
            if fragment in path:
                raise urllib.error.HTTPError(path, code, "refused", Message(), None)
        url = urllib.parse.urlsplit(path)
        query = dict(urllib.parse.parse_qsl(url.query))
        page, per_page = int(query.get("page", "1")), int(query.get("per_page", "30"))
        if url.path.startswith("/orgs/"):
            return self.repos[(page - 1) * per_page : page * per_page], ""
        parts = url.path.split("/")
        if parts[-1] == "jobs":
            assert query["filter"] == "all"
            found = self.jobs[int(parts[-2])]
            return {"total_count": len(found), "jobs": found[(page - 1) * per_page : page * per_page]}, ""
        start, end = query["created"].split("..")
        found = sorted(
            (run for run in self.runs.get(parts[3], []) if start <= run["created_at"] <= end),
            key=lambda run: run["created_at"],
            reverse=True,
        )
        shown = found[:1000]  # GitHub serves at most 1,000 results, but reports the whole count
        return {"total_count": len(found), "workflow_runs": shown[(page - 1) * per_page : page * per_page]}, ""


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setattr(aw, "api_json", fake)
    monkeypatch.setenv("GITHUB_BILLING_TOKEN", "t")
    return fake


def measure(*extra: str, now: datetime = NOW, alerts=None, publish: bool = False) -> dict[str, aw.Measurement]:
    args = aw._parse_args([*BASE, *extra, *(["--publish"] if publish else [])])
    facts = aw.measure(args, now, alerts)
    assert tuple(fact.key for fact in facts) == aw.expected_keys(args, now)
    return {fact.key: fact for fact in facts}


def details(capsys) -> dict[str, dict]:
    """The detail documents a dry run printed, by name."""
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    return {line["name"]: line["document"] for line in lines if line.get("step") == "detail"}


def test_a_busy_window_is_split_until_no_query_hits_the_1000_ceiling(github, capsys):
    """GitHub silently drops runs past 1,000; a day with more must still count them all."""
    for second in range(2500):
        github.run("private-a", YESTERDAY + timedelta(seconds=second * 30), [job(second, YESTERDAY, 1)])
    facts = measure()
    assert facts["day:2030-03-03"].state == "attention"
    assert "2,500 minutes" in facts["day:2030-03-03"].detail
    windows = {
        urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["created"][0]
        for path in github.asked
        if "private-a/actions/runs?" in path
    }
    assert "2030-03-03T00:00:00Z..2030-03-03T23:59:59Z" in windows
    assert len(windows) > 4  # the day, then halves until each holds fewer than 1,000
    day = details(capsys)["days/2030-03-03.json"]
    assert day["total_runs"] == 2500


def test_one_second_with_1000_runs_is_unknown_not_a_partial_count(github):
    for key in range(1000):
        github.run("private-a", YESTERDAY, [job(key, YESTERDAY, 60)])
    fact = measure()["day:2030-03-03"]
    assert fact.state == "unknown"
    assert "pages did not add up" in fact.detail


def test_pages_that_come_back_short_are_not_trusted(github, monkeypatch):
    for key in range(150):
        github.run("private-a", YESTERDAY + timedelta(minutes=key), [job(key, YESTERDAY, 60)])
    real = github.__call__

    def short(method, path, token):
        body, link = real(method, path, token)
        if "/actions/runs?" in path and "page=2" in path:
            body = {**body, "workflow_runs": body["workflow_runs"][:-1]}
        return body, link

    monkeypatch.setattr(aw, "api_json", short)
    assert measure()["day:2030-03-03"].state == "unknown"


def test_each_job_is_rounded_up_to_a_whole_minute_on_its_own(github, capsys):
    github.run(
        "private-a",
        YESTERDAY,
        [job(1, YESTERDAY, 1), job(2, YESTERDAY, 60), job(3, YESTERDAY, 61), job(4, YESTERDAY, 0), job(5, None, None)],
    )
    facts = measure()
    assert "4 minutes" in facts["day:2030-03-03"].detail  # 1 + 1 + 2 + 0 + 0, not ceil(122 s) = 3
    assert facts["day:2030-03-03"].state == "ok"
    assert details(capsys)["days/2030-03-03.json"]["total_minutes"] == 4


@pytest.mark.parametrize(
    "hosting",
    [
        {"labels": ("self-hosted", "linux")},
        {"labels": ("Self-Hosted",)},
        {"labels": ("build-box",), "runner_group": "self-hosted pool"},
        {"labels": ("build-box",), "runner": "self-hosted-7", "runner_group": "Default"},
    ],
)
def test_self_hosted_minutes_are_not_counted_as_paid(github, hosting):
    github.run("private-a", YESTERDAY, [job(1, YESTERDAY, 600 * 60, **hosting), job(2, YESTERDAY, 120)])
    fact = measure()["day:2030-03-03"]
    assert (fact.state, fact.detail) == ("ok", "2 minutes, cap 100")


def test_a_running_job_paces_today_and_is_left_out_of_the_settled_day(github, capsys):
    github.run("private-a", YESTERDAY + timedelta(hours=23), [job(1, YESTERDAY + timedelta(hours=23), None)])
    github.run("private-a", NOW - timedelta(minutes=30), [job(2, NOW - timedelta(minutes=10, seconds=30), None)])
    facts = measure()
    assert facts["day:2030-03-03"].detail == "0 minutes, cap 100; 1 jobs not finished, not counted"
    assert facts["today"].value == 11.0  # 10.5 minutes so far, rounded up
    found = details(capsys)
    assert found["days/2030-03-03.json"]["unfinished_jobs"] == 1
    assert found["today.json"]["unfinished_jobs"] == 0


@pytest.mark.parametrize("fail", ["/orgs/", "/repos/example/private-a/actions/runs?", "/jobs", "internal-c"])
@pytest.mark.parametrize("code", [403, 404, 500])
def test_any_failed_read_makes_the_figures_unknown_never_zero_or_ok(github, fail, code, capsys):
    github.run("private-a", YESTERDAY, [job(1, YESTERDAY, 60)])
    github.run("private-a", NOW - timedelta(hours=2), [job(2, NOW - timedelta(hours=2), 60)])
    github.fail[fail] = code
    facts = measure("--repo-cap", "internal-c=10")
    assert facts["day:2030-03-03"].state == "unknown"
    assert facts["today"].state == "unknown" and facts["today"].value is None
    assert f"HTTP {code}" in facts["day:2030-03-03"].detail
    if fail != "/orgs/":
        assert details(capsys)["days/2030-03-03.json"]["total_minutes"] is None


@pytest.mark.parametrize(
    "bad",
    [
        {"labels": "ubuntu-latest"},
        {"id": "7"},
        {"started_at": "2030-03-03 00:00:00"},
        {"completed_at": "2030-03-02T00:00:00Z", "status": "completed"},
    ],
)
def test_an_answer_of_the_wrong_shape_is_unknown(github, bad):
    github.run("private-a", YESTERDAY, [{**job(1, YESTERDAY, 60), **bad}])
    assert measure()["day:2030-03-03"].state == "unknown"


def test_a_repository_of_unknown_visibility_is_not_taken_for_free(github):
    github.repos.append({"name": "mystery", "visibility": "public"})
    assert measure()["today"].state == "unknown"


def test_public_repositories_are_skipped_and_internal_ones_counted(github):
    github.run("public-b", YESTERDAY, [job(1, YESTERDAY, 600 * 60)])
    github.run("internal-c", YESTERDAY, [job(2, YESTERDAY, 300)])
    assert measure()["day:2030-03-03"].detail == "5 minutes, cap 100"
    assert not any("public-b" in path for path in github.asked)


@pytest.mark.parametrize(
    "hour, so_far, state, says",
    [
        (12, 49, "ok", "projected 98 minutes from 49 so far"),
        (12, 51, "attention", "projected 102 minutes from 51 so far"),
        (6, 26, "attention", "projected 104 minutes"),
        (0.5, 90, "ok", "90 minutes so far in the first hour, not projected"),
        (0.5, 101, "attention", "101 minutes so far in the first hour"),
    ],
)
def test_today_is_projected_over_the_day_but_not_in_its_first_hour(github, hour, so_far, state, says):
    now = datetime(2030, 3, 4, tzinfo=timezone.utc) + timedelta(hours=hour)
    github.run("private-a", now - timedelta(minutes=5), [job(1, now - timedelta(minutes=5), so_far * 60 - 30)])
    fact = measure(now=now)["today"]
    assert fact.state == state
    assert says in fact.detail
    assert fact.final_at == now


def test_a_repository_cap_grades_that_repository_alone(github, capsys):
    github.run("private-a", YESTERDAY, [job(1, YESTERDAY, 30 * 60)], name="Build", path=".github/workflows/build.yml")
    github.run("private-a", YESTERDAY, [job(2, YESTERDAY, 5 * 60)])
    github.run("internal-c", YESTERDAY, [job(3, YESTERDAY, 50 * 60)])
    facts = measure(
        "--repo-cap", "private-a=30", "--repo-cap", "Internal-C=49", "--repo-cap", "public-b=1", "--repo-cap", "gone=1"
    )
    assert (facts["repo:private-a"].state, facts["repo:private-a"].detail) == ("attention", "35 minutes, cap 30")
    assert facts["repo:Internal-C"].state == "attention"
    assert facts["repo:public-b"].state == "unknown"
    assert facts["repo:gone"].state == "unknown"
    assert facts["day:2030-03-03"].state == "ok"
    day = details(capsys)["days/2030-03-03.json"]
    assert [row["repo"] for row in day["repositories"]] == ["internal-c", "private-a"]
    assert [(row["repo"], row["path"], row["minutes"], row["runs"]) for row in day["workflows"]] == [
        ("internal-c", ".github/workflows/ci.yml", 50, 1),
        ("private-a", ".github/workflows/build.yml", 30, 1),
        ("private-a", ".github/workflows/ci.yml", 5, 1),
    ]


def test_a_repository_cap_on_an_unreadable_repository_is_unknown(github):
    github.fail["internal-c"] = 502
    facts = measure("--repo-cap", "internal-c=10", "--repo-cap", "private-a=10")
    assert facts["repo:internal-c"].state == "unknown"
    assert facts["repo:private-a"].state == "ok"


def test_dollars_ride_beside_minutes_only_when_a_rate_is_given(github, capsys):
    github.run("private-a", YESTERDAY, [job(1, YESTERDAY, 40 * 60)])
    plain = measure()["day:2030-03-03"].detail
    assert "$" not in plain
    assert details(capsys)["days/2030-03-03.json"]["total_usd"] is None
    priced = measure("--usd-per-minute", "0.5")["day:2030-03-03"].detail
    assert priced == "40 minutes ($20.00), cap 100"
    day = details(capsys)["days/2030-03-03.json"]
    assert (day["total_usd"], day["repositories"][0]["usd"], day["workflows"][0]["usd"]) == (20.0, 20.0, 20.0)


@pytest.mark.parametrize(
    "bad",
    [
        ["--usd-per-minute", "0"],
        ["--usd-per-minute", "nan"],
        ["--repo-cap", "x"],
        ["--repo-cap", "a=1", "--repo-cap", "A=2"],
        ["--daily-cap", "0"],
    ],
)
def test_refused_arguments_stop_before_anything_is_read(bad, github):
    with pytest.raises(SystemExit) as refused:
        aw._parse_args([*BASE, *bad])
    assert refused.value.code == 2
    assert not github.asked


class FakeAlerts:
    def __init__(self, fail: int = 0) -> None:
        self.sent: list[dict] = []
        self.fail = fail

    def publish(self, message: str, **kwargs: object) -> object:
        if self.fail:
            self.fail -= 1
            raise RuntimeError("transport down")
        self.sent.append({"message": message, **kwargs})
        return object()


@pytest.fixture
def over_today(github, monkeypatch) -> FakeGitHub:
    """60 minutes by noon: 120 projected against a cap of 100. The details are not what these tests check."""
    monkeypatch.setattr(aw, "write_detail", lambda *_, **__: None)
    github.run("private-a", NOW - timedelta(hours=1), [job(1, NOW - timedelta(hours=1), 3600)])
    return github


def test_today_heading_over_pages_once_a_day_across_runs(over_today, tmp_path):
    alerts = FakeAlerts()
    for _ in range(3):
        fact = measure("--alerts", "--state-dir", str(tmp_path), alerts=alerts, publish=True)["today"]
        assert fact.state == "attention"
    assert len(alerts.sent) == 1
    sent = alerts.sent[0]
    assert sent["dedup_key"] == sent["identity_key"] == "actions-workflows:over:2030-03-04"
    assert sent["dedup_window_min"] >= 1440
    assert "already paged today" in fact.detail
    tomorrow = NOW + timedelta(days=1)
    over_today.run("private-a", tomorrow - timedelta(hours=1), [job(9, tomorrow - timedelta(hours=1), 3600)])
    measure("--alerts", "--state-dir", str(tmp_path), alerts=alerts, publish=True, now=NOW + timedelta(days=1))
    assert [one["dedup_key"] for one in alerts.sent][-1] == "actions-workflows:over:2030-03-05"


def test_a_failed_page_is_tried_again_by_the_next_run(over_today, tmp_path):
    alerts = FakeAlerts(fail=1)
    first = measure("--alerts", "--state-dir", str(tmp_path), alerts=alerts, publish=True)["today"]
    assert "page failed (RuntimeError)" in first.detail
    assert not (tmp_path / "actions-workflows-pages.json").exists()
    second = measure("--alerts", "--state-dir", str(tmp_path), alerts=alerts, publish=True)["today"]
    assert second.detail.endswith("; paged")
    assert len(alerts.sent) == 1


def test_an_ok_day_pages_nothing(github, tmp_path, monkeypatch):
    monkeypatch.setattr(aw, "write_detail", lambda *_, **__: None)
    alerts = FakeAlerts()
    measure("--alerts", "--state-dir", str(tmp_path), alerts=alerts, publish=True)
    assert not alerts.sent


def test_alerts_without_a_state_directory_are_refused(monkeypatch):
    monkeypatch.delenv("STATE_DIRECTORY", raising=False)
    with pytest.raises(SystemExit) as refused:
        aw._parse_args([*BASE, "--alerts", "--publish"])
    assert refused.value.code == 2


def test_a_dry_run_publishes_and_pages_nothing(github, monkeypatch, tmp_path, capsys):
    github.run("private-a", NOW - timedelta(hours=1), [job(1, NOW - timedelta(hours=1), 3600)])
    alerts = FakeAlerts()
    monkeypatch.setitem(sys.modules, "krepis.alerts", types.SimpleNamespace(publish=alerts.publish))
    seen: list[tuple[str, bool]] = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    def run_check(check_id, measure, *, publish, **_):
        facts = {fact.key: fact for fact in measure()}
        assert facts["today"].state == "attention"
        seen.append((check_id, publish))
        return 1

    monkeypatch.setattr(aw, "datetime", Clock)
    monkeypatch.setattr(aw, "run_check", run_check)
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="example-bucket")
        assert aw.main([*BASE, "--alerts", "--state-dir", str(tmp_path)]) == 1
        assert s3.list_objects_v2(Bucket="example-bucket").get("KeyCount") == 0
    assert seen == [("actions-workflows", False)]
    assert not alerts.sent
    assert not list(tmp_path.iterdir())
    assert set(details(capsys)) == {"days/2030-03-03.json", "today.json"}


def test_a_published_run_writes_both_details_and_the_record(github, monkeypatch):
    monkeypatch.setenv("FLEET_CHECK_RESULT_ALLOW_TEST_WRITES", "1")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    github.run("private-a", now, [job(1, now, 1)])
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="example-bucket")
        assert aw.main([*BASE, "--daily-cap", "100000", "--publish"]) == 0
        keys = {item["Key"] for item in s3.list_objects_v2(Bucket="example-bucket")["Contents"]}
        day = (now - timedelta(days=1)).date().isoformat()
        assert {f"ops/checks/actions-workflows/days/{day}.json", "ops/checks/actions-workflows/today.json"} <= keys
        today = json.loads(
            s3.get_object(Bucket="example-bucket", Key="ops/checks/actions-workflows/today.json")["Body"].read()
        )
        assert today["total_minutes"] == 1
        assert today["workflows"] == [
            {
                "repo": "private-a",
                "workflow": "CI",
                "path": ".github/workflows/ci.yml",
                "minutes": 1,
                "runs": 1,
                "usd": None,
            }
        ]
        record = json.loads(
            s3.get_object(Bucket="example-bucket", Key="ops/checks/actions-workflows/latest.json")["Body"].read()
        )
    assert record["status"] == "ok"
    assert [{key: row[key] for key in ("day", "today")} for row in record["rows"]] == [
        {"day": now.date().isoformat(), "today": 1.0}
    ]
