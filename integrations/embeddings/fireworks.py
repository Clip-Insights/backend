"""Fireworks embeddings through its OpenAI-compatible API, using FIREWORKS_API_KEYS."""
import os

from integrations.fireworks import fireworks_key_manager, openai_client

# 768 dimensions, the size of the existing video_transcript_chunks column.
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "nomic-ai/nomic-embed-text-v1.5")

# Nomic models are trained with task prefixes and retrieve worse without them.
_NOMIC_DOCUMENT, _NOMIC_QUERY = "search_document: ", "search_query: "


class FireworksEmbeddings:
    def __init__(self):
        self._key_manager = fireworks_key_manager()
        self.model_id = EMBEDDING_MODEL

    def _embed(self, texts: list[str], prefix: str) -> list[list[float]]:
        if "nomic-embed" in self.model_id:
            texts = [prefix + text for text in texts]
        client = openai_client(self._key_manager.get_next_key())
        response = client.embeddings.create(model=self.model_id, input=texts)
        return [item.embedding for item in sorted(response.data, key=lambda item: item.index)]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._embed(texts, _NOMIC_DOCUMENT)

    def embed_query(self, text: str) -> list[float]:
        return self._embed([text], _NOMIC_QUERY)[0]
