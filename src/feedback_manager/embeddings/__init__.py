"""Embedding-space metadata recorded on learned artifacts.

Embedding models plug into RetrievalLoom through its ``EmbeddingModelABC``.
"""

from feedback_manager.embeddings.models import EmbeddingSpace

__all__ = ["EmbeddingSpace"]
