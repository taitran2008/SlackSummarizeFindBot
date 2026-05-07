"""MiniMax embeddings via the OpenAI-compatible /v1/embeddings endpoint.

Reuses OPENAI_API_KEY + OPENAI_BASE_URL from .env. The default embedding
model targets MiniMax (`embo-01`); change EMBEDDING_MODEL in .env if you
point the bot at another provider.
"""
from __future__ import annotations

import os
from typing import Iterable

from openai import OpenAI

_DEFAULT_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.minimax.io/v1")
_EMBED_MODEL = os.getenv("EMBEDDING_MODEL", "embo-01")
_BATCH_SIZE = int(os.getenv("EMBEDDING_BATCH_SIZE", "32"))

_client: OpenAI | None = None


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is not set")
        _client = OpenAI(api_key=api_key, base_url=_DEFAULT_BASE_URL)
    return _client


def _batched(items: list[str], size: int) -> Iterable[list[str]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def embed_texts(texts: list[str], *, model: str | None = None) -> list[list[float]]:
    """Embed a batch of strings. Returns one vector per input, same order."""
    if not texts:
        return []
    client = _get_client()
    out: list[list[float]] = []
    for batch in _batched(texts, _BATCH_SIZE):
        res = client.embeddings.create(model=model or _EMBED_MODEL, input=batch)
        # OpenAI SDK returns data sorted by `index`, but be defensive.
        ordered = sorted(res.data, key=lambda d: d.index)
        out.extend(d.embedding for d in ordered)
    return out


def embed_query(text: str, *, model: str | None = None) -> list[float]:
    return embed_texts([text], model=model)[0]
