import importlib
import os
import threading
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from integrations.analytics.base import AnalyticsFetcher
    from integrations.email.base import EmailSender
    from integrations.embeddings.base import EmbeddingProvider
    from integrations.llm.base import LLMProvider
    from integrations.oauth.base import OAuthVerifier
    from integrations.payment.base import PaymentProvider
    from integrations.storage.base import ObjectStorageProvider
    from integrations.transcription.base import TranscriptionProvider
    from integrations.vectorstore.base import VectorStoreProvider

_PROVIDERS = {
    "llm": {
        "fireworks": "integrations.llm.fireworks.FireworksLLM",
        "gemini": "integrations.llm.gemini.GeminiLLM",
        "noop": "integrations.llm.noop.NoopLLM",
    },
    "transcription": {
        "groq": "integrations.transcription.groq_whisper.GroqWhisperTranscription",
    },
    "embedding": {
        "fireworks": "integrations.embeddings.fireworks.FireworksEmbeddings",
        "gemini": "integrations.embeddings.gemini.GeminiEmbeddings",
        "noop": "integrations.embeddings.noop.NoopEmbeddings",
    },
    "vectorstore": {
        "cockroach": "integrations.vectorstore.cockroach.CockroachVectorStore",
        "memory": "integrations.vectorstore.memory.MemoryVectorStore",
    },
    "storage": {
        "s3": "integrations.storage.s3.S3Storage",
        "memory": "integrations.storage.memory.MemoryStorage",
    },
    # Same providers, separate capability: a bucket without public access.
    "private_storage": {
        "s3": "integrations.storage.s3.PrivateS3Storage",
        "memory": "integrations.storage.memory.MemoryStorage",
    },
    "email": {
        "smtp": "integrations.email.smtp.SMTPEmailSender",
        "console": "integrations.email.console.ConsoleEmailSender",
        "resend": "integrations.email.resend.ResendEmailSender",
    },
    "oauth": {
        "google": "integrations.oauth.google.GoogleOAuthVerifier",
    },
    "analytics": {
        "ga4": "integrations.analytics.ga4.GA4AnalyticsFetcher",
        "noop": "integrations.analytics.noop.NoopAnalyticsFetcher",
    },
    "payment": {
        "paddle": "integrations.payment.paddle.PaddlePayment",
        "noop": "integrations.payment.noop.NoopPayment",
    },
}

# Env var and default provider for each kind. The getters below and the Django
# system check (core/checks.py) both read this, so they cannot drift apart.
_SELECTORS = {
    "llm": ("LLM_PROVIDER", "fireworks"),
    "transcription": ("TRANSCRIPTION_PROVIDER", "groq"),
    "embedding": ("EMBEDDING_PROVIDER", "fireworks"),
    "vectorstore": ("VECTORSTORE_PROVIDER", "cockroach"),
    "storage": ("STORAGE_PROVIDER", "s3"),
    "private_storage": ("PRIVATE_STORAGE_PROVIDER", None),  # falls back to STORAGE_PROVIDER
    "email": ("EMAIL_PROVIDER", "smtp"),
    "oauth": ("OAUTH_PROVIDER", "google"),
    "analytics": ("ANALYTICS_PROVIDER", "ga4"),
    "payment": ("PAYMENT_PROVIDER", "paddle"),
}

_singletons: dict = {}
_lock = threading.Lock()


def _import_class(dotted: str):
    module_path, class_name = dotted.rsplit(".", 1)
    return getattr(importlib.import_module(module_path), class_name)


def configured_provider(kind: str) -> tuple[str, str]:
    """Return (env var, provider name) for a kind without importing or building it."""
    env_var, default = _SELECTORS[kind]
    if default is None:
        default = os.getenv("STORAGE_PROVIDER", "s3")
    return env_var, os.getenv(env_var, default).lower()


def invalid_providers() -> list[str]:
    """Describe every configured provider name that is not registered. Builds nothing."""
    problems = []
    for kind in _SELECTORS:
        env_var, provider = configured_provider(kind)
        if provider not in _PROVIDERS[kind]:
            problems.append(f"{env_var}={provider!r} is not one of {sorted(_PROVIDERS[kind])}")
    return problems


def _get(kind: str) -> Any:
    env_var, provider = configured_provider(kind)
    options = _PROVIDERS[kind]
    if provider not in options:
        raise ValueError(f"Unknown {env_var}={provider!r}. Valid: {list(options)}")
    key = f"{kind}:{provider}"
    if key not in _singletons:
        with _lock:
            if key not in _singletons:
                _singletons[key] = _import_class(options[provider])()
    return _singletons[key]


def get_llm() -> "LLMProvider":
    return cast("LLMProvider", _get("llm"))


def get_transcription() -> "TranscriptionProvider":
    return cast("TranscriptionProvider", _get("transcription"))


def get_embeddings() -> "EmbeddingProvider":
    return cast("EmbeddingProvider", _get("embedding"))


def get_vectorstore() -> "VectorStoreProvider":
    return cast("VectorStoreProvider", _get("vectorstore"))


def get_storage() -> "ObjectStorageProvider":
    return cast("ObjectStorageProvider", _get("storage"))


def get_private_storage() -> "ObjectStorageProvider":
    """Storage for objects only reachable via presigned URLs (synced screenshots)."""
    return cast("ObjectStorageProvider", _get("private_storage"))


def get_email() -> "EmailSender":
    return cast("EmailSender", _get("email"))


def get_oauth() -> "OAuthVerifier":
    return cast("OAuthVerifier", _get("oauth"))


def get_analytics() -> "AnalyticsFetcher":
    return cast("AnalyticsFetcher", _get("analytics"))


def get_payment() -> "PaymentProvider":
    return cast("PaymentProvider", _get("payment"))
