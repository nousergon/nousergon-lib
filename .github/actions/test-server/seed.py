"""Fills the imitation of AWS, which keeps nothing, at each start and before anything of the server's own runs."""

import json
import pathlib

import boto3
from botocore.config import Config


def new(name: str):  # noqa: ANN201 - boto3 makes its clients' types at run time
    return boto3.client(
        name,
        endpoint_url="http://127.0.0.1:5000",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
        config=Config(retries={"max_attempts": 10}),
    )


seed = json.loads(pathlib.Path("/opt/test-server/seed.json").read_text())
for name, value in seed["parameters"].items():
    new("ssm").put_parameter(Name=name, Value=value, Type="SecureString", Overwrite=True)
s3 = new("s3")
# The imitation has no identity document, but answers that address from a bucket named `latest`.
for bucket in [*seed["buckets"], "latest"]:
    s3.create_bucket(Bucket=bucket)
for bucket, key, body in seed["objects"]:
    s3.put_object(Bucket=bucket, Key=key, Body=body)
s3.put_object(
    Bucket="latest",
    Key="dynamic/instance-identity/document",
    ACL="public-read",
    Body=json.dumps(
        {
            "instanceId": "test-server",
            "region": "us-east-1",
            "accountId": "example",
            "instanceType": "example",
            "imageId": "example",
            "availabilityZone": "us-east-1a",
        }
    ),
)
