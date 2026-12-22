"""Record how many lines each repository holds, once a day. A metric with no limit.

Each run counts every ``--repo`` at its default branch's newest commit with pygount, and writes one
``repo_lines_daily`` row per repository for the run's UTC day. A second run that day replaces the rows. The
last ``HISTORY_DAYS`` days are then published as one document for the console's record reader.

``config`` is code lines in data and configuration languages, ``code`` those in every other language, and
``docs`` comments, Markdown and plain text. Pygount leaves out blank lines and lines of brackets only, binary
and generated files, lock files and exact copies of a file already counted. It can't count a text file in no
language it knows, such as a script without an extension: ``unknown_files`` says how many there were.

The verdict comes from :func:`nousergon_lib.run_check.run_check`, with one declared key per repository: ``ok``
when it was counted, ``unknown`` when it was not. A repository that can't be counted gets no row, never a zero.

``python -m nousergon_lib.repo_lines --help`` lists the arguments. It reads ``GITHUB_TOKEN`` (read access to
each repository's contents) and, with ``--publish``, ``DATABASE_URL``. Without ``--publish`` nothing is stored or
published. Needs the ``[repo-lines]`` extra.
"""

from __future__ import annotations

import argparse
import http.client
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol, cast
from uuid import uuid4

from pydantic import BaseModel, Field

from nousergon_lib.github_http import GITHUB_API, api_json, safe_urlopen
from nousergon_lib.run_check import Measurement, run_check

#: Days in the published document.
HISTORY_DAYS = 90
#: A run that takes longer than this grades old figures.
MAX_AGE = timedelta(hours=2)

#: Pygount's names for languages that hold data or configuration, before any ``+`` for an embedded one.
CONFIG = frozenset({"ApacheConf", "INI", "JSON", "Nginx configuration file", "Properties", "Systemd", "TOML",
                    "Terraform", "YAML"})
PROSE = frozenset({"Markdown", "Text only", "reStructuredText"})

DDL = """CREATE TABLE IF NOT EXISTS repo_lines_daily (
    day date NOT NULL,
    repo text NOT NULL,
    commit_sha text NOT NULL,
    code bigint NOT NULL,
    config bigint NOT NULL,
    docs bigint NOT NULL,
    unknown_files bigint NOT NULL,
    languages jsonb NOT NULL,
    observed_at timestamptz NOT NULL,
    run_id text NOT NULL,
    PRIMARY KEY (day, repo)
)"""
UPSERT = """INSERT INTO repo_lines_daily (day, repo, commit_sha, code, config, docs, unknown_files, languages,
        observed_at, run_id)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
    ON CONFLICT (day, repo) DO UPDATE SET commit_sha = excluded.commit_sha, code = excluded.code,
        config = excluded.config, docs = excluded.docs, unknown_files = excluded.unknown_files,
        languages = excluded.languages, observed_at = excluded.observed_at, run_id = excluded.run_id"""
HISTORY = """SELECT day, repo, commit_sha, code, config, docs, unknown_files, observed_at
    FROM repo_lines_daily WHERE day > %s ORDER BY day, repo"""


class _Commit(BaseModel):
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")


class Language(BaseModel):
    """One language of pygount's summary. Its source lines include those that hold only a string."""

    language: str
    files: int = Field(alias="fileCount", ge=0)
    source: int = Field(alias="sourceCount", ge=0)
    comments: int = Field(alias="documentationCount", ge=0)


class _Summary(BaseModel):
    languages: list[Language]


class Lines(BaseModel):
    commit: str
    code: int
    config: int
    docs: int
    unknown_files: int
    languages: dict[str, dict[str, int]]


class _S3(Protocol):
    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...  # noqa: N803


class NotCounted(Exception):  # noqa: N818 - an outcome of one repository, not a fault of the run
    """Why one repository has no figures. Its text is published."""


def fetch(org: str, repo: str, token: str, folder: Path) -> str:
    """Unpack the regular files of the default branch's newest commit into ``folder``. Returns the commit."""
    body, _ = api_json("GET", f"/repos/{org}/{repo}/commits/HEAD", token)
    commit = _Commit.model_validate(body).sha
    request = urllib.request.Request(  # noqa: S310 - safe_urlopen refuses anything but https
        f"{GITHUB_API}/repos/{org}/{repo}/tarball/{commit}",
        headers={"Authorization": f"Bearer {token}", "User-Agent": "nousergon-lib-repo-lines"},
    )
    with tempfile.TemporaryFile() as packed:
        with safe_urlopen(request) as response:
            shutil.copyfileobj(response, packed)
        _ = packed.seek(0)
        with tarfile.open(fileobj=packed, mode="r:gz") as archive:
            # Links are left out: pygount skips them, and one that points outside would stop the unpacking.
            archive.extractall(folder, members=[item for item in archive if item.isreg()], filter="data")
    return commit


def count(folder: Path) -> list[Language]:
    """Pygount's summary by language. Folders whose name starts with a dot are read too, as ``.github`` is."""
    counted = subprocess.run(  # noqa: S603 - a fixed command
        [sys.executable, "-I", "-m", "pygount.command", "--format=json", "--folders-to-skip=__pycache__",
         "--encoding=automatic;latin-1", folder.name],  # latin-1 reads any byte, so an odd file is still counted
        cwd=folder.parent, capture_output=True, check=True, timeout=1200,
    )
    return _Summary.model_validate_json(counted.stdout).languages


def total(commit: str, languages: Sequence[Language]) -> Lines:
    """The three figures, or :class:`NotCounted` when a file could not be read or nothing was counted."""
    code = config = docs = unknown_files = 0
    for item in languages:
        if item.language == "__error__":
            raise NotCounted(f"{item.files} files could not be read")
        docs += item.comments
        name = item.language.partition("+")[0]
        if name == "__unknown__":
            unknown_files = item.files
        elif name in PROSE:
            docs += item.source
        elif name in CONFIG:
            config += item.source
        else:
            code += item.source
    if not code + config + docs:
        raise NotCounted("no line was counted")
    by_language = {item.language: {"files": item.files, "source": item.source, "comments": item.comments}
                   for item in sorted(languages, key=lambda item: item.language)}
    return Lines(commit=commit, code=code, config=config, docs=docs, unknown_files=unknown_files, languages=by_language)


def measure_repo(org: str, repo: str, token: str) -> Lines:
    with tempfile.TemporaryDirectory(prefix="repo-lines-") as temporary:
        folder = Path(temporary) / "tree"
        folder.mkdir()
        try:
            return total(fetch(org, repo, token, folder), count(folder))
        except urllib.error.HTTPError as exc:
            raise NotCounted(f"GitHub answered HTTP {exc.code}") from None
        except (OSError, EOFError, http.client.HTTPException, tarfile.TarError, subprocess.SubprocessError,
                ValueError) as exc:
            raise NotCounted(f"could not be read or counted: {type(exc).__name__}") from None


def store(database_url: str, day: date, found: Mapping[str, Lines], observed_at: datetime, run_id: str,
          ) -> list[dict[str, object]]:
    """Write the day's rows and return the last ``HISTORY_DAYS`` days, in one transaction."""
    import psycopg2

    with closing(psycopg2.connect(database_url, connect_timeout=10)) as conn, conn, conn.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = '30s'")
        cursor.execute(DDL)
        for repo, lines in sorted(found.items()):
            cursor.execute(UPSERT, (day, repo, lines.commit, lines.code, lines.config, lines.docs, lines.unknown_files,
                                    json.dumps(lines.languages), observed_at, run_id))
        cursor.execute(HISTORY, (day - timedelta(days=HISTORY_DAYS),))
        rows = cast("list[tuple[date, str, str, int, int, int, int, datetime]]", cursor.fetchall())
    return [
        {"day": kept.isoformat(), "repo": repo, "commit": commit, "code": code, "config": config, "docs": docs,
         "lines": code + config + docs, "unknown_files": unknown_files, "observed_at": seen.isoformat()}
        for kept, repo, commit, code, config, docs, unknown_files, seen in rows
    ]


def _log(step: str, run_id: str, **fields: object) -> None:
    print(json.dumps({"component": "repo-lines", "step": step, "run_id": run_id, **fields}), flush=True)


def _env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} is not set")
    return value


def measure(org: str, repos: Sequence[str], bucket: str, check_id: str, publish: bool, now: datetime) -> list[Measurement]:
    """Count every repository, store and publish the figures, then state each expected key."""
    run_id, token = uuid4().hex, _env("GITHUB_TOKEN")
    database_url = _env("DATABASE_URL") if publish else ""
    found: dict[str, Lines] = {}
    measured: list[Measurement] = []
    for repo in repos:
        try:
            lines = found[repo] = measure_repo(org, repo, token)
            state, detail = "ok", f"{lines.code:,} code, {lines.config:,} config, {lines.docs:,} docs"
        except NotCounted as exc:
            state, detail = "unknown", str(exc)
        _log("count", run_id, repo=repo, state=state, detail=detail)
        measured.append(Measurement(key=f"repo:{repo}", state=state, detail=detail, observed_at=now,
                                    max_age=MAX_AGE, final_at=now))
    if publish:
        rows = store(database_url, now.date(), found, now, run_id)
        body = json.dumps({"generated_utc": now.isoformat(), "rows": rows}).encode()
        _ = cast("_S3", importlib.import_module("boto3").client("s3")).put_object(
            Bucket=bucket, Key=f"ops/checks/{check_id}/rows.json", Body=body, ContentType="application/json")
        _log("store", run_id, stored=len(found), published=len(rows))
    return measured


def _name(text: str) -> str:
    if not re.fullmatch(r"(?!\.{1,2}\Z)[A-Za-z0-9._-]+", text):
        raise argparse.ArgumentTypeError("not a GitHub name")
    return text


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.repo_lines", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--org", required=True, type=_name)
    _ = parser.add_argument("--repo", action="append", required=True, type=_name, help="repository to count; repeat")
    _ = parser.add_argument("--bucket", required=True, help="S3 bucket the check and the rows are published to")
    _ = parser.add_argument("--check-id", default="repo-lines", type=_name, help="default %(default)s")
    _ = parser.add_argument("--cadence-minutes", type=int, required=True, help="minutes between scheduled runs")
    _ = parser.add_argument("--grace-minutes", type=int, required=True, help="minutes a run may be late")
    _ = parser.add_argument("--publish", action="store_true", help="store and publish; only the scheduled unit does")
    args = parser.parse_args(argv)
    repos = tuple(dict.fromkeys(cast("list[str]", args.repo)))
    org, bucket, check_id, publish = (cast(str, args.org), cast(str, args.bucket), cast(str, args.check_id),
                                      cast(bool, args.publish))
    now = datetime.now(timezone.utc)
    return run_check(
        check_id, lambda: measure(org, repos, bucket, check_id, publish, now), label="Lines per repository",
        expected=tuple(f"repo:{repo}" for repo in repos), bucket=bucket,
        cadence_minutes=cast(int, args.cadence_minutes), grace_minutes=cast(int, args.grace_minutes), publish=publish,
    )


if __name__ == "__main__":
    raise SystemExit(main())
