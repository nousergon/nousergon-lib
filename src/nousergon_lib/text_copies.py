"""Do copies of a shared text still match their source?

    python -m nousergon_lib.text_copies --config FILE [--publish]

The config file is YAML (:class:`Config`)::

    check_id: text-copies
    bucket: example-bucket
    cadence_minutes: 1440
    grace_minutes: 120
    org: acme
    texts:
      - source: {repo: docs, path: rules.md}
        copies:
          - {repo: agents, path: AGENTS.md, sections: [Core]}
          - {repo: ops, path: context.md, sections: [Core, Card]}

GITHUB_TOKEN must be able to read each file on its repository's default branch. A section runs
from the line after ``## Name`` to the next line starting with ``## `` or the end of the source.
After trimming whitespace at both ends, it must appear exactly once as complete lines anywhere
in the copy. Attention names the copy and section. An unreadable file or a missing or empty
source section makes the measurement unknown.
"""

from __future__ import annotations

import argparse
import base64
import re
import sys
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from typing import Annotated, cast
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from nousergon_lib.check_settings import CheckSettings
from nousergon_lib.config_args import read_config
from nousergon_lib.github_http import api_json
from nousergon_lib.required_env import required_env
from nousergon_lib.run_check import Measurement, run_check

Text = Annotated[str, StringConstraints(min_length=1)]


class File(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    repo: Text
    path: Text


class Copy(File):
    sections: list[Text] = Field(min_length=1)


class SharedText(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: File
    copies: list[Copy] = Field(min_length=1)


class Config(CheckSettings):
    """The operator's config file."""

    bucket: Text
    org: Text
    texts: list[SharedText] = Field(min_length=1)


def _read(org: str, file: File, token: str) -> str | None:
    path = f"/repos/{org}/{file.repo}/contents/{quote(file.path)}"
    try:
        found, _ = api_json("GET", path, token)
        data = cast("dict[str, object]", found)
        content = data["content"]
        if data.get("encoding", "base64") != "base64" or not isinstance(content, str):
            return None
        return base64.b64decode("".join(content.splitlines()), validate=True).decode()
    except (OSError, HTTPException, KeyError, TypeError, ValueError):
        return None


def _sections(source: str) -> dict[str, str]:
    parts = re.split(r"^## (.*)$", source, flags=re.MULTILINE)
    return {name.removesuffix("\r"): body.strip() for name, body in zip(parts[1::2], parts[2::2], strict=True)}


def measure(config: Config, now: datetime) -> list[Measurement]:
    token = required_env("GITHUB_TOKEN")
    unknown: list[str] = []
    differences: list[str] = []
    for text in config.texts:
        source = text.source
        original = _read(config.org, source, token)
        if original is None:
            unknown.append(f"{source.repo}/{source.path} could not be read")
            continue
        sections = _sections(original)
        for copy in text.copies:
            contents = _read(config.org, copy, token)
            if contents is None:
                unknown.append(f"{copy.repo}/{copy.path} could not be read")
                continue
            for name in copy.sections:
                body = sections.get(name)
                if not body:
                    unknown.append(f"{source.repo}/{source.path} has no nonempty section {name}")
                    continue
                # Look ahead so two occurrences that share a line still count twice.
                matches = re.findall(rf"^(?={re.escape(body)}\r?$)", contents, re.MULTILINE)
                if len(matches) != 1:
                    differences.append(f"{copy.repo}/{copy.path} ({name}): {len(matches)} matches")
    return [Measurement(
        key="copies", state="unknown" if unknown else "attention" if differences else "ok",
        detail="; ".join([*unknown, *differences]) or "all copies match",
        observed_at=now, max_age=timedelta(minutes=config.cadence_minutes), final_at=now)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.text_copies", description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    loaded = read_config(parser, argv, Config, SharedText, File, Copy, component="text_copies")
    if loaded is None:
        return 1
    config, publish = loaded
    now = datetime.now(timezone.utc)
    return run_check(
        config.check_id, lambda: measure(config, now), label="Copies of shared texts",
        expected=("copies",), bucket=config.bucket, cadence_minutes=config.cadence_minutes,
        grace_minutes=config.grace_minutes, publish=publish)


if __name__ == "__main__":
    sys.exit(main())
