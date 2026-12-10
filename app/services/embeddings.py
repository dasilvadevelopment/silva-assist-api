"""Embedding model wrapper around fastembed.

The model is loaded once at startup (in a threadpool — the first run
downloads ~2 GB) and reused for every ingestion and query. fastembed is
imported lazily so unit tests and tools that never embed stay light.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from app.core.config import get_settings
from app.models.files import EMBEDDING_DIMENSION

logger = logging.getLogger(__name__)


class EmbeddingError(RuntimeError):
    """Raised when the embedding model cannot be loaded or misbehaves."""


class Embedder:
    """Thin wrapper around a fastembed ``TextEmbedding`` model.

    All methods are synchronous and CPU-bound; callers must run them in a
    threadpool (``asyncio.to_thread``).
    """

    def __init__(self, model_name: str) -> None:
        # Lazy import: keeps the rest of the app importable without
        # fastembed installed (e.g. in lightweight unit tests).
        from fastembed import TextEmbedding

        self.model_name = model_name
        self._model = TextEmbedding(model_name=model_name)

        # Fail loudly on a dimension mismatch: the database column is a
        # fixed vector(1024) and the HNSW index depends on it.
        probe = next(iter(self._model.embed(["passage: dimension probe"])))
        dimension = len(probe)
        if dimension != EMBEDDING_DIMENSION:
            raise EmbeddingError(
                f"Embedding model {model_name!r} produced {dimension} dimensions, "
                f"expected {EMBEDDING_DIMENSION}. The database column is fixed "
                "at vector(1024); refusing to continue."
            )
        logger.info("Embedding model %s ready (dim=%d)", model_name, dimension)

    def embed_passages(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed document chunks with e5's ``passage:`` prefix."""
        return [
            [float(x) for x in vector]
            for vector in self._model.embed([f"passage: {text}" for text in texts])
        ]

    def embed_query(self, text: str) -> list[float]:
        """Embed a search query with e5's ``query:`` prefix."""
        vector = next(iter(self._model.embed([f"query: {text}"])))
        return [float(x) for x in vector]


_embedder: Embedder | None = None


def set_embedder(embedder: Embedder | None) -> None:
    """Install the process-wide embedder (called at startup)."""
    global _embedder
    _embedder = embedder


def get_embedder() -> Embedder:
    """Return the embedder loaded at startup.

    Raises ``EmbeddingError`` when the model was not loaded (or failed to
    load), so the file fails with a clear error instead of a ``None``
    crash deep in the pipeline.
    """
    if _embedder is None:
        raise EmbeddingError(
            "Embedding model is not loaded. Check the startup logs for the "
            f"embedding model {get_settings().embedding_model!r}."
        )
    return _embedder


def init_embedder() -> Embedder | None:
    """Load the configured embedding model, or return ``None`` on failure.

    Runs in a threadpool at startup. A failure is logged loudly but does
    not crash the API: files then fail at the indexing step with a clear
    error, and can be reprocessed once the model is available.
    """
    settings = get_settings()
    try:
        embedder = Embedder(settings.embedding_model)
    except Exception:
        logger.exception(
            "Failed to load embedding model %s — file indexing will fail "
            "until it is available",
            settings.embedding_model,
        )
        return None
    set_embedder(embedder)
    return embedder