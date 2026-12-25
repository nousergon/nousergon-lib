"""Batch reads of the S3 parquet tier.

Pairs with :mod:`nousergon_lib.rag.parquet_mirror`: that module writes the
corpus to S3 as partitioned parquet at ingest time; this module reads it
back on whatever box runs the
batch job (the canary/predictor spot box, an eval run, a backtest). No
Neon connection is opened by either half — this is the "zero Neon egress
for batch workloads" path the RAG storage-tiering design calls for.

Batch jobs whose access pattern is a groupby/aggregate (e.g.
``filing_change_detection``'s per-ticker centroid) need only
:func:`load_corpus_dataframe` (a plain pandas DataFrame); pandas groupby
replaces the Neon-side ``AVG(...) GROUP BY``.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import date
from typing import IO, TYPE_CHECKING, NotRequired, Protocol, TypedDict, Unpack, runtime_checkable

from .parquet_mirror import DEFAULT_BUCKET, DEFAULT_PREFIX

if TYPE_CHECKING:
    from pandas import DataFrame  # pyright: ignore[reportMissingTypeStubs]  # pandas ships no stubs

logger = logging.getLogger(__name__)


class _ListedObject(TypedDict):
    """One ``Contents`` entry of an S3 ``ListObjectsV2`` response; only ``Key`` is read."""

    Key: str


class _ListObjectsPage(TypedDict, total=False):
    """The ``ListObjectsV2`` response fields read here; S3 omits each one when it does not apply."""

    Contents: Sequence[_ListedObject]
    IsTruncated: bool
    NextContinuationToken: str


class _ListObjectsRequest(TypedDict):
    Bucket: str
    Prefix: str
    ContinuationToken: NotRequired[str]


class _ObjectBody(Protocol):
    """The streaming ``Body`` of an S3 ``GetObject`` response."""

    def read(self) -> bytes: ...


class _GetObjectOutput(TypedDict):
    Body: _ObjectBody


class _S3ListClient(Protocol):
    """The one S3 call :func:`list_parquet_keys` makes (a boto3 S3 client satisfies it)."""

    def list_objects_v2(self, **kwargs: Unpack[_ListObjectsRequest]) -> _ListObjectsPage: ...


class _S3GetClient(Protocol):
    """The one S3 call :func:`load_corpus_dataframe` makes (a boto3 S3 client satisfies it)."""

    def get_object(self, *, Bucket: str, Key: str) -> _GetObjectOutput: ...


@runtime_checkable
class _S3ReadClient(_S3ListClient, _S3GetClient, Protocol):
    """Both S3 calls; what the default boto3 S3 client is checked against."""


class _Boto3(Protocol):
    """The ``boto3`` module's client factory; boto3 ships no stubs, so the client it returns is untyped."""

    def client(self, service_name: str, /) -> object: ...


class _Pandas(Protocol):
    """The two ``pandas`` functions :func:`load_corpus_dataframe` calls; pandas ships no stubs."""

    def read_parquet(self, path: IO[bytes], *, engine: str) -> DataFrame: ...
    def concat(self, objs: Sequence[DataFrame], *, ignore_index: bool) -> DataFrame: ...


def _default_s3_client(boto3: _Boto3) -> _S3ReadClient:
    client = boto3.client("s3")
    if not isinstance(client, _S3ReadClient):
        raise TypeError("boto3.client('s3') returned an object without list_objects_v2 and get_object")
    return client


def list_parquet_keys(
    *,
    doc_type: str | None = None,
    filed_date_gte: date | None = None,
    s3_client: _S3ListClient | None = None,
    bucket: str = DEFAULT_BUCKET,
    prefix: str = DEFAULT_PREFIX,
) -> list[str]:
    """List mirror object keys under the Hive-partitioned prefix.

    ``doc_type`` narrows to a single partition directory (cheap prefix
    list). ``filed_date_gte`` is applied client-side against the
    ``filed_date=YYYY-MM-DD`` segment of each key, since S3 list
    operations can't range-filter a partition value — fine at this
    corpus's key-count scale (~tens of thousands of objects, one LIST
    call per 1000 keys).
    """
    import boto3  # pyright: ignore[reportMissingTypeStubs]  # boto3 ships no stubs and boto3-stubs is not a dependency

    client = s3_client if s3_client is not None else _default_s3_client(boto3)
    list_prefix = f"{prefix}/doc_type={doc_type}/" if doc_type else f"{prefix}/"

    keys: list[str] = []
    continuation_token: str | None = None
    while True:
        kwargs: _ListObjectsRequest = {"Bucket": bucket, "Prefix": list_prefix}
        if continuation_token:
            kwargs["ContinuationToken"] = continuation_token
        resp = client.list_objects_v2(**kwargs)
        for obj in resp.get("Contents", []):
            key = obj["Key"]
            if not key.endswith(".parquet"):
                continue
            if filed_date_gte is not None:
                marker = "filed_date="
                start = key.find(marker)
                if start == -1:
                    continue
                key_date = key[start + len(marker):start + len(marker) + 10]
                if key_date < filed_date_gte.isoformat():
                    continue
            keys.append(key)
        if not resp.get("IsTruncated"):
            break
        continuation_token = resp.get("NextContinuationToken")

    return keys


def load_corpus_dataframe(
    keys: list[str],
    *,
    s3_client: _S3GetClient | None = None,
    bucket: str = DEFAULT_BUCKET,
) -> DataFrame:
    """Read and concatenate the given parquet mirror objects into one DataFrame.

    Empty ``keys`` returns an empty (but correctly-columned) DataFrame so
    callers can groupby/concat without a special-case branch.
    """
    import pandas as pd  # pyright: ignore[reportMissingTypeStubs]  # pandas ships no stubs and pandas-stubs is not a dependency

    columns = [
        "document_id", "ticker", "sector", "doc_type", "source",
        "filed_date", "title", "url", "chunk_index", "content",
        "section_label", "embedding",
    ]
    if not keys:
        # pd.Index(...), not the bare list: pandas' inline stubs type `columns`
        # as Axes, and a bare list[str] fails structural matching against the
        # SequenceNotStr protocol on `.index()`'s parameter type (pyright).
        return pd.DataFrame(columns=pd.Index(columns))

    import boto3  # pyright: ignore[reportMissingTypeStubs]  # boto3 ships no stubs and boto3-stubs is not a dependency

    client = s3_client if s3_client is not None else _default_s3_client(boto3)

    return _concat_parquet_objects(pd, client, bucket, keys)


def _concat_parquet_objects(pandas: _Pandas, client: _S3GetClient, bucket: str, keys: list[str]) -> DataFrame:
    import io

    frames: list[DataFrame] = []
    for key in keys:
        obj = client.get_object(Bucket=bucket, Key=key)
        frames.append(pandas.read_parquet(io.BytesIO(obj["Body"].read()), engine="pyarrow"))

    return pandas.concat(frames, ignore_index=True)
