"""Pytest bootstrap shared by the whole backend suite.

Sets safe provider defaults *before* Django/settings import so that nothing tries
to read real third-party credentials during collection. Individual tests still
patch `get_llm` etc. where they exercise that behaviour.
"""
import os

os.environ.setdefault("LLM_PROVIDER", "noop")
os.environ.setdefault("EMAIL_PROVIDER", "console")
os.environ.setdefault("ANALYTICS_PROVIDER", "noop")
os.environ.setdefault("EMBEDDING_PROVIDER", "noop")
os.environ.setdefault("VECTORSTORE_PROVIDER", "memory")
os.environ.setdefault("LLM_API_KEYS", "test-key")
os.environ.setdefault("FIREWORKS_API_KEYS", "test-key")
# Forced, not setdefault: settings' load_dotenv() may already have set this
# from .env (dotenv does not override, but it runs before this file on some
# paths), and tests must never talk to the real Paddle API.
os.environ["PAYMENT_PROVIDER"] = "noop"
# Same reasoning: tests must never reach a real bucket. The in-memory provider
# records objects so storage-dependent code (e.g. sync uploads) is inspectable.
os.environ["STORAGE_PROVIDER"] = "memory"
os.environ["PRIVATE_STORAGE_PROVIDER"] = "memory"
