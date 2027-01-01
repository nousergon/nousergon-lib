"""Find who can alert a person without the alert sorter hearing of it.

Run with ``python -m nousergon_lib.alert_senders --config FILE [--publish]``.

A role, user or group that may publish to an alert topic, send mail or read a chat bot's token, but may not write
to the alert log (``events:PutEvents`` on its bus), alerts around the sorter: its message reaches a person and no record.
The config declares each known one with how the sorter hears of it instead (an alarm, a check result) and, when
that ends, a last day. A sender that is not declared is a finding. So is a declared one past its last day, and one
that is no longer found.

The rights are read once with ``iam:GetAccountAuthorizationDetails`` and resolved by :mod:`nousergon_lib.costs.capability`.
A policy that can't be read makes the result ``unknown``, never ``ok``.

In doubt a sender counts as one that goes around the log: a condition or a permissions boundary may take its right to
write there away. AWS's own service-linked roles are left out, because nobody here writes what they send. So is what sends
without a role: an alarm, an event rule or a budget that names a topic itself.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Annotated, Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from nousergon_lib.check_settings import CheckSettings
from nousergon_lib.config_refusal import config_refusal
from nousergon_lib.costs.capability import (
    IamClient,
    Principal,
    Statement,
    build_inventory,
    fetch_account_authorization_details,
    iam_client,
    statement_covers,
)
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.yaml_strict import safe_load_unique

EXPECTED = ("senders", "both")
LOG_ACTION = "events:PutEvents"
TOKEN_ACTIONS = ("ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath")
MAIL_ACTIONS = ("ses:SendEmail", "ses:SendRawEmail", "ses:SendBulkEmail", "ses:SendTemplatedEmail", "ses:SendBulkTemplatedEmail")

Text = Annotated[str, Field(min_length=1)]
Arn = Annotated[str, Field(pattern=r"^arn:[^*?]+$")]


class Known(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    #: How the sorter hears of what this one sends.
    reaches: Text
    #: The last day it may still be found.
    until: Annotated[date, Field(strict=False)] | None = None


class AlertSendersConfig(CheckSettings):
    checks_bucket: Text
    #: ARNs of the topics whose messages reach a person.
    topics: Annotated[list[Arn], Field(min_length=1)]
    #: ARNs of the parameters that hold chat bots' tokens.
    bot_tokens: list[Arn] = Field(default_factory=list)
    #: ARN of the event bus of the alert log.
    log: Arn
    #: ``role:NAME``, ``user:NAME`` or ``group:NAME`` to what is known of it.
    known: dict[str, Known]


def _names(statement: Statement, arn: str) -> bool:
    """The statement's resources hold ``arn``. IAM knows ``*`` and ``?`` there, and a letter's case counts."""
    excluded = "NotResource" in statement
    value = statement.get("NotResource" if excluded else "Resource")
    patterns = cast("list[object]", value if isinstance(value, list) else [value])
    return excluded != any(fnmatchcase(arn, str(pattern).replace("[", "[[]")) for pattern in patterns)


def _denied(principal: Principal, action: str, arn: str) -> bool:
    return any(statement_covers(grant.statement, action) and _names(grant.statement, arn)
               and not grant.statement.get("Condition") for grant in principal.denies)


def can_alert(principal: Principal, topics: Sequence[str], bot_tokens: Sequence[str] = ()) -> bool:
    """It may publish to one of ``topics``, send mail or read a chat bot's token."""
    allows = principal.statements()

    def permitted(action: str, arn: str) -> bool:
        return any(statement_covers(st, action) and _names(st, arn) for st in allows) and not _denied(principal, action, arn)

    return any(permitted("sns:Publish", topic) for topic in topics) or any(
        permitted(action, token) for token in bot_tokens for action in TOKEN_ACTIONS
    ) or any(
        statement_covers(st, action) and not principal.standing_denies(action) for st in allows for action in MAIL_ACTIONS)


def can_log(principal: Principal, log: str) -> bool:
    """It may surely write to the alert log: no condition, deny or permissions boundary can stand in its way."""
    denied = any(statement_covers(grant.statement, LOG_ACTION) and _names(grant.statement, log) for grant in principal.denies)
    return not principal.boundary and not denied and any(
        statement_covers(st, LOG_ACTION) and _names(st, log) and not st.get("Condition") for st in principal.statements())


def measure(config: AlertSendersConfig, inventory: Mapping[str, Principal], now: datetime) -> list[Measurement]:
    """``senders``: those the sorter doesn't hear of. ``both``: how many write to the log and may still send as well."""
    def item(key: str, state: Literal["ok", "attention", "unknown"], detail: str, value: float | None) -> Measurement:
        return Measurement(key=key, state=state, detail=detail, value=value, observed_at=now, final_at=now,
                           max_age=timedelta(hours=1))

    unread = sorted(who for who, principal in inventory.items() if principal.unresolved)
    if unread or not inventory:
        detail = f"policies that can't be read: {', '.join(unread) or 'no principal was returned'}"
        return [item(key, "unknown", detail, None) for key in EXPECTED]
    senders = {who for who, principal in inventory.items() if can_alert(principal, config.topics, config.bot_tokens)}
    around = {who for who in senders if not can_log(inventory[who], config.log)}
    ended = {who for who, known in config.known.items() if known.until and known.until < now.date()}
    problems = [
        *(f"{who} can alert a person and not write to the alert log" for who in sorted(around - set(config.known))),
        *(f"{who} was to end by {config.known[who].until}" for who in sorted(around & ended)),
        *(f"{who} is declared and no longer found: take it off the list" for who in sorted(set(config.known) - around)),
    ]
    count = f"{len(around)} known sender(s) reach the sorter another way"
    return [
        item("senders", "attention" if problems else "ok", "; ".join(problems) or count, len(around)),
        item("both", "ok", f"{len(senders - around)} write to the alert log and may still send by themselves",
             len(senders - around)),
    ]


def main(argv: Sequence[str] | None = None, *, client: Callable[[], IamClient] = iam_client) -> int:
    parser = argparse.ArgumentParser(prog="python -m nousergon_lib.alert_senders")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = AlertSendersConfig.model_validate(safe_load_unique(args.config.read_text(encoding="utf-8")))
    except Exception as exc:  # noqa: BLE001 - parser messages can expose config values
        print(json.dumps({"step": "config", "error": config_refusal(exc, AlertSendersConfig, Known)}), flush=True)
        return 1
    now = datetime.now(timezone.utc)
    return run_check(
        config.check_id,
        lambda: measure(config, build_inventory(fetch_account_authorization_details(client())), now),
        label="Senders around the alert sorter", expected=EXPECTED, bucket=config.checks_bucket,
        cadence_minutes=config.cadence_minutes, grace_minutes=config.grace_minutes, publish=args.publish,
    )


if __name__ == "__main__":
    sys.exit(main())
