"""Store SEC filings, earnings transcripts and theses with their embeddings.

Install the ``[rag]`` extra, and ``voyageai``, which no extra contains:

    pip install "nousergon-lib[rag]" voyageai

It needs a Postgres database with pgvector, set up with the packaged ``schema.sql`` and
``migrations/``, and two settings: ``RAG_DATABASE_URL`` (the connection string) and
``VOYAGE_API_KEY`` (embeddings, Voyage ``voyage-3-lite``, 512 dimensions). Each is read from SSM
or the environment.

Batch jobs can read a parquet copy of the corpus on S3 instead of the database:
:mod:`.parquet_mirror` (``[rag-parquet]``) writes it and :mod:`.local_ann` (``[rag-local-ann]``)
reads it.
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

from .db import coerce_embedding, get_connection
from .embeddings import embed_texts
from .retrieval import (
    document_exists,
    ingest_document,
)

# parquet_mirror and local_ann need pandas and pyarrow ([rag-parquet], [rag-local-ann]), so import them directly.

__all__ = [
    "coerce_embedding",
    "get_connection",
    "embed_texts",
    "ingest_document",
    "document_exists",
]
