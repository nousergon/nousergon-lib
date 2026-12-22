"""Each test names the production failure it prevents. All names and figures are invented."""

from __future__ import annotations

import gzip
import io
import json
import os
import shutil
import subprocess
import tarfile
import urllib.error
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from nousergon_lib import repo_lines
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV

psycopg2 = pytest.importorskip("psycopg2")

BUCKET = "example-bucket"
ARGS = ["--org", "example", "--repo", "a", "--repo", "b", "--bucket", BUCKET, "--cadence-minutes", "1440",
        "--grace-minutes", "120"]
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
    "odd.sh": b"# coding: standards\necho '\x81\x8d'\n",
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


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes | int]:
    """What GitHub sends per repository: a tarball, or the status it refuses with."""
    answers: dict[str, bytes | int] = {}

    def api(_method: str, path: str, _token: str) -> tuple[object, str]:
        answer = answers[path.split("/")[3]]
        if isinstance(answer, int):
            raise urllib.error.HTTPError(path, answer, "secret text", Message(), None)
        return {"sha": "0" * 40}, ""

    monkeypatch.setattr(repo_lines, "api_json", api)
    monkeypatch.setattr(repo_lines, "safe_urlopen", lambda request: io.BytesIO(answers[request.full_url.split("/")[5]]))
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    return answers


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A throwaway local Postgres: the write rule is SQL, so only a real server can test it."""
    found = sorted(Path("/usr/lib/postgresql").glob("*/bin/pg_ctl")) or [Path(shutil.which("pg_ctl") or "")]
    if not found[-1].is_file():
        assert not os.environ.get("CI"), "CI must run the Postgres tests"
        pytest.skip("no local Postgres")
    root = tmp_path_factory.mktemp("pg")
    ctl = [str(found[-1]), "-D", str(root / "data"), "-w", "-s"]
    subprocess.run([*ctl, "initdb", "-o", "-A trust -U test"], check=True)
    subprocess.run([*ctl, "-l", str(root / "log"), "-o", f"-k {root} -c listen_addresses=''", "start"], check=True)
    yield f"host={root} user=test dbname=postgres"
    subprocess.run([*ctl, "-m", "immediate", "stop"], check=True)


def test_locks_copies_or_workflows_are_counted_wrongly(github: dict[str, bytes | int]) -> None:
    github["a"] = packed(TREE)
    lines = repo_lines.measure_repo("example", "a", "t")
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
    "answer", [404, packed(TREE)[:-200], damaged(), b"not a tarball",
               packed(TREE)[:100] + b"\xff" * 200 + packed(TREE)[300:], packed({"logo.png": b"\x00"})]
)
def test_a_repository_that_was_not_counted_reads_as_empty(github: dict[str, bytes | int], answer: bytes | int) -> None:
    github["a"] = answer
    with pytest.raises(repo_lines.NotCounted) as raised:
        _ = repo_lines.measure_repo("example", "a", "t")
    assert "secret" not in str(raised.value)


def test_a_file_that_could_not_be_read_is_left_out_silently() -> None:
    error = repo_lines.Language(language="__error__", fileCount=1, sourceCount=0, documentationCount=0)
    fine = repo_lines.Language(language="Python", fileCount=1, sourceCount=5, documentationCount=0)
    with pytest.raises(repo_lines.NotCounted, match="1 files"):
        _ = repo_lines.total("0" * 40, [fine, error])


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-32", "latin-1"])
def test_the_encoding_of_a_file_or_a_comment_about_coding_changes_its_figures(
    github: dict[str, bytes | int], encoding: str
) -> None:
    github["a"] = packed({
        "app.py": "# \u00c5ngstr\u00f6m\n\nx = 1\n".encode(encoding),
        "run.sh": "#!/bin/sh\n# coding: standards\necho \u00c5\n".encode(encoding),
    })
    lines = repo_lines.measure_repo("example", "a", "t")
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
    old = datetime.now(timezone.utc) - timedelta(days=repo_lines.HISTORY_DAYS)
    with psycopg2.connect(server) as conn, conn.cursor() as cursor:
        cursor.execute(repo_lines.UPSERT, (old.date(), "a", "0" * 40, 1, 1, 1, 0, 0, "{}", old, "r"))
    conn.close()
    assert repo_lines.main([*ARGS, "--publish"]) == 0
    assert [(row["repo"], row["lines"]) for row in published("rows.json")["rows"]] == [("a", 1), ("b", 16)]
    assert published("latest.json")["status"] == "ok"
    assert "secret" not in capsys.readouterr().out
