"""Each test names the production failure it prevents. All names, accounts and figures are invented."""

from __future__ import annotations

import io
import json
import random
from datetime import datetime, timezone

import pytest
import yaml

from nousergon_lib.costs import s3_requests
from nousergon_lib.costs.s3_requests import count, requester_name, tier

NOW = datetime(2030, 1, 3, 9, tzinfo=timezone.utc)
ACCOUNT = "1" * 12
ROLE = f"arn:aws:sts::{ACCOUNT}:assumed-role/{{}}/i-0abc"
CONFIG = {
    "check_id": "s3-requests", "cadence_minutes": 1440, "grace_minutes": 60, "checks_bucket": "checks",
    "logs": [{"log_bucket": "logs", "log_prefix": "data/"}], "tier1_per_1000": 0.005, "tier2_per_1000": 0.0004}


def line(operation: str = "REST.PUT.OBJECT", key: str = "ops/checks/a/latest.json", requester: str = ROLE.format("box")) -> str:
    """As the documentation of S3 shows it, with a quote in the caller's own text and a field that is new."""
    return (f'79a59df9 widgets [02/Jan/2030:00:00:38 +0000] 192.0.2.3 {requester} 3E57427F3EXAMPLE {operation} {key} '
            f'"PUT /{key}?secret=sk-the-key HTTP/1.1" 200 - 113 - 7 - "-" "a "quoted" agent" - s9lzHYrFp76ZVxRcpX9= '
            'SigV4 ECDHE-RSA-AES128-GCM-SHA256 AuthHeader widgets.example.com TLSV1.2 - Yes new\n')


class S3:
    """The bucket of the logs. A value of None can't be read."""

    def __init__(self, objects: dict[str, str | None]) -> None:
        self.objects = objects

    def get_paginator(self, _name: str) -> S3:
        return self

    def paginate(self, *, Bucket: str, Prefix: str) -> list[dict[str, object]]:
        keys = [{"Key": key} for key in self.objects if key.startswith(Prefix)]
        return [{"Contents": keys[:1]}, {"Contents": keys[1:]}] if keys else [{}]

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, object]:
        if (text := self.objects[Key]) is None:
            raise OSError("sk-the-key")
        return {"Body": io.BytesIO(text.encode())}


def check(monkeypatch, tmp_path, capsys, objects: dict[str, str | None], **settings: object) -> dict:
    monkeypatch.setattr(s3_requests.boto3, "client", lambda _name: S3(objects))
    monkeypatch.setattr(s3_requests, "datetime", type("Clock", (datetime,), {"now": classmethod(lambda _cls, _zone: NOW)}))
    monkeypatch.setattr("nousergon_lib.run_check.datetime", type("Clock", (datetime,), {"now": classmethod(lambda _cls, _zone: NOW)}))
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(CONFIG | settings))
    s3_requests.main(["--config", str(tmp_path / "config.yaml")])
    said = capsys.readouterr()
    assert "sk-the-key" not in said.out + said.err
    assert ACCOUNT not in said.out + said.err
    return json.loads(said.out[said.out.index("{\n"):said.out.rindex("\n}\n") + 2])


def test_a_request_is_counted_for_the_wrong_caller_or_day_or_at_the_wrong_price(monkeypatch, tmp_path, capsys):
    objects = {
        "data/2030-01-02-00-10-00-A1": line() + line()[:line().index('"') + 1],
        "data/2030-01-02-23-10-00-B2": line() + line("REST.GET.OBJECT", requester=ROLE.format("console")),
        "data/2030-01-01-23-10-00-C3": line(), "data/2030-01-03-00-10-00-D4": line()}
    found = check(monkeypatch, tmp_path, capsys, objects)
    group = {"bucket": "widgets", "key_prefix": "ops/checks/a"}
    assert found["status"] == "ok"
    assert (found["day"], found["as_of"], found["unparsed"]) == ("2030-01-02", NOW.isoformat(), 1)
    assert found["rows"] == [
        {**group, "operation": "REST.PUT.OBJECT", "requester": "box", "count": 2, "estimated_usd": 0.00001},
        {**group, "operation": "REST.GET.OBJECT", "requester": "console", "count": 1, "estimated_usd": 0.0000004}]
    assert found["totals"] == {"tier1": {"count": 2, "estimated_usd": 0.00001}, "tier2": {"count": 1, "estimated_usd": 0.0000004},
                               "free": {"count": 0, "estimated_usd": 0.0}}
    shuffled = list(objects.items())
    random.Random(1).shuffle(shuffled)
    assert check(monkeypatch, tmp_path, capsys, dict(shuffled)) == found


@pytest.mark.parametrize("objects, detail", [
    ({"data/2030-01-01-23-10-00-C3": line()}, "no access logs for 2030-01-02"),
    ({"data/2030-01-02-00-10-00-A1": line(), "data/2030-01-02-00-20-00-B2": None}, "1 of 2 log objects of 2030-01-02 could not be read"),
    ({"data/2030-01-02-00-10-00-A1": line(), "data/2030-01-02-00-20-00-B2": "another format\n"}, "1 of 2 log objects of 2030-01-02 hold no request in S3's format"),
    ({"data/2030-01-02-00-10-00-A1": line(), "data/2030-01-02-00-20-00-B2": ""}, "1 of 2 log objects of 2030-01-02 hold no request in S3's format"),
])
def test_logs_that_are_missing_or_read_in_part_look_like_few_requests(monkeypatch, tmp_path, capsys, objects, detail):
    found = check(monkeypatch, tmp_path, capsys, objects)
    assert found["status"] == "error"
    assert detail in json.dumps(found["findings"])
    assert not {"rows", "totals", "day"} & found.keys()


def test_one_bucket_without_logs_leaves_the_counts_of_the_others_standing_alone(monkeypatch, tmp_path, capsys):
    logs = [*CONFIG["logs"], {"log_bucket": "logs", "log_prefix": "web/"}]
    assert "totals" not in check(monkeypatch, tmp_path, capsys, {"data/2030-01-02-00-10-00-A1": line()}, logs=logs)


def test_the_totals_leave_out_the_groups_without_a_row(monkeypatch, tmp_path, capsys):
    text = "".join(line(key=f"ops/{number}/x/y") for number in range(60))
    found = check(monkeypatch, tmp_path, capsys, {"data/2030-01-02-00-10-00-A1": text})
    assert (len(found["rows"]), found["totals"]["tier1"]["count"]) == (50, 60)


def test_an_account_id_is_published(monkeypatch, tmp_path, capsys):
    text = line(key=f"AWSLogs/{ACCOUNT}/x/y") + line(requester="79a59df900b949e5") + line(requester=f"arn:aws:iam::{ACCOUNT}:root")
    logs = [{"log_bucket": f"logs-{ACCOUNT}", "log_prefix": f"{ACCOUNT}/"}]
    for objects in ({f"{ACCOUNT}/2030-01-02-00-10-00-A1": text}, {}):
        assert ACCOUNT not in json.dumps(check(monkeypatch, tmp_path, capsys, objects, logs=logs))


@pytest.mark.parametrize("requester, name", [
    (ROLE.format("box"), "box"), (f"arn:aws:iam::{ACCOUNT}:user/team/ann", "ann"), (f"arn:aws:iam::{ACCOUNT}:root", "other"),
    (f"arn:aws:sts::{ACCOUNT}:federated-user/ann@example.com", "other"), (f"arn:aws:sts::{ACCOUNT}:assumed-role/box", "other"),
    ("79a59df900b949e5", "other"), ("-", "anonymous")])
def test_a_caller_cannot_be_told_from_another(requester, name):
    assert requester_name(requester) == name


@pytest.mark.parametrize("operation, wanted", [
    ("REST.COPY.OBJECT", "tier1"), ("REST.COPY.OBJECT_GET", "free"), ("REST.POST.UPLOAD", "tier1"), ("REST.PUT.PART", "tier1"),
    ("REST.GET.BUCKET", "tier1"), ("REST.GET.VERSIONING", "tier2"), ("REST.HEAD.OBJECT", "tier2"), ("WEBSITE.GET.OBJECT", "tier2"),
    ("REST.DELETE.OBJECT", "free"), ("BATCH.DELETE.OBJECT", "free"), ("S3.EXPIRE.OBJECT", "free")])
def test_a_list_is_priced_as_a_read_or_a_delete_as_a_write(operation, wanted):
    assert tier(operation) == wanted
    [[group, requests]] = count(line(operation, key="-"), 3)[0].items()
    assert (group.operation, group.key_prefix, requests) == (operation, "-", 1)


def test_a_cut_or_foreign_line_is_counted_as_a_request():
    whole = line()
    assert count(whole, 3)[1] == 0
    # A line that ends in one of the last fields holds all that is counted, but its end shows that the object is cut.
    for end in range(1, len(whole)):
        assert count(whole[:end], 3) == ({}, 1), whole[:end]
    last = whole.index(" TLSV1.2")
    for end in range(1, last):
        assert count(whole[:end] + "\n", 3) == ({}, 1), whole[:end]
    for field, other in ((" 113 ", " many "), (" 200 ", " OK "), ("02/Jan/2030", "yesterday"), (" 7 - ", " 7 ")):
        assert count(whole.replace(field, other), 3) == ({}, 1), other
    # A caller that fills its agent with quotes doesn't stop the run.
    assert count(whole.replace('"quoted"', '" ' * 50_000)[:-60] + "\n", 3) == ({}, 1)
