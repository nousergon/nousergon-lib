"""Each test names the production failure it prevents. All names and figures are invented."""

from __future__ import annotations

import gzip
import io
import json
import tarfile
import urllib.error
from datetime import datetime, timedelta, timezone
from email.message import Message

import boto3
import pytest
from moto import mock_aws

from nousergon_lib import repo_lines
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV

psycopg2 = pytest.importorskip("psycopg2")

BUCKET = "example-bucket"
ARGS = ["--org", "example", "--bucket", BUCKET, "--cadence-minutes", "1440",
        "--grace-minutes", "120"]
HEAD = "0" * 40
TREE = {
    "app.py": b"# why\nx = 1\n\nprint(x)\n",
    "a_copy_without_extension": b"# why\nx = 1\n\nprint(x)\n",
    "copy_of_app.py": b"# why\nx = 1\n\nprint(x)\n",
    ".github/workflows/ci.yml": b"on: push\njobs: {}\n",
    ".hidden.toml": b"a = 1\n",
    "settings.json": b'{\n  "a": 1\n}\n',
    "job.service": b"[Service]\nType=oneshot\n",
    "uv.lock": b"[[package]]\nname = 'x'\n",
    "package-lock.json": b'{\n  "lockfileVersion": 3\n}\n',
    "README.md": b"# Title\n\nWords.\n",
    "odd.sh": b"# coding: standards\necho odd\n",
    "check": b"#!/bin/sh\necho no extension\n",
    "logo.png": b"\x89PNG\r\n\x1a\n\x00\x00",
}


def packed(tree: dict[str, bytes]) -> bytes:
    """A tarball as GitHub sends one: everything under one folder, and here a link that points outside it."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as archive:
        for name, body in tree.items():
            entry = tarfile.TarInfo(f"example-a-1/{name}")
            entry.size = len(body)
            archive.addfile(entry, io.BytesIO(body))
        link = tarfile.TarInfo("example-a-1/link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/hostname"
        archive.addfile(link)
    return raw.getvalue()


def commit(sha: str, date: datetime, *parents: str) -> dict[str, object]:
    """A commit as GitHub's REST API describes it, reduced to the fields that are read."""
    return {"sha": sha, "commit": {"committer": {"date": date.isoformat()}},
            "parents": [{"sha": parent} for parent in parents]}


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes | int]:
    """What GitHub sends per repository: a tarball, or the status it refuses with."""
    answers: dict[str, bytes | int] = {}
    new = commit(HEAD, datetime.now(timezone.utc))

    def api(_method: str, path: str, _token: str) -> tuple[object, str]:
        answer = answers[path.split("/")[3]]
        if isinstance(answer, int):
            raise urllib.error.HTTPError(path, answer, "secret text", Message(), None)
        return (new if path.endswith("/HEAD") else [new]), ""

    monkeypatch.setattr(repo_lines, "api_json", api)
    monkeypatch.setattr(repo_lines, "list_org_repos_archived_flags",
                        lambda _org, _token: {"example/a": False, "example/b": False, "example/old": True})
    monkeypatch.setattr(repo_lines, "safe_urlopen", lambda request: io.BytesIO(answers[request.full_url.split("/")[5]]))
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    return answers


def test_locks_copies_or_workflows_are_counted_wrongly(github: dict[str, bytes | int]) -> None:
    github["a"] = packed(TREE)
    lines = repo_lines.measure_repo("example", "a", HEAD, "t")
    # Code is app.py, its copy and odd.sh; config is the workflow, the unit, the hidden file and the JSON file without its brackets.
    assert (lines.code, lines.config, lines.docs) == (5, 6, 5)
    assert (lines.unknown_files, lines.generated_files) == (2, 2)
    assert lines.languages["Python"] == {"files": 2, "source": 4, "comments": 2}


def damaged() -> bytes:
    """A complete tarball in which one member's header is wrong, so that tarfile takes it for the end."""
    plain = bytearray(gzip.decompress(packed(TREE)))
    whole = gzip.compress(bytes(plain))
    plain[1024] ^= 1
    return gzip.compress(bytes(plain))[:-8] + whole[-8:]


@pytest.mark.parametrize(
    "answer", [packed(TREE)[:-200], damaged(), b"not a tarball",
               packed(TREE)[:100] + b"\xff" * 200 + packed(TREE)[300:], packed({"logo.png": b"\x00"})]
)
def test_a_repository_that_was_not_counted_reads_as_empty(github: dict[str, bytes | int], answer: bytes) -> None:
    github["a"] = answer
    with pytest.raises(repo_lines.NotCounted):
        _ = repo_lines.measure_repo("example", "a", HEAD, "t")


def test_a_file_in_another_encoding_is_left_out_or_miscounted_silently(github: dict[str, bytes | int]) -> None:
    legacy = '# coding: cp932\nx = """\n\u8868"""\n'.encode("cp932")
    github["a"] = packed({"app.py": b"x = 1\n", "legacy.py": legacy})
    with pytest.raises(repo_lines.NotCounted, match="1 files"):
        _ = repo_lines.measure_repo("example", "a", HEAD, "t")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-32"])
def test_a_byte_order_mark_or_a_comment_about_coding_changes_its_figures(
    github: dict[str, bytes | int], encoding: str
) -> None:
    github["a"] = packed({
        "app.py": "# \u00c5ngstr\u00f6m\n\nx = 1\n".encode(encoding),
        "run.sh": "#!/bin/sh\n# coding: standards\necho \u00c5\n".encode(encoding),
    })
    lines = repo_lines.measure_repo("example", "a", HEAD, "t")
    assert (lines.code, lines.docs, lines.unknown_files) == (2, 3, 0)


@mock_aws
def test_a_rerun_repeats_a_day_or_one_bad_repository_hides_the_others(
    github: dict[str, bytes | int], server: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket=BUCKET)

    def published(key: str) -> dict[str, object]:
        return json.loads(client.get_object(Bucket=BUCKET, Key=f"ops/checks/repo-lines/{key}")["Body"].read())

    monkeypatch.setenv("DATABASE_URL", server)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    github["a"], github["b"] = packed(TREE), 500
    assert repo_lines.main(ARGS) == 1  # a dry run stores nothing
    assert "Contents" not in client.list_objects_v2(Bucket=BUCKET)
    assert repo_lines.main([*ARGS, "--publish"]) == 1
    assert [row["repo"] for row in published("rows.json")["rows"]] == ["a"]
    assert published("latest.json")["findings"] == [{"key": "repo:b", "detail": "GitHub answered HTTP 500"}]
    github["a"], github["b"] = packed({"app.py": b"x = 1\n"}), packed(TREE)
    new = commit("1" * 40, datetime.now(timezone.utc))
    monkeypatch.setattr(repo_lines, "api_json", lambda _m, path, _t: (new if path.endswith("/HEAD") else [new], ""))
    old = datetime.now(timezone.utc) - timedelta(days=repo_lines.HISTORY_DAYS)
    with psycopg2.connect(server) as conn, conn.cursor() as cursor:
        cursor.execute(repo_lines.UPSERT, (old.date(), "a", "0" * 40, 1, 1, 1, 0, 0, "{}", old, "r"))
    conn.close()
    assert repo_lines.main([*ARGS, "--publish"]) == 0
    assert [(row["repo"], row["lines"]) for row in published("rows.json")["rows"]] == [("a", 1), ("b", 16)]
    assert published("latest.json")["status"] == "ok"
    assert "secret" not in capsys.readouterr().out


NOW = datetime(2026, 5, 31, 9, 20, tzinfo=timezone.utc)
MOMENTS = {(NOW - timedelta(days=days)).date(): NOW - timedelta(days=days) for days in repo_lines.CHANGE_DAYS}


def test_a_past_day_is_counted_at_a_branch_that_was_merged_later(monkeypatch: pytest.MonkeyPatch) -> None:
    merge, side, main, old = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
    listed = [commit(merge, NOW - timedelta(hours=1), main, side), commit(side, NOW - timedelta(days=2), main),
              commit(main, NOW - timedelta(days=5), old)]
    monkeypatch.setattr(repo_lines, "api_json", lambda *_: (listed, ""))
    head = repo_lines._Commit.model_validate(listed[0])
    found = repo_lines.commits_at("example", "a", "t", head, MOMENTS)
    assert list(found.values()) == [main, old, old]  # and `old` itself is before the list begins
    first = repo_lines._Commit.model_validate(commit(merge, NOW - timedelta(days=3)))
    monkeypatch.setattr(repo_lines, "api_json", lambda *_: ([], ""))
    assert list(repo_lines.commits_at("example", "a", "t", first, MOMENTS)) == [(NOW - timedelta(days=1)).date()]


def test_an_unknown_change_reads_as_no_change_or_an_archived_repository_stays(server: str) -> None:
    today = NOW.date()

    def lines(code: int) -> repo_lines.Lines:
        return repo_lines.Lines(commit=HEAD, code=code, config=0, docs=0, unknown_files=0, generated_files=0, languages={})

    found = {(today, "kept"): lines(80), (today - timedelta(days=1), "kept"): lines(90),
             (today - timedelta(days=30), "kept"): lines(50), (today, "archived"): lines(5)}
    _ = repo_lines.store(server, today, ["kept", "archived"], found, NOW, "r")
    _ = repo_lines.store(server, today, ["kept"], {}, NOW, "r")
    with psycopg2.connect(server) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT repo, lines, change_1d, change_7d, change_30d, stale FROM repo_lines_page")
        assert cursor.fetchall() == [("kept", 80, -10, None, 30, True)]
        cursor.execute("DELETE FROM repo_lines_daily WHERE run_id = 'r'")
    conn.close()


@mock_aws
def test_a_day_that_was_missed_leaves_a_gap_for_good(
    github: dict[str, bytes | int], server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket=BUCKET)
    monkeypatch.setenv("DATABASE_URL", server)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    monkeypatch.setattr(repo_lines, "list_org_repos_archived_flags", lambda *_: {"example/c": False})
    monkeypatch.setattr(repo_lines, "commits_at", lambda _o, _r, _t, _h, moments: dict.fromkeys(moments, "e" * 40))
    github["c"] = packed(TREE)
    assert repo_lines.main([*ARGS, "--publish"]) == 0
    body = json.loads(client.get_object(Bucket=BUCKET, Key="ops/checks/repo-lines/rows.json")["Body"].read())
    assert [row["commit"] for row in body["rows"] if row["repo"] == "c"] == ["e" * 40] * 3 + [HEAD]
    with psycopg2.connect(server) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT repo, change_1d, change_30d, stale FROM repo_lines_page")
        assert cursor.fetchall() == [("c", 0, 0, False)]
    conn.close()


@mock_aws
def test_no_list_of_repositories_reads_as_nothing_to_count(monkeypatch: pytest.MonkeyPatch) -> None:
    boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=BUCKET)
    monkeypatch.setenv("GITHUB_TOKEN", "t")

    def refused(*_: object) -> dict[str, bool]:
        raise urllib.error.HTTPError("u", 403, "no", Message(), None)

    monkeypatch.setattr(repo_lines, "list_org_repos_archived_flags", refused)
    assert repo_lines.main(ARGS) == 1


@mock_aws
def test_an_unchanged_repository_is_downloaded_again_every_day(
    github: dict[str, bytes | int], server: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=BUCKET)
    monkeypatch.setenv("DATABASE_URL", server)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    head = commit(HEAD, NOW - timedelta(days=40))
    monkeypatch.setattr(repo_lines, "api_json", lambda _m, path, _t: (head if path.endswith("/HEAD") else [head], ""))
    downloads = []

    def download(request: object) -> io.BytesIO:
        downloads.append(request)
        return io.BytesIO(packed(TREE))

    monkeypatch.setattr(repo_lines, "safe_urlopen", download)
    for day in (NOW, NOW + timedelta(days=1)):
        measured = repo_lines.measure("example", ["unchanged"], BUCKET, "repo-lines", True, day)
        assert measured[0].state == "ok"
        assert len(downloads) == 1
    with psycopg2.connect(server) as conn, conn.cursor() as cursor:
        cursor.execute("""SELECT code, config, docs, unknown_files, generated_files, languages
            FROM repo_lines_daily WHERE repo = 'unchanged' AND day = ANY(%s) ORDER BY day""",
                       ([NOW.date(), (NOW + timedelta(days=1)).date()],))
        rows = cursor.fetchall()
    conn.close()
    assert len(rows) == 2
    assert rows[0] == rows[1]
    assert rows[1][:5] == (5, 6, 5, 2, 2)
    assert rows[1][5]["Python"] == {"files": 2, "source": 4, "comments": 2}
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["counted"] for line in logs if line["step"] == "count"] == [True, False]
    assert [line["reused"] for line in logs if line["step"] == "store"] == [3, 3]


def test_a_past_day_at_a_stored_commit_is_counted_again(server: str, monkeypatch: pytest.MonkeyPatch) -> None:
    lines = repo_lines.Lines(commit=HEAD, code=5, config=6, docs=5, unknown_files=2, generated_files=2,
                            languages={"Python": {"files": 2, "source": 4, "comments": 2}})
    old = lines.model_copy(update={"code": 1, "languages": {}})
    _ = repo_lines.store(server, NOW.date(), ["cached"],
                         {(NOW.date(), "cached"): lines, ((NOW - timedelta(days=2)).date(), "cached"): old}, NOW, "cache")
    cached = repo_lines.known(server, ["cached"])
    assert cached == {("cached", HEAD): lines}
    head = repo_lines._Commit.model_validate(commit(HEAD, NOW - timedelta(days=40)))
    monkeypatch.setattr(repo_lines, "commits_at", lambda _o, _r, _t, _h, moments: dict.fromkeys(moments, HEAD))

    def unexpected_download(*_: object) -> None:
        pytest.fail("a stored commit must not request a tarball")

    monkeypatch.setattr(repo_lines, "safe_urlopen", unexpected_download)
    found = repo_lines.missing_days("example", "t", NOW, {"cached": head}, [], "cache", cached)
    assert found == {(day, "cached"): lines for day in MOMENTS}


def test_an_unreadable_cache_counts_everything_before_the_write_fails(
    github: dict[str, bytes | int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", "unused")

    def failed_read(*_: object) -> dict[tuple[str, str], repo_lines.Lines]:
        raise psycopg2.OperationalError("read failed")

    monkeypatch.setattr(repo_lines, "known", failed_read)
    with pytest.raises(psycopg2.OperationalError, match="read failed"):
        _ = repo_lines.measure("example", ["a"], BUCKET, "repo-lines", True, NOW)
