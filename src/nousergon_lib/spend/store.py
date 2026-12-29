"""Keep the monitor's one document per month in S3."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Protocol, TypedDict, cast

import boto3  # pyright: ignore[reportMissingTypeStubs]
from botocore.exceptions import ClientError  # pyright: ignore[reportMissingTypeStubs]

from nousergon_lib.spend.models import Document, SpendConfig, SpendError
from nousergon_lib.spend.values import code as _code


class _Body(Protocol):
    def read(self) -> bytes: ...


class _Object(TypedDict):
    Body: _Body
    ETag: str


class _Stored(TypedDict):
    ETag: str


class _Listed(TypedDict):
    Key: str
    LastModified: datetime


class _ListPage(TypedDict, total=False):
    Contents: list[_Listed]
    IsTruncated: bool
    NextContinuationToken: str


class S3Client(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> _Object: ...
    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str, **condition: str) -> _Stored: ...
    def list_objects_v2(
        self, *, Bucket: str, Prefix: str, ContinuationToken: str = ""
    ) -> _ListPage: ...


class DocumentStore:
    """``<prefix>YYYY-MM.json``. ``load`` notes the version it found and ``save`` replaces only that one,
    so a run that was overtaken fails instead of putting its older figures back. Nothing is retried or
    merged: the next run reads and derives everything again."""

    def __init__(self, config: SpendConfig, client: S3Client | None = None) -> None:
        self._check_id = config.check_id
        self._bucket, _, self._prefix = config.document.removeprefix("s3://").partition("/")
        self._client = client or cast(S3Client, boto3.client("s3"))  # pyright: ignore[reportUnknownMemberType]
        self._condition: dict[str, str] | None = None

    def _read(self, period: str) -> tuple[Document, str] | None:
        try:
            found = self._client.get_object(Bucket=self._bucket, Key=f"{self._prefix}{period}.json")
        except ClientError as exc:
            if _code(exc) == "NoSuchKey":
                return None
            # Without list permission on the prefix, S3 says AccessDenied for an object that is not there.
            raise SpendError(f"S3 answered {_code(exc)}") from exc
        document = Document.model_validate_json(found["Body"].read())
        if (document.period, document.check_id) != (period, self._check_id):
            raise SpendError("it belongs to another month or another check")
        return document, found["ETag"]

    def load(self, now: datetime) -> Document | None:
        """This month's document, or last month's when this month has none. ``None`` when neither exists.
        Anything not understood raises, and then ``save`` refuses to write over it."""
        current = self._read(now.strftime("%Y-%m"))
        last_month = now.date().replace(day=1) - timedelta(days=1)
        previous = None if current else self._read(last_month.strftime("%Y-%m"))
        self._condition = {"IfMatch": current[1]} if current else {"IfNoneMatch": "*"}
        found = current or previous
        return found[0] if found else None

    def fetch(self, uri: str) -> bytes:
        """The bytes of another job's object, such as a published balance, with this store's client."""
        bucket, _, key = uri.removeprefix("s3://").partition("/")
        try:
            return self._client.get_object(Bucket=bucket, Key=key)["Body"].read()
        except ClientError as exc:
            raise SpendError(f"S3 answered {_code(exc)}") from exc

    def list_objects(self, uri: str) -> list[tuple[str, datetime]]:
        """The key and last-modified time of each object under an S3 prefix, with this store's client."""
        bucket, _, prefix = uri.removeprefix("s3://").partition("/")
        found: list[tuple[str, datetime]] = []
        seen: set[str] = set()
        token: str | None = None
        while True:
            try:
                if token is None:
                    page = self._client.list_objects_v2(Bucket=bucket, Prefix=prefix)
                else:
                    page = self._client.list_objects_v2(Bucket=bucket, Prefix=prefix, ContinuationToken=token)
            except ClientError as exc:
                raise SpendError(f"S3 answered {_code(exc)}") from exc
            found.extend((item["Key"], item["LastModified"]) for item in page.get("Contents", []))
            if page.get("IsTruncated") is False:
                break
            next_token = page.get("NextContinuationToken")
            if not next_token or next_token in seen:
                raise SpendError("incomplete S3 listing")
            seen.add(next_token)
            token = next_token
        return found

    def save(self, document: Document) -> None:
        """Replace the version last read or written here. After a failed ``save`` that version is not known."""
        condition, self._condition = self._condition, None
        if condition is None:
            raise SpendError("the stored version is not known")
        try:
            stored = self._client.put_object(Bucket=self._bucket, Key=f"{self._prefix}{document.period}.json",
                                             Body=document.model_dump_json().encode(), ContentType="application/json",
                                             **condition)
        except ClientError as exc:
            raise SpendError(f"S3 answered {_code(exc)}") from exc
        self._condition = {"IfMatch": stored["ETag"]}
