"""RAG reranking — reorder retrieval candidates under a joint query+doc model.

Reranking sits between candidate generation (`retrieve(method="hybrid", ...)`)
and LLM consumption: hybrid retrieval over a wide candidate pool gives high
recall, and the cross-encoder then gives precision by scoring each
``(query, document)`` pair jointly under a model built for relevance ranking.

The only implementation is :class:`CrossEncoderReranker`, which runs a local
cross-encoder (``bge-reranker-v2-m3`` by default) with no external API. The
:class:`RerankCache` is process-local, because query embeddings drift with
corpus updates and rerank scores are cheap to recompute.
"""

from __future__ import annotations

import hashlib
import logging
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Protocol, SupportsFloat, cast, runtime_checkable

from .retrieval import RetrievalResult

logger = logging.getLogger(__name__)


# Cap on retained ``(query, doc)`` pairs, so a long-running Lambda container
# does not grow unbounded: 1024 entries covers one research run's burst.
_DEFAULT_CACHE_MAXSIZE = 1024


# ── Cache ───────────────────────────────────────────────────────────────────


class RerankCache:
    """Process-local LRU cache for rerank scores keyed by the query and the result's ``_document_id``.

    ``maxsize`` caps memory, evicting in insertion order. The lifetime is the
    container; nothing persists across invocations.
    """

    def __init__(self, maxsize: int = _DEFAULT_CACHE_MAXSIZE) -> None:
        self._store: OrderedDict[str, float] = OrderedDict()
        self._maxsize = maxsize

    @staticmethod
    def make_key(query: str, document_id: str) -> str:
        digest = hashlib.sha256(query.encode("utf-8")).hexdigest()[:16]
        return f"{digest}:{document_id}"

    def get(self, key: str) -> float | None:
        if key not in self._store:
            return None
        self._store.move_to_end(key)
        return self._store[key]

    def put(self, key: str, score: float) -> None:
        if key in self._store:
            self._store.move_to_end(key)
        self._store[key] = score
        if len(self._store) > self._maxsize:
            self._store.popitem(last=False)

    def __len__(self) -> int:
        return len(self._store)


# ── Reranker protocol ───────────────────────────────────────────────────────


@runtime_checkable
class Reranker(Protocol):
    """Score-and-reorder a candidate list under a joint query+doc model.

    Implementations may consult a cache; the interface takes a query and a
    candidate list and returns the same candidates reordered (and optionally
    truncated to ``top_k``) with ``rerank_score`` populated.
    """

    name: str

    def rerank(
        self,
        query: str,
        candidates: list[RetrievalResult],
        top_k: int,
    ) -> list[RetrievalResult]:
        ...


# ── Cross-encoder (local model) ─────────────────────────────────────────────


class _CrossEncoderModel(Protocol):
    def predict(self, sentences: list[list[str]]) -> Iterable[SupportsFloat]: ...


def _document_id(result: RetrievalResult) -> str:
    """The chunk id, or the hash of the text for a result without one, so that
    two such results never share a cached score."""
    if result.chunk_id is not None:
        return result.chunk_id
    return hashlib.sha256(result.content.encode("utf-8")).hexdigest()


@dataclass
class CrossEncoderReranker:
    """Local cross-encoder reranker.

    ``model_name`` defaults to ``bge-reranker-v2-m3``; any
    sentence-transformers :class:`CrossEncoder`-compatible model works.

    The dependency sits behind the ``[rerank]`` extra, and the model loads on
    the first :meth:`rerank` call rather than at import, so importing this
    module stays cheap.
    """

    model_name: str = "BAAI/bge-reranker-v2-m3"
    cache: RerankCache = field(default_factory=RerankCache)
    name: str = "cross_encoder"
    # Tests patch this with a predict-able fake to avoid the model download.
    _model: object | None = None

    def _ensure_model(self) -> object:
        if self._model is not None:
            return self._model
        try:
            # Imported lazily so consumers that don't rerank stay cheap; the
            # optional dependency is not installed in CI.
            from sentence_transformers import (  # pyright: ignore[reportMissingImports]
                CrossEncoder,  # pyright: ignore[reportUnknownVariableType]  # Optional dependency has no typed factory.
            )
        except ImportError as exc:
            raise ImportError(
                "CrossEncoderReranker requires sentence-transformers. "
                "Install with: pip install 'nousergon-lib[rerank]'"
            ) from exc
        logger.info("Loading cross-encoder model: %s", self.model_name)
        # The optional model exposes predict(), but its factory is untyped.
        factory = cast(Callable[[str], _CrossEncoderModel], CrossEncoder)
        self._model = factory(self.model_name)
        return self._model

    def rerank(
        self,
        query: str,
        candidates: list[RetrievalResult],
        top_k: int,
    ) -> list[RetrievalResult]:
        if not candidates:
            return []

        uncached_pairs: list[tuple[int, str]] = []
        scores: list[float | None] = [None] * len(candidates)
        for idx, cand in enumerate(candidates):
            key = self.cache.make_key(query, _document_id(cand))
            cached = self.cache.get(key)
            if cached is not None:
                scores[idx] = cached
            else:
                uncached_pairs.append((idx, cand.content))

        if uncached_pairs:
            # Tests and the optional library supply the same predict interface.
            model = cast(_CrossEncoderModel, self._ensure_model())
            pair_inputs = [[query, content] for _, content in uncached_pairs]
            # One logit per pair; higher is more relevant. ``float`` converts
            # the numpy array the real model returns and the test fake's list.
            raw = model.predict(pair_inputs)
            fresh_scores = list(map(float, raw))
            for (idx, _content), score in zip(uncached_pairs, fresh_scores):
                scores[idx] = score
                self.cache.put(
                    self.cache.make_key(query, _document_id(candidates[idx])),
                    score,
                )

        return _attach_and_sort(candidates, scores, self.name, top_k)


# ── Helpers ─────────────────────────────────────────────────────────────────


def _attach_and_sort(
    candidates: list[RetrievalResult],
    scores: list[float | None],
    method_name: str,
    top_k: int,
) -> list[RetrievalResult]:
    """Stamp ``rerank_score`` + ``rerank_method`` on each result and sort.

    ``RetrievalResult`` is a dataclass, so the fields are set directly. A
    ``None`` score sorts to the tail rather than dropping the candidate.
    """
    paired = list(zip(candidates, scores))
    paired.sort(key=lambda x: (x[1] is None, -(x[1] or 0.0)))
    out: list[RetrievalResult] = []
    for cand, score in paired[:top_k]:
        cand.rerank_score = score  # type: ignore[attr-defined]
        cand.rerank_method = method_name  # type: ignore[attr-defined]
        out.append(cand)
    return out


# ── Factory for the retrieve() integration ──────────────────────────────────


# Named reranker instances, memoized so every ``retrieve(rerank=...)`` call in
# a container shares one cache and one model handle.
_RERANKER_REGISTRY: dict[str, Reranker] = {}


def get_reranker(name: str) -> Reranker:
    """Resolve a named reranker, constructing + caching on first use.

    The only supported name is ``"cross_encoder"``. Tests register fakes by
    writing directly to :data:`_RERANKER_REGISTRY`.
    """
    if name in _RERANKER_REGISTRY:
        return _RERANKER_REGISTRY[name]
    if name == "cross_encoder":
        instance: Reranker = CrossEncoderReranker()
    else:
        raise ValueError(
            f"Unknown reranker {name!r}; supported: 'cross_encoder'"
        )
    _RERANKER_REGISTRY[name] = instance
    return instance
