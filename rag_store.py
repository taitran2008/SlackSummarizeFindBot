"""Persistent Chroma store for Slack message chunks.

Strategy: one chunk per Slack message. The ID `{channel_id}:{ts}` makes
upserts idempotent — re-running ingest, or handling `message_changed`
events, simply overwrites the same row. Deletes use the same ID.

For retrieval the store can either return raw hits (used by `/find`)
or expand each hit to its full thread (used by topic-mode summaries).
"""
from __future__ import annotations

import os
from typing import Any, Iterable

import chromadb

from embeddings import embed_query, embed_texts

_DATA_DIR = os.getenv("RAG_DATA_DIR", "./data/chroma")
_COLLECTION_NAME = "slack_messages"

_SKIP_SUBTYPES = {
    "channel_join",
    "channel_leave",
    "channel_topic",
    "channel_purpose",
    "channel_name",
    "bot_add",
    "bot_remove",
}

_chroma_client: chromadb.api.ClientAPI | None = None


def _client() -> chromadb.api.ClientAPI:
    global _chroma_client
    if _chroma_client is None:
        os.makedirs(_DATA_DIR, exist_ok=True)
        _chroma_client = chromadb.PersistentClient(path=_DATA_DIR)
    return _chroma_client


def collection():
    return _client().get_or_create_collection(
        name=_COLLECTION_NAME,
        metadata={"hnsw:space": "cosine"},
    )


# ---------- write path -------------------------------------------------------


def _format_chunk_text(message: dict, author: str) -> str:
    text = (message.get("text") or "").strip()
    return f"{author}: {text}" if text else ""


def _is_indexable(message: dict) -> bool:
    if message.get("subtype") in _SKIP_SUBTYPES:
        return False
    if not (message.get("text") or "").strip():
        return False
    return True


def chunks_from_messages(
    messages: Iterable[dict],
    *,
    channel_id: str,
    channel_name: str,
    user_lookup: dict[str, str],
) -> tuple[list[str], list[dict], list[str]]:
    """Turn raw Slack messages into (documents, metadatas, ids) — one per msg."""
    docs, metas, ids = [], [], []
    for m in messages:
        if not _is_indexable(m):
            continue
        ts = m.get("ts")
        if not ts:
            continue
        author_id = m.get("user") or m.get("bot_id") or ""
        author = user_lookup.get(author_id, author_id or "unknown")
        doc = _format_chunk_text(m, author)
        if not doc:
            continue
        docs.append(doc)
        metas.append(
            {
                "channel_id": channel_id,
                "channel_name": channel_name,
                "ts": ts,
                "thread_ts": m.get("thread_ts") or ts,
                "user": author_id,
                "author": author,
            }
        )
        ids.append(f"{channel_id}:{ts}")
    return docs, metas, ids


def upsert_messages(
    messages: Iterable[dict],
    *,
    channel_id: str,
    channel_name: str,
    user_lookup: dict[str, str],
) -> int:
    docs, metas, ids = chunks_from_messages(
        messages,
        channel_id=channel_id,
        channel_name=channel_name,
        user_lookup=user_lookup,
    )
    if not docs:
        return 0
    embs = embed_texts(docs)
    collection().upsert(ids=ids, documents=docs, metadatas=metas, embeddings=embs)
    return len(docs)


def delete_message(channel_id: str, ts: str) -> None:
    try:
        collection().delete(ids=[f"{channel_id}:{ts}"])
    except Exception:
        pass


# ---------- read path --------------------------------------------------------


def search(
    query: str,
    *,
    k: int = 10,
    channel_ids: Iterable[str] | None = None,
) -> list[dict]:
    """Return top-k hits as a list of {document, metadata, distance} dicts."""
    if not query.strip():
        return []
    emb = embed_query(query)
    where: dict[str, Any] | None = None
    if channel_ids:
        ids = list(channel_ids)
        where = {"channel_id": {"$in": ids}} if len(ids) > 1 else {"channel_id": ids[0]}
    res = collection().query(
        query_embeddings=[emb],
        n_results=k,
        where=where,
    )
    docs = (res.get("documents") or [[]])[0]
    metas = (res.get("metadatas") or [[]])[0]
    dists = (res.get("distances") or [[]])[0]
    out = []
    for doc, meta, dist in zip(docs, metas, dists):
        out.append({"document": doc, "metadata": meta or {}, "distance": dist})
    return out


def expand_hit_to_thread(hit: dict) -> dict | None:
    """Return {channel_id, thread_ts} so the caller can pull the full thread."""
    meta = hit.get("metadata") or {}
    channel_id = meta.get("channel_id")
    thread_ts = meta.get("thread_ts") or meta.get("ts")
    if not channel_id or not thread_ts:
        return None
    return {"channel_id": channel_id, "thread_ts": thread_ts}


def stats() -> dict:
    try:
        return {"count": collection().count(), "data_dir": _DATA_DIR}
    except Exception as exc:
        return {"error": str(exc), "data_dir": _DATA_DIR}
