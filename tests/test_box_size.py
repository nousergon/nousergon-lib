"""Failures the box-size monitor must surface without exposing response text."""

import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests

from nousergon_lib.costs import box_size
from nousergon_lib.run_check import derive


def config():
    return box_size.BoxSizeConfig(
        check_id="example-size", checks_bucket="example-checks", cadence_minutes=1440,
        grace_minutes=60, instance_type="example1.small", next_review=date(2030, 4, 5),
        reason="Recorded workload review",
    )


def response(text, status=200):
    result = requests.Response()
    result.status_code = status
    result._content = text.encode()
    return result


@pytest.mark.parametrize("failure", [requests.Timeout("private response"), response("private response", 403), response("")])
@pytest.mark.parametrize("stage", ["token", "type"])
def test_an_unreadable_imds_is_unknown_not_a_match(failure, stage, capsys):
    replies = [failure] if stage == "token" else [response("example-token"), failure]
    now = datetime(2030, 4, 5, tzinfo=timezone.utc)
    with patch.object(box_size, "request_with_retry", side_effect=replies):
        measured = box_size.measure(config(), now, "example-run")
    assert measured[0].state == "unknown"
    assert measured[0].detail in {"Timeout", "HTTPError", "ValueError"}
    assert measured[1].state == "ok"
    assert derive(measured, box_size.EXPECTED, now, now)[0] == "error"
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["step"] for line in logs] == ["type", "review", "disk_used_percent"]
    assert all(line["run_id"] == "example-run" for line in logs)
    assert "private response" not in json.dumps(logs)


def test_a_live_type_other_than_the_record_is_attention():
    calls = []

    def request(url, **kwargs):
        calls.append((url, dict(kwargs["session"].headers), kwargs))
        return response("example-token" if len(calls) == 1 else "example2.large")

    now = datetime(2030, 4, 5, tzinfo=timezone.utc)
    with patch.object(box_size, "request_with_retry", side_effect=request):
        measured = box_size.measure(config(), now, "example-run")
    assert measured[0].state == "attention"
    assert measured[0].detail == "live example2.large, recorded example1.small: resize the box or correct the record"
    assert derive(measured, box_size.EXPECTED, now, now)[0] == "attention"
    assert calls[0][0].endswith("/latest/api/token")
    assert calls[0][2]["method"] == "PUT"
    assert calls[0][1]["X-aws-ec2-metadata-token-ttl-seconds"] == "60"
    assert calls[1][0].endswith("/latest/meta-data/instance-type")
    assert calls[1][1]["X-aws-ec2-metadata-token"] == "example-token"
    assert all(call[2]["timeout"] == 3 for call in calls)
    assert all(call[2]["session"].trust_env is False for call in calls)


@pytest.mark.parametrize("now, expected", [
    (datetime(2030, 4, 5, 23, 59, tzinfo=timezone.utc), "ok"),
    (datetime(2030, 4, 6, tzinfo=timezone.utc), "attention"),
    (datetime(2030, 4, 6, 1, tzinfo=timezone(timedelta(hours=2))), "ok"),
])
def test_the_review_day_is_ok_and_the_day_after_is_attention(now, expected):
    with patch.object(box_size, "request_with_retry", side_effect=[response("example-token"), response("example1.small")]):
        measured = box_size.measure(config(), now, "example-run")
    assert measured[0].state == "ok"
    assert measured[1].state == expected
    if expected == "attention":
        assert measured[1].detail == "the size review was due on 2030-04-05: decide the size and set next_review"
    assert derive(measured, box_size.EXPECTED, now, now)[0] == expected


@pytest.mark.parametrize("publish", [False, True])
def test_the_cli_routes_both_keys_and_publication_through_run_check(tmp_path, publish):
    path = tmp_path / "config.yaml"
    path.write_text("check_id: example-size\nchecks_bucket: example-checks\ncadence_minutes: 1440\n"
                    "grace_minutes: 60\ninstance_type: example1.small\nnext_review: 2030-04-05\nreason: review\n")
    with patch.object(box_size, "run_check", return_value=3) as run:
        assert box_size.main(["--config", str(path), *(["--publish"] if publish else [])]) == 3
    assert run.call_args.kwargs["expected"] == ("type", "review", "disk_used_percent")
    assert run.call_args.kwargs["publish"] is publish
    assert run.call_args.kwargs["bucket"] == "example-checks"
    with patch.object(box_size, "live_type", return_value="example1.small"):
        assert [item.key for item in run.call_args.args[1]()] == ["type", "review", "disk_used_percent"]


@pytest.mark.parametrize("field, value", [
    ("reason", "'   '"), ("private-key", "private-value"),
    ("cadence_minutes", "'1440'"), ("instance_type", "private-value"),
    ("next_review", "'2030-04-05'"),
])
def test_invalid_config_never_reads_imds_or_echoes_input(tmp_path, capsys, field, value):
    path = tmp_path / "config.yaml"
    fields = {"check_id": "example-size", "checks_bucket": "example-checks",
              "cadence_minutes": "1440", "grace_minutes": "60", "instance_type": "example1.small",
              "next_review": "2030-04-05", "reason": "review"}
    fields[field] = value
    path.write_text("".join(f"{key}: {item}\n" for key, item in fields.items()))
    with patch.object(box_size, "live_type") as read:
        assert box_size.main(["--config", str(path)]) == 1
    read.assert_not_called()
    log = json.loads(capsys.readouterr().out)
    assert log["step"] == "config"
    assert log["run_id"]
    assert "private-value" not in log["error"]
    assert "private-key" not in log["error"]


def test_duplicate_config_keys_are_refused_before_measurement(tmp_path, capsys):
    path = tmp_path / "config.yaml"
    path.write_text("reason: first\nreason: private-value\n")
    with patch.object(box_size, "run_check") as run:
        assert box_size.main(["--config", str(path)]) == 1
    run.assert_not_called()
    log = json.loads(capsys.readouterr().out)
    assert log["error"] == "DuplicateKeyError at line 1"
    assert "private-value" not in log["error"]


def test_a_disk_that_no_job_can_write_to_reads_as_full():
    """Root's reserve is free to root only: a percent of the total would stop short of 100 on a disk that is full."""
    usage = SimpleNamespace(total=100, used=95, free=0)
    now = datetime(2030, 4, 5, tzinfo=timezone.utc)
    with (patch.object(box_size, "live_type", return_value="example1.small"),
          patch.object(box_size.shutil, "disk_usage", return_value=usage)):
        assert box_size.measure(config(), now, "example-run")[2].value == 100.0
