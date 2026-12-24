"""RAG submodule — semantic retrieval over SEC filings, earnings transcripts, and theses.

Shared library code used by both alpha-engine-research (retrieval consumer:
qual analyst tools) and alpha-engine-data (ingestion producer: weekly Saturday
RAGIngestion step). Previously duplicated across both repos with drift; moved
here in nousergon-lib v0.3.0 as the single source of truth.

Top-level imports re-export the most common surface so consumers can write
``from nousergon_lib.rag import retrieve`` without reaching into submodules.

Install the ``[rag]`` extra, and ``voyageai``, which no extra contains:

    pip install "nousergon-lib[rag]" voyageai

It needs a Postgres database with pgvector, set up with the packaged ``schema.sql`` and
``migrations/``, and two settings: ``RAG_DATABASE_URL`` (the connection string) and
``VOYAGE_API_KEY`` (embeddings, Voyage ``voyage-3-lite``, 512 dimensions). Each is read from SSM
or the environment.

Batch jobs can read a parquet copy of the corpus on S3 instead of the database:
:mod:`.parquet_mirror` (``[rag-parquet]``) writes it and :mod:`.local_ann` (``[rag-local-ann]``)
reads and searches it.
"""

# Auto-load .env so RAG_DATABASE_URL and VOYAGE_API_KEY are available
# whether run from CLI, Lambda (already in env), or imported in tests.
# python-dotenv is an optional soft dependency, declared under no runtime extra: this
# try/except is the dependency contract.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # python-dotenv not installed (e.g. Lambda) — env vars set externally

from .db import coerce_embedding, get_connection, is_available
from .embeddings import embed_texts
from .retrieval import (
    document_exists,
    ingest_document,
    retrieve,
)

# parquet_mirror / local_ann are NOT re-exported at top level (unlike the
# rest of this list) — they pull pandas/pyarrow/hnswlib ([rag-parquet] /
# [rag-local-ann] extras) which most `from nousergon_lib.rag import ...`
# callers (the live-retrieval path) don't need. Import the submodules
# directly: `from nousergon_lib.rag import parquet_mirror, local_ann`.

__all__ = [
    "coerce_embedding",
    "get_connection",
    "is_available",
    "embed_texts",
    "retrieve",
    "ingest_document",
    "document_exists",
]
