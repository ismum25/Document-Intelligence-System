"""Local embeddings (fastembed, ONNX), loaded from MODELS_DIR only: workers never download."""

from __future__ import annotations

from collections.abc import Sequence
from functools import cache
from typing import Protocol

import numpy as np
import structlog
from numpy.typing import NDArray

from app.core.config import get_settings

log = structlog.get_logger(__name__)

BATCH = 64
MAX_CHARS = 2000  # ~512 tokens, the model's window; longer text is cut, not chunked


class Embedder(Protocol):
    def embed(self, texts: Sequence[str]) -> NDArray[np.float32]: ...

    def embed_query(self, text: str) -> NDArray[np.float32]: ...


class FastEmbedder:
    def __init__(self, model_name: str, cache_dir: str) -> None:
        from fastembed import TextEmbedding

        self._model = TextEmbedding(
            model_name, cache_dir=cache_dir, threads=1, local_files_only=True
        )
        log.info("embed.loaded", model=model_name)

    def embed(self, texts: Sequence[str]) -> NDArray[np.float32]:
        vectors = self._model.passage_embed([t[:MAX_CHARS] for t in texts], batch_size=BATCH)
        return np.array(list(vectors), dtype=np.float32)

    def embed_query(self, text: str) -> NDArray[np.float32]:
        return np.array(next(iter(self._model.query_embed(text[:MAX_CHARS]))), dtype=np.float32)


@cache
def get_embedder() -> Embedder:
    """Per-process singleton (the model takes ~1 s and ~100 MB to load)."""
    settings = get_settings()
    return FastEmbedder(settings.embedding_model, str(settings.models_dir / "fastembed"))
