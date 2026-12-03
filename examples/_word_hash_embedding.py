"""A dependency-free embedding model for examples, tests and benchmarks.

It implements RetrievalLoom's ``EmbeddingModelABC`` with hashed bag-of-words
vectors, so texts that share words rank close together. Replace it with a real
model (see ``_bge_m3_embedding.py``) in production.
"""

from __future__ import annotations

import hashlib
import math
from typing import TYPE_CHECKING

from retrievalloom.contracts.component import ComponentInfo, make_info
from retrievalloom.contracts.models import EmbeddingModelABC

if TYPE_CHECKING:
    from collections.abc import Sequence


class WordHashEmbedding(EmbeddingModelABC):
    """Hashed bag-of-words vectors with a small bias so no vector is zero."""

    dimensions = 64

    @property
    def info(self) -> ComponentInfo:
        return make_info(
            component="embedding",
            implementation="example.word-hash",
            version="1",
            model_identity="word-hash",
            dimensions=self.dimensions,
        )

    async def embed_documents(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        return [await self.embed_query(text) for text in texts]

    async def embed_query(self, text: str) -> Sequence[float]:
        vector = [0.0] * self.dimensions
        vector[0] = 0.01
        for word in text.casefold().split():
            digest = hashlib.sha256(word.encode()).digest()
            vector[int.from_bytes(digest[:4], "big") % self.dimensions] += 1.0
        norm = math.sqrt(sum(value * value for value in vector))
        return [value / norm for value in vector]
