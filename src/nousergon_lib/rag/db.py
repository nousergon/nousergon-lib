"""Neon PostgreSQL connection management for RAG.

Uses psycopg2 with connection pooling suitable for Lambda (short-lived
connections via Neon's built-in pgbouncer pooler).

Requires: RAG_DATABASE_URL environment variable (Neon pooled connection string).
"""

from __future__ import annotations

import logging
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Protocol, cast

import numpy as np
import psycopg2
import psycopg2.extras
from pgvector.psycopg2 import register_vector

if TYPE_CHECKING:  # pragma: no cover
    from numpy.typing import NDArray
    from psycopg2.extensions import connection, cursor

logger = logging.getLogger(__name__)


class _ToNumpy(Protocol):
    """A ``pgvector.Vector`` (or anything else exposing ``to_numpy``)."""

    def to_numpy(self) -> object: ...


class _ExecuteBatch(Protocol):
    """``psycopg2.extras.execute_batch``, whose bundled stub leaves every parameter untyped."""

    def __call__(
        self, cur: cursor, sql: str, argslist: Sequence[Sequence[object]], page_size: int = 100
    ) -> None: ...


def coerce_embedding(value: object) -> NDArray[np.float32]:
    """Normalize a pgvector ``vector`` column read to a float32 ndarray.

    Normalize every embedding read through here: the codec registered by
    :func:`get_connection` may return an ndarray, list, or ``pgvector.Vector``
    depending on the build, and direct numpy conversion of ``pgvector.Vector``
    fails because it lacks ``__array__``/``__len__``/``__iter__``.

    Accepts a numpy ndarray, a ``pgvector.Vector`` (normalized via its
    documented ``.to_numpy()``), or a plain sequence of floats (``list`` /
    ``tuple``).

    FAIL-LOUD, by design: a ``str``/``bytes`` value means the pgvector codec
    silently failed to register on the connection, so the DB handed back the
    stringified vector. We refuse to parse it — a silently mis-parsed (or
    single-element-coerced) embedding would corrupt every downstream cosine
    computation without a trace. The caller must see the unregistered-codec
    failure and fix the connection path, not have it papered over here.
    """
    if isinstance(value, (str, bytes, bytearray)):
        snippet = repr(value)[:48]
        raise TypeError(
            f"coerce_embedding received a raw {type(value).__name__} "
            f"({snippet}...): the pgvector codec did not register on this "
            "connection, so a stringified vector was returned. Refusing to "
            "silently parse it — read vectors through "
            "nousergon_lib.rag.get_connection (which registers the codec) with "
            "pgvector installed. This is fail-loud on purpose (config#2221)."
        )
    if hasattr(value, "to_numpy"):  # pgvector.Vector — not numpy-coercible
        value = cast(_ToNumpy, value).to_numpy()
    return np.asarray(value, dtype=np.float32)

_database_url: str | None = None


def _get_url() -> str:
    global _database_url
    if _database_url is None:
        from krepis.secrets import get_secret

        # Resolve RAG_DATABASE_URL through SSM with environment fallback;
        # a direct environment read would bypass the shared secret lookup.
        _database_url = get_secret("RAG_DATABASE_URL", required=False)
        if not _database_url:
            raise RuntimeError("RAG_DATABASE_URL not set — cannot connect to vector DB")
    return _database_url


@contextmanager
def get_connection() -> Generator[connection, None, None]:
    """Context manager for a database connection.

    Opens a new connection per call (Neon pooler handles connection reuse
    server-side). Commits on success, rolls back on exception.

    Vector-column reads: this registers pgvector's psycopg2 codec so ``vector``
    columns *usually* deserialize to numpy arrays — but that representation is
    codec-and-build-dependent and has flip-flopped across pgvector versions
    (ndarray / list / naked ``pgvector.Vector`` / raw string). Do NOT rely on
    the codec's output type. The ENFORCED guarantee lives in
    :func:`coerce_embedding`: normalize every embedding you read through it and
    the representation-fragility can't reach your arithmetic.
    """
    conn = psycopg2.connect(_get_url())
    # Best-effort: register pgvector's psycopg2 codec so SELECTs on `vector`
    # columns deserialize to numpy arrays where the resolved build supports it.
    # This is NOT the guarantee — the codec's read representation is build-
    # dependent (see get_connection docstring); coerce_embedding
    # is the enforced normalization. Must run per-connection because psycopg2
    # scopes type adapters to the connection.
    register_vector(conn)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def execute_query(sql: str, params: Sequence[object] = ()) -> list[dict[str, object]]:
    """Execute a SELECT query and return results as list of dicts."""
    with get_connection() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]


def execute_batch(sql: str, params_list: Sequence[Sequence[object]]) -> None:
    """Execute a batch of INSERT statements efficiently."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cast(_ExecuteBatch, psycopg2.extras.execute_batch)(cur, sql, params_list, page_size=100)


def is_available() -> bool:
    """Check if the RAG database is reachable. Never raises.

    Use ``get_connection()`` directly when connection errors must raise
    instead of returning a failed probe.
    """
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        return True
    except Exception as e:
        logger.warning("RAG database unavailable: %s", e)
        return False
