"""Start GitHub workflows at a fixed time, from a host that keeps time.

    python -m nousergon_lib.workflow_dispatch --config FILE [--publish]

GitHub starts a scheduled workflow hours late under load. A workflow that must run near a set
time can declare ``workflow_dispatch`` too, and a host timer starts it through this module. The
workflow must then drop whichever of its two starts arrives second.

For each target it mints a GitHub App installation token with ``actions: write`` for that one
repository (:func:`nousergon_lib.github_app.installation_token`, so the App's credentials come
from the ``GROOM_GH_APP_*`` environment or SSM) and sends one ``workflow_dispatch`` event. The
target is ``ok`` only when GitHub answers 204, ``attention`` for any other answer, and
``unknown`` when no token could be minted or no answer came. :func:`nousergon_lib.run_check.run_check`
derives the verdict and sets the exit status. Without ``--publish`` it mints the tokens, sends no
event and stores nothing. Needs the ``[github_app]`` extra.

The config file is YAML (:class:`Config`)::

    check_id: workflow-dispatch
    bucket: example-bucket
    cadence_minutes: 1440
    grace_minutes: 120
    targets:
      - {repo: acme/widgets, workflow: report.yml, ref: main, inputs: {source: relay}}

Each run logs one JSON line per target with the run's ``run_id``: the repository, workflow, ref,
outcome and the HTTP status. No line or record holds a token or a response body.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.github_app import installation_token
from nousergon_lib.github_http import api_request, safe_urlopen
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.yaml_strict import safe_load_unique

#: The only grant a dispatch needs. GitHub refuses a mint that asks for more than the App holds.
PERMISSIONS = {"actions": "write"}
#: GitHub's answer to an accepted ``workflow_dispatch`` event.
ACCEPTED = 204


class Target(BaseModel):
    """One workflow to start."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    repo: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")]
    #: The workflow's file name in ``.github/workflows``.
    workflow: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]+\.ya?ml$")]
    ref: Annotated[str, StringConstraints(min_length=1)]
    inputs: dict[str, str] = Field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.repo}:{self.workflow}"


class Config(BaseModel):
    """The operator's config file."""

    model_config = ConfigDict(extra="forbid", strict=True)

    check_id: str
    bucket: str
    #: How often the caller really runs this, and how late a run may be before its record is stale.
    cadence_minutes: Annotated[int, Field(gt=0)]
    grace_minutes: Annotated[int, Field(gt=0)]
    targets: list[Target] = Field(min_length=1)

    @field_validator("targets")
    @classmethod
    def _once_each(cls, value: list[Target]) -> list[Target]:
        if len({target.key for target in value}) != len(value):
            raise ValueError("a workflow is listed twice, so it would be started twice")
        return value


def _post(target: Target, token: str) -> int:
    """The HTTP status GitHub answered the dispatch with. Raises only when no answer came."""
    path = f"/repos/{target.repo}/actions/workflows/{urllib.parse.quote(target.workflow)}/dispatches"
    request = api_request("POST", path, token, {"ref": target.ref, "inputs": dict(target.inputs)})
    try:
        with safe_urlopen(request) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        exc.close()  # its body is never read: it may repeat what was sent
        return exc.code


def start(target: Target, dispatch: bool) -> tuple[Literal["ok", "attention", "unknown"], str, int | None]:
    """``(state, detail, HTTP status)`` for one target. The detail holds no exception text."""
    try:
        token = installation_token(permissions=PERMISSIONS, repositories=[target.repo.split("/")[1]])
    except Exception as exc:  # noqa: BLE001 - its text can hold the mint's response body
        return "unknown", f"no token was minted: {failure_location(exc)}", None
    if not dispatch:
        return "ok", "token minted; not started, as this is a dry run", None
    try:
        status = _post(target, token)
    except Exception as exc:  # noqa: BLE001 - reported as unknown, so one target cannot hide the others
        return "unknown", f"GitHub did not answer: {failure_location(exc)}", None
    if status == ACCEPTED:
        return "ok", f"started on {target.ref}", status
    return "attention", f"GitHub answered HTTP {status}, not {ACCEPTED}: the workflow was not started", status


def measure(config: Config, now: datetime, dispatch: bool) -> Iterator[Measurement]:
    run_id = uuid4().hex
    for target in config.targets:
        state, detail, status = start(target, dispatch)
        print(json.dumps({"component": config.check_id, "step": "dispatch" if dispatch else "dry-run",
                          "run_id": run_id, "repo": target.repo, "workflow": target.workflow, "ref": target.ref,
                          "state": state, "http_status": status, "detail": detail}), flush=True)
        yield Measurement(key=target.key, state=state, detail=detail, observed_at=datetime.now(timezone.utc),
                          max_age=timedelta(minutes=config.cadence_minutes), final_at=now)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.workflow_dispatch", description=__doc__,
                                     allow_abbrev=False, formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--config", type=Path, required=True)
    _ = parser.add_argument("--publish", action="store_true",
                            help="start the workflows and store the record; only the unit file passes this")
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        parser.error("unrecognized arguments")  # argparse's own text repeats them
    publish = bool(args.publish)
    try:
        config = Config.model_validate(safe_load_unique(Path(args.config).read_text(encoding="utf-8")))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(json.dumps({"component": "workflow_dispatch", "step": "config", "status": "error",
                          "reason": failure_location(exc)}), flush=True)
        return 1
    now = datetime.now(timezone.utc)  # before run_check starts, which refuses an ok that became final later
    return run_check(
        config.check_id, lambda: measure(config, now, publish), label="Workflows started on time",
        expected=frozenset(target.key for target in config.targets), bucket=config.bucket,
        cadence_minutes=config.cadence_minutes, grace_minutes=config.grace_minutes, publish=publish)


if __name__ == "__main__":
    sys.exit(main())
