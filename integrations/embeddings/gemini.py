"""Gemini embeddings through langchain-google-genai, using the LLM_API_KEYS rotation.

The defaults reproduce the key production wrote its stored vectors under,
`models/gemini-embedding-001@768`, so existing rows in video_transcript_chunks
(a VECTOR(768) column) stay searchable.
"""
import os

from langchain_google_genai import GoogleGenerativeAIEmbeddings

from integrations.keys import APIKeyManager, load_api_keys

EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "models/gemini-embedding-001")
EMBEDDING_DIMENSIONS = int(os.getenv("EMBEDDING_DIMENSIONS", "768"))


class GeminiEmbeddings:
    def __init__(self):
        self._key_manager = APIKeyManager(load_api_keys("LLM_API_KEYS"))
        self.model = EMBEDDING_MODEL
        self.dimensions = EMBEDDING_DIMENSIONS
        self.model_id = f"{self.model}@{self.dimensions}"

    def _client(self) -> GoogleGenerativeAIEmbeddings:
        return GoogleGenerativeAIEmbeddings(  # type: ignore[call-arg]  # Pydantic field name; alias is api_key
            model=self.model, google_api_key=self._key_manager.get_next_key()
        )

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._client().embed_documents(texts, output_dimensionality=self.dimensions)

    def embed_query(self, text: str) -> list[float]:
        return self._client().embed_query(text, output_dimensionality=self.dimensions)
