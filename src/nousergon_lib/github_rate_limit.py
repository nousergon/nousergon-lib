"""Check how much GitHub API rate limit is left for each token.

The check reads GitHub's ``GET /rate_limit`` REST endpoint for every token named
by a ``--token-env`` flag. GitHub reports ``limit`` and ``remaining`` per
resource (``core``, ``search``, ``graphql`` and so on); a resource is ``ok``
when the remaining share is above the threshold fraction (default 10% of
``limit``), ``attention`` at or below it, and ``unknown`` when the endpoint
cannot be read or a field is missing. An unknown is never reported as ``ok``.

A token's value is only ever sent in the Authorization header. It is never put
in a measurement, a structured log line, or an error detail: records name the
environment variable (``--token-env``), never its value.

The check follows the platform's GitHub REST endpoint and publishes through
``nousergon_lib.run_check`` like every other scheduled check. Its system-ops
unit and timer live in the system-ops repository.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, cast

import requests

from nousergon_lib.run_check import Measurement, run_check

RATE_LIMIT_URL = "https://api.github.com/rate_limit"
CHECK_NAME = "github-rate-limit"
CHECK_LABEL = "GitHub API rate limit"
DEFAULT_THRESHOLD_PERCENT = 10.0
DEFAULT_THRESHOLD_FRACTION = DEFAULT_THRESHOLD_PERCENT / 100.0
DEFAULT_MAX_AGE = timedelta(minutes=10)

State = Literal["ok", "attention", "unknown"]

_STATE_RANK: dict[State, int] = {"ok": 0, "attention": 1, "unknown": 2}

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ResourceOutcome:
    """The verdict for one GitHub rate-limit resource of one token."""

    resource: str
    state: State
    detail: str


@dataclass(frozen=True)
class TokenOutcome:
    """The verdict for one token, summarizing all of its resources."""

    token_env: str
    state: State
    detail: str
    resources: tuple[ResourceOutcome, ...]


def _as_mapping(value: object) -> Mapping[str, object] | None:
    if isinstance(value, Mapping):
        return cast("Mapping[str, object]", value)
    return None


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _worst(states: Sequence[State]) -> State:
    if not states:
        return "unknown"
    return max(states, key=lambda state: _STATE_RANK[state])


def _error_location(exc: BaseException) -> str:
    """Return the exception type and code location only, never its message."""
    tb = exc.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    if tb is None:
        return f"{type(exc).__name__} (no traceback)"
    code = tb.tb_frame.f_code
    return f"{type(exc).__name__} at {os.path.basename(code.co_filename)}:{tb.tb_lineno} in {code.co_name}"


def evaluate_resource(resource: str, entry: object, threshold_fraction: float) -> ResourceOutcome:
    """Judge one resource entry from ``/rate_limit``.

    Missing, malformed or non-positive fields are ``unknown``; the caller must
    never treat them as ``ok``.
    """
    mapping = _as_mapping(entry)
    if mapping is None:
        return ResourceOutcome(resource=resource, state="unknown", detail="resource entry is missing or malformed")
    limit = _as_int(mapping.get("limit"))
    remaining = _as_int(mapping.get("remaining"))
    if limit is None or remaining is None:
        return ResourceOutcome(resource=resource, state="unknown", detail="limit or remaining is missing")
    if limit <= 0:
        return ResourceOutcome(resource=resource, state="unknown", detail="limit is not positive")
    fraction = remaining / limit
    state: State = "ok" if fraction > threshold_fraction else "attention"
    detail = f"{remaining}/{limit} remaining ({fraction:.1%})"
    return ResourceOutcome(resource=resource, state=state, detail=detail)


def evaluate_payload(payload: object, threshold_fraction: float = DEFAULT_THRESHOLD_FRACTION) -> list[ResourceOutcome]:
    """Judge every resource in one ``/rate_limit`` response.

    A response with no usable ``resources`` mapping is a single ``unknown``
    outcome, never an empty success.
    """
    mapping = _as_mapping(payload)
    if mapping is None:
        return [ResourceOutcome(resource="rate_limit", state="unknown", detail="response is not a JSON object")]
    resources = _as_mapping(mapping.get("resources"))
    if not resources:
        return [ResourceOutcome(resource="rate_limit", state="unknown", detail="resources mapping is missing or empty")]
    outcomes = [
        evaluate_resource(str(name), entry, threshold_fraction)
        for name, entry in resources.items()
    ]
    outcomes.sort(key=lambda outcome: outcome.resource)
    return outcomes


def summarize(token_env: str, outcomes: Sequence[ResourceOutcome]) -> TokenOutcome:
    """Fold per-resource outcomes into one verdict for a token."""
    state = _worst([outcome.state for outcome in outcomes])
    detail = "; ".join(f"{outcome.resource}: {outcome.detail}" for outcome in outcomes)
    if not detail:
        detail = "no resources measured"
    return TokenOutcome(token_env=token_env, state=state, detail=detail, resources=tuple(outcomes))


def fetch_rate_limit(token: str, *, timeout: float = 15.0, session: requests.Session | None = None) -> object:
    """Read ``GET /rate_limit`` for one token.

    The token travels only in the Authorization header. Callers must not put a
    raised exception's message into a record (see ``_error_location``).
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    if session is not None:
        response = session.get(RATE_LIMIT_URL, headers=headers, timeout=timeout)
    else:
        response = requests.get(RATE_LIMIT_URL, headers=headers, timeout=timeout)
    response.raise_for_status()
    return cast("object", response.json())


def build_outcomes(
    token_envs: Sequence[str],
    *,
    threshold_fraction: float = DEFAULT_THRESHOLD_FRACTION,
    environ: Mapping[str, str] | None = None,
    fetcher: Callable[[str], object] = fetch_rate_limit,
) -> list[TokenOutcome]:
    """Read and judge every token named by ``token_envs``.

    An unset variable or a failed read becomes ``unknown``; no exception
    message is copied into the outcome.
    """
    env = os.environ if environ is None else environ
    results: list[TokenOutcome] = []
    for name in token_envs:
        token = env.get(name)
        if not token:
            results.append(TokenOutcome(name, "unknown", f"environment variable {name} is not set or empty", ()))
            continue
        try:
            payload = fetcher(token)
        except Exception as exc:  # noqa: BLE001 - every fetch failure must become unknown, not a crash
            results.append(TokenOutcome(name, "unknown", f"could not read /rate_limit ({_error_location(exc)})", ()))
            continue
        results.append(summarize(name, evaluate_payload(payload, threshold_fraction)))
    return results


def outcome_log_record(run_id: str, outcome: TokenOutcome) -> dict[str, object]:
    """Build the one structured log line for a token; it never holds the value."""
    return {
        "event": "github_rate_limit_check",
        "run_id": run_id,
        "token_env": outcome.token_env,
        "outcome": outcome.state,
        "resources": {resource.resource: resource.state for resource in outcome.resources},
    }


def measure(
    token_envs: Sequence[str],
    *,
    threshold_fraction: float = DEFAULT_THRESHOLD_FRACTION,
    environ: Mapping[str, str] | None = None,
    fetcher: Callable[[str], object] = fetch_rate_limit,
    run_id: str | None = None,
    logger: logging.Logger = log,
    max_age: timedelta = DEFAULT_MAX_AGE,
    started: datetime | None = None,
) -> Sequence[Measurement]:
    """Yield one Measurement per token and emit one structured log line per token."""
    started_at = started if started is not None else datetime.now(timezone.utc)
    run_identifier = run_id if run_id is not None else uuid.uuid4().hex
    outcomes = build_outcomes(
        token_envs,
        threshold_fraction=threshold_fraction,
        environ=environ,
        fetcher=fetcher,
    )
    measurements: list[Measurement] = []
    for outcome in outcomes:
        logger.info(json.dumps(outcome_log_record(run_identifier, outcome), sort_keys=True))
        measurements.append(
            Measurement(
                key=outcome.token_env,
                state=outcome.state,
                detail=outcome.detail,
                observed_at=datetime.now(timezone.utc),
                max_age=max_age,
                final_at=started_at,
            )
        )
    return measurements


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check-github-rate-limit",
        description="Check the GitHub API rate limit left for each token.",
    )
    parser.add_argument(
        "--token-env",
        action="append",
        default=[],
        dest="token_env",
        metavar="NAME",
        help="Environment variable holding a GitHub token; repeat for each token.",
    )
    parser.add_argument(
        "--threshold-percent",
        type=float,
        default=DEFAULT_THRESHOLD_PERCENT,
        help="Percent of limit at or below which a resource is attention (default: 10).",
    )
    parser.add_argument("--bucket", default=None, help="S3 bucket to publish the check record to.")
    parser.add_argument("--cadence-minutes", type=int, default=60, help="Expected cadence in minutes (default: 60).")
    parser.add_argument("--grace-minutes", type=int, default=30, help="Grace window in minutes (default: 30).")
    parser.add_argument("--publish", action="store_true", help="Publish the record to S3 instead of printing it.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    token_envs = list(dict.fromkeys(args.token_env))
    if not token_envs:
        parser.error("at least one --token-env is required")
    threshold_percent = float(args.threshold_percent)
    if not 0.0 <= threshold_percent <= 100.0:
        parser.error("--threshold-percent must be between 0 and 100")
    threshold_fraction = threshold_percent / 100.0
    run_id = uuid.uuid4().hex

    def measurement_factory() -> Sequence[Measurement]:
        return measure(
            token_envs,
            threshold_fraction=threshold_fraction,
            run_id=run_id,
        )

    status = run_check(
        CHECK_NAME,
        measurement_factory,
        label=CHECK_LABEL,
        expected=tuple(token_envs),
        bucket=args.bucket,
        cadence_minutes=args.cadence_minutes,
        grace_minutes=args.grace_minutes,
        publish=args.publish,
    )
    return int(status)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
