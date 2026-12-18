from typing import Protocol


class EmbeddingProvider(Protocol):
    """Turns text into vectors for the per-video RAG store.

    `model_id` prefixes every vector-store key (see videos/services/chat.py), so
    vectors from different models or sizes are never compared. Changing what a
    provider returns for `model_id` makes every stored video re-embed.
    """

    model_id: str

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...
