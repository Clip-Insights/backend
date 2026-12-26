import json
import logging
from contextlib import aclosing

from asgiref.sync import sync_to_async

from integrations.registry import get_embeddings, get_llm, get_vectorstore
from utils.db import release_connection
from videos.prompts import CHAT_SYSTEM_PROMPT, build_chat_user_message
from videos.services.chunking import chunk_text

logger = logging.getLogger(__name__)

CHAT_MEMORY_WINDOW = 3
RETRIEVAL_K = 3
MIN_TRANSCRIPT_CHARS = 40
FALLBACK_CONTEXT_CHARS = 4000

CHAT_DONE_FRAME = "data: [DONE]\n\n"
CHAT_ERROR_FRAME = "data: Error: Something went wrong\n\n"
CHAT_ACCOUNTING_ERROR_FRAME = "data: Error: Could not record usage\n\n"


def _history_messages(chat_history: list[dict] | None) -> list[dict]:
    """Normalise client history into role/content dicts, keeping the recent window."""
    messages = []
    for message in (chat_history or [])[-CHAT_MEMORY_WINDOW:]:
        content = (message.get("content") or "").strip()
        if not content:
            continue
        role = "user" if message.get("role") == "user" else "assistant"
        messages.append({"role": role, "content": content})
    return messages


def _store_key(embeddings, youtube_url: str) -> str:
    """Vectors are only comparable within one embedding model, so the storage
    key carries the model identity — switching models re-embeds instead of
    silently searching against stale vectors."""
    return f"{getattr(embeddings, 'model_id', 'default')}::{youtube_url}"


def _retrieve_context(youtube_url: str, transcription: str, user_query: str) -> str | None:
    """Embed the transcript (once per video) and return the top-K chunks for the query.

    Returns None if there is nothing usable to retrieve from or if the vector
    store/embeddings fail — the caller then falls back to the raw transcript so
    chat never breaks.
    """
    if not transcription or len(transcription.strip()) < MIN_TRANSCRIPT_CHARS:
        return None
    try:
        store = get_vectorstore()
        embeddings = get_embeddings()
        key = _store_key(embeddings, youtube_url)

        if not store.has_video(key):
            chunks = chunk_text(transcription)
            if not chunks:
                return None
            store.add_video(key, chunks, embeddings.embed_documents(chunks))

        query_vector = embeddings.embed_query(user_query)
        documents = store.similarity_search(key, query_vector, RETRIEVAL_K)
        return "\n\n".join(documents) if documents else None
    except Exception as exc:
        logger.warning("Vector retrieval failed (%s); falling back to transcript", exc)
        return None


def build_chat_stream(
    youtube_url: str,
    user_query: str,
    transcription: str,
    chat_history: list[dict] | None = None,
    *,
    on_complete=None,
    asgi: bool = False,
):
    """Match the server's iterator protocol so Django never materializes the stream."""
    def prepare():
        try:
            context = _retrieve_context(youtube_url, transcription, user_query)
            if context is None:
                context = (transcription or "")[:FALLBACK_CONTEXT_CHARS]

            messages = _history_messages(chat_history)
            content = build_chat_user_message(context=context, query=user_query)
            messages.append({"role": "user", "content": content})
        finally:
            release_connection()
        return get_llm(), messages

    def finish():
        try:
            if on_complete is not None:
                on_complete()
        except Exception as exc:
            logger.error("Error recording chat usage after stream: %s", exc)
            return CHAT_ACCOUNTING_ERROR_FRAME
        finally:
            release_connection()
        return CHAT_DONE_FRAME

    return _async_stream(prepare, finish) if asgi else _sync_stream(prepare, finish)


def _sync_stream(prepare, finish):
    try:
        llm, messages = prepare()
        for chunk in llm.chat_stream(messages, system=CHAT_SYSTEM_PROMPT):
            yield f"data: {json.dumps(chunk)}\n\n"
    except Exception as exc:
        logger.error("Error during chat streaming: %s", exc)
        yield CHAT_ERROR_FRAME
        return
    yield finish()


async def _async_stream(prepare, finish):
    try:
        llm, messages = await sync_to_async(prepare)()
        async with aclosing(llm.achat_stream(messages, system=CHAT_SYSTEM_PROMPT)) as stream:
            async for chunk in stream:
                yield f"data: {json.dumps(chunk)}\n\n"
    except Exception as exc:
        logger.error("Error during chat streaming: %s", exc)
        yield CHAT_ERROR_FRAME
        return
    yield await sync_to_async(finish)()
