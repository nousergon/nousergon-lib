"""Store the monitor's one document per month in S3 and read back the last one."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Protocol, TypedDict, cast

import boto3  # pyright: ignore[reportMissingTypeStubs]
from botocore.exceptions import ClientError  # pyright: ignore[reportMissingTypeStubs]

from nousergon_lib.spend.models import Document, SpendConfig, SpendError


class _Body(Protocol):
    def read(self) -> bytes: ...


class _Object(TypedDict):
    Body: _Body


class S3Client(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> _Object: ...
    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...


class DocumentStore:
    """Live documents at ``<prefix>YYYY-MM.json``, shadow ones at ``<prefix>shadow/YYYY-MM.json``:
    neither mode ever reads or writes the other's."""

    def __init__(self, config: SpendConfig, client: S3Client | None = None) -> None:
        self._mode = config.mode
        self._bucket, _, prefix = config.document.removeprefix("s3://").partition("/")
        self._prefix = f"{prefix}shadow/" if config.mode == "shadow" else prefix
        self._client = client or cast(S3Client, boto3.client("s3"))  # pyright: ignore[reportUnknownMemberType]

    def _load(self, period: str, now: datetime) -> Document | None:
        try:
            found = self._client.get_object(Bucket=self._bucket, Key=f"{self._prefix}{period}.json")
        except ClientError as exc:
            response = cast("dict[str, dict[str, str]]", exc.response)
            code = response.get("Error", {}).get("Code")
            if code == "NoSuchKey":
                return None
            raise SpendError(f"the {period} document could not be read: {code}") from exc
        document = Document.model_validate_json(found["Body"].read())
        if (document.period, document.mode) != (period, self._mode):
            raise SpendError(f"the object for {period} ({self._mode}) holds another period's or mode's document")
        times = [document.as_of, *(row.last_read.at for row in document.providers if row.last_read)]
        if max(times) > now:
            raise SpendError(f"the {period} document holds a time in the future")
        return document

    def previous(self, now: datetime) -> Document | None:
        """This month's document, or last month's on the first run of a month. Anything but a missing
        object raises, so a document that was not understood is never written over. Without list
        permission on the prefix S3 answers a missing object with AccessDenied, which raises."""
        last_month = now.date().replace(day=1) - timedelta(days=1)
        return self._load(now.strftime("%Y-%m"), now) or self._load(last_month.strftime("%Y-%m"), now)

    def save(self, document: Document) -> None:
        self._client.put_object(
            Bucket=self._bucket,
            Key=f"{self._prefix}{document.period}.json",
            Body=document.model_dump_json().encode(),
            ContentType="application/json",
        )
