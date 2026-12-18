"""Static protocol conformance checks for registered integration adapters.

Type-checked by mypy (under TYPE_CHECKING so importing this module has zero
runtime cost and never instantiates a client or imports optional SDKs).
"""
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from integrations.analytics.base import AnalyticsFetcher
    from integrations.analytics.ga4 import GA4AnalyticsFetcher
    from integrations.analytics.noop import NoopAnalyticsFetcher
    from integrations.email.base import EmailSender
    from integrations.email.console import ConsoleEmailSender
    from integrations.email.resend import ResendEmailSender
    from integrations.email.smtp import SMTPEmailSender
    from integrations.embeddings.base import EmbeddingProvider
    from integrations.embeddings.fireworks import FireworksEmbeddings
    from integrations.embeddings.gemini import GeminiEmbeddings
    from integrations.embeddings.noop import NoopEmbeddings
    from integrations.llm.base import LLMProvider
    from integrations.llm.fireworks import FireworksLLM
    from integrations.llm.gemini import GeminiLLM
    from integrations.llm.noop import NoopLLM
    from integrations.oauth.base import OAuthVerifier
    from integrations.oauth.google import GoogleOAuthVerifier
    from integrations.payment.base import PaymentProvider
    from integrations.payment.noop import NoopPayment
    from integrations.payment.paddle import PaddlePayment
    from integrations.storage.base import ObjectStorageProvider
    from integrations.storage.memory import MemoryStorage
    from integrations.storage.s3 import PrivateS3Storage, S3Storage
    from integrations.transcription.base import TranscriptionProvider
    from integrations.transcription.groq_whisper import GroqWhisperTranscription
    from integrations.vectorstore.base import VectorStoreProvider
    from integrations.vectorstore.cockroach import CockroachVectorStore
    from integrations.vectorstore.memory import MemoryVectorStore

    def _check_adapters(
        fireworks_llm: FireworksLLM,
        gemini_llm: GeminiLLM,
        noop_llm: NoopLLM,
        groq_tx: GroqWhisperTranscription,
        fireworks_emb: FireworksEmbeddings,
        gemini_emb: GeminiEmbeddings,
        noop_emb: NoopEmbeddings,
        cockroach_vs: CockroachVectorStore,
        memory_vs: MemoryVectorStore,
        s3_storage: S3Storage,
        private_s3_storage: PrivateS3Storage,
        memory_storage: MemoryStorage,
        smtp_email: SMTPEmailSender,
        console_email: ConsoleEmailSender,
        resend_email: ResendEmailSender,
        google_oauth: GoogleOAuthVerifier,
        ga4_analytics: GA4AnalyticsFetcher,
        noop_analytics: NoopAnalyticsFetcher,
        paddle_payment: PaddlePayment,
        noop_payment: NoopPayment,
    ) -> None:
        _llms: tuple[LLMProvider, ...] = (fireworks_llm, gemini_llm, noop_llm)
        _tx: tuple[TranscriptionProvider, ...] = (groq_tx,)
        _embs: tuple[EmbeddingProvider, ...] = (fireworks_emb, gemini_emb, noop_emb)
        _vs: tuple[VectorStoreProvider, ...] = (cockroach_vs, memory_vs)
        _storage: tuple[ObjectStorageProvider, ...] = (s3_storage, private_s3_storage, memory_storage)
        _email: tuple[EmailSender, ...] = (smtp_email, console_email, resend_email)
        _oauth: tuple[OAuthVerifier, ...] = (google_oauth,)
        _analytics: tuple[AnalyticsFetcher, ...] = (ga4_analytics, noop_analytics)
        _payment: tuple[PaymentProvider, ...] = (paddle_payment, noop_payment)
        del _llms, _tx, _embs, _vs, _storage, _email, _oauth, _analytics, _payment
