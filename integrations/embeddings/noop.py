"""Offline embeddings for tests and local development: no network, no keys."""
import hashlib
import struct

NOOP_DIMENSIONS = 16


def _vector(text: str) -> list[float]:
    digest = hashlib.sha256(text.encode("utf-8")).digest()  # 32 bytes = 16 shorts
    return [value / 32768.0 for value in struct.unpack(f">{NOOP_DIMENSIONS}h", digest)]


class NoopEmbeddings:
    model_id = f"noop@{NOOP_DIMENSIONS}"

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [_vector(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return _vector(text)
