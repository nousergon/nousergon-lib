"""Store the monitor's one document per month in S3 and read back the last one."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Protocol, TypedDict, cast

import boto3  # pyright: ignore[reportMissingTypeStubs]
from botocore.exceptions import ClientError  # pyright: ignore[reportMissingTypeStubs]

from nousergon_lib.spend.models import Document


class _Body(Protocol):
    def read(self) -> bytes: ...


class _Object(TypedDict):
    Body: _Body


class S3Client(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> _Object: ...
    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...


class DocumentStore:
    """Documents at ``<prefix>YYYY-MM.json``."""

    def __init__(self, prefix: str, client: S3Client | None = None) -> None:
        self._bucket, _, self._prefix = prefix.removeprefix("s3://").partition("/")
        self._client = client or cast(S3Client, boto3.client("s3"))  # pyright: ignore[reportUnknownMemberType]

    def _load(self, period: str) -> Document | None:
        try:
            found = self._client.get_object(Bucket=self._bucket, Key=f"{self._prefix}{period}.json")
        except ClientError as exc:
            response = cast("dict[str, dict[str, str]]", exc.response)
            if response.get("Error", {}).get("Code") == "NoSuchKey":
                return None
            raise
        return Document.model_validate_json(found["Body"].read())

    def previous(self, now: datetime) -> Document | None:
        """This month's document, or last month's on the first run of a month. Any failure but a
        missing object raises: writing over a history that could not be read would lose it. Without
        list permission on the prefix S3 answers a missing object with AccessDenied, which raises."""
        last_month = now.date().replace(day=1) - timedelta(days=1)
        return self._load(now.strftime("%Y-%m")) or self._load(last_month.strftime("%Y-%m"))

    def save(self, document: Document) -> None:
        self._client.put_object(
            Bucket=self._bucket,
            Key=f"{self._prefix}{document.period}.json",
            Body=document.model_dump_json().encode(),
            ContentType="application/json",
        )
