"""Each test names the failure it prevents. All names are invented."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
from pydantic import ValidationError

from nousergon_lib import alert_senders
from nousergon_lib.alert_senders import AlertSendersConfig, measure
from nousergon_lib.costs.capability import StaticIam, build_inventory

NOW = datetime(2030, 5, 2, 6, 0, tzinfo=timezone.utc)
TOPIC = "arn:aws:sns:us-east-1:000000000000:pages"
PUBLISH = {"Effect": "Allow", "Action": "sns:Publish", "Resource": TOPIC}
BUS = "arn:aws:events:us-east-1:000000000000:event-bus/alerts"
LOG = {"Effect": "Allow", "Action": "events:Put*", "Resource": BUS}
MAIL = {"Effect": "Allow", "Action": ["ses:SendBulkEmail"], "Resource": "*"}
TOKEN = "arn:aws:ssm:us-east-1:000000000000:parameter/chat/token"
READ = {"Effect": "Allow", "Action": "ssm:GetParameter", "Resource": TOKEN}


def account(**roles: list[object]) -> dict[str, object]:
    return {"RoleDetailList": [
        {"RoleName": name, "Path": "/", "RolePolicyList": [{"PolicyName": "own", "PolicyDocument": {"Statement": statements}}]}
        for name, statements in roles.items()
    ]}


def senders(details: dict[str, object], known: dict[str, object] | None = None, **settings: object) -> tuple[str, str, float | None]:
    config = AlertSendersConfig.model_validate({
        "check_id": "alert-senders", "cadence_minutes": 1440, "grace_minutes": 60, "checks_bucket": "example-bucket",
        "topics": [TOPIC], "log": BUS, "known": known or {}, **settings,
    })
    found = {item.key: item for item in measure(config, build_inventory(details), NOW)}
    return found["senders"].state, found["senders"].detail, found["both"].value


@pytest.mark.parametrize("sends", [PUBLISH, MAIL, {**PUBLISH, "Resource": "arn:aws:sns:*:*:*"}, {**PUBLISH, "Action": "sns:*"}])
def test_a_role_that_can_alert_but_not_write_the_log_is_named(sends: dict[str, object]) -> None:
    state, detail, _ = senders(account(job=[sends]))
    assert (state, "role:job" in detail) == ("attention", True)


@pytest.mark.parametrize("action", ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath"])
def test_only_a_role_that_can_read_the_listed_bot_token_is_named(action: str) -> None:
    read = {**READ, "Action": action}
    state, detail, _ = senders(account(job=[read]), bot_tokens=[TOKEN])
    assert (state, "role:job" in detail) == ("attention", True)
    other = {**read, "Resource": TOKEN + "-other"}
    denied = [{**read, "Resource": "*"}, {**read, "Effect": "Deny"}]
    assert senders(account(quiet=[other], off=denied), bot_tokens=[TOKEN])[0] == "ok"


def test_an_old_config_does_not_count_parameter_readers_as_senders() -> None:
    assert senders(account(job=[READ], logged=[READ, LOG]))[::2] == ("ok", 0)


def test_a_bot_token_reader_is_counted_once_and_respects_known_and_the_log() -> None:
    known = {"role:known": {"reaches": "an alarm"}}
    roles = account(job=[READ, PUBLISH], known=[READ], logged=[READ, LOG])
    state, detail, both = senders(roles, known, bot_tokens=[TOKEN])
    assert (state, detail.count("role:"), "role:job" in detail, both) == ("attention", 1, True, 1)


@pytest.mark.parametrize("token", [TOKEN + "*", "chat/token"])
def test_a_bot_token_must_be_a_literal_arn(token: str) -> None:
    with pytest.raises(ValidationError, match="bot_tokens"):
        senders(account(job=[READ]), bot_tokens=[token])


def test_a_role_that_writes_the_log_or_sends_to_no_person_is_no_finding() -> None:
    other = {**PUBLISH, "Resource": "arn:aws:sns:us-east-1:000000000000:Pages"}
    all_but = {"Effect": "Allow", "Action": "sns:Publish", "NotResource": TOPIC}
    kept_off = [{**PUBLISH, "Resource": "*"}, {**PUBLISH, "Effect": "Deny"}]
    assert senders(account(good=[PUBLISH, LOG], quiet=[other], most=[all_but], off=kept_off, idle=[LOG]))[::2] == ("ok", 1)


@pytest.mark.parametrize("log", [
    [{**LOG, "Resource": "arn:aws:events:us-east-1:000000000000:event-bus/other"}],
    [LOG, {**LOG, "Effect": "Deny"}],
    [{**LOG, "Condition": {"StringEquals": {"events:source": "x"}}}],
])
def test_a_right_that_may_not_reach_the_log_does_not_count(log: list[object]) -> None:
    assert senders(account(job=[PUBLISH, *log]))[0] == "attention"


def test_a_known_sender_stays_quiet_only_until_its_last_day_and_only_while_it_exists() -> None:
    known = {"role:job": {"reaches": "an alarm"}}
    assert senders(account(job=[PUBLISH]), known)[0] == "ok"
    ended = {"role:job": {"reaches": "an alarm", "until": date(2030, 5, 1)}}
    assert "was to end by 2030-05-01" in senders(account(job=[PUBLISH]), ended)[1]
    assert "no longer found" in senders(account(job=[LOG]), known)[1]


def test_a_policy_that_cannot_be_read_is_never_healthy() -> None:
    details = account(job=[LOG])
    details["RoleDetailList"][0]["AttachedManagedPolicies"] = [{"PolicyName": "gone", "PolicyArn": "arn:x"}]  # type: ignore[index]
    assert senders(details)[0] == "unknown"
    assert senders({})[0] == "unknown"


def test_an_account_that_cannot_be_read_ends_in_an_error(tmp_path, capsys) -> None:  # noqa: ANN001
    path = tmp_path / "config.yaml"
    path.write_text("check_id: alert-senders\nchecks_bucket: example-bucket\ncadence_minutes: 1440\ngrace_minutes: 60\n"
                    f"topics: ['{TOPIC}']\nlog: '{BUS}'\nknown: {{}}\n", encoding="utf-8")

    def refused() -> StaticIam:
        raise PermissionError("refused")

    assert alert_senders.main(["--config", str(path)], client=refused) == 1
    assert '"status": "ok"' not in capsys.readouterr().out
