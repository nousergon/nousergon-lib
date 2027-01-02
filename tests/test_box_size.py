"""Failures the box-size monitor must surface without exposing response text."""

import json
import os
import shutil
import subprocess
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
from botocore.exceptions import ClientError
from pydantic import ValidationError

from nousergon_lib.costs import box_size
from nousergon_lib.run_check import derive

SMALLER = {"instance_type": "example1.tiny", "memory_gib": 8, "current_memory_gib": 16, "spare_percent": 15,
           "metric_namespace": "Example", "metric_name": "Available"}
INSTANCE_ID = "i-" + "a" * 17
END = datetime(2030, 4, 5, tzinfo=timezone.utc)


def config(smaller=None):
    return box_size.BoxSizeConfig(
        check_id="example-size", checks_bucket="example-checks", cadence_minutes=1440,
        grace_minutes=60, instance_type="example1.small", next_review=date(2030, 4, 5),
        reason="Recorded workload review", smaller=smaller,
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
@pytest.mark.parametrize("smaller", [False, True])
def test_the_cli_routes_configured_keys_and_publication_through_run_check(tmp_path, publish, smaller):
    path = tmp_path / "config.yaml"
    path.write_text("check_id: example-size\nchecks_bucket: example-checks\ncadence_minutes: 1440\n"
                    "grace_minutes: 60\ninstance_type: example1.small\nnext_review: 2030-04-05\nreason: review\n")
    expected = ("type", "review", "disk_used_percent")
    if smaller:
        with path.open("a") as stream:
            stream.write(f"smaller: {json.dumps(SMALLER)}\n")
        expected += ("memory_peak_gib",)
    with patch.object(box_size, "run_check", return_value=3) as run:
        assert box_size.main(["--config", str(path), *(["--publish"] if publish else [])]) == 3
    assert run.call_args.kwargs["expected"] == expected
    assert run.call_args.kwargs["publish"] is publish
    assert run.call_args.kwargs["bucket"] == "example-checks"
    with (patch.object(box_size, "live_type", return_value="example1.small"),
          patch.object(box_size, "request_with_retry", side_effect=[response("token"), response(INSTANCE_ID)]),
          patch.object(box_size.boto3, "client") as client):
        client.return_value.get_metric_statistics.return_value = {"Datapoints": []}
        assert tuple(item.key for item in run.call_args.args[1]()) == expected
    if smaller:
        client.assert_called_once_with("cloudwatch")
    else:
        client.assert_not_called()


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


@pytest.mark.parametrize("override", [
    {"memory_gib": 0}, {"current_memory_gib": 8}, {"spare_percent": 0}, {"spare_percent": 51},
    {"memory_gib": "8"}, {"metric_name": " "}, {"metric_namespace": ""}, {"instance_type": "bad"}, {"extra": 1},
])
def test_invalid_smaller_settings_cannot_trigger_a_recommendation(override):
    with pytest.raises(ValidationError):
        config(SMALLER | override)


@pytest.fixture
def readings():
    return [{"Timestamp": END - timedelta(days=i), "Minimum": 80.0} for i in range(1, 15)]


def measure_memory(readings, *, error=None, instance_id=INSTANCE_ID):
    now = datetime(2030, 4, 6, 1, tzinfo=timezone(timedelta(hours=2)))
    replies = [response("token"), response("example1.small"), response("token"), response(instance_id)]
    with (patch.object(box_size, "request_with_retry", side_effect=replies) as request,
          patch.object(box_size.boto3, "client") as client):
        statistics = client.return_value.get_metric_statistics
        statistics.return_value = {"Datapoints": readings}
        statistics.side_effect = error
        measured = box_size.measure(config(SMALLER), now, "example-run")
    assert request.call_args.args[0].endswith("/meta-data/instance-id")
    assert request.call_args.kwargs["session"].headers["X-aws-ec2-metadata-token"] == "token"
    if instance_id == INSTANCE_ID:
        statistics.assert_called_once_with(
            Namespace="Example", MetricName="Available", Dimensions=[{"Name": "InstanceId", "Value": INSTANCE_ID}],
            StartTime=END - timedelta(days=14), EndTime=END, Period=86400, Statistics=["Minimum"],
        )
    else:
        client.assert_not_called()
    assert [item.state for item in measured[:3]] == ["ok"] * 3
    assert measured[3].key == "memory_peak_gib"
    return measured[3]


@pytest.mark.parametrize("minimum, peak", [(60.0, 6.4), (57.5, 6.8)])
def test_a_smaller_machine_that_fits_is_reported(readings, minimum, peak, capsys):
    readings[7]["Minimum"] = minimum
    memory = measure_memory(readings)
    assert (memory.state, memory.value) == ("attention", peak)
    assert memory.detail == f"the peak of 14 days, {peak} GiB, fits example1.tiny: decide the size"
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["step"] for line in logs] == [*box_size.EXPECTED, memory.key]
    assert logs[-1]["detail"] == memory.detail


@pytest.mark.parametrize("minimum, peak, excess", [(45.1, 8.8, "2.0"), (57.4, 6.8, "less than 0.1")])
def test_rounding_cannot_propose_a_machine_that_is_too_small(readings, minimum, peak, excess):
    readings[-1]["Minimum"] = minimum
    memory = measure_memory(readings)
    assert (memory.state, memory.value) == ("ok", peak)
    assert memory.detail == f"the peak of 14 days, {peak} GiB, is {excess} GiB too much"


def test_a_gap_prevents_a_verdict_even_with_a_duplicate_day(readings):
    for points in (readings[:-1], readings[:-1] + readings[:1]):
        memory = measure_memory(points)
        assert (memory.state, memory.value, memory.detail) == ("ok", 3.2, "13 of 14 days measured")
    memory = measure_memory(readings[1:])
    assert (memory.state, memory.value, memory.detail) == ("unknown", None, "ValueError")


@pytest.mark.parametrize("invalid", [-1, 101, float("nan"), True, "60", None])
def test_bad_minimum_cannot_look_like_low_usage(readings, invalid):
    readings[3]["Minimum"] = invalid
    memory = measure_memory(readings)
    assert (memory.state, memory.value, memory.detail) == ("unknown", None, "ValidationError")


@pytest.mark.parametrize("instance_id", ["private response", INSTANCE_ID[:-1]])
def test_unreadable_instance_id_stops_the_query(readings, instance_id):
    memory = measure_memory(readings, instance_id=instance_id)
    assert (memory.state, memory.detail) == ("unknown", "ValueError")


def test_a_refused_call_preserves_other_figures_and_hides_error_text(readings, capsys):
    error = ClientError({"Error": {"Code": "AccessDenied", "Message": "private response"}}, "GetMetricStatistics")
    memory = measure_memory(readings, error=error)
    assert (memory.state, memory.value, memory.detail) == ("unknown", None, "ClientError")
    assert "private response" not in capsys.readouterr().out


MIB = box_size.MIB


def folders_config(tmp_path, listed=("/var", "/opt", "/var/lib")):
    (tmp_path / "folders").write_text("".join(f"{path}\n" for path in listed))
    folders = box_size.Folders(paths_file=tmp_path / "folders", sizes_file=tmp_path / "du.tsv",
                               state_file=tmp_path / "state.json")
    return config().model_copy(update={"folders": folders})


def folders_on(cfg, now, sizes, stored, publish=True, text=None):
    cfg.folders.sizes_file.write_text(text if text is not None else "".join(f"{b}\t{p}\n" for p, b in sizes.items()))
    os.utime(cfg.folders.sizes_file, (now.timestamp(), now.timestamp()))
    with (patch.object(box_size, "live_type", return_value="example1.small"),
          patch.object(box_size, "store_rows", side_effect=lambda *a, **k: stored.append((a, k)))):
        return box_size.measure(cfg, now, "example-run", publish)[-1]


def test_the_folder_that_fills_the_disk_is_named_with_its_exact_growth_since_the_day_before(tmp_path):
    cfg, stored = folders_config(tmp_path), []
    now = datetime.now(timezone.utc)
    first = folders_on(cfg, now - timedelta(days=1), {"/var": 10 * MIB, "/opt": 5 * MIB, "/var/lib": 4 * MIB}, stored)
    assert (first.state, first.value) == ("ok", None) and "changes from the next day" in first.detail
    assert stored[0][1]["name"] == "folders"
    second = folders_on(cfg, now, {"/var": 10 * MIB + 1, "/opt": 5 * MIB + 2, "/var/lib": 4 * MIB}, stored)
    assert [(r["folder"], r["change_bytes"]) for r in stored[1][0][1]] == [("/opt", 2), ("/var", 1), ("/var/lib", 0)]
    assert second.value == 2 / MIB and "/opt +2 bytes, /var +1 bytes" in second.detail
    again = folders_on(cfg, now, {"/var": 13 * MIB, "/opt": 5 * MIB, "/var/lib": 4 * MIB}, stored)
    assert stored[2][0][1][0] == {"folder": "/var", "bytes": 13 * MIB, "change_bytes": 3 * MIB,
                                  "since": (now - timedelta(days=1)).date().isoformat()}
    assert again.value == 3.0
    assert oct(cfg.folders.state_file.stat().st_mode & 0o777) == "0o600"


def test_a_dry_run_keeps_the_baseline_of_the_next_published_run(tmp_path):
    cfg, stored = folders_config(tmp_path), []
    folders_on(cfg, datetime.now(timezone.utc), {"/var": 1, "/opt": 1, "/var/lib": 1}, stored, publish=False)
    assert stored and not cfg.folders.state_file.exists()


def test_the_yaml_config_takes_folder_paths_as_text(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("check_id: example-size\nchecks_bucket: example-checks\n"
                    "cadence_minutes: 1440\ngrace_minutes: 60\ninstance_type: example1.small\n"
                    "next_review: 2030-04-05\nreason: review\n"
                    f"folders: {{paths_file: {tmp_path}/f, sizes_file: {tmp_path}/du.tsv, state_file: {tmp_path}/s.json}}\n")
    with patch.object(box_size, "run_check", return_value=0) as run:
        assert box_size.main(["--config", str(path)]) == 0
    assert run.call_args.kwargs["expected"] == (*box_size.EXPECTED, "folders")


@pytest.mark.parametrize("fault", ["stale", "future", "unterminated", "repeated", "unlisted", "missing", "bad_list"])
def test_a_sizes_file_that_cannot_be_trusted_is_unknown_and_changes_nothing(tmp_path, fault):
    cfg, stored = folders_config(tmp_path, ("/var", "/etc/x y") if fault == "bad_list" else ("/var", "/opt")), []
    good = "1\t/var\n2\t/opt\n"
    text = {"unterminated": "1\t/var\n2\t/o", "repeated": good + "1\t/var\n", "unlisted": good + "3\t/home/person\n",
            "missing": "1\t/var\n"}.get(fault, good)
    now = datetime.now(timezone.utc)
    when = now + {"stale": timedelta(hours=-2), "future": timedelta(seconds=30)}.get(fault, timedelta(0))
    measured = folders_on(cfg, now, {}, stored, text=text) if fault not in {"stale", "future"} else None
    if measured is None:
        cfg.folders.sizes_file.write_text(text)
        os.utime(cfg.folders.sizes_file, (when.timestamp(), when.timestamp()))
        with (patch.object(box_size, "live_type", return_value="example1.small"),
              patch.object(box_size, "store_rows", side_effect=lambda *a, **k: stored.append(a))):
            measured = box_size.measure(cfg, now, "example-run", True)[-1]
    assert (measured.state, measured.detail) == ("unknown", "ValueError")
    assert stored == [] and not cfg.folders.state_file.exists()
    assert "person" not in measured.detail


def test_nested_folders_are_each_sized_whole_by_one_du_per_folder(tmp_path):
    """One du given /var and /var/lib counts each file once, so a nested folder would read as 0 or miss its child."""
    root = tmp_path / "disk"
    (root / "lib").mkdir(parents=True)
    (root / "lib" / "data").write_bytes(b"x" * 300_000)
    listed = [str(root), str(root / "lib")]
    cfg, stored = folders_config(tmp_path, listed), []
    lines = [subprocess.run([shutil.which("du") or "du", "-sx", "-B1", path], capture_output=True, text=True, check=True).stdout.splitlines()[-1]
             for path in listed]
    folders_on(cfg, datetime.now(timezone.utc), {}, stored, text="\n".join(lines) + "\n")
    sizes = {row["folder"]: row["bytes"] for row in stored[0][0][1]}
    assert sizes[str(root / "lib")] >= 300_000 and sizes[str(root)] >= sizes[str(root / "lib")]


@pytest.mark.parametrize("stored_day, before_day", [(1, None), (0, 0), (0, 1)])
def test_a_state_dated_out_of_order_is_unknown_and_kept(tmp_path, stored_day, before_day):
    """After a clock goes back, a baseline from a later day must not pass for today's or be overwritten."""
    cfg, stored = folders_config(tmp_path, ("/var", "/opt")), []
    now = datetime.now(timezone.utc)
    day = lambda shift: (now.date() + timedelta(days=shift)).isoformat()  # noqa: E731
    state = {"day": day(stored_day), "bytes": {"/var": 1}}
    if before_day is not None:
        state["before"] = {"day": day(before_day), "bytes": {"/var": 1}}
    cfg.folders.state_file.write_text(json.dumps(state))
    measured = folders_on(cfg, now, {"/var": 2, "/opt": 2}, stored)
    assert measured.state == "unknown" and stored == []
    assert json.loads(cfg.folders.state_file.read_text()) == state
