"""Each test names the production failure it prevents. All names, accounts and figures are invented."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
import yaml
from botocore.exceptions import ClientError

from nousergon_lib.costs import aws_resources

NOW = datetime(2030, 1, 3, 9, tzinfo=timezone.utc)
ACCOUNT = "1" * 12
ROLE = f"arn:aws:iam::{ACCOUNT}:role/reads"
CONFIG = {"check_id": "aws-resources", "cadence_minutes": 1440, "grace_minutes": 60, "checks_bucket": "checks",
          "aggregator_region": "eu-north-1", "role_arn": ROLE}
ARN = "arn:aws:ec2:eu-north-1:0:{}"


def resource(name: str, kind: str = "ec2:instance", tags: list[dict[str, str]] | None = None) -> dict[str, object]:
    return {"Arn": ARN.format(f"instance/{name}"), "ResourceType": kind, "Region": "eu-north-1", "Service": "ec2",
            "Properties": [{"Name": "tags", "Data": tags}] if tags else []}


def advice(name: str, **values: object) -> dict[str, object]:
    return {"recommendationId": "r", "resourceArn": ARN.format(f"instance/{name}"), "region": "eu-north-1", "currentResourceType": "Ec2Instance",
            "actionType": "Stop", "currentResourceSummary": "zq.small", "recommendedResourceSummary": "stopped", "currencyCode": "USD",
            "estimatedMonthlyCost": 12.5, "estimatedMonthlySavings": 12.5, "lastRefreshTimestamp": datetime(2030, 1, 1, tzinfo=timezone.utc)} | values


class Aws:
    """Each operation's pages. An error ends them."""

    def __init__(self, resources: list[object], recommendations: list[object]) -> None:
        self.pages = {"list_resources": resources, "list_recommendations": recommendations}
        self.made: list[tuple[str, str | None, str | None]] = []
        self.asked: list[object] = []

    def client(self, service: str, region_name: str | None = None, aws_session_token: str | None = None, **_keys: str) -> Aws:
        self.made.append((service, region_name, aws_session_token))
        return self

    def assume_role(self, *, RoleArn: str, RoleSessionName: str) -> dict[str, dict[str, str]]:
        return {"Credentials": {"AccessKeyId": "a", "SecretAccessKey": "b", "SessionToken": RoleArn}}

    def get_paginator(self, name: str) -> Aws:
        self.asked = self.pages[name]
        return self

    def paginate(self):
        for page in self.asked:
            if isinstance(page, Exception):
                raise page
            yield page


@pytest.fixture
def check(monkeypatch, tmp_path, capsys):
    def run(resources: list[object], recommendations: list[object]) -> dict:
        aws = Aws(resources, recommendations)
        monkeypatch.setattr(aws_resources.boto3, "client", aws.client)
        clock = type("Clock", (datetime,), {"now": classmethod(lambda _cls, _zone: NOW)})
        monkeypatch.setattr(aws_resources, "datetime", clock)
        monkeypatch.setattr("nousergon_lib.run_check.datetime", clock)
        (tmp_path / "config.yaml").write_text(yaml.safe_dump(CONFIG))
        aws_resources.main(["--config", str(tmp_path / "config.yaml")])
        # Without the role's rights, or in another region, the lists would be others.
        assert [one for one in aws.made if one[0] != "sts"] == [("resource-explorer-2", "eu-north-1", ROLE), ("cost-optimization-hub", "us-east-1", ROLE)]
        said = capsys.readouterr()
        assert "secret words" not in said.out + said.err
        return json.loads(said.out[said.out.index("{\n"):said.out.rindex("\n}\n") + 2])
    return run


def test_a_resource_gets_no_advice_or_a_zero_for_what_is_unknown(check):
    found = check([{"Resources": [resource("quiet"), resource("i-1", tags=[{"Key": "Name", "Value": "box"}])]}], [{"items": [advice("i-1")]}])
    assert found["status"] == "ok"
    assert (found["resource_count"], found["with_advice"], found["monthly_savings_usd"], found["as_of"]) == (2, 1, 12.5, NOW.isoformat())
    place = {"type": "ec2:instance", "region": "eu-north-1", "service": "ec2"}
    assert found["resources"] == [
        {**place, "arn": ARN.format("instance/i-1"), "name": "box", "action": "Stop", "current": "zq.small", "summary": "stopped",
         "monthly_cost_usd": 12.5, "monthly_savings_usd": 12.5, "advice_as_of": "2030-01-01T00:00:00+00:00"},
        {**place, "arn": ARN.format("instance/quiet"), "name": "quiet", "action": None, "current": None, "summary": None,
         "monthly_cost_usd": None, "monthly_savings_usd": None, "advice_as_of": None}]


def test_a_page_or_advice_for_a_resource_that_is_not_listed_is_dropped(check):
    pages = [{"Resources": [resource("e", "b"), resource("d", "b")]}, {"Resources": [resource("c", "a"), resource("b", "a")]}, {"Resources": [resource("a", "c")]}]
    plan = {"recommendationId": "plan-1", "actionType": "PurchaseSavingsPlans", "currentResourceType": "ComputeSavingsPlans",
            "estimatedMonthlySavings": 30.1}
    recommended = [{"items": [advice("gone", estimatedMonthlySavings=0.2), advice("a", estimatedMonthlySavings=None)]}, {"items": [plan]}]
    found = check(pages, recommended)
    assert [(one["name"], one["type"], one["service"], one["monthly_savings_usd"]) for one in found["resources"]] == [
        ("plan-1", "ComputeSavingsPlans", None, 30.1), ("gone", "Ec2Instance", "ec2", 0.2), ("a", "c", "ec2", None),
        ("b", "a", "ec2", None), ("c", "a", "ec2", None), ("d", "b", "ec2", None), ("e", "b", "ec2", None)]
    # A total that leaves one out would look like the whole.
    assert (found["resource_count"], found["with_advice"], found["monthly_savings_usd"]) == (7, 3, None)
    assert check(pages[::-1], recommended[::-1]) == found
    assert check(pages, [{"items": []}])["monthly_savings_usd"] == 0


DENIED = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "secret words"}}, "ListResources")  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize("resources, recommendations, service, why", [
    ([{"Resources": [resource("a")]}, DENIED], [{"items": []}], "Resource Explorer", "AccessDeniedException"),
    ([{"Resources": [resource("a")]}], [{"items": [advice("a")]}, DENIED], "Cost Optimization Hub", "AccessDeniedException"),
    ([{"Resources": [resource("a")]}], [{}], "Cost Optimization Hub", "KeyError"),
    ([{"Resources": []}], [{"items": []}], "Resource Explorer", "ValueError"),
    ([{"Resources": [resource("a")]}], [{"items": [advice("a", currencyCode="SEK")]}], "Cost Optimization Hub", "ValueError"),
    ([{"Resources": [resource("a")]}], [{"items": [advice("a", estimatedMonthlyCost=float("nan"))]}], "Cost Optimization Hub", "ValueError"),
    ([OSError("secret words")], [{"items": []}], "Resource Explorer", "OSError"),
])
def test_a_list_that_was_read_in_part_looks_whole(check, resources, recommendations, service, why):
    found = check(resources, recommendations)
    assert found["status"] == "error"
    [finding] = found["findings"]
    assert service in json.dumps(finding) and why in json.dumps(finding)
    assert not {"resources", "resource_count", "monthly_savings_usd"} & found.keys()
