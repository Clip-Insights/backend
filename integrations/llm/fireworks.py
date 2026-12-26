"""Fireworks AI LLM provider (OpenAI-compatible API)."""

import asyncio
import os
from typing import TypeVar

import instructor
from openai import AsyncOpenAI
from pydantic import BaseModel

from integrations import fireworks

LLM_MODEL = os.getenv("LLM_MODEL", "accounts/fireworks/models/deepseek-v4-flash")
LLM_TEMPERATURE = float(os.getenv("LLM_TEMPERATURE", "0"))
LLM_MAX_OUTPUT_TOKENS = int(os.getenv("LLM_MAX_OUTPUT_TOKENS", "8000"))

T = TypeVar("T", bound=BaseModel)


class FireworksLLM:
    def __init__(self):
        self._key_manager = fireworks.fireworks_key_manager()

    def _client(self):
        return fireworks.openai_client(self._key_manager.get_next_key())

    def _chat_kwargs(self, *, temperature: float | None):
        temp = temperature if temperature is not None else LLM_TEMPERATURE
        return {
            "model": LLM_MODEL,
            "temperature": temp,
            "max_tokens": LLM_MAX_OUTPUT_TOKENS,
        }

    def complete(self, prompt: str, *, temperature: float | None = None) -> str:
        response = self._client().chat.completions.create(
            messages=[{"role": "user", "content": prompt}],
            **self._chat_kwargs(temperature=temperature),
        )
        return response.choices[0].message.content or ""

    def stream(self, prompt: str, *, temperature: float | None = None):
        stream = self._client().chat.completions.create(
            messages=[{"role": "user", "content": prompt}],
            stream=True,
            **self._chat_kwargs(temperature=temperature),
        )
        for chunk in stream:
            delta = chunk.choices[0].delta.content if chunk.choices else None
            if delta:
                yield delta

    def _chat_request(self, messages, system, temperature):
        api_messages = []
        if system:
            api_messages.append({"role": "system", "content": system})
        for message in messages:
            role = "user" if message.get("role") == "user" else "assistant"
            api_messages.append({"role": role, "content": message.get("content", "")})
        return {"messages": api_messages, "stream": True, **self._chat_kwargs(temperature=temperature)}

    def chat_stream(self, messages: list[dict], *, system: str | None = None, temperature: float | None = None):
        request = self._chat_request(messages, system, temperature)
        finished = False
        with self._client() as client, client.chat.completions.create(**request) as stream:
            for chunk in stream:
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                if choice.delta.content:
                    yield choice.delta.content
                finished = finished or choice.finish_reason is not None
        if not finished:
            raise RuntimeError("Fireworks stream ended without a finish reason")

    def _async_chat_client(self):
        # The SDK loads its chat resources lazily. Resolve them off the event loop.
        client = AsyncOpenAI(api_key=self._key_manager.get_next_key(), base_url=fireworks.FIREWORKS_BASE_URL)
        return client, client.chat.completions

    async def achat_stream(self, messages: list[dict], *, system: str | None = None, temperature: float | None = None):
        request = self._chat_request(messages, system, temperature)
        client, completions = await asyncio.to_thread(self._async_chat_client)
        finished = False
        async with client, await completions.create(**request) as stream:
            async for chunk in stream:
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                if choice.delta.content:
                    yield choice.delta.content
                finished = finished or choice.finish_reason is not None
        if not finished:
            raise RuntimeError("Fireworks stream ended without a finish reason")

    def structured(
        self, prompt: str, response_model: type[T], *, temperature: float | None = None
    ) -> T:
        """Return a validated Pydantic object using instructor for structured output."""
        client = instructor.from_openai(self._client())
        return client.chat.completions.create(
            response_model=response_model,
            messages=[{"role": "user", "content": prompt}],
            **self._chat_kwargs(temperature=temperature),
        )
