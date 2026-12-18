"""Embedding providers. Network clients are replaced, so these run offline.

The Gemini defaults must keep producing the key production stored its vectors
under, or every stored video is re-embedded and the old rows stop matching.
"""
import importlib

import pytest


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setenv("LLM_API_KEYS", "key-a,key-b")
    monkeypatch.delenv("EMBEDDING_MODEL", raising=False)
    monkeypatch.delenv("EMBEDDING_DIMENSIONS", raising=False)
    import integrations.embeddings.gemini as module

    return importlib.reload(module)  # module-level defaults read the env above


def test_gemini_defaults_match_the_stored_production_key(gemini):
    assert gemini.GeminiEmbeddings().model_id == "models/gemini-embedding-001@768"


def test_gemini_requests_the_configured_size_and_rotates_keys(gemini, monkeypatch):
    calls = []

    class FakeClient:
        def __init__(self, *, model, google_api_key):
            self.model, self.key = model, google_api_key

        def embed_documents(self, texts, *, output_dimensionality):
            calls.append(("documents", self.model, self.key, output_dimensionality))
            return [[0.0] * output_dimensionality for _ in texts]

        def embed_query(self, text, *, output_dimensionality):
            calls.append(("query", self.model, self.key, output_dimensionality))
            return [0.0] * output_dimensionality

    monkeypatch.setattr(gemini, "GoogleGenerativeAIEmbeddings", FakeClient)
    embeddings = gemini.GeminiEmbeddings()

    assert len(embeddings.embed_documents(["a", "b"])) == 2
    assert len(embeddings.embed_query("q")) == 768
    assert calls == [
        ("documents", "models/gemini-embedding-001", "key-a", 768),
        ("query", "models/gemini-embedding-001", "key-b", 768),
    ]


def test_fireworks_returns_vectors_in_input_order(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEYS", "fw-test-key")
    import integrations.embeddings.fireworks as module

    class Item:
        def __init__(self, index):
            self.index, self.embedding = index, [float(index)]

    class FakeClient:
        class embeddings:
            @staticmethod
            def create(*, model, input):
                return type("Response", (), {"data": [Item(i) for i in reversed(range(len(input)))]})

    monkeypatch.setattr(module, "openai_client", lambda _key: FakeClient())
    embeddings = module.FireworksEmbeddings()
    embeddings.model_id = "some-org/plain-model"  # no nomic task prefixes

    assert embeddings.embed_documents(["a", "b", "c"]) == [[0.0], [1.0], [2.0]]


def test_noop_vectors_differ_by_text_and_fit_the_memory_store():
    from integrations.embeddings.noop import NOOP_DIMENSIONS, NoopEmbeddings
    from integrations.vectorstore.memory import MemoryVectorStore

    embeddings = NoopEmbeddings()
    assert embeddings.embed_query("a") != embeddings.embed_query("b")
    store = MemoryVectorStore()
    store.add_video("v", ["a", "b"], embeddings.embed_documents(["a", "b"]))
    assert store.similarity_search("v", embeddings.embed_query("a"), k=1) == ["a"]
    assert len(embeddings.embed_query("a")) == NOOP_DIMENSIONS
