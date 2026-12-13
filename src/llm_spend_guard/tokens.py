"""Offline, dependency-free token estimation.

Exact tokenizers need vocabulary files that are usually downloaded at runtime, which
breaks air-gapped deployments and deterministic tests. Budget enforcement only needs a
conservative upper bound before the call, because the real usage reported by the
provider is reconciled afterwards. The heuristic below deliberately overestimates
slightly for English prose and code.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from typing import Any

CHARS_PER_TOKEN = 3.6
MESSAGE_OVERHEAD_TOKENS = 4
REPLY_PRIMER_TOKENS = 3
DEFAULT_MAX_COMPLETION_TOKENS = 1024

_WORDISH = re.compile(r"\w+|[^\w\s]", re.UNICODE)


def estimate_text_tokens(text: str) -> int:
    """Estimate tokens for ``text`` as the max of a char-based and a word-based bound."""
    if not text:
        return 0
    by_chars = math.ceil(len(text) / CHARS_PER_TOKEN)
    by_pieces = len(_WORDISH.findall(text))
    return max(by_chars, by_pieces)


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                parts.append(str(part["text"]))
        return "\n".join(parts)
    return ""


def estimate_messages_tokens(messages: Iterable[Mapping[str, Any]]) -> int:
    """Estimate prompt tokens for an OpenAI-style ``messages`` array."""
    total = REPLY_PRIMER_TOKENS
    for message in messages:
        total += MESSAGE_OVERHEAD_TOKENS
        total += estimate_text_tokens(str(message.get("role", "")))
        total += estimate_text_tokens(_content_text(message.get("content")))
        name = message.get("name")
        if isinstance(name, str):
            total += estimate_text_tokens(name)
    return total


def estimate_embedding_tokens(inputs: str | list[str]) -> int:
    """Estimate tokens for an embeddings ``input`` field."""
    if isinstance(inputs, str):
        return estimate_text_tokens(inputs)
    return sum(estimate_text_tokens(item) for item in inputs)
