"""Write a document and its embedded chunks to the store, once per source and content."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import date

logger = logging.getLogger(__name__)


# ── Vector path ─────────────────────────────────────────────────────────────


# ── Keyword path ────────────────────────────────────────────────────────────


# ── Hybrid blender ──────────────────────────────────────────────────────────


# ── Metadata WHERE builder (shared by vector + keyword paths) ───────────────


# ── Ingestion helpers (unchanged from v0.5.7) ───────────────────────────────


def document_exists(
    ticker: str,
    doc_type: str,
    filed_date: date,
    source: str,
    external_id: str | None = None,
) -> bool:
    """Check if a document has already been ingested (dedup).

    ``external_id`` is the per-article identity news ingestion must pass
    — without it, distinct same-day articles for one (ticker, source)
    collapse onto a single existing row. Every other doc_type omits it;
    the query keys on the original 4-column shape.
    """
    from .db import execute_query

    if external_id is not None:
        rows = execute_query(
            "SELECT 1 FROM rag.documents WHERE ticker=%s AND doc_type=%s "
            "AND filed_date=%s AND source=%s AND external_id=%s LIMIT 1",
            (ticker, doc_type, filed_date, source, external_id),
        )
    else:
        rows = execute_query(
            "SELECT 1 FROM rag.documents WHERE ticker=%s AND doc_type=%s AND filed_date=%s AND source=%s LIMIT 1",
            (ticker, doc_type, filed_date, source),
        )
    return len(rows) > 0


def ingest_document(
    ticker: str,
    sector: str | None,
    doc_type: str,
    source: str,
    filed_date: date,
    title: str | None,
    url: str | None,
    chunks: Sequence[Mapping[str, object]],
    external_id: str | None = None,
    mirror_to_parquet: bool = True,
) -> str | None:
    """Ingest a document and its embedded chunks into the RAG store.

    Args:
        ticker: Stock symbol.
        sector: GICS sector (optional).
        doc_type: '10-K', '10-Q', 'earnings_transcript', 'thesis', 'news'.
        source: 'sec_edgar', 'fmp', 'alpha_engine'.
        filed_date: Date the document was filed/published.
        title: Document title (optional).
        url: Source URL (optional).
        chunks: List of dicts with keys: content, section_label, embedding.
        external_id: Stable per-article identity, REQUIRED for reliable
            dedup when doc_type='news' — omit for every other doc_type.
        mirror_to_parquet: also write the document + chunks to the S3
            parquet batch tier after the Neon insert commits.
            Best-effort — a mirror failure is logged, not raised (Neon
            already has the durable copy by that point); see
            ``parquet_mirror.py``'s module docstring. Set False for
            callers that intentionally don't want the [rag-parquet]
            extra's pandas/pyarrow dependency pulled at import time
            (mirroring is a plain top-level ``import pandas`` inside the
            helper, so this only matters if that import would fail).

    Returns:
        Document UUID on success, None on failure.
    """
    from .db import get_connection

    if document_exists(ticker, doc_type, filed_date, source, external_id):
        logger.debug("Skipping duplicate: %s %s %s", ticker, doc_type, filed_date)
        return None

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO rag.documents (ticker, sector, doc_type, source, filed_date, title, url, external_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   RETURNING id""",
                (ticker, sector, doc_type, source, filed_date, title, url, external_id),
            )
            row = cur.fetchone()
            if row is None:
                # INSERT ... RETURNING id not returning a row would mean
                # the insert silently didn't happen — a driver/DB-level
                # anomaly, not a normal "no match" case (unlike a SELECT).
                raise RuntimeError(
                    f"INSERT INTO rag.documents returned no row for "
                    f"{ticker} {doc_type} {filed_date}"
                )
            doc_id = row[0]

            chunk_params = [
                (doc_id, i, c["content"], c.get("section_label"), str(c["embedding"]))
                for i, c in enumerate(chunks)
            ]
            from psycopg2.extras import (
                execute_batch,  # pyright: ignore[reportUnknownVariableType]  # psycopg2 ships no types for it
            )
            execute_batch(
                cur,
                """INSERT INTO rag.chunks (document_id, chunk_index, content, section_label, embedding)
                   VALUES (%s, %s, %s, %s, %s::vector)""",
                chunk_params,
                page_size=100,
            )

    logger.info("Ingested %s %s %s: %d chunks", ticker, doc_type, filed_date, len(chunks))

    if mirror_to_parquet:
        # mirror_document_to_parquet already catches and logs everything
        # internally (see its module docstring); this call-site guard is
        # defense-in-depth so ingest_document's own "never raises for the
        # mirror" contract holds even against a bug in that internal
        # handling, not just its currently-intended behavior.
        try:
            from .parquet_mirror import mirror_document_to_parquet

            mirror_document_to_parquet(
                document_id=str(doc_id),
                ticker=ticker,
                sector=sector,
                doc_type=doc_type,
                source=source,
                filed_date=filed_date,
                title=title,
                url=url,
                chunks=chunks,
            )
        except Exception:
            logger.error(
                "Parquet mirror call site raised for document %s — Neon "
                "insert already committed, ingest is unaffected",
                doc_id, exc_info=True,
            )

    return str(doc_id)
