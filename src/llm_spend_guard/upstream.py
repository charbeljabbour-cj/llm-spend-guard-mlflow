"""Upstream LLM providers: a deterministic offline mock and an HTTP passthrough."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import AsyncIterator
from typing import Any, Protocol

import httpx

from llm_spend_guard.tokens import (
    DEFAULT_MAX_COMPLETION_TOKENS,
    estimate_embedding_tokens,
    estimate_messages_tokens,
    estimate_text_tokens,
)

JsonDict = dict[str, Any]


class UpstreamError(Exception):
    """The upstream provider failed; the reservation should be released."""

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"upstream returned {status_code}: {body[:200]}")
        self.status_code = status_code
        self.body = body


class Upstream(Protocol):
    async def chat(self, payload: JsonDict) -> JsonDict: ...

    def stream_chat(self, payload: JsonDict) -> AsyncIterator[JsonDict]: ...

    async def embeddings(self, payload: JsonDict) -> JsonDict: ...

    async def aclose(self) -> None: ...


_WORDS = (
    "budget",
    "forecast",
    "token",
    "ledger",
    "policy",
    "model",
    "trace",
    "cost",
    "team",
    "project",
    "latency",
    "reservation",
    "reconcile",
    "catalog",
    "quota",
    "usage",
    "report",
    "alert",
    "override",
    "window",
)


class MockUpstream:
    """Offline provider that produces deterministic text and OpenAI-style usage.

    The reply length is derived from a hash of the prompt and capped by ``max_tokens``
    so tests can reason about costs without any network access.
    """

    def __init__(self, reply_words: int = 24, fail_with: int | None = None) -> None:
        self.reply_words = reply_words
        self.fail_with = fail_with
        self.calls = 0

    def _reply(self, payload: JsonDict) -> tuple[str, int, int]:
        messages = payload.get("messages", [])
        prompt_tokens = estimate_messages_tokens(messages)
        seed = hashlib.sha256(json.dumps(messages, sort_keys=True).encode()).digest()
        stream = bytearray()
        block = seed
        while len(stream) < self.reply_words:
            stream.extend(block)
            block = hashlib.sha256(block).digest()
        words = [_WORDS[b % len(_WORDS)] for b in stream[: self.reply_words]]
        text = " ".join(words)
        cap = int(
            payload.get("max_completion_tokens")
            or payload.get("max_tokens")
            or DEFAULT_MAX_COMPLETION_TOKENS
        )
        completion_tokens = min(estimate_text_tokens(text), cap)
        return text, prompt_tokens, completion_tokens

    def _check(self) -> None:
        self.calls += 1
        if self.fail_with is not None:
            raise UpstreamError(self.fail_with, '{"error":"mock failure"}')

    async def chat(self, payload: JsonDict) -> JsonDict:
        self._check()
        text, prompt_tokens, completion_tokens = self._reply(payload)
        return {
            "id": f"chatcmpl-mock-{self.calls}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": payload.get("model", "unknown"),
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }

    async def stream_chat(self, payload: JsonDict) -> AsyncIterator[JsonDict]:
        self._check()
        text, prompt_tokens, completion_tokens = self._reply(payload)
        base = {
            "id": f"chatcmpl-mock-{self.calls}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": payload.get("model", "unknown"),
        }
        for index, word in enumerate(text.split(" ")):
            piece = word if index == 0 else f" {word}"
            yield {
                **base,
                "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
            }
        yield {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
        include_usage = bool((payload.get("stream_options") or {}).get("include_usage"))
        if include_usage:
            yield {
                **base,
                "choices": [],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            }

    async def embeddings(self, payload: JsonDict) -> JsonDict:
        self._check()
        inputs = payload.get("input", "")
        items = [inputs] if isinstance(inputs, str) else list(inputs)
        data = []
        for index, item in enumerate(items):
            digest = hashlib.sha256(str(item).encode()).digest()
            vector = [round((b - 128) / 128, 4) for b in digest[:8]]
            data.append({"object": "embedding", "index": index, "embedding": vector})
        tokens = estimate_embedding_tokens([str(i) for i in items])
        return {
            "object": "list",
            "model": payload.get("model", "unknown"),
            "data": data,
            "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
        }

    async def aclose(self) -> None:
        return None


class HttpUpstream:
    """Forwards requests to any OpenAI-compatible endpoint."""

    def __init__(self, base_url: str, api_key: str, timeout_s: float = 120.0) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout_s,
        )

    async def _post(self, path: str, payload: JsonDict) -> JsonDict:
        response = await self._client.post(path, json=payload)
        if response.status_code >= 400:
            raise UpstreamError(response.status_code, response.text)
        body: JsonDict = response.json()
        return body

    async def chat(self, payload: JsonDict) -> JsonDict:
        return await self._post("/chat/completions", payload)

    async def stream_chat(self, payload: JsonDict) -> AsyncIterator[JsonDict]:
        async with self._client.stream("POST", "/chat/completions", json=payload) as response:
            if response.status_code >= 400:
                body = (await response.aread()).decode("utf-8", "replace")
                raise UpstreamError(response.status_code, body)
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[len("data:") :].strip()
                if not data or data == "[DONE]":
                    continue
                chunk: JsonDict = json.loads(data)
                yield chunk

    async def embeddings(self, payload: JsonDict) -> JsonDict:
        return await self._post("/embeddings", payload)

    async def aclose(self) -> None:
        await self._client.aclose()
