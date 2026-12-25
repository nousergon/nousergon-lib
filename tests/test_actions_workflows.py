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
from krepis.alerts import ChannelResult, PublishResult
from moto import mock_aws

from nousergon_lib import actions_workflows as aw
from nousergon_lib.github_http import GitHubRateLimitFault

NOW = datetime(2030, 3, 4, 12, tzinfo=timezone.utc)
#: What the module's clock says: measure() compares it with the time it was given.
CLOCK = [NOW]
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
        #: The organization's own count of private repositories; ``None`` leaves the field out.
        self.private_count: int | None = 2
        #: Requests left to the token, as ``x-ratelimit-remaining`` reports them after each answer.
        self.remaining = 5000

    def run(
        self,
        repo: str,
        created: datetime,
        jobs: list[dict],
        *,
        path: str = ".github/workflows/ci.yml",
        name: str = "CI",
        status: str = "completed",
    ) -> dict:
        key, self.next_id = self.next_id, self.next_id + 1
        run = {
            "id": key,
            "name": name,
            "path": path,
            "status": status,
            "run_attempt": 1,
            "created_at": stamp(created),
            "updated_at": stamp(created),
        }
        self.runs.setdefault(repo, []).append(run)
        self.jobs[key] = jobs
        return run

    def __call__(self, path: str, _token: str) -> tuple[object, dict[str, str]]:
        self.asked.append(path)
        self.remaining -= 1
        for fragment, code in self.fail.items():
            if fragment in path:
                raise urllib.error.HTTPError(path, code, "refused", Message(), None)
        return self.answer(path), {"x-ratelimit-remaining": str(self.remaining)}

    def answer(self, path: str) -> object:
        url = urllib.parse.urlsplit(path)
        query = dict(urllib.parse.parse_qsl(url.query))
        page, per_page = int(query.get("page", "1")), int(query.get("per_page", "30"))
        if url.path == "/orgs/example":
            return {} if self.private_count is None else {"total_private_repos": self.private_count}
        if url.path.startswith("/orgs/"):
            return self.repos[(page - 1) * per_page : page * per_page]
        parts = url.path.split("/")
        if parts[-1] == "jobs":
            assert query["filter"] == "all"
            found = self.jobs[int(parts[-2])]
            return {"total_count": len(found), "jobs": found[(page - 1) * per_page : page * per_page]}
        start, end = query["created"].split("..")
        found = sorted(
            (run for run in self.runs.get(parts[3], []) if start <= run["created_at"] <= end),
            key=lambda run: run["created_at"],
            reverse=True,
        )
        shown = found[:1000]  # GitHub serves at most 1,000 results, but reports the whole count
        return {"total_count": len(found), "workflow_runs": shown[(page - 1) * per_page : page * per_page]}

    def jobs_asked(self) -> list[str]:
        return [path for path in self.asked if "/jobs?" in path]


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return CLOCK[0]


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setattr(aw, "_fetch", fake)
    monkeypatch.setattr(aw, "datetime", Clock)
    monkeypatch.setenv("GITHUB_BILLING_TOKEN", "t")
    monkeypatch.delenv("STATE_DIRECTORY", raising=False)
    CLOCK[0] = NOW
    return fake


def measure(*extra: str, now: datetime = NOW, alerts=None, publish: bool = False) -> dict[str, aw.Measurement]:
    CLOCK[0] = now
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

    def short(path, token):
        body, headers = real(path, token)
        if "/actions/runs?" in path and "page=2" in path:
            body = {**body, "workflow_runs": body["workflow_runs"][:-1]}
        return body, headers

    monkeypatch.setattr(aw, "_fetch", short)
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
    assert facts["day:2030-03-03"].state == "unknown"
    assert facts["day:2030-03-03"].detail.startswith("1 jobs not finished after the settle time")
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
        {"status": "completed", "completed_at": None},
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
    github.run("private-a", now - timedelta(minutes=5), [job(1, now - timedelta(minutes=so_far), so_far * 60 - 30)])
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


def outcome(*, sns: bool = False, telegram: bool = False, **more: object) -> PublishResult:
    """What krepis.alerts.publish returns, with the channels that delivered."""
    return PublishResult(sns=ChannelResult(ok=sns), telegram=ChannelResult(ok=telegram), **more)


class FakeAlerts:
    """``fail`` publishes raise first; then each publish returns the next of ``results``, else SNS delivered."""

    def __init__(self, fail: int = 0, results: list[object] | None = None) -> None:
        self.sent: list[dict] = []
        self.fail = fail
        self.results = list(results or [])

    def publish(self, message: str, **kwargs: object) -> object:
        if self.fail:
            self.fail -= 1
            raise RuntimeError("transport down")
        self.sent.append({"message": message, **kwargs})
        return self.results.pop(0) if self.results else outcome(sns=True)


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


@pytest.mark.parametrize("extra", [[], ["--alerts"]])
def test_publishing_without_a_state_directory_is_refused(monkeypatch, extra):
    monkeypatch.delenv("STATE_DIRECTORY", raising=False)
    with pytest.raises(SystemExit) as refused:
        aw._parse_args([*BASE, *extra, "--publish"])
    assert refused.value.code == 2


def test_a_dry_run_publishes_and_pages_nothing(github, monkeypatch, tmp_path, capsys):
    github.run("private-a", NOW - timedelta(hours=1), [job(1, NOW - timedelta(hours=1), 3600)])
    alerts = FakeAlerts()
    monkeypatch.setitem(sys.modules, "krepis.alerts", types.SimpleNamespace(publish=alerts.publish))
    seen: list[tuple[str, bool]] = []

    def run_check(check_id, measure, *, publish, **_):
        facts = {fact.key: fact for fact in measure()}
        assert facts["today"].state == "attention"
        seen.append((check_id, publish))
        return 1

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


def test_a_published_run_writes_both_details_and_the_record(github, monkeypatch, tmp_path):
    monkeypatch.setenv("FLEET_CHECK_RESULT_ALLOW_TEST_WRITES", "1")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    CLOCK[0] = now
    github.run("private-a", now, [job(1, now - timedelta(seconds=30), 1)])
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="example-bucket")
        assert aw.main([*BASE, "--daily-cap", "100000", "--state-dir", str(tmp_path), "--publish"]) == 0
        keys = {item["Key"] for item in s3.list_objects_v2(Bucket="example-bucket")["Contents"]}
        day = ((now - timedelta(hours=6)).date() - timedelta(days=1)).isoformat()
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


@pytest.fixture
def state(github, monkeypatch, tmp_path) -> list[str]:
    """Published runs with a state directory; the details are not what these tests check."""
    monkeypatch.setattr(aw, "write_detail", lambda *_, **__: None)
    return ["--state-dir", str(tmp_path)]


def test_a_completed_run_is_not_read_again_until_it_is_re_run(github, state):
    """Reading every run's jobs on every run would spend the token that other checks share."""
    first = github.run("private-a", NOW - timedelta(hours=3), [job(1, NOW - timedelta(hours=3), 600)])
    github.run("internal-c", NOW - timedelta(hours=2), [job(2, NOW - timedelta(hours=2), 300)])
    assert measure(*state, publish=True)["today"].detail.startswith("projected 30 minutes from 15 so far")
    assert len(github.jobs_asked()) == 2
    github.asked.clear()
    assert measure(*state, publish=True, now=NOW + timedelta(minutes=1))["today"].state == "ok"
    assert github.jobs_asked() == []
    first.update(run_attempt=2, updated_at=stamp(NOW))
    github.jobs[first["id"]].append(job(3, NOW, 120))
    facts = measure(*state, publish=True, now=NOW + timedelta(minutes=2))
    assert github.jobs_asked() == [
        f"/repos/example/private-a/actions/runs/{first['id']}/jobs?filter=all&per_page=100&page=1"
    ]
    assert "from 17 so far" in facts["today"].detail


def test_a_run_still_going_is_read_again(github, state):
    github.run(
        "private-a", NOW - timedelta(minutes=30), [job(1, NOW - timedelta(minutes=20), None)], status="in_progress"
    )
    measure(*state, publish=True)
    github.asked.clear()
    measure(*state, publish=True)
    assert len(github.jobs_asked()) == 1


def test_a_settled_day_is_stored_and_not_read_again(github, state):
    github.run("private-a", YESTERDAY, [job(1, YESTERDAY, 600)])
    assert measure(*state, publish=True)["day:2030-03-03"].detail == "10 minutes, cap 100"
    github.asked.clear()
    github.run("private-a", YESTERDAY + timedelta(hours=1), [job(2, YESTERDAY, 6000)])  # unseen once stored
    facts = measure(*state, "--repo-cap", "private-a=5", publish=True, now=NOW + timedelta(hours=2))
    assert facts["day:2030-03-03"].detail == "10 minutes, cap 100"
    assert facts["repo:private-a"].state == "attention"
    assert not [path for path in github.asked if "created=2030-03-03" in path]


def test_a_day_that_is_not_graded_is_not_stored(github, state):
    github.run("private-a", YESTERDAY, [job(1, YESTERDAY, 600)])
    github.fail["internal-c"] = 500
    assert measure(*state, publish=True)["day:2030-03-03"].state == "unknown"
    del github.fail["internal-c"]
    github.asked.clear()
    assert measure(*state, publish=True)["day:2030-03-03"].state == "ok"
    assert [path for path in github.asked if "created=2030-03-03" in path]


def test_old_cache_entries_and_stored_days_are_dropped(github, state, tmp_path):
    github.run("private-a", YESTERDAY, [job(1, YESTERDAY, 600)])
    measure(*state, publish=True)
    assert (tmp_path / "actions-workflows-day-2030-03-03.json").exists()
    later = NOW + timedelta(days=aw.CACHE_DAYS + 2)
    measure(*state, publish=True, now=later)
    assert not (tmp_path / "actions-workflows-day-2030-03-03.json").exists()
    cache = json.loads((tmp_path / "actions-workflows-runs.json").read_text())
    assert cache == {"runs": {}}


def test_reading_stops_at_the_rate_margin_and_what_is_unread_is_unknown(github, capsys):
    github.run("private-a", YESTERDAY, [job(1, YESTERDAY, 60)])
    github.run("internal-c", NOW - timedelta(hours=1), [job(2, NOW - timedelta(hours=1), 60)])
    # The list, the count and internal-c's runs of the day are read; that answer leaves fewer than the margin.
    github.remaining = aw.RATE_MARGIN + 2
    facts = measure("--repo-cap", "private-a=10")
    assert {fact.state for fact in facts.values()} == {"unknown"}
    assert "token is down to the requests kept for other checks" in facts["today"].detail
    assert facts["today"].value is None
    assert github.remaining == aw.RATE_MARGIN - 1  # nothing was asked after the answer that crossed it
    found = details(capsys)
    assert found["days/2030-03-03.json"]["total_minutes"] is None
    assert found["today.json"]["total_minutes"] is None


def test_a_rate_limited_answer_is_unknown(github, monkeypatch):
    real = github.__call__

    def limited(path, token):
        if "/jobs?" in path:
            raise GitHubRateLimitFault(path, 403, "limited", Message(), None)
        return real(path, token)

    github.run("private-a", YESTERDAY, [job(1, YESTERDAY, 60)])
    monkeypatch.setattr(aw, "_fetch", limited)
    fact = measure()["day:2030-03-03"]
    assert fact.state == "unknown"
    assert "rate limit was reached" in fact.detail


def test_the_day_is_the_newest_one_that_has_settled(github):
    early = datetime(2030, 3, 4, 3, tzinfo=timezone.utc)
    github.run("private-a", YESTERDAY - timedelta(days=1), [job(1, YESTERDAY - timedelta(days=1), 60)])
    facts = measure(now=early)
    assert set(facts) == {"day:2030-03-02", "today"}
    assert facts["day:2030-03-02"].final_at == datetime(2030, 3, 3, 6, tzinfo=timezone.utc)
    assert set(measure("--settle-hours", "2", now=early)) == {"day:2030-03-03", "today"}


@pytest.mark.parametrize("hours", ["0", "24"])
def test_a_settle_time_outside_the_day_is_refused(github, hours):
    with pytest.raises(SystemExit):
        aw._parse_args([*BASE, "--settle-hours", hours])


def test_a_job_that_ends_before_it_starts_counts_zero_and_does_not_blank_its_repository(github, capsys):
    github.run(
        "private-a",
        YESTERDAY,
        [{**job(1, YESTERDAY, 60), "completed_at": "2030-03-02T00:00:00Z"}, job(2, YESTERDAY, 120)],
    )
    fact = measure()["day:2030-03-03"]
    assert (fact.state, fact.detail) == ("ok", "2 minutes, cap 100; 1 jobs ended before they started, counted 0")
    assert details(capsys)["days/2030-03-03.json"]["jobs_ending_before_start"] == 1


def test_repositories_hidden_from_the_token_make_the_totals_unknown(github, capsys):
    github.private_count = 5
    facts = measure("--repo-cap", "private-a=10")
    assert facts["day:2030-03-03"].state == facts["today"].state == "unknown"
    assert "3 of 5 private repositories are hidden from the token" in facts["day:2030-03-03"].detail
    assert facts["repo:private-a"].state == "ok"
    assert (
        details(capsys)["today.json"]["hidden_repositories"] == "3 of 5 private repositories are hidden from the token"
    )


def test_a_count_github_does_not_give_is_said_not_checked(github, capsys):
    github.private_count = None
    facts = measure()
    assert facts["day:2030-03-03"].state == "ok"
    assert "completeness not checked" in facts["day:2030-03-03"].detail
    assert "completeness not checked" in details(capsys)["today.json"]["completeness"]


def test_a_job_listed_under_two_attempts_is_counted_once_and_not_taken_for_a_short_read(github):
    github.run("private-a", YESTERDAY, [job(1, YESTERDAY, 600), job(1, YESTERDAY, 600)])
    fact = measure()["day:2030-03-03"]
    assert (fact.state, fact.detail) == ("ok", "10 minutes, cap 100")


def test_the_row_is_not_dated_by_a_day_other_than_the_one_measured(github):
    github.run("private-a", NOW - timedelta(hours=1), [job(1, NOW - timedelta(hours=1), 60)])
    args = aw._parse_args(BASE)
    CLOCK[0] = NOW.replace(hour=23, minute=59, second=59)
    assert {fact.key: fact for fact in aw.measure(args, CLOCK[0], None)}["today"].value == 1.0
    late = CLOCK[0]
    CLOCK[0] = late + timedelta(seconds=2)  # run_check started after midnight
    assert {fact.key: fact for fact in aw.measure(args, late, None)}["today"].value is None


@pytest.mark.parametrize(
    "result, paged",
    [
        (outcome(sns=True), True),
        (outcome(telegram=True), True),
        (outcome(dedup_skipped=True), True),
        (outcome(digest=ChannelResult(ok=True)), True),
        (outcome(), False),  # the event was recorded, but no channel delivered it
        (outcome(digest=ChannelResult(ok=False)), False),
        (object(), False),
        (None, False),
    ],
)
def test_a_day_counts_as_paged_only_when_a_channel_delivered(over_today, tmp_path, result, paged):
    """publish returns normally when only the intake event was recorded; such a day must page again."""
    alerts = FakeAlerts(results=[result])
    first = measure("--alerts", "--state-dir", str(tmp_path), alerts=alerts, publish=True)["today"]
    state_file = tmp_path / "actions-workflows-pages.json"
    if paged:
        assert first.detail.endswith("; paged")
        assert json.loads(state_file.read_text()) == {"paged": ["2030-03-04"]}
    else:
        assert first.detail.endswith("; page reached no channel, tried again next run")
        assert not state_file.exists()
    second = measure("--alerts", "--state-dir", str(tmp_path), alerts=alerts, publish=True)["today"]
    assert len(alerts.sent) == (1 if paged else 2)
    assert second.detail.endswith("already paged today" if paged else "; paged")


def test_today_stops_at_the_cutoff_and_such_a_run_is_not_cached(github, state):
    """A job that finished between the cutoff and the read of its page must not add minutes past the cutoff."""
    github.run("private-a", NOW - timedelta(hours=1), [job(1, NOW - timedelta(minutes=30), 35 * 60)])
    facts = measure(*state, publish=True)
    assert "from 30 so far" in facts["today"].detail
    assert facts["today"].value == 30.0
    github.asked.clear()
    later = measure(*state, publish=True, now=NOW + timedelta(minutes=10))
    assert len(github.jobs_asked()) == 1  # read again, as it was not final at the first cutoff
    assert "from 35 so far" in later["today"].detail


def test_a_job_that_ended_but_still_says_in_progress_closes_its_day(github, capsys):
    github.run("private-a", YESTERDAY, [job(1, YESTERDAY, 600), job(2, YESTERDAY, 60) | {"status": "in_progress"}])
    assert measure()["day:2030-03-03"].state == "ok"
    day = details(capsys)["days/2030-03-03.json"]
    assert (day["total_minutes"], day["unfinished_jobs"]) == (11, 0)


def test_a_settled_day_with_an_unfinished_job_gives_no_total(github, capsys):
    github.run("private-a", YESTERDAY, [job(1, YESTERDAY, 600), job(2, YESTERDAY + timedelta(hours=23), None)])
    fact = measure()["day:2030-03-03"]
    assert fact.state == "unknown"
    day = details(capsys)["days/2030-03-03.json"]
    assert (day["complete"], day["total_minutes"], day["total_runs"], day["counted_minutes"]) == (False, None, None, 10)
    assert day["unfinished_jobs"] == 1


@pytest.mark.parametrize(
    "never_started, state",
    [
        ({"status": "queued", "started_at": None, "completed_at": None}, "unknown"),
        ({"status": "completed", "started_at": None, "completed_at": "2030-03-03T01:00:00Z"}, "ok"),
    ],
)
def test_a_queued_job_keeps_the_day_open_and_a_finished_one_that_never_started_counts_zero(
    github, never_started, state
):
    github.run("private-a", YESTERDAY, [job(1, YESTERDAY, 120), {**job(2, YESTERDAY, 60), **never_started}])
    fact = measure()["day:2030-03-03"]
    assert fact.state == state
    if state == "ok":
        assert fact.detail == "2 minutes, cap 100"
    else:
        assert fact.detail.startswith("1 jobs not finished after the settle time; at least 2 minutes counted")


def test_a_lower_bound_already_over_the_cap_is_over_and_the_day_is_not_stored(github, state, tmp_path):
    # 110 minutes counted and one job unfinished: the day is at least 110 against a cap of 100
    github.run("private-a", YESTERDAY, [job(1, YESTERDAY, 6600), job(2, YESTERDAY + timedelta(hours=23), None)])
    facts = measure(*state, "--repo-cap", "private-a=50", publish=True)
    assert facts["day:2030-03-03"].state == "attention"
    assert "at least 110 minutes counted, cap 100" in facts["day:2030-03-03"].detail
    assert facts["repo:private-a"].state == "attention"
    assert "at least 110 minutes" in facts["repo:private-a"].detail
    assert not (tmp_path / "actions-workflows-day-2030-03-03.json").exists()
    github.asked.clear()
    measure(*state, publish=True)
    assert [path for path in github.asked if "created=2030-03-03" in path]  # read again: not final


def test_a_lower_bound_under_the_cap_stays_unknown(github):
    github.run("private-a", YESTERDAY, [job(1, YESTERDAY, 600), job(2, YESTERDAY + timedelta(hours=23), None)])
    facts = measure("--repo-cap", "private-a=50")
    assert facts["day:2030-03-03"].state == "unknown"
    assert facts["repo:private-a"].state == "unknown"


def test_today_not_fully_read_is_over_when_its_pace_already_is(github):
    # 60 minutes counted in 12 hours is a pace of at least 120 a day against 100; internal-c is unread
    github.run("private-a", NOW - timedelta(hours=1), [job(1, NOW - timedelta(hours=1), 3600)])
    github.fail["internal-c"] = 500
    fact = measure()["today"]
    assert fact.state == "attention"
    assert "on pace for at least 120" in fact.detail


def test_today_not_fully_read_under_the_cap_stays_unknown(github):
    github.run("private-a", NOW - timedelta(hours=1), [job(1, NOW - timedelta(hours=1), 600)])
    github.fail["internal-c"] = 500
    assert measure()["today"].state == "unknown"


def test_a_day_with_an_unread_repository_is_over_when_the_rest_already_is(github):
    github.run("private-a", YESTERDAY, [job(1, YESTERDAY, 6600)])
    github.fail["internal-c"] = 500
    fact = measure()["day:2030-03-03"]
    assert fact.state == "attention"
    assert "at least 110 minutes counted" in fact.detail
