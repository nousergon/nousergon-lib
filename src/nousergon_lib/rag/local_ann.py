"""Local (in-process) ANN index over the S3 parquet batch tier.

Pairs with :mod:`nousergon_lib.rag.parquet_mirror`: that module writes the
corpus to S3 as partitioned parquet at ingest time; this module reads it
back and builds an ephemeral HNSW index (hnswlib) on whatever box runs the
batch job (the canary/predictor spot box, an eval run, a backtest). No
Neon connection is opened by either half — this is the "zero Neon egress
for batch workloads" path the RAG storage-tiering design calls for.

Batch jobs whose access pattern is a groupby/aggregate (e.g.
``filing_change_detection``'s per-ticker centroid) don't need the ANN
index at all — :func:`load_corpus_dataframe` alone (a plain pandas
DataFrame) is enough; pandas groupby replaces the Neon-side ``AVG(...)
GROUP BY``. The :class:`LocalANNIndex` is for consumers that need
nearest-neighbor *search* (evals judging retrieval quality, backtests
replaying historical retrieval) rather than aggregation.

Not a replacement for Neon's pgvector HNSW index on the live retrieval
path — this is a batch/offline structure, rebuilt per-run from whatever
parquet partitions the caller selects, with no incremental-update or
concurrent-write story. See parquet_mirror.py's module docstring for why
that's an acceptable, deliberate scope boundary.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import IO, TYPE_CHECKING, NotRequired, Protocol, TypedDict, Unpack, runtime_checkable

from .parquet_mirror import DEFAULT_BUCKET, DEFAULT_PREFIX

if TYPE_CHECKING:
    import hnswlib
    import numpy as np
    from numpy.typing import ArrayLike, NDArray
    from pandas import DataFrame  # pyright: ignore[reportMissingTypeStubs]  # pandas ships no stubs

logger = logging.getLogger(__name__)

EMBEDDING_DIM = 512  # must match rag.chunks.embedding vector(512) — voyage-3-lite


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


class _EmbeddingColumn(Protocol):
    """A corpus ``embedding`` column: one float sequence per row (parquet_mirror.py writes lists of floats)."""

    def to_numpy(self) -> NDArray[np.object_]: ...


class _CorpusFrame(Protocol):
    """The ``DataFrame`` operations :func:`build_local_ann_index` uses."""

    def __len__(self) -> int: ...
    def __getitem__(self, key: str, /) -> _EmbeddingColumn: ...
    def reset_index(self, *, drop: bool) -> DataFrame: ...


class _Row(Protocol):
    def to_dict(self) -> dict[str, object]: ...


class _RowsByPosition(Protocol):
    def __getitem__(self, position: int, /) -> _Row: ...


class _RowSource(Protocol):
    """Positional row lookup, as ``DataFrame.iloc`` provides it."""

    @property
    def iloc(self) -> _RowsByPosition: ...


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


@dataclass
class LocalANNIndex:
    """A built HNSW index plus the row metadata it was built from.

    ``index.knn_query(vector, k=k)`` returns hnswlib-internal integer
    labels; use :meth:`query` instead, which resolves labels back to the
    source DataFrame rows.
    """

    index: hnswlib.Index
    rows: DataFrame  # same row order as the labels used to build the index

    def query(self, embedding: ArrayLike, k: int = 10) -> list[dict[str, object]]:
        import numpy as np

        labels, distances = self.index.knn_query(np.asarray(embedding, dtype=np.float32), k=k)
        results: list[dict[str, object]] = []
        for label, distance in zip(labels[0], distances[0]):
            row = _row_at(self.rows, int(label))
            row["cosine_similarity"] = 1.0 - float(distance)  # hnswlib "cosine" space returns 1 - cos_sim
            results.append(row)
        return results


def _row_at(rows: _RowSource, position: int) -> dict[str, object]:
    return rows.iloc[position].to_dict()


def build_local_ann_index(rows: _CorpusFrame, *, ef_construction: int = 200, m: int = 16) -> LocalANNIndex:
    """Build an in-memory cosine HNSW index over a corpus DataFrame's embeddings.

    ``rows`` is typically the output of :func:`load_corpus_dataframe`. Its
    ``embedding`` column entries must all be ``EMBEDDING_DIM``-length
    sequences (as parquet stores them — see parquet_mirror.py).
    """
    import hnswlib
    import numpy as np

    n = len(rows)
    index = hnswlib.Index(space="cosine", dim=EMBEDDING_DIM)
    index.init_index(max_elements=max(n, 1), ef_construction=ef_construction, M=m)
    if n:
        vectors = np.stack(list(rows["embedding"].to_numpy())).astype(np.float32)
        index.add_items(vectors, np.arange(n))
        index.set_ef(max(ef_construction, 2 * m))

    return LocalANNIndex(index=index, rows=rows.reset_index(drop=True))
